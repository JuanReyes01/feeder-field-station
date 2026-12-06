"""Calibrating a trap's latch from the station (CALIBRATE/CALIBRATION,
docs/protocol/messages.md). A fake trap answers through the real ingest
path, following the firmware's rules (apps/reader/main.c, handle_calibrate)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from feeder_station import app as app_module
from feeder_station.adapters.ingest import ingest_frame
from feeder_station.adapters.store import Store
from feeder_station.app import create_app
from feeder_station.domain import frames, payloads

NODE = 0x9AB4


@dataclass
class FakeTrap:
    """Answers each CALIBRATE like the firmware does; `silent` drops them."""

    store: Store
    client: TestClient
    silent: bool = False
    refuse_save: int | None = None
    calibrating: bool = False
    angle: int | None = None
    released: int | None = None
    armed: int | None = None
    sent: list[frames.Frame] = field(default_factory=list)
    next_uplink_id: int = 1

    def write_frame(self, raw: bytes) -> bool:
        frame = frames.decode(raw)
        self.sent.append(frame)
        if self.silent:
            return True
        action, angle, released, armed = frame.payload
        result = payloads.CALIBRATION_OK
        if action == payloads.CALIBRATE_START:
            self.calibrating = True
        elif action == payloads.CALIBRATE_MOVE:
            self.calibrating, self.angle = True, angle
        elif action == payloads.CALIBRATE_SAVE:
            if self.refuse_save is not None:
                result = self.refuse_save
            else:
                self.calibrating, self.released, self.armed = True, released, armed
        elif action == payloads.CALIBRATE_END:
            self.calibrating, self.angle = False, None
        self.report(answers=frame.msg_id, action=action, result=result)
        return True

    def report(
        self,
        *,
        answers: int = 0,
        action: int = payloads.CALIBRATION_UNSOLICITED,
        result: int = payloads.CALIBRATION_OK,
    ) -> None:
        def byte(value: int | None) -> int:
            return payloads.CALIBRATION_NONE if value is None else value

        payload = bytes(
            [
                answers & 0xFF,
                answers >> 8,
                action,
                result,
                1 if self.calibrating else 0,
                byte(self.angle),
                byte(self.released),
                byte(self.armed),
            ]
        )
        uplink = frames.Frame(
            msg_type=payloads.CALIBRATION, node_id=NODE, msg_id=self.next_uplink_id, payload=payload
        )
        self.next_uplink_id += 1
        app = self.client.app
        ingest_frame(
            frames.encode(uplink),
            store=self.store,
            ack_port=self,
            registry=app.state.registry,  # type: ignore[attr-defined]
            publish=lambda _event: None,
            received_epoch=time.time(),
            clock_trust="ntp",
        )


def _station(tmp_path: Path) -> tuple[TestClient, FakeTrap]:
    store = Store(tmp_path / "station.db")
    client = TestClient(create_app(store=store))
    trap = FakeTrap(store=store, client=client)
    client.app.state.gateway = trap  # type: ignore[attr-defined]
    return client, trap


def _calibrate(client: TestClient, **body: object) -> dict[str, object]:
    response = client.post(f"/api/traps/{NODE}/calibration", json=body)
    assert response.status_code == 200, response.text
    result: dict[str, object] = response.json()
    return result


def test_a_trap_is_calibrated_step_by_step_and_answers_each_step(tmp_path: Path) -> None:
    client, trap = _station(tmp_path)
    assert _calibrate(client, action="start")["calibrating"] is True
    assert _calibrate(client, action="move", angle=72)["angle"] == 72
    saved = _calibrate(client, action="save", released=70, armed=50)
    assert (saved["released"], saved["armed"]) == (70, 50)
    assert saved["saved_epoch"] is not None
    done = _calibrate(client, action="end")
    assert (done["calibrating"], done["released"], done["armed"]) == (False, 70, 50)
    # Each request is its own CALIBRATE, with its own msg_id for the answer.
    assert [f.msg_type for f in trap.sent] == [payloads.CALIBRATE] * 4
    assert len({f.msg_id for f in trap.sent}) == 4
    assert all(f.node_id == NODE for f in trap.sent)


def test_the_home_page_shows_what_the_trap_reported(tmp_path: Path) -> None:
    client, trap = _station(tmp_path)
    with client.app.state.registry_lock:  # type: ignore[attr-defined]
        from datetime import UTC, datetime

        from feeder_station.domain.traps import TrapState

        client.app.state.registry.heartbeat(  # type: ignore[attr-defined]
            NODE, TrapState.IDLE, at=datetime.now(UTC), targets_version=1
        )
    [before] = client.get("/api/overview").json()["traps"]
    assert before["calibration"]["supported"] is False
    trap.released, trap.armed = 70, 50
    trap.report()  # what a trap with new firmware says after HELLO
    [after] = client.get("/api/overview").json()["traps"]
    assert after["calibration"]["supported"] is True
    assert (after["calibration"]["released"], after["calibration"]["armed"]) == (70, 50)


def test_the_station_remembers_angles_a_trap_lost(tmp_path: Path) -> None:
    """A trap whose NVS was erased reports no angles; the page offers the old ones."""
    client, trap = _station(tmp_path)
    _calibrate(client, action="save", released=70, armed=50)
    trap.released = trap.armed = None
    trap.report()
    view = _calibrate(client, action="report")
    assert (view["released"], view["armed"]) == (None, None)
    remembered = view["remembered"]
    assert isinstance(remembered, dict)
    assert (remembered["released"], remembered["armed"]) == (70, 50)


def test_angles_too_close_are_refused_before_anything_is_sent(tmp_path: Path) -> None:
    client, trap = _station(tmp_path)
    response = client.post(
        f"/api/traps/{NODE}/calibration", json={"action": "save", "released": 70, "armed": 67}
    )
    assert response.status_code == 422
    assert "5°" in response.json()["detail"]
    assert trap.sent == []


@pytest.mark.parametrize("body", [{"action": "move"}, {"action": "move", "angle": 181}])
def test_a_move_needs_an_angle_from_0_to_180(tmp_path: Path, body: dict[str, object]) -> None:
    client, trap = _station(tmp_path)
    assert client.post(f"/api/traps/{NODE}/calibration", json=body).status_code == 422
    assert trap.sent == []


def test_a_refusal_from_the_trap_is_explained(tmp_path: Path) -> None:
    client, trap = _station(tmp_path)
    trap.refuse_save = payloads.CALIBRATION_SAVE_FAILED
    response = client.post(
        f"/api/traps/{NODE}/calibration", json={"action": "save", "released": 70, "armed": 50}
    )
    assert response.status_code == 422
    assert "memoria" in response.json()["detail"]


def test_a_trap_that_does_not_answer_gets_the_same_frame_again_then_a_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "_CALIBRATE_WAIT_S", 0.05)
    client, trap = _station(tmp_path)
    trap.silent = True
    response = client.post(f"/api/traps/{NODE}/calibration", json={"action": "start"})
    assert response.status_code == 504
    assert "no respondió" in response.json()["detail"]
    assert len(trap.sent) == app_module._CALIBRATE_ATTEMPTS
    assert len({(f.msg_id, f.payload) for f in trap.sent}) == 1


def test_an_answer_to_an_older_request_is_not_taken_for_this_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "_CALIBRATE_WAIT_S", 0.05)
    client, trap = _station(tmp_path)
    _calibrate(client, action="start")
    trap.silent = True
    assert client.post(f"/api/traps/{NODE}/calibration", json={"action": "end"}).status_code == 504


def test_without_a_gateway_calibration_says_so(tmp_path: Path) -> None:
    client, _ = _station(tmp_path)
    client.app.state.gateway = None  # type: ignore[attr-defined]
    response = client.post(f"/api/traps/{NODE}/calibration", json={"action": "start"})
    assert response.status_code == 503


def test_the_log_records_the_saved_angles(tmp_path: Path) -> None:
    client, _ = _station(tmp_path)
    _calibrate(client, action="start")
    _calibrate(client, action="move", angle=72)
    _calibrate(client, action="save", released=70, armed=50)
    texts = [e["text"] for e in client.get("/api/log?kind=commands").json()["events"]]
    assert "Calibración guardada en la trampa: suelto 70°, armado 50°" in texts
    assert "Calibración: empezó" in texts
    assert not any("72" in text for text in texts)  # moves are not news
