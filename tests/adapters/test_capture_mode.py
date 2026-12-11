"""Capture mode and the manual close through the real ingest, store,
rehydration and command sender (docs/protocol/messages.md, 2026-12-07)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from feeder_station.adapters.command_sender import send_due_commands
from feeder_station.adapters.ingest import ingest_frame
from feeder_station.adapters.store import Store
from feeder_station.domain import events, payloads
from feeder_station.domain.capture_control import CLOSE_GIVE_UP_S
from feeder_station.domain.events import StationEvent
from feeder_station.domain.frames import Frame, decode, encode
from feeder_station.domain.traps import CaptureReport, Registry, TrapState

TAG = bytes([0x03, 0x84, 0x19, 0x9C, 0x87, 0xEC, 0x06])
NOW = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)


class _Ack:
    def write_frame(self, raw_frame: bytes) -> bool:
        return True


class _Gateway:
    def __init__(self) -> None:
        self.written: list[Frame] = []

    def write_frame(self, raw_frame: bytes) -> bool:
        self.written.append(decode(raw_frame))
        return True


class _Budget:
    def try_send(self) -> bool:
        return True


def _registry() -> Registry:
    return Registry(silence_after=timedelta(minutes=15))


def _ingest(store: Store, registry: Registry, msg_type: int, payload: bytes, msg_id: int) -> None:
    ingest_frame(
        encode(Frame(msg_type=msg_type, node_id=7, msg_id=msg_id, payload=payload)),
        store=store,
        ack_port=_Ack(),
        registry=registry,
        publish=lambda event: None,
        received_epoch=NOW.timestamp() + msg_id,
        clock_trust="rtc",
    )


def _heartbeat(capturing: bool, pause_at: int | None = 1320) -> bytes:
    raw_pause = 0xFFFF if pause_at is None else pause_at
    return bytes([1]) + bytes(15) + bytes([1 if capturing else 0, raw_pause & 0xFF, raw_pause >> 8])


def test_a_manual_close_with_no_tag_is_stored_without_one(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    registry = _registry()
    _ingest(store, registry, payloads.CAPTURED, bytes(7) + bytes([1, 0, 0, 0, 2, 1]), msg_id=1)
    row = store.latest(7, payloads.CAPTURED)
    assert row is not None
    assert row.tag is None
    capture = registry.trap(7).capture
    assert capture is not None
    assert (capture.tag, capture.manual) == (None, True)
    # And it survives a restart as the same unanswered manual capture.
    rehydrated = _registry()
    store.rehydrate(rehydrated)
    restored = rehydrated.trap(7).capture
    assert restored is not None
    assert (restored.tag, restored.manual) == (None, True)


def test_a_manual_close_names_the_bird_read_just_before(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    registry = _registry()
    _ingest(store, registry, payloads.CAPTURED, TAG + bytes([1, 0, 0, 0, 2, 1]), msg_id=1)
    capture = registry.trap(7).capture
    assert capture is not None
    assert (capture.tag, capture.manual) == (TAG, True)


def test_a_refused_close_reads_its_reason_and_is_not_a_fault_after_restart(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    registry = _registry()
    _ingest(store, registry, payloads.HEARTBEAT, _heartbeat(True), msg_id=1)
    registry.command_close(7, close_id=1, at=NOW)
    _ingest(store, registry, payloads.FAULT, bytes([11]) + b"armando", msg_id=2)
    trap = registry.trap(7)
    assert (trap.state, trap.close_refusal, trap.close_command) == (
        TrapState.ARMED,
        "armando",
        None,
    )
    rehydrated = _registry()
    store.rehydrate(rehydrated)
    assert rehydrated.trap(7).state is TrapState.ARMED


def test_capture_mode_survives_a_restart(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    registry = _registry()
    _ingest(store, registry, payloads.HEARTBEAT, _heartbeat(False, 1320), msg_id=1)
    rehydrated = _registry()
    store.rehydrate(rehydrated)
    trap = rehydrated.trap(7)
    assert (trap.capture_supported, trap.capturing, trap.pause_at_utc_min) == (True, False, 1320)


def _operator_set_capture(store: Store, capture: bool, at: float) -> None:
    store.append(
        StationEvent(
            source="operator",
            node_id=7,
            msg_type=events.OPERATOR_SET_CAPTURE,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={"capture": capture, "pause_at_utc_min": 1320},
            payload=None,
        ),
        received_epoch=at,
        clock_trust="rtc",
    )


def test_an_unconfirmed_resume_is_still_pending_after_a_restart(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    registry = _registry()
    _ingest(store, registry, payloads.HEARTBEAT, _heartbeat(False), msg_id=1)
    _operator_set_capture(store, True, NOW.timestamp() + 10)
    rehydrated = _registry()
    store.rehydrate(rehydrated)
    command = rehydrated.trap(7).capture_command
    assert command is not None
    assert command.capture is True


def test_a_resume_the_trap_applied_is_not_sent_again_after_its_own_pause(tmp_path: Path) -> None:
    """Resumed, confirmed, then paused by its own schedule: a restart must not
    resume it again just because the newest heartbeat says paused."""
    store = Store(tmp_path / "station.db")
    registry = _registry()
    _ingest(store, registry, payloads.HEARTBEAT, _heartbeat(False), msg_id=1)
    _operator_set_capture(store, True, NOW.timestamp() + 10)
    _ingest(store, registry, payloads.HEARTBEAT, _heartbeat(True), msg_id=20)
    _ingest(store, registry, payloads.HEARTBEAT, _heartbeat(False), msg_id=30)
    rehydrated = _registry()
    store.rehydrate(rehydrated)
    assert rehydrated.trap(7).capture_command is None


def test_the_sender_writes_set_capture_and_close_now() -> None:
    registry = _registry()
    registry.heartbeat(7, TrapState.ARMED, at=NOW, capture=CaptureReport(True, 1320))
    registry.command_capture(7, capture=False, pause_at_utc_min=1320)
    registry.command_close(7, close_id=0x1234, at=NOW)
    gateway = _Gateway()
    send_due_commands(registry, store=_NoStore(), gateway=gateway, now=NOW, budget=_Budget())
    sent = {(f.msg_type, f.payload) for f in gateway.written}
    assert (payloads.SET_CAPTURE, bytes([0, 0x28, 0x05])) in sent
    assert (payloads.CLOSE_NOW, bytes([0x34, 0x12])) in sent
    # Backing off: nothing again in the same instant.
    gateway.written.clear()
    send_due_commands(registry, store=_NoStore(), gateway=gateway, now=NOW, budget=_Budget())
    assert gateway.written == []


def test_a_close_nobody_answers_is_given_up() -> None:
    registry = _registry()
    registry.heartbeat(7, TrapState.ARMED, at=NOW)
    registry.command_close(7, close_id=5, at=NOW)
    later = NOW + timedelta(seconds=CLOSE_GIVE_UP_S)
    gateway = _Gateway()
    send_due_commands(registry, store=_NoStore(), gateway=gateway, now=later, budget=_Budget())
    trap = registry.trap(7)
    assert trap.close_command is None
    assert trap.close_refusal == "sin respuesta de la trampa"
    assert gateway.written == []


class _NoStore:
    def latest(self, node_id: int, msg_type: int) -> None:
        return None


def _legacy_heartbeat() -> bytes:
    """16 bytes: a trap built before SET_CAPTURE existed (firmware rc11)."""
    return bytes([1]) + bytes(15)


def test_a_pause_asked_before_the_first_heartbeat_is_dropped_for_old_firmware() -> None:
    """Paused while its firmware was still unknown, then its first heartbeat
    is a 16-byte one: the trap will never apply it, so it is not resent."""
    registry = _registry()
    registry.command_capture(7, capture=False, pause_at_utc_min=1320)
    assert registry.trap(7).capture_command is not None
    registry.heartbeat(7, TrapState.ARMED, at=NOW)
    assert registry.trap(7).capture_command is None
    gateway = _Gateway()
    send_due_commands(registry, store=_NoStore(), gateway=gateway, now=NOW, budget=_Budget())
    assert [f for f in gateway.written if f.msg_type == payloads.SET_CAPTURE] == []


def test_old_firmware_is_not_asked_to_pause_at_all() -> None:
    registry = _registry()
    registry.heartbeat(7, TrapState.ARMED, at=NOW)
    registry.command_capture(7, capture=False, pause_at_utc_min=1320)
    assert registry.trap(7).capture_command is None


def test_a_restart_does_not_revive_a_pause_for_old_firmware(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    registry = _registry()
    _operator_set_capture(store, False, NOW.timestamp())
    _ingest(store, registry, payloads.HEARTBEAT, _legacy_heartbeat(), msg_id=5)
    rehydrated = _registry()
    store.rehydrate(rehydrated)
    trap = rehydrated.trap(7)
    assert (trap.capture_supported, trap.capture_command) == (False, None)


def test_a_resume_on_schedule_is_not_sent_past_its_pause_hour() -> None:
    registry = _registry()
    registry.heartbeat(7, TrapState.ARMED, at=NOW, capture=CaptureReport(False, 1320))
    registry.command_capture(7, capture=True, pause_at_utc_min=1320, expires_at=NOW)
    gateway = _Gateway()
    send_due_commands(registry, store=_NoStore(), gateway=gateway, now=NOW, budget=_Budget())
    assert gateway.written == []
    assert registry.trap(7).capture_command is None


def test_a_resume_on_schedule_keeps_its_expiry_across_a_restart(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    registry = _registry()
    _ingest(store, registry, payloads.HEARTBEAT, _heartbeat(False), msg_id=1)
    expires = NOW + timedelta(hours=14)
    store.append(
        StationEvent(
            source="operator",
            node_id=7,
            msg_type=events.OPERATOR_SET_CAPTURE,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={
                "capture": True,
                "pause_at_utc_min": 0,
                "all": True,
                "schedule": True,
                "expires_epoch": expires.timestamp(),
            },
            payload=None,
        ),
        received_epoch=NOW.timestamp() + 10,
        clock_trust="rtc",
    )
    rehydrated = _registry()
    store.rehydrate(rehydrated)
    command = rehydrated.trap(7).capture_command
    assert command is not None
    assert (command.capture, command.expires_at) == (True, expires)
