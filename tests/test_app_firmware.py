"""The firmware routes: what the station can install, who is plugged in,
and an update followed to the end -- with a fake board behind the updater."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from feeder_station.adapters.firmware_update import FirmwareCatalog, FirmwareUpdater
from feeder_station.adapters.settings import load_settings
from feeder_station.adapters.store import Store
from feeder_station.app import create_app
from feeder_station.domain.traps import TrapState
from tests.firmware_images import OLD_LAYOUT, FakeBoard, package_zip

NOW = 1_796_800_000.0


def _client(tmp_path: Path, board: FakeBoard) -> tuple[TestClient, Store]:
    store = Store(tmp_path / "station.db")
    app = create_app(store=store)
    app.state.firmware = FirmwareUpdater(
        catalog=FirmwareCatalog(
            tmp_path / "firmware",
            station_version="0.2.0-rc12",
            fetch=list,
            download=lambda url, target: None,
        ),
        connect=lambda device, baud: board,
        backups=tmp_path / "respaldos" / "firmware",
        gateway=None,
        trap_seen=lambda node_id: (NOW + 1e6, True),
        publish=lambda event: None,
        known_trap=lambda node_id: False,
        clock=lambda: NOW,
        sleep=lambda seconds: None,
        list_ports=lambda: [
            {"device": "/dev/ttyUSB1", "description": "USB Serial", "vid": 0x1A86, "pid": 0x7523}
        ],
        run=lambda work: work(),
    )
    return TestClient(app), store


def test_a_station_with_a_store_offers_firmware_updates(tmp_path: Path) -> None:
    client = TestClient(create_app(store=Store(tmp_path / "station.db")))
    view = client.get("/api/firmware").json()
    assert view["newest"] == {"trap": None, "gateway": None}
    assert view["folder"].endswith("firmware")
    assert view["job"] is None


def test_without_a_store_there_is_nowhere_to_keep_firmware() -> None:
    client = TestClient(create_app())
    assert client.get("/api/firmware").status_code == 503


def test_upload_probe_and_update_a_trap(tmp_path: Path) -> None:
    board = FakeBoard(layout=OLD_LAYOUT)
    client, store = _client(tmp_path, board)
    store.update_trap_profile(0x9AB4, {"number": 3})
    client.app.state.registry.heartbeat(  # type: ignore[attr-defined]
        0x9AB4, TrapState.ARMED, at=_at(NOW)
    )

    uploaded = client.post("/api/firmware/upload", content=package_zip(version="0.2.0-rc12"))
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["newest"]["trap"]["version"] == "0.2.0-rc12"
    bad = client.post("/api/firmware/upload", content=b"hola")
    assert bad.status_code == 422

    ports = client.get("/api/firmware/ports").json()
    assert ports["ports"][0]["device"] == "/dev/ttyUSB1"

    probe = client.post("/api/firmware/probe", json={"device": "/dev/ttyUSB1"}).json()
    assert probe["node_id"] == 0x9AB4
    assert probe["firmware"]["version"] == "v0.2.0-rc11"
    assert probe["layout"] == "anterior"
    assert (probe["trap"]["node_id"], probe["trap"]["number"]) == (0x9AB4, 3)
    assert probe["trap"]["capture_supported"] is False

    started = client.post(
        "/api/firmware/update",
        json={
            "device": "/dev/ttyUSB1",
            "file": "FirmwareTrampa-0.2.0-rc12.zip",
            "mac": probe["mac"],
        },
    )
    assert started.status_code == 202, started.text
    job = client.get("/api/firmware/job").json()
    assert job["state"] == "done", job
    assert job["before"] == "v0.2.0-rc11"
    assert Path(job["backup"]).is_dir()
    assert (job["kept"], job["added"], job["board_kind"]) == (
        ["nvs", "phy_init"],
        ["nvs_tgt"],
        "trap",
    )
    assert probe["kind"] == "trap"


def test_a_board_that_says_nothing_is_written_only_when_the_operator_confirms(
    tmp_path: Path,
) -> None:
    board = FakeBoard(namespaces=())
    client, _ = _client(tmp_path, board)
    client.post("/api/firmware/upload", content=package_zip())
    probe = client.post("/api/firmware/probe", json={"device": "/dev/ttyUSB1"}).json()
    assert (probe["kind"], probe["trap"]) == (None, None)
    request = {"device": "/dev/ttyUSB1", "file": "FirmwareTrampa-0.2.0-rc12.zip"}
    client.post("/api/firmware/update", json={**request, "mac": probe["mac"]})
    assert client.get("/api/firmware/job").json()["state"] == "failed"
    client.post("/api/firmware/update", json={**request, "mac": probe["mac"], "unknown_ok": True})
    assert client.get("/api/firmware/job").json()["state"] == "done"


def test_the_gateway_a_station_updates_is_remembered_by_its_mac(tmp_path: Path) -> None:
    settings = tmp_path / "station.settings.json"
    app = create_app(store=Store(tmp_path / "station.db"), settings_path=settings)
    updater = app.state.firmware
    updater._remember_gateway(bytes.fromhex("a842e3a9ce2c"))
    assert load_settings(settings).gateway_macs == ("a8:42:e3:a9:ce:2c",)
    assert tuple(updater._gateway_macs()) == (bytes.fromhex("a842e3a9ce2c"),)
    # A station started again knows it too.
    again = create_app(store=Store(tmp_path / "station.db"), settings_path=settings)
    assert tuple(again.state.firmware._gateway_macs()) == (bytes.fromhex("a842e3a9ce2c"),)


def test_the_firmware_view_says_whether_the_gateways_port_is_known(tmp_path: Path) -> None:
    client = TestClient(create_app(store=Store(tmp_path / "station.db")))
    view = client.get("/api/firmware").json()
    assert (view["gateway_device"], view["gateway_known"]) == (None, True)


def test_a_trap_update_needs_the_board_it_recognised(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, FakeBoard())
    client.post("/api/firmware/upload", content=package_zip())
    refused = client.post(
        "/api/firmware/update",
        json={"device": "/dev/ttyUSB1", "file": "FirmwareTrampa-0.2.0-rc12.zip"},
    )
    assert refused.status_code == 409
    unknown = client.post(
        "/api/firmware/update",
        json={"device": "/dev/ttyUSB1", "file": "FirmwareTrampa-9.zip", "mac": "a8:42:e3:11:9a:b4"},
    )
    assert unknown.status_code == 409


def test_the_page_has_the_firmware_screen(tmp_path: Path) -> None:
    client = TestClient(create_app())
    page = client.get("/").text
    assert "#/firmware" in page
    assert "Actualizar por USB" in page


def _at(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=UTC)
