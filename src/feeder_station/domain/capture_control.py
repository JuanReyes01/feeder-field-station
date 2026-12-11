"""Capture mode and the manual close (docs/protocol/messages.md, SET_CAPTURE
0x8A and CLOSE_NOW 0x8B, added 2026-12-07).

**Capture mode.** Pausing a trap used to be ``DISARM``, which released the
latch. A paused trap now stays armed and only stops firing on its list; the
trap itself is the authority on whether it is capturing (its ``HEARTBEAT``
says so), and it can pause itself once a day at the schedule it holds, even
with the station off. So the station never keeps a "desired" capture mode to
enforce: a :class:`CaptureCommand` is one operator decision, pending until a
report shows it applied, the same shape as ``domain.commands.Command``. It
has its own slot on the trap, so pausing never knocks out a list in flight.

The schedule is the one thing the station does reconcile: every trap should
hold the station's automatic-pause time, and the trap never changes it on its
own, so a mismatch is always the station's to fix (``capture`` KEEP).

**Resuming on a schedule** (Juan, 2026-12-10: the researchers go to sleep,
the traps pause, and resume on their own in the morning). The trap only
knows its pause hour, so the resume is the station's: once per capture day
-- the stretch from the resume hour to the next pause hour, see
:func:`capture_day` -- it resumes every paused trap, as "Reanudar todas"
would. Once: a trap paused by hand after that stays paused for the rest of
the day. A station that was off at the resume hour does it when it opens,
if the day has not reached its pause hour yet. A resume a trap out of range
has not taken expires at the pause hour (``CaptureCommand.expires_at``):
delivered at night it would keep that trap capturing until the next day.

**Manual close.** A :class:`CloseCommand` is resent quickly until the trap
answers -- ``CAPTURED`` with cause MANUAL, or ``FAULT`` 11 -- and given up
after :data:`CLOSE_GIVE_UP_S`: a close that lands minutes late, on a trap
the operator has stopped watching, is worse than one that never happens. The
trap closes once per ``close_id``, so the resends are safe.

A leaf module, like ``domain.commands``: nothing here imports ``traps`` or
``payloads`` (which imports ``traps``); ``adapters/command_sender.py`` turns
these into frames.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

# Resent faster than an ARM: the operator is waiting on the answer, and the
# trap confirms within one heartbeat. Capped like a list (30 s) once it is
# clearly out of range.
CAPTURE_RESEND_S: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)
CLOSE_RESEND_S: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 15.0)
CLOSE_GIVE_UP_S = 60.0

# The CICG's default (decided 2026-12-07): every trap pauses itself at 17:00.
DEFAULT_AUTO_PAUSE_LOCAL = "17:00"

# FAULT.code the trap answers a CLOSE_NOW with when it is not armed.
FAULT_CLOSE_NOT_ARMED = 11
# FAULT.code for a refused ARM (STATION_FAULT_ARM_REQUIRES_PRESENCE): "sin
# calibrar", "en calibracion", or a two-board trap that needs a person.
FAULT_ARM_REFUSED = 5

MINUTES_PER_DAY = 1440


def _backoff_due(schedule: tuple[float, ...], attempts: int, last: datetime, now: datetime) -> bool:
    index = min(max(attempts - 1, 0), len(schedule) - 1)
    return now - last >= timedelta(seconds=schedule[index])


@dataclass(frozen=True)
class CaptureCommand:
    """One SET_CAPTURE the station is waiting to see applied.

    ``capture`` is ``True`` (capture), ``False`` (pause) or ``None`` (keep:
    only the schedule changes). ``pause_at_utc_min`` is the schedule every
    SET_CAPTURE carries, ``None`` for no automatic pause.
    """

    capture: bool | None
    pause_at_utc_min: int | None
    attempts: int = 0
    last_sent_at: datetime | None = None
    # Not sent at or after this: a resume on schedule, past its pause hour.
    expires_at: datetime | None = None

    def expired(self, now: datetime) -> bool:
        return self.expires_at is not None and now >= self.expires_at

    def satisfied_by(self, capturing: bool | None, pause_at_utc_min: int | None) -> bool:
        if capturing is None:
            return False  # a trap that does not report capture mode cannot confirm it
        if self.capture is not None and capturing is not self.capture:
            return False
        return pause_at_utc_min == self.pause_at_utc_min

    def due_for_resend(self, now: datetime) -> bool:
        if self.last_sent_at is None:
            return True
        return _backoff_due(CAPTURE_RESEND_S, self.attempts, self.last_sent_at, now)

    def sent(self, at: datetime) -> CaptureCommand:
        return replace(self, attempts=self.attempts + 1, last_sent_at=at)

    def with_schedule(self, pause_at_utc_min: int | None) -> CaptureCommand:
        """The same decision carrying a new schedule, sent again from scratch."""
        return CaptureCommand(
            capture=self.capture, pause_at_utc_min=pause_at_utc_min, expires_at=self.expires_at
        )


@dataclass(frozen=True)
class CloseCommand:
    """One CLOSE_NOW, pending until the trap answers or CLOSE_GIVE_UP_S pass."""

    close_id: int
    issued_at: datetime
    attempts: int = 0
    last_sent_at: datetime | None = None

    def expired(self, now: datetime) -> bool:
        return now - self.issued_at >= timedelta(seconds=CLOSE_GIVE_UP_S)

    def due_for_resend(self, now: datetime) -> bool:
        if self.last_sent_at is None:
            return True
        return _backoff_due(CLOSE_RESEND_S, self.attempts, self.last_sent_at, now)

    def sent(self, at: datetime) -> CloseCommand:
        return replace(self, attempts=self.attempts + 1, last_sent_at=at)


def parse_local_time(text: str) -> int:
    """``"HH:MM"`` as a minute of the day. Raises ``ValueError`` otherwise."""
    hours, sep, minutes = text.strip().partition(":")
    if not sep or not hours.isdigit() or not minutes.isdigit() or len(minutes) != 2:
        raise ValueError(f"expected HH:MM, got {text!r}")
    h, m = int(hours), int(minutes)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"expected HH:MM, got {text!r}")
    return h * 60 + m


def format_local_time(minute_of_day: int) -> str:
    return f"{minute_of_day // 60:02d}:{minute_of_day % 60:02d}"


def local_to_utc_minute(local_minute: int, utc_offset: timedelta) -> int:
    """The UTC minute of the day for a local one, given the station's offset
    from UTC (Colombia: -5 h, no daylight saving). The trap only knows UTC."""
    offset_min = int(utc_offset.total_seconds() // 60)
    return (local_minute - offset_min) % MINUTES_PER_DAY


def utc_to_local_minute(utc_minute: int, utc_offset: timedelta) -> int:
    offset_min = int(utc_offset.total_seconds() // 60)
    return (utc_minute + offset_min) % MINUTES_PER_DAY


@dataclass(frozen=True)
class CaptureDay:
    """One stretch of capture between the resume hour and the next pause
    hour, as UTC instants."""

    resume_at: datetime
    pause_at: datetime


def capture_day(now: datetime, *, pause_utc_min: int, resume_utc_min: int) -> CaptureDay | None:
    """The capture day ``now`` (aware) falls in, or ``None`` while the traps
    are meant to be paused (from the pause hour to the resume hour). The two
    hours are minutes of the UTC day and must differ."""
    if pause_utc_min == resume_utc_min:
        raise ValueError("the pause and resume hours are the same")
    now = now.astimezone(UTC)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    resume_at = midnight + timedelta(minutes=resume_utc_min)
    if resume_at > now:
        resume_at -= timedelta(days=1)
    length = (pause_utc_min - resume_utc_min) % MINUTES_PER_DAY
    pause_at = resume_at + timedelta(minutes=length)
    if now >= pause_at:
        return None
    return CaptureDay(resume_at=resume_at, pause_at=pause_at)
