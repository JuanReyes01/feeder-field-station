"""Capture mode and the manual close, station side (docs/protocol/messages.md,
SET_CAPTURE 0x8A / CLOSE_NOW 0x8B, added 2026-12-07)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from feeder_station.domain import payloads
from feeder_station.domain.capture_control import (
    CLOSE_GIVE_UP_S,
    CaptureCommand,
    CaptureDay,
    CloseCommand,
    capture_day,
    format_local_time,
    local_to_utc_minute,
    parse_local_time,
    utc_to_local_minute,
)
from feeder_station.domain.traps import (
    CaptureReport,
    Registry,
    TrapState,
    capture_report_from_fields,
)

NOW = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
BOGOTA = timedelta(hours=-5)
TAG = bytes.fromhex("03843D3C797055")


# ---- payloads ----------------------------------------------------------------


def test_a_16_byte_heartbeat_reports_no_capture_mode() -> None:
    hb = payloads.decode_heartbeat(bytes(16))
    assert (hb.capturing, hb.pause_at_utc_min) == (None, None)


def test_a_19_byte_heartbeat_reports_capturing_and_its_pause_time() -> None:
    hb = payloads.decode_heartbeat(bytes(16) + bytes([0x01, 0x28, 0x05]))
    assert (hb.capturing, hb.pause_at_utc_min) == (True, 1320)
    hb = payloads.decode_heartbeat(bytes(16) + bytes([0x00, 0xFF, 0xFF]))
    assert (hb.capturing, hb.pause_at_utc_min) == (False, None)


@pytest.mark.parametrize("length", [15, 17, 18, 20])
def test_any_other_heartbeat_length_is_refused(length: int) -> None:
    with pytest.raises(payloads.PayloadError):
        payloads.decode_heartbeat(bytes(length))


def test_captured_carries_its_cause_when_the_trap_sends_one() -> None:
    old = payloads.decode_captured(TAG + bytes([0, 0, 0, 0, 2]))
    assert old.cause is None
    manual = payloads.decode_captured(bytes(7) + bytes([0, 0, 0, 0, 2, 1]))
    assert manual.cause == payloads.CAUSE_MANUAL
    with pytest.raises(payloads.PayloadError):
        payloads.decode_captured(TAG + bytes(7))


def test_set_capture_and_close_now_encoders() -> None:
    assert payloads.encode_set_capture(capture=1, pause_at_utc_min=1320) == bytes([1, 0x28, 5])
    assert payloads.encode_set_capture(capture=0, pause_at_utc_min=None) == bytes([0, 0xFF, 0xFF])
    assert payloads.encode_close_now(close_id=0x1234) == bytes([0x34, 0x12])
    with pytest.raises(ValueError):
        payloads.encode_set_capture(capture=2, pause_at_utc_min=None)
    with pytest.raises(ValueError):
        payloads.encode_set_capture(capture=1, pause_at_utc_min=1440)
    with pytest.raises(ValueError):
        payloads.encode_close_now(close_id=0)


# ---- time of day ---------------------------------------------------------------


def test_17_00_in_colombia_is_22_00_utc_and_back() -> None:
    minute = parse_local_time("17:00")
    assert local_to_utc_minute(minute, BOGOTA) == 22 * 60
    assert utc_to_local_minute(22 * 60, BOGOTA) == minute
    assert local_to_utc_minute(parse_local_time("20:30"), BOGOTA) == 60 + 30  # next UTC day
    assert format_local_time(minute) == "17:00"


@pytest.mark.parametrize("text", ["17", "24:00", "17:60", "5:7", "aa:bb", ""])
def test_a_bad_hour_is_refused(text: str) -> None:
    with pytest.raises(ValueError):
        parse_local_time(text)


# ---- commands --------------------------------------------------------------------


def test_a_capture_command_is_satisfied_only_by_a_matching_report() -> None:
    resume = CaptureCommand(capture=True, pause_at_utc_min=1320)
    assert resume.satisfied_by(True, 1320)
    assert not resume.satisfied_by(True, None)
    assert not resume.satisfied_by(False, 1320)
    assert not resume.satisfied_by(None, 1320)
    schedule_only = CaptureCommand(capture=None, pause_at_utc_min=1320)
    assert schedule_only.satisfied_by(False, 1320)
    assert schedule_only.satisfied_by(True, 1320)


def test_a_capture_command_backs_off_to_30_s() -> None:
    command = CaptureCommand(capture=False, pause_at_utc_min=None)
    assert command.due_for_resend(NOW)
    command = command.sent(NOW)
    assert not command.due_for_resend(NOW + timedelta(seconds=0.5))
    assert command.due_for_resend(NOW + timedelta(seconds=1))
    for _ in range(10):
        command = command.sent(NOW)
    assert command.due_for_resend(NOW + timedelta(seconds=30))


def test_a_close_is_given_up_after_a_minute() -> None:
    close = CloseCommand(close_id=7, issued_at=NOW)
    assert not close.expired(NOW + timedelta(seconds=CLOSE_GIVE_UP_S - 1))
    assert close.expired(NOW + timedelta(seconds=CLOSE_GIVE_UP_S))


# ---- registry ---------------------------------------------------------------------


def _registry() -> Registry:
    return Registry(silence_after=timedelta(minutes=5))


def test_a_heartbeat_with_capture_mode_confirms_a_pause() -> None:
    registry = _registry()
    registry.heartbeat(1, TrapState.ARMED, at=NOW, capture=CaptureReport(True, 1320))
    registry.command_capture(1, capture=False, pause_at_utc_min=1320)
    registry.heartbeat(1, TrapState.ARMED, at=NOW, capture=CaptureReport(True, 1320))
    assert registry.trap(1).capture_command is not None
    registry.heartbeat(1, TrapState.ARMED, at=NOW, capture=CaptureReport(False, 1320))
    trap = registry.trap(1)
    assert trap.capture_command is None
    assert (trap.capture_supported, trap.capturing, trap.state) == (True, False, TrapState.ARMED)


def test_a_heartbeat_without_capture_mode_marks_old_firmware() -> None:
    registry = _registry()
    registry.heartbeat(1, TrapState.ARMED, at=NOW)
    trap = registry.trap(1)
    assert (trap.capture_supported, trap.capturing) == (False, None)


def test_a_manual_capture_ends_the_close_and_may_have_no_tag() -> None:
    registry = _registry()
    registry.command_close(1, close_id=3, at=NOW)
    registry.captured(1, None, TrapState.FIRED, at=NOW, manual=True)
    trap = registry.trap(1)
    assert trap.close_command is None
    assert trap.capture is not None
    assert (trap.capture.tag, trap.capture.manual) == (None, True)
    view = registry.view(NOW)[0]
    assert view["capture"]["tag"] is None
    assert view["capture"]["manual"] is True


def test_a_refused_close_is_not_a_fault_state() -> None:
    registry = _registry()
    registry.heartbeat(1, TrapState.IDLE, at=NOW, capture=CaptureReport(True, None))
    registry.command_close(1, close_id=3, at=NOW)
    registry.fault(1, at=NOW, code=11, detail="armando")
    trap = registry.trap(1)
    assert trap.state is TrapState.IDLE
    assert trap.close_command is None
    assert trap.close_refusal == "armando"
    registry.command_close(1, close_id=4, at=NOW)
    assert registry.trap(1).close_refusal is None


def test_the_log_says_who_closed_the_trap() -> None:
    from feeder_station.domain import event_log
    from feeder_station.domain.events import OPERATOR_CLOSE, OPERATOR_SET_CAPTURE

    manual = event_log.describe(payloads.CAPTURED, {"cause": payloads.CAUSE_MANUAL}, "")
    assert manual is not None and manual.text == "Cerrada desde la app"
    named = event_log.describe(payloads.CAPTURED, {"cause": payloads.CAUSE_MANUAL}, "C1")
    assert named is not None and named.text == "Cerrada desde la app, con C1 en la antena"
    refused = event_log.describe(payloads.FAULT, {"code": 11, "detail": b"armando".hex()}, "")
    assert (
        refused is not None and refused.text == "No se cerró: la trampa no estaba armada: armando"
    )
    paused = event_log.describe(OPERATOR_SET_CAPTURE, {"capture": False, "all": True}, "")
    assert paused is not None and paused.text == "Pausar captura: enviado a todas"
    closed = event_log.describe(OPERATOR_CLOSE, {"close_id": 1}, "")
    assert closed is not None and closed.kind == "commands"


# ---- what the trap is doing (HEARTBEAT flags, 2026-12-07) ----------------------


def test_heartbeat_flags_say_arming_calibrating_and_maintenance() -> None:
    hb = payloads.decode_heartbeat(bytes(16) + bytes([0x01 | 0x02, 0xFF, 0xFF]))
    assert hb.flags == 0x03
    report = capture_report_from_fields(vars(hb))
    assert report is not None
    assert (report.capturing, report.arming, report.calibrating, report.maintenance) == (
        True,
        True,
        False,
        False,
    )
    report = capture_report_from_fields({"capturing": False, "flags": 0x04 | 0x08})
    assert report is not None
    assert (report.arming, report.calibrating, report.maintenance) == (False, True, True)


def test_a_trap_arming_itself_says_so_in_its_view() -> None:
    registry = _registry()
    registry.heartbeat(1, TrapState.IDLE, at=NOW, capture=CaptureReport(True, None, arming=True))
    view = registry.view(NOW)[0]
    assert (view["state"], view["arming"], view["calibrating"]) == ("idle", True, False)
    registry.heartbeat(1, TrapState.ARMED, at=NOW, capture=CaptureReport(True, None))
    assert registry.view(NOW)[0]["arming"] is False


def test_a_refused_arm_is_not_a_fault_state_and_cancels_the_arm() -> None:
    registry = _registry()
    registry.heartbeat(
        1, TrapState.IDLE, at=NOW, capture=CaptureReport(True, None, calibrating=True)
    )
    registry.command_arm(1, at=NOW)
    registry.fault(1, at=NOW, code=5, detail="en calibracion")
    trap = registry.trap(1)
    assert trap.state is TrapState.IDLE
    assert trap.pending_command is None
    assert trap.arm_refusal == "en calibracion"
    registry.command_arm(1, at=NOW)
    assert registry.trap(1).arm_refusal is None


# ---- resuming on a schedule (2026-12-10) -----------------------------------------------


def _utc(local_hhmm: str) -> int:
    return local_to_utc_minute(parse_local_time(local_hhmm), BOGOTA)


def _bogota(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC) - BOGOTA


def test_a_capture_day_runs_from_the_resume_hour_to_the_pause_hour() -> None:
    # Juan's night: pause at 19:00, resume at 05:00, Bogotá time.
    pause, resume = _utc("19:00"), _utc("05:00")
    day = CaptureDay(resume_at=_bogota(11, 5), pause_at=_bogota(11, 19))
    for at in (_bogota(11, 5), _bogota(11, 12), _bogota(11, 18, 59)):
        assert capture_day(at, pause_utc_min=pause, resume_utc_min=resume) == day
    # The night between: none, on either side of midnight (UTC or local).
    for at in (_bogota(11, 19), _bogota(11, 23, 30), _bogota(12, 0, 30), _bogota(12, 4, 59)):
        assert capture_day(at, pause_utc_min=pause, resume_utc_min=resume) is None


def test_a_capture_day_can_cross_midnight() -> None:
    # Pause at 02:00, resume at 06:00: the day runs past midnight.
    pause, resume = _utc("02:00"), _utc("06:00")
    day = capture_day(_bogota(12, 1), pause_utc_min=pause, resume_utc_min=resume)
    assert day == CaptureDay(resume_at=_bogota(11, 6), pause_at=_bogota(12, 2))
    assert capture_day(_bogota(12, 3), pause_utc_min=pause, resume_utc_min=resume) is None


def test_the_same_hour_for_both_is_refused() -> None:
    with pytest.raises(ValueError):
        capture_day(NOW, pause_utc_min=600, resume_utc_min=600)


def test_a_resume_on_schedule_expires_and_keeps_its_expiry() -> None:
    command = CaptureCommand(capture=True, pause_at_utc_min=0, expires_at=NOW)
    assert not command.expired(NOW - timedelta(seconds=1))
    assert command.expired(NOW)
    assert command.with_schedule(60).expires_at == NOW
    assert command.sent(NOW).expires_at == NOW
    assert not CaptureCommand(capture=True, pause_at_utc_min=0).expired(NOW)
