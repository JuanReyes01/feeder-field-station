"""Whether each trap reaches the gateway directly or through a relay trap
(LINK_REPORT, docs/protocol/messages.md): what the home page and the log say."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from feeder_station.adapters.store import Store
from feeder_station.app import create_app
from feeder_station.domain import payloads
from feeder_station.domain.events import StationEvent
from feeder_station.domain.traps import TrapState

RELAY = 0x9AB4
FAR = 0x5E28


def _client(tmp_path: Path) -> tuple[TestClient, Store]:
    store = Store(tmp_path / "station.db")
    client = TestClient(create_app(store=store))
    for node_id in (RELAY, FAR):
        with client.app.state.registry_lock:  # type: ignore[attr-defined]
            client.app.state.registry.heartbeat(  # type: ignore[attr-defined]
                node_id, TrapState.IDLE, at=datetime.now(UTC), targets_version=1
            )
    return client, store


def _report(store: Store, node_id: int, payload: bytes, msg_id: int, at: float) -> None:
    decoded = payloads.decode_link_report(payload)
    store.append(
        StationEvent(
            source="node",
            node_id=node_id,
            msg_type=payloads.LINK_REPORT,
            msg_id=msg_id,
            node_epoch=None,
            tag=None,
            fields={
                "reason": decoded.reason,
                "via_relay": decoded.via_relay,
                "parent": decoded.parent,
                "parent_rssi": decoded.parent_rssi,
                "children": [list(child) for child in decoded.children],
            },
            payload=payload,
        ),
        received_epoch=at,
        clock_trust="ntp",
    )


def _links(client: TestClient) -> dict[int, dict[str, object] | None]:
    return {t["node_id"]: t["link"] for t in client.get("/api/overview").json()["traps"]}


def test_the_home_page_says_which_trap_relays_and_which_goes_through_it(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    now = time.time()
    # The relay: direct to the gateway, carrying the far trap.
    _report(store, RELAY, bytes([1, 0, 0, 0, 0xC4, 1, 0x28, 0x5E, 0xB0, 3, 0]), 10, now)
    # The far trap: through the relay.
    _report(store, FAR, bytes([1, 1, 0xB4, 0x9A, 0xBD, 0]), 11, now)
    links = _links(client)
    relay, far = links[RELAY], links[FAR]
    assert relay is not None and far is not None
    assert (relay["via_relay"], relay["parent"], relay["rssi"]) == (False, None, -60)
    assert relay["children"] == [{"node_id": FAR, "rssi": -80, "frames": 3}]
    assert (far["via_relay"], far["parent"], far["rssi"], far["fresh"]) == (True, RELAY, -67, True)


def test_a_trap_with_older_firmware_has_no_link(tmp_path: Path) -> None:
    client, _ = _client(tmp_path)
    assert _links(client) == {RELAY: None, FAR: None}


def test_an_old_report_is_marked_as_not_fresh(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    _report(store, FAR, bytes([0, 0, 0, 0, 0xC4, 0]), 5, time.time() - 600)
    far = _links(client)[FAR]
    assert far is not None and far["fresh"] is False


def test_the_log_records_changes_of_path_not_the_periodic_reports(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    now = time.time()
    _report(store, FAR, bytes([1, 1, 0xB4, 0x9A, 0xBD, 0]), 1, now)
    _report(store, FAR, bytes([0, 1, 0xB4, 0x9A, 0xBD, 0]), 2, now)
    _report(store, RELAY, bytes([1, 0, 0, 0, 0xC4, 1, 0x28, 0x5E, 0xB0, 3, 0]), 3, now)
    texts = [e["text"] for e in client.get("/api/log?kind=connections").json()["events"]]
    assert texts.count("Conectada por relay, a través de la trampa 9AB4, señal -67 dBm") == 1
    assert "Conectada directo a la gateway, señal -60 dBm · hace relay para 5E28" in texts
