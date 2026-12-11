"""Where each trap is, and was: a place and its coordinates with history
(SCHEMA_VERSION 10). Exports put every read and visit at the place the trap
was in that moment, not where it is today."""

import csv
import io
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from feeder_station.adapters.store import Store
from feeder_station.app import create_app
from feeder_station.domain.traps import CaptureReport, TrapState
from tests.test_app_station import TAG_A, _import, _read

# 2026-11-20 and 2026-12-07, by the station's clock.
NOV_20 = 1795186800
DEC_07 = 1796652000


def _client(tmp_path: Path) -> tuple[TestClient, Store]:
    store = Store(tmp_path / "station.db")
    return TestClient(create_app(store=store)), store


def _local(epoch: float) -> str:
    # The station's local time, as the page sends it.
    return datetime.fromtimestamp(epoch, tz=UTC).astimezone().strftime("%Y-%m-%dT%H:%M")


def _rows(client: TestClient, url: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(client.get(url).content.decode("utf-8-sig"))))


def test_a_trap_starts_with_no_location(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    assert client.get("/api/traps/1/locations").json() == {"locations": []}


def test_correcting_a_trap_with_no_location_gives_it_one_from_its_first_message(
    tmp_path: Path,
) -> None:
    client, store = _client(tmp_path)
    _read(store, TAG_A, NOV_20)
    body = {"place": "Caseta exterior", "lat": 4.336712, "lon": -74.364021, "alt": 1750}
    [here] = client.put("/api/traps/1/location", json=body).json()["locations"]
    assert (here["place"], here["lat"], here["lon"], here["alt"]) == (
        "Caseta exterior",
        4.336712,
        -74.364021,
        1750,
    )
    assert here["since"] == NOV_20 and here["until"] is None
    # The name says where it is.
    assert store.trap_profiles()[1].name == "Caseta exterior"


def test_moving_a_trap_closes_where_it_was(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    _read(store, TAG_A, NOV_20)
    client.put("/api/traps/1/location", json={"place": "Bebedero del jardín"})
    moved = client.post(
        "/api/traps/1/locations",
        json={
            "place": "Caseta exterior",
            "lat": 4.336712,
            "lon": -74.364021,
            "since": _local(DEC_07),
        },
    )
    assert moved.status_code == 200, moved.text
    now_here, before = moved.json()["locations"]
    assert now_here["place"] == "Caseta exterior" and now_here["until"] is None
    assert before["place"] == "Bebedero del jardín"
    assert before["until"] == now_here["since"] == DEC_07 // 60 * 60
    assert store.trap_profiles()[1].name == "Caseta exterior"


def test_a_move_has_to_be_after_the_current_place_and_not_in_the_future(
    tmp_path: Path,
) -> None:
    client, store = _client(tmp_path)
    _read(store, TAG_A, DEC_07)
    client.put("/api/traps/1/location", json={"place": "Jardín"})
    early = client.post("/api/traps/1/locations", json={"place": "X", "since": _local(NOV_20)})
    assert early.status_code == 422
    future = client.post("/api/traps/1/locations", json={"place": "X", "since": "2099-01-01T00:00"})
    assert future.status_code == 422


def test_coordinates_go_in_pairs_and_within_range(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    assert client.put("/api/traps/1/location", json={"lat": 4.3}).status_code == 422
    assert client.put("/api/traps/1/location", json={"lat": 91, "lon": 0}).status_code == 422
    assert client.put("/api/traps/1/location", json={"lat": 4, "lon": -181}).status_code == 422


def test_a_past_location_is_edited_between_its_neighbours(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    _read(store, TAG_A, NOV_20)
    client.put("/api/traps/1/location", json={"place": "Banco de pruebas"})
    client.post("/api/traps/1/locations", json={"place": "Jardín", "since": _local(DEC_07)})
    _, first = client.get("/api/traps/1/locations").json()["locations"]
    fixed = client.patch(
        f"/api/traps/1/locations/{first['id']}",
        json={"place": "Banco de pruebas", "lat": 4.33695, "lon": -74.36348},
    )
    assert fixed.status_code == 200
    assert fixed.json()["locations"][1]["lat"] == 4.33695
    # Not after the next location starts.
    late = client.patch(
        f"/api/traps/1/locations/{first['id']}", json={"since": _local(DEC_07 + 3600)}
    )
    assert late.status_code == 422
    # The name follows the current place only.
    assert store.trap_profiles()[1].name == "Jardín"


def test_a_location_of_another_trap_is_not_edited(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    _read(store, TAG_A, NOV_20)
    [here] = client.put("/api/traps/1/location", json={"place": "Jardín"}).json()["locations"]
    assert client.patch(f"/api/traps/2/locations/{here['id']}", json={}).status_code == 404


def test_exports_carry_the_place_and_coordinates_of_that_day(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    _import(client)
    _read(store, TAG_A, NOV_20, seq=1)
    _read(store, TAG_A, DEC_07 + 600, seq=2)
    client.put(
        "/api/traps/1/location",
        json={"place": "Bebedero del jardín", "lat": 4.33695, "lon": -74.36348},
    )
    client.post(
        "/api/traps/1/locations",
        json={
            "place": "Caseta exterior",
            "lat": 4.336712,
            "lon": -74.364021,
            "alt": 1750,
            "since": _local(DEC_07),
        },
    )
    for url in ("/api/export/reads.csv", "/api/export/visits.csv"):
        rows = _rows(client, url)
        # Reads come oldest first, visits newest first.
        assert sorted((r["lugar"], r["latitud"], r["longitud"], r["altitud_m"]) for r in rows) == [
            ("Bebedero del jardín", "4.336950", "-74.363480", ""),
            ("Caseta exterior", "4.336712", "-74.364021", "1750"),
        ]


def test_the_visits_of_each_place_are_counted(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    _read(store, TAG_A, NOV_20, seq=1)
    _read(store, TAG_A, NOV_20 + 60, seq=2)
    _read(store, TAG_A, DEC_07 + 600, seq=3)
    client.put("/api/traps/1/location", json={"place": "Jardín"})
    client.post("/api/traps/1/locations", json={"place": "Caseta", "since": _local(DEC_07)})
    now_here, before = client.get("/api/traps/1/locations").json()["locations"]
    assert (now_here["visits"], before["visits"]) == (1, 2)


def test_the_overview_says_where_each_trap_is(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    _read(store, TAG_A, NOV_20)
    app = client.app
    with app.state.registry_lock:  # type: ignore[attr-defined]
        app.state.registry.heartbeat(1, TrapState.IDLE, at=datetime.now(UTC))  # type: ignore[attr-defined]
    client.patch("/api/traps/1/profile", json={"number": 4})
    client.put("/api/traps/1/location", json={"place": "Caseta exterior", "lat": 4.3, "lon": -74.3})
    [trap] = client.get("/api/overview").json()["traps"]
    assert trap["name"] == "Trampa 4 · Caseta exterior"
    assert (trap["location"]["lat"], trap["location"]["lon"]) == (4.3, -74.3)


def test_a_version_9_database_keeps_its_places_as_first_locations(tmp_path: Path) -> None:
    path = tmp_path / "station.db"
    store = Store(path)
    _read(store, TAG_A, NOV_20)
    store.update_trap_profile(1, {"name": "Comedero del jardín"})
    store.update_trap_profile(2, {"number": 3})
    store.close()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE trap_location")
    conn.execute("UPDATE meta SET value = '9' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    reopened = Store(path)
    [first] = reopened.trap_locations()
    assert (first.node_id, first.since, first.place, first.lat) == (
        1,
        NOV_20,
        "Comedero del jardín",
        None,
    )
    reopened.close()
    # An older station writing 9 back must not duplicate it.
    conn = sqlite3.connect(path)
    conn.execute("UPDATE meta SET value = '9' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    assert len(Store(path).trap_locations()) == 1


def test_specimens_say_where_each_tag_was_last_read(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    _import(client)
    _read(store, TAG_A, NOV_20, node_id=1, seq=1)
    _read(store, TAG_A, DEC_07, node_id=2, seq=1)
    row = next(
        s
        for s in client.get("/api/specimens").json()["specimens"]
        if s["tag"] == TAG_A.hex().upper()
    )
    assert row["seen_at"] == {"1": NOV_20, "2": DEC_07}


def _beat(client: TestClient, node_id: int, *, new_firmware: bool) -> None:
    app = client.app
    capture = CaptureReport(capturing=True, pause_at_utc_min=None) if new_firmware else None
    with app.state.registry_lock:  # type: ignore[attr-defined]
        app.state.registry.heartbeat(  # type: ignore[attr-defined]
            node_id, TrapState.ARMED, at=datetime.now(UTC), capture=capture
        )


def _pits(n: int) -> list[str]:
    return [f"{0x03843D00000000 + i:014X}" for i in range(n)]


def test_a_trap_on_older_firmware_is_held_to_130_tags(tmp_path: Path) -> None:
    """Compatibility: a station update must not send a trap a list its
    firmware refuses whole (before 2026-12-07 it reassembles 5 parts)."""
    client, _ = _client(tmp_path)
    _beat(client, 1, new_firmware=False)
    _beat(client, 2, new_firmware=True)
    old = client.post(
        "/api/specimens/interest/change",
        json={"action": "add", "node_id": 1, "entries": _pits(131)},
    )
    assert old.status_code == 422
    assert "firmware anterior admite hasta 130" in old.json()["detail"]
    fits = client.post(
        "/api/specimens/interest/change",
        json={"action": "add", "node_id": 1, "entries": _pits(130)},
    )
    assert fits.status_code == 200
    new = client.post(
        "/api/specimens/interest/change",
        json={"action": "add", "node_id": 2, "entries": _pits(300)},
    )
    assert new.status_code == 200
    limits = {t["node_id"]: t["list_limit"] for t in client.get("/api/overview").json()["traps"]}
    assert limits == {1: 130, 2: 832}


def test_the_page_has_the_lists_screen_the_trap_menu_and_the_location_form() -> None:
    html = (
        Path(__file__).resolve().parents[1] / "src" / "feeder_station" / "static" / "index.html"
    ).read_text(encoding="utf-8")
    for needle in (
        'href="#/listas"',
        "function renderListas()",
        "Quitar todos de todas las trampas",
        "Vaciar la lista",
        'id="nav-traps"',
        "Ir a una trampa",
        "Mover la trampa",
        "Corregir esta ubicación",
        "Sin capturar desde",
        "Asignar ${plan.birdsAssigned} a las trampas donde se vieron",
    ):
        assert needle in html, needle
