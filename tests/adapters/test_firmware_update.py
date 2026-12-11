"""Firmware over USB: the catalog (GitHub and files) and the update itself,
against a fake board whose flash is a bytearray -- so every test can check
the one promise that matters: the board's memory is the same after."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from feeder_station.adapters.firmware_update import FirmwareCatalog, FirmwareUpdater
from feeder_station.domain import firmware as fw
from tests.firmware_images import (
    GATEWAY_NAMESPACES,
    NEW_LAYOUT,
    OLD_LAYOUT,
    FakeBoard,
    app_image,
    package_zip,
)

TRAP_MAC = bytes.fromhex("a842e3119ab4")
GATEWAY_MAC = bytes.fromhex("a842e3a9ce2c")


def _gateway_board(**changes: Any) -> FakeBoard:
    """Juan's gateway: rc11 firmware, which does not say what it is, and
    nothing of a trap's in its memory."""
    return FakeBoard(mac=GATEWAY_MAC, namespaces=GATEWAY_NAMESPACES, **changes)


class _Clock:
    def __init__(self) -> None:
        self.now = 1_796_800_000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Releases:
    """What GitHub's releases API answers, plus the files it serves."""

    def __init__(self) -> None:
        self.releases: list[dict[str, Any]] = []
        self.files: dict[str, bytes] = {}
        self.downloads: list[str] = []
        self.fail: Exception | None = None

    def add(
        self, tag: str, packages: dict[str, bytes], *, prerelease: bool = False, digest: bool = True
    ) -> None:
        assets = []
        for name, raw in packages.items():
            url = f"https://github.test/{tag}/{name}"
            self.files[url] = raw
            assets.append(
                {
                    "name": name,
                    "browser_download_url": url,
                    "digest": f"sha256:{hashlib.sha256(raw).hexdigest()}" if digest else None,
                }
            )
        self.releases.append(
            {
                "tag_name": tag,
                "draft": False,
                "prerelease": prerelease,
                "html_url": f"https://github.test/releases/{tag}",
                "assets": assets,
            }
        )

    def fetch(self) -> list[dict[str, Any]]:
        if self.fail is not None:
            raise self.fail
        return self.releases

    def download(self, url: str, target: Path) -> None:
        self.downloads.append(url)
        target.write_bytes(self.files[url])


def _catalog(
    tmp_path: Path, releases: _Releases | None = None, station: str = "0.2.0-rc12"
) -> FirmwareCatalog:
    source = releases or _Releases()
    return FirmwareCatalog(
        tmp_path / "firmware",
        station_version=station,
        fetch=source.fetch,
        download=source.download,
    )


# ---- catalog ------------------------------------------------------------------------


def test_the_newest_release_of_each_kind_is_downloaded_once(tmp_path: Path) -> None:
    releases = _Releases()
    releases.add(
        "v0.2.0-rc11",
        {"FirmwareTrampa-0.2.0-rc11.zip": package_zip(version="0.2.0-rc11", min_station="")},
    )
    releases.add(
        "v0.2.0-rc12",
        {
            "FirmwareTrampa-0.2.0-rc12.zip": package_zip(version="0.2.0-rc12"),
            "FirmwareGateway-0.2.0-rc12.zip": package_zip(kind="gateway", version="0.2.0-rc12"),
        },
        prerelease=True,
    )
    catalog = _catalog(tmp_path, releases)
    view = catalog.check()
    assert view["check_error"] is None
    assert view["newest"]["trap"]["version"] == "0.2.0-rc12"
    assert view["newest"]["gateway"]["version"] == "0.2.0-rc12"
    assert view["newest"]["trap"]["source"] == "github"
    assert len(releases.downloads) == 2
    catalog.check()
    assert len(releases.downloads) == 2  # already here, same SHA-256


def test_firmware_for_a_newer_station_is_skipped_with_a_note(tmp_path: Path) -> None:
    releases = _Releases()
    releases.add(
        "v0.2.0-rc12", {"FirmwareTrampa-0.2.0-rc12.zip": package_zip(version="0.2.0-rc12")}
    )
    releases.add(
        "v0.3.0",
        {"FirmwareTrampa-0.3.0.zip": package_zip(version="0.3.0", min_station="0.3.0")},
    )
    view = _catalog(tmp_path, releases).check()
    assert view["newest"]["trap"]["version"] == "0.2.0-rc12"
    assert view["skipped"] == [{"kind": "trap", "version": "0.3.0", "min_station": "0.3.0"}]


def test_a_final_station_is_not_offered_test_firmware(tmp_path: Path) -> None:
    releases = _Releases()
    releases.add(
        "v0.2.0", {"FirmwareTrampa-0.2.0.zip": package_zip(version="0.2.0", min_station="0.2.0")}
    )
    releases.add(
        "v0.2.1-rc1",
        {"FirmwareTrampa-0.2.1-rc1.zip": package_zip(version="0.2.1-rc1", min_station="0.2.0")},
        prerelease=True,
    )
    view = _catalog(tmp_path, releases, station="0.2.0").check()
    assert view["newest"]["trap"]["version"] == "0.2.0"


def test_a_damaged_download_is_not_kept(tmp_path: Path) -> None:
    releases = _Releases()
    releases.add("v0.2.0-rc12", {"FirmwareTrampa-0.2.0-rc12.zip": package_zip()})
    url = releases.releases[0]["assets"][0]["browser_download_url"]
    releases.files[url] = b"truncated"
    catalog = _catalog(tmp_path, releases)
    view = catalog.check()
    assert "dañado" in view["check_error"]
    assert view["newest"]["trap"] is None
    assert list((tmp_path / "firmware").glob("*.zip")) == []


def test_no_internet_keeps_what_is_already_here(tmp_path: Path) -> None:
    releases = _Releases()
    catalog = _catalog(tmp_path, releases)
    catalog.add_file(package_zip(version="0.2.0-rc12"))
    releases.fail = OSError("Name or service not known")
    view = catalog.check()
    assert view["check_error"].startswith("No se pudo consultar GitHub")
    assert view["newest"]["trap"]["version"] == "0.2.0-rc12"
    assert view["newest"]["trap"]["source"] == "archivo"


def test_a_file_the_operator_gives_is_checked_and_named_like_a_release(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    cached = catalog.add_file(package_zip(kind="gateway", version="0.2.0-rc12"))
    assert cached.file == "FirmwareGateway-0.2.0-rc12.zip"
    with pytest.raises(fw.FirmwareError):
        catalog.add_file(b"not a zip")


# ---- the update -----------------------------------------------------------------------


class _Gateway:
    """The station's link: open on ``device`` when connected; while it is
    down, ``known`` is what SerialGateway.known_port would answer."""

    def __init__(
        self,
        device: str | None = "/dev/ttyUSB0",
        connected: bool = True,
        *,
        known: tuple[str | None, bool] | None = None,
        heard: bool = True,
    ) -> None:
        self.calls: list[str] = []
        self._device = device
        self._connected = connected
        self._known = known if known is not None else (device, True)
        self.heard = heard

    def known_port(self) -> tuple[str | None, bool]:
        if self._connected:
            return self._device, True
        return self._known

    @property
    def link_state(self) -> Any:
        class _State:
            pass

        state = _State()
        state.device = self._device if self._connected else None  # type: ignore[attr-defined]
        state.connected = self._connected  # type: ignore[attr-defined]
        return state

    def suspend(self, reason: str, *, timeout: float = 5.0) -> bool:
        self.calls.append("suspend")
        self._connected = False
        return True

    def resume(self) -> None:
        self.calls.append("resume")
        self._connected = True


def _updater(
    tmp_path: Path,
    board: FakeBoard,
    *,
    gateway: _Gateway | None = None,
    trap_seen: Callable[[int], tuple[float | None, bool | None]] | None = None,
    clock: _Clock | None = None,
    known_trap: Callable[[int], bool] | None = None,
    gateway_macs: list[bytes] | None = None,
) -> tuple[FirmwareUpdater, list[dict[str, Any]]]:
    published: list[dict[str, Any]] = []
    clock = clock or _Clock()
    macs = gateway_macs if gateway_macs is not None else []
    updater = FirmwareUpdater(
        catalog=_catalog(tmp_path),
        connect=lambda device, baud: board,
        backups=tmp_path / "respaldos",
        gateway=gateway,
        trap_seen=trap_seen or (lambda node_id: (clock.now, True)),
        publish=published.append,
        known_trap=known_trap or (lambda node_id: False),
        gateway_macs=lambda: tuple(macs),
        remember_gateway=macs.append,
        clock=clock,
        sleep=clock.sleep,
        list_ports=lambda: [
            {"device": "/dev/ttyUSB0", "description": "CP2102", "vid": 0x10C4, "pid": 0xEA60},
            {"device": "/dev/ttyUSB1", "description": "USB Serial", "vid": 0x1A86, "pid": 0x7523},
        ],
        run=lambda work: work(),
    )
    return updater, published


def _memory(board: FakeBoard, layout: Any) -> dict[str, bytes]:
    return {
        name: bytes(board.flash[offset : offset + size])
        for name, ptype, _s, offset, size in layout
        if ptype == 1
    }


def test_a_trap_from_rc11_gets_the_new_firmware_and_keeps_its_memory(tmp_path: Path) -> None:
    board = FakeBoard(layout=OLD_LAYOUT)
    before = _memory(board, OLD_LAYOUT)
    updater, published = _updater(tmp_path, board, trap_seen=lambda node_id: (2e9, True))
    cached = updater.catalog.add_file(package_zip(version="0.2.0-rc12"))
    job = updater.start(device="/dev/ttyUSB1", file=cached.file, expect_mac=TRAP_MAC)

    assert job.state == "done", job.message
    assert (job.node_id, job.before, job.version) == (0x9AB4, "v0.2.0-rc11", "0.2.0-rc12")
    assert job.radio == "back"
    assert job.written and not job.restored
    assert _memory(board, OLD_LAYOUT) == before
    # The three images are where the new table says.
    package = cached.package
    for image in package.images:
        assert bytes(board.flash[image.offset : image.end]) == image.data
    assert "reset" in board.calls and board.closed
    # Nothing was ever written over the memory.
    writes = [call for call in board.calls if call.startswith("write")]
    assert writes == ["write 0x1000 0x6000", "write 0x8000 0xc00", "write 0x20000 0x1000"]
    # The backup is on disk, byte for byte, with how to put it back.
    backup = Path(job.backup or "")
    info = json.loads((backup / "respaldo.json").read_text())
    assert [p["name"] for p in info["partitions"]] == ["nvs", "phy_init"]
    assert (backup / "nvs-0x9000.bin").read_bytes() == before["nvs"]
    assert info["firmware_before"] == "v0.2.0-rc11"
    assert any("nueva" in note or "partición" in note for note in job.notes)
    assert published and published[-1] == {"type": "firmware_job"}


def test_the_operator_is_told_the_trap_now_starts_paused(tmp_path: Path) -> None:
    board = FakeBoard(layout=OLD_LAYOUT)
    clock = _Clock()
    seen = {"supported": False}

    def trap_seen(node_id: int) -> tuple[float | None, bool | None]:
        return clock.now, seen["supported"]

    updater, _ = _updater(tmp_path, board, trap_seen=trap_seen, clock=clock)
    cached = updater.catalog.add_file(package_zip())
    original_reset = board.reset

    def reset() -> None:
        original_reset()
        seen["supported"] = True

    board.reset = reset  # type: ignore[method-assign]
    job = updater.start(device="/dev/ttyUSB1", file=cached.file, expect_mac=TRAP_MAC)
    assert job.state == "done"
    assert "arranca en pausa" in (job.message or "")


def test_memory_that_changed_while_writing_is_put_back(tmp_path: Path) -> None:
    board = FakeBoard(layout=NEW_LAYOUT, version="v0.2.0-rc12")
    before = _memory(board, NEW_LAYOUT)
    board.corrupt_on_write = (0x9100, b"\x00" * 32)
    updater, _ = _updater(tmp_path, board)
    cached = updater.catalog.add_file(package_zip(version="0.2.1"))
    job = updater.start(device="/dev/ttyUSB1", file=cached.file, expect_mac=TRAP_MAC)
    assert job.state == "done", job.message
    assert job.restored
    assert _memory(board, NEW_LAYOUT) == before


def test_another_board_on_the_port_is_not_written(tmp_path: Path) -> None:
    board = FakeBoard(mac=bytes.fromhex("a842e3115e28"))
    updater, _ = _updater(tmp_path, board)
    cached = updater.catalog.add_file(package_zip())
    job = updater.start(device="/dev/ttyUSB1", file=cached.file, expect_mac=TRAP_MAC)
    assert job.state == "failed"
    assert "ya no es la que se reconoció" in (job.message or "")
    assert "No se escribió nada" in (job.message or "")
    assert not any(call.startswith("write") for call in board.calls)


def test_firmware_that_would_move_the_memory_is_not_written(tmp_path: Path) -> None:
    board = FakeBoard(layout=NEW_LAYOUT)
    updater, _ = _updater(tmp_path, board)
    cached = updater.catalog.add_file(
        package_zip(layout=OLD_LAYOUT, version="0.2.0-rc11", min_station="")
    )
    job = updater.start(device="/dev/ttyUSB1", file=cached.file, expect_mac=TRAP_MAC)
    assert job.state == "failed"
    assert "nvs_tgt" in (job.message or "")
    assert not any(call.startswith("write") for call in board.calls)
    assert job.backup is None


def test_a_write_cut_halfway_says_so_and_leaves_the_memory(tmp_path: Path) -> None:
    board = FakeBoard(layout=OLD_LAYOUT)
    before = _memory(board, OLD_LAYOUT)
    board.fail_write_after = 0x6000
    updater, _ = _updater(tmp_path, board)
    cached = updater.catalog.add_file(package_zip())
    job = updater.start(device="/dev/ttyUSB1", file=cached.file, expect_mac=TRAP_MAC)
    assert job.state == "failed"
    assert "no terminó" in (job.message or "")
    assert _memory(board, OLD_LAYOUT) == before
    assert board.closed


def test_a_trap_that_never_comes_back_by_radio_is_reported(tmp_path: Path) -> None:
    board = FakeBoard()
    updater, _ = _updater(tmp_path, board, trap_seen=lambda node_id: (None, None))
    cached = updater.catalog.add_file(package_zip())
    job = updater.start(device="/dev/ttyUSB1", file=cached.file, expect_mac=TRAP_MAC)
    assert job.state == "done"
    assert job.radio == "silent"
    assert "no se ha oído por radio" in (job.message or "")


def test_trap_firmware_never_goes_to_the_gateways_port(tmp_path: Path) -> None:
    board = FakeBoard()
    updater, _ = _updater(tmp_path, board, gateway=_Gateway("/dev/ttyUSB0"))
    cached = updater.catalog.add_file(package_zip())
    with pytest.raises(fw.FirmwareError, match="puerto de la gateway"):
        updater.start(device="/dev/ttyUSB0", file=cached.file, expect_mac=TRAP_MAC)
    with pytest.raises(fw.FirmwareError, match="puerto de la gateway"):
        updater.probe("/dev/ttyUSB0")
    assert board.calls == []
    ports = updater.ports()
    assert [(p["device"], p["gateway"]) for p in ports["ports"]] == [
        ("/dev/ttyUSB0", True),
        ("/dev/ttyUSB1", False),
    ]
    assert (ports["gateway_known"], ports["gateway_connected"]) == (True, True)


def test_the_gateway_lets_go_of_its_port_while_it_is_updated(tmp_path: Path) -> None:
    board = _gateway_board()
    gateway = _Gateway("/dev/ttyUSB0")
    macs: list[bytes] = []
    updater, _ = _updater(tmp_path, board, gateway=gateway, gateway_macs=macs)
    cached = updater.catalog.add_file(package_zip(kind="gateway"))
    job = updater.start(device="/dev/ttyUSB0", file=cached.file, expect_mac=None)
    assert job.state == "done", job.message
    assert gateway.calls == ["suspend", "resume"]
    assert job.radio == "back"
    assert "gateway volvió" in (job.message or "")
    # From now on this board is known as a gateway.
    assert macs == [GATEWAY_MAC]


def test_a_failed_gateway_update_still_gives_the_port_back(tmp_path: Path) -> None:
    board = _gateway_board()
    board.fail_write_after = 0
    gateway = _Gateway("/dev/ttyUSB0")
    updater, _ = _updater(tmp_path, board, gateway=gateway)
    cached = updater.catalog.add_file(package_zip(kind="gateway"))
    job = updater.start(device="/dev/ttyUSB0", file=cached.file, expect_mac=None)
    assert job.state == "failed"
    assert gateway.calls == ["suspend", "resume"]


def test_probe_says_who_is_plugged_in(tmp_path: Path) -> None:
    board = FakeBoard(layout=OLD_LAYOUT, version="v0.2.0-rc11")
    updater, _ = _updater(tmp_path, board)
    info = updater.probe("/dev/ttyUSB1").view()
    assert info["mac"] == "a8:42:e3:11:9a:b4"
    assert info["node_id"] == 0x9AB4
    assert info["layout"] == "anterior"
    assert info["memory"] == ["nvs", "phy_init"]
    assert info["firmware"]["version"] == "v0.2.0-rc11"
    assert info["flash_mb"] == 2
    assert (info["kind"], info["kind_why"]) == ("trap", "su memoria tiene datos de trampa")
    assert board.calls[-2:] == ["reset", "close"]
    assert not any(call.startswith("write") for call in board.calls)


def test_one_update_at_a_time(tmp_path: Path) -> None:
    board = FakeBoard()
    pending: list[Callable[[], None]] = []
    updater = FirmwareUpdater(
        catalog=_catalog(tmp_path),
        connect=lambda device, baud: board,
        backups=tmp_path / "respaldos",
        gateway=None,
        trap_seen=lambda node_id: (None, None),
        publish=lambda event: None,
        run=pending.append,
    )
    cached = updater.catalog.add_file(package_zip())
    updater.start(device="/dev/ttyUSB1", file=cached.file, expect_mac=TRAP_MAC)
    with pytest.raises(fw.FirmwareError, match="en curso"):
        updater.start(device="/dev/ttyUSB2", file=cached.file, expect_mac=TRAP_MAC)


# ---- trap or gateway -----------------------------------------------------------------


def _start(updater: FirmwareUpdater, kind: str = "trap", **changes: Any) -> Any:
    cached = updater.catalog.add_file(package_zip(kind=kind))
    arguments: dict[str, Any] = {
        "device": "/dev/ttyUSB1",
        "file": cached.file,
        "expect_mac": TRAP_MAC if kind == "trap" else None,
    }
    arguments.update(changes)
    return updater.start(**arguments)


def _wrote(board: FakeBoard) -> bool:
    return any(call.startswith("write") for call in board.calls)


def test_with_the_link_down_and_no_way_to_tell_the_screen_is_told_so(tmp_path: Path) -> None:
    gateway = _Gateway("/dev/ttyUSB0", connected=False, known=(None, False))
    updater, _ = _updater(tmp_path, FakeBoard(), gateway=gateway)
    ports = updater.ports()
    assert (ports["gateway_device"], ports["gateway_known"]) == (None, False)
    assert not any(p["gateway"] for p in ports["ports"])


def test_the_remembered_gateway_port_is_marked_while_the_link_is_down(tmp_path: Path) -> None:
    gateway = _Gateway("/dev/ttyUSB0", connected=False, known=("/dev/ttyUSB0", True))
    board = _gateway_board()
    updater, _ = _updater(tmp_path, board, gateway=gateway)
    ports = updater.ports()
    assert ports["gateway_known"] and not ports["gateway_connected"]
    assert [p["device"] for p in ports["ports"] if p["gateway"]] == ["/dev/ttyUSB0"]
    # The operator can still ask what it is (the link is not holding it).
    assert updater.probe("/dev/ttyUSB0").kind.kind is None
    # But trap firmware needs proof it is a trap: this one gives none.
    job = _start(updater, device="/dev/ttyUSB0", expect_mac=GATEWAY_MAC, unknown_ok=True)
    assert job.state == "failed"
    assert "puerto de la gateway" in (job.message or "")
    assert not _wrote(board)


def test_trap_firmware_never_goes_onto_a_board_that_says_it_is_the_gateway(
    tmp_path: Path,
) -> None:
    board = _gateway_board(version="v0.2.0-rc12", project="CICG-gateway")
    updater, _ = _updater(tmp_path, board)
    assert updater.probe("/dev/ttyUSB1").kind == fw.BoardKind(
        "gateway", "su firmware es el de gateway"
    )
    job = _start(updater, expect_mac=GATEWAY_MAC, unknown_ok=True)
    assert job.state == "failed"
    assert "Esta placa es la gateway" in (job.message or "")
    assert not _wrote(board)


def test_trap_firmware_never_goes_onto_a_board_updated_as_the_gateway(tmp_path: Path) -> None:
    board = _gateway_board()
    updater, _ = _updater(tmp_path, board, gateway_macs=[GATEWAY_MAC])
    job = _start(updater, expect_mac=GATEWAY_MAC, unknown_ok=True)
    assert job.state == "failed"
    assert "actualizó como gateway" in (job.message or "")
    assert not _wrote(board)


def test_gateway_firmware_never_goes_onto_a_trap(tmp_path: Path) -> None:
    board = FakeBoard()  # rc11: its NVS has "hello" and "trapstate"
    gateway = _Gateway("/dev/ttyUSB0", connected=False, known=(None, False))
    updater, _ = _updater(tmp_path, board, gateway=gateway)
    job = _start(updater, kind="gateway", unknown_ok=True)
    assert job.state == "failed"
    assert "Esta placa es una trampa" in (job.message or "")
    assert not _wrote(board)


def test_a_board_that_says_nothing_needs_the_operators_word(tmp_path: Path) -> None:
    board = FakeBoard(namespaces=())  # a new DevKit, say, with someone else's app
    updater, _ = _updater(tmp_path, board)
    job = _start(updater)
    assert job.state == "failed"
    assert "no sabe si esta placa es una trampa" in (job.message or "")
    assert not _wrote(board)
    job = _start(updater, unknown_ok=True)
    assert job.state == "done", job.message


def test_a_trap_the_station_has_heard_by_radio_needs_no_more_proof(tmp_path: Path) -> None:
    board = FakeBoard(namespaces=())
    updater, _ = _updater(tmp_path, board, known_trap=lambda node_id: node_id == 0x9AB4)
    assert updater.probe("/dev/ttyUSB1").kind.kind == "trap"
    assert _start(updater).state == "done"


def test_the_job_says_what_memory_the_board_has_now(tmp_path: Path) -> None:
    board = FakeBoard(layout=OLD_LAYOUT)
    updater, _ = _updater(tmp_path, board)
    view = _start(updater).view()
    assert view["state"] == "done", view["message"]
    assert (view["kept"], view["added"], view["board_kind"]) == (
        ["nvs", "phy_init"],
        ["nvs_tgt"],
        "trap",
    )


def test_a_port_the_station_opened_but_never_heard_from_is_explained(tmp_path: Path) -> None:
    # Automatic mode, gateway unplugged: the station opened the only port,
    # which is a trap's.
    gateway = _Gateway("/dev/ttyUSB1", heard=False)
    updater, _ = _updater(tmp_path, FakeBoard(), gateway=gateway)
    with pytest.raises(fw.FirmwareError, match="no ha recibido nada"):
        updater.probe("/dev/ttyUSB1")
    with pytest.raises(fw.FirmwareError, match="no ha recibido nada"):
        _start(updater)


def test_a_package_whose_firmware_is_for_the_other_kind_is_refused() -> None:
    gateway_app = app_image("v0.2.0-rc12", project="CICG-gateway")
    with pytest.raises(fw.FirmwareError, match="el de gateway"):
        fw.read_package(package_zip(kind="trap", app=gateway_app))
    trap_app = app_image("v0.2.0-rc12", project="CICG-trampa")
    assert fw.read_package(package_zip(kind="trap", app=trap_app)).app is not None
