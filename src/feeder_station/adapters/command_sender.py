"""Wires ``domain/traps.py``'s pending-``Command`` model (DD15, slice 8)
into real downlink frames: the last of slice 12's four orphaned drivers,
``Command.due_for_resend()``/``sent()``, had a fully tested contract and no
caller until this module.

**ARM, DISARM and SET_TARGETS are all sent for real, as of slice 13.**
Before this slice, ``SET_TARGETS`` was deliberately withheld here:
``domain/traps.py::Command`` only ever carries a ``targets_version`` (slice
8's own model), never the tag bytes an operator actually typed, and nothing
persisted those bytes anywhere. Slice 13 closes that gap on the other end:
``app.py``'s ``PUT /targets`` route now writes the operator's exact tag
list to the store (``OPERATOR_SET_TARGETS``, ``domain/events.py``), so this
module can finally read them back through :func:`_stored_tags` and encode a
real frame instead of guessing at one.

**What is proven here, and what plainly is not.** This module's own tests,
and ``tests/domain/test_traps.py``'s existing S2 scenarios, prove the
frames are byte-correct -- chunked exactly as
``domain/payloads.py::encode_set_targets`` (slice 2) specifies -- and that
a trap's pending command clears only once its own ``HEARTBEAT`` reports the
matching ``targets_version`` (S4/DD15), never from merely having sent a
frame. What none of that proves, and what this docstring says plainly
instead of leaving implied: **no real trap has ever received one.** Real
delivery needs the firmware's own ``station_link`` component, which does
not exist anywhere in this repository. Until it does, every ``SET_TARGETS``
frame this module writes is correct-and-unconfirmed, never
correct-and-delivered -- exactly the same honest distance separately named
for the serial gateway (slice 5) and the deployment unit (slice 12): a
passing test here proves the station's own half of the wire, not the other
end of it.

**`GET_TARGETS` (0x87), added alongside `TARGETS` (0x07, docs/protocol/
messages.md).** A second, unrelated kind of pending fact this module now
dispatches: `Trap.pending_targets_fetch`, armed and cleared entirely by
`Registry._note_targets_mismatch`, never by an operator action -- see
`PendingTargetsFetch`'s own docstring (`domain/traps.py`) for why it
cannot share `pending_command`'s slot. `_send_get_targets` mirrors the
single-frame ARM/DISARM path above, not `_send_set_targets`'s chunked
one: the request itself is always one empty-payload frame, and it is the
*answer* that may need reassembling, on the way back in.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from feeder_station.domain import events, frames, payloads
from feeder_station.domain.commands import Command, CommandKind
from feeder_station.domain.frames import Frame
from feeder_station.domain.traps import PendingTargetsFetch, Registry, Trap

# What each single-frame `CommandKind` this module sends becomes on the
# wire. `SET_TARGETS` is handled separately by `_send_set_targets` below --
# it is the one kind that can span more than one frame, and the one kind
# whose bytes come from the store rather than from the command itself.
_WIRE_MSG_TYPE: dict[CommandKind, int] = {
    CommandKind.ARM: payloads.ARM,
    CommandKind.DISARM: payloads.DISARM,
}


class CommandGateway(Protocol):
    """The one call this module needs from ``SerialGateway``."""

    def write_frame(self, raw_frame: bytes) -> bool: ...


class TransmitBudget(Protocol):
    """The one call this module needs from ``adapters/workers.py``'s
    shared station-wide pacer (CRITICAL 3, sdd-verify field-station-p4).

    Required, not optional -- WARNING 13's own lesson, applied here: a
    defaultable parameter that silently changes behaviour under test (or
    in production, for a future caller that forgets it) is the wrong
    default. A caller with no budget object to hand it must construct one,
    not skip the check.
    """

    def try_send(self) -> bool:
        """One token for one frame -- every frame this module writes,
        each part of a split ``SET_TARGETS`` included (see
        :func:`_send_set_targets`)."""
        ...


class _FieldsRow(Protocol):
    """The one attribute this module needs off a stored row --
    ``adapters/store.py::StoredEvent`` satisfies this structurally, and a
    test can fake it with nothing heavier than a two-field double (DD16's
    own "Protocol fake" discipline, applied one layer up the stack).

    A read-only ``@property`` rather than a plain attribute: ``StoredEvent``
    is a frozen dataclass, so mypy treats its ``fields`` as a read-only
    attribute -- a plain Protocol attribute is assumed settable and would
    reject it as an incompatible match.
    """

    @property
    def fields(self) -> dict[str, object]: ...


class CommandStore(Protocol):
    """The one call this module needs from ``adapters/store.py::Store``:
    reading back the exact tag bytes an operator submitted for a pending
    ``SET_TARGETS`` -- ``domain/traps.py::Command`` itself carries only the
    version number (slice 8's own model), never the bytes.
    """

    def latest(self, node_id: int, msg_type: int) -> _FieldsRow | None: ...


def _encode_single_frame(command: Command) -> bytes | None:
    if command.kind is CommandKind.ARM:
        # Position model (docs/protocol/messages.md): ARM is a command to
        # drive the servo to the armed position, always obeyed, never a
        # state transition the node may accept or refuse -- so there is no
        # verdict left on the node side for a deadline to be judged
        # against. `expires_epoch` stays in the wire format (retired, not
        # removed: renumbering or repurposing a pinned field is exactly
        # what this protocol's own fault-code registry refuses to do) and
        # is always `0`, messages.md's own "no deadline on the order".
        return payloads.encode_arm(expires_epoch=0)
    if command.kind is CommandKind.DISARM:
        return payloads.encode_disarm()
    return None  # SET_TARGETS is handled by `_send_set_targets`, never here.


def _stored_tags(store: CommandStore, node_id: int, targets_version: int) -> list[bytes] | None:
    """The exact bytes an operator submitted for ``targets_version``, read
    back from the store row ``app.py``'s ``PUT /targets`` route wrote.

    Returns ``None`` -- nothing durable to send yet -- when no row exists
    at all, or when the most recently stored row is for a *different*
    version: a fresher edit has already superseded the one this
    ``Command`` was issued for, and ``Registry.command_set_targets`` would
    already have replaced ``pending_command`` with one carrying that newer
    version on its own next call, so this is a narrow defensive read, not
    the expected path.
    """
    row = store.latest(node_id, events.OPERATOR_SET_TARGETS)
    if row is None:
        return None
    if row.fields.get("targets_version") != targets_version:
        return None
    tags = row.fields.get("tags")
    if not isinstance(tags, list):
        return None
    return [bytes.fromhex(tag) for tag in tags if isinstance(tag, str)]


# How many SET_TARGETS parts one `send_due_commands` call may write, across
# every trap (2026-12-07). A trap's list is now up to 32 parts
# (`payloads.NODE_MAX_TARGET_PARTS`); written back to back they would overrun
# the gateway, which drained its UART 64 bytes per 20 ms pass into a 256-byte
# ring (feeder-node-firmware apps/gateway/main.c before 2026-12-07) and sends
# each frame over ESP-NOW the moment it decodes. Two full parts (~410 bytes on
# the wire) is the burst that gateway is known to carry (a 48-tag list,
# 2026-11-07), so this works with the old gateway firmware too.
# The scheduler calls once per tick (1 s), so a full 832-tag list takes ~16 s.
SET_TARGETS_PARTS_PER_PASS = 2


def _send_set_targets(
    trap: Trap,
    command: Command,
    *,
    store: CommandStore,
    gateway: CommandGateway,
    now: datetime,
    budget: TransmitBudget,
    allowance: list[int],
) -> bool:
    """Write the next parts of this command's split list, continuing where
    the last call stopped (``command.parts_sent``).

    Each part costs one token (``budget.try_send()``), the same as any other
    frame, and at most ``allowance[0]`` parts go out per call -- the
    allowance is shared by every trap in one ``send_due_commands`` sweep and
    decremented here. When the last part of the round is out the command is
    marked ``sent()``, which starts its resend backoff; until then it stays
    due (``Command.due_for_resend``) and the next sweep sends the following
    parts. A list that fits in ``allowance`` parts still goes out in one
    call, exactly as before.

    **What replaced BEHAVIOUR 1's atomic N-token charge (2026-12-07).**
    That charge (verify-report-final.md) let a split list spend N tokens at
    once, all or none, so a list could never need more parts than the
    bucket could hold -- three -- which is where the station's old 78-tag
    limit came from. The trap never needed the parts together: it keeps
    each part it has received and commits only when the set is complete
    (feeder-node-firmware components/target_list), across any number of
    sends. So the list goes out part by part, still one token per frame --
    the budget's own question, "how many frames did the station put on the
    wire", is answered exactly -- and its length is bounded by what the
    trap can hold (``payloads.MAX_TARGET_TAGS``), not by the bucket.

    A failed write stops this round where it is, without counting it as
    sent: the next sweep resumes from the same part. Delivery is still
    never assumed from writing (S2/S4): the command stays pending until the
    trap's own report carries the new ``targets_version``.
    """
    assert command.targets_version is not None  # only None for ARM/DISARM (domain/commands.py)
    tags = _stored_tags(store, trap.node_id, command.targets_version)
    if tags is None:
        return False

    parts = payloads.encode_set_targets(targets_version=command.targets_version, tags=tags)
    next_part = command.parts_sent if command.parts_sent < len(parts) else 0
    wrote = False
    while next_part < len(parts) and allowance[0] > 0:
        if not budget.try_send():
            break
        frame = Frame(msg_type=payloads.SET_TARGETS, node_id=trap.node_id, payload=parts[next_part])
        if not gateway.write_frame(frames.encode(frame)):
            break
        allowance[0] -= 1
        next_part += 1
        wrote = True

    if next_part >= len(parts):
        trap.pending_command = command.sent(now)
    elif next_part != command.parts_sent:
        trap.pending_command = command.parts_out(next_part)
    return wrote


def _send_get_targets(
    trap: Trap,
    fetch: PendingTargetsFetch,
    *,
    gateway: CommandGateway,
    now: datetime,
    budget: TransmitBudget,
) -> bool:
    """One `GET_TARGETS` frame (docs/protocol/messages.md) -- always a
    single, empty-payload frame, never chunked (that is `TARGETS`'s own
    answer's problem, reassembled on the way back in
    `Registry.reported_targets_chunk`), so this mirrors the ARM/DISARM
    single-frame path above, not ``_send_set_targets``'s multi-chunk one.
    """
    if not budget.try_send():
        return False

    frame = Frame(
        msg_type=payloads.GET_TARGETS, node_id=trap.node_id, payload=payloads.encode_get_targets()
    )
    if not gateway.write_frame(frames.encode(frame)):
        return False

    trap.pending_targets_fetch = fetch.sent(now)
    return True


def _send_capture(
    trap: Trap, *, gateway: CommandGateway, now: datetime, budget: TransmitBudget
) -> bool:
    """One `SET_CAPTURE` frame (messages.md, 2026-12-07) for the trap's
    pending capture decision. Answered only by the trap's next HEARTBEAT
    (`Registry._apply_capture_report`), so a write starts the backoff and
    nothing more."""
    command = trap.capture_command
    if command is not None and command.expired(now):
        # A resume on schedule the trap never took, now past its pause hour.
        trap.capture_command = None
        return False
    if command is None or not command.due_for_resend(now) or not budget.try_send():
        return False
    if command.capture is None:
        wire = payloads.CAPTURE_KEEP
    else:
        wire = payloads.CAPTURE_ON if command.capture else payloads.CAPTURE_PAUSE
    payload = payloads.encode_set_capture(capture=wire, pause_at_utc_min=command.pause_at_utc_min)
    frame = Frame(msg_type=payloads.SET_CAPTURE, node_id=trap.node_id, payload=payload)
    if not gateway.write_frame(frames.encode(frame)):
        return False
    trap.capture_command = command.sent(now)
    return True


def _send_close(
    trap: Trap,
    *,
    registry: Registry,
    gateway: CommandGateway,
    now: datetime,
    budget: TransmitBudget,
) -> bool:
    """One `CLOSE_NOW` frame (messages.md, 2026-12-07), resent until the trap
    answers and dropped after `CLOSE_GIVE_UP_S`: a close that lands minutes
    late is worse than one that never happens. The trap closes once per
    `close_id`, so a resend never closes twice."""
    command = trap.close_command
    if command is None:
        return False
    if command.expired(now):
        registry.give_up_close(trap)
        return False
    if not command.due_for_resend(now) or not budget.try_send():
        return False
    frame = Frame(
        msg_type=payloads.CLOSE_NOW,
        node_id=trap.node_id,
        payload=payloads.encode_close_now(close_id=command.close_id),
    )
    if not gateway.write_frame(frames.encode(frame)):
        return False
    trap.close_command = command.sent(now)
    return True


def _send_resolve_capture(
    trap: Trap,
    *,
    gateway: CommandGateway,
    budget: TransmitBudget,
) -> bool:
    """One `RESOLVE_CAPTURE` frame (docs/protocol/messages.md): the operator
    answered the capture, so the trap forgets the tag it last fired on.
    Empty payload, no answer, so there is nothing to confirm -- the count
    only goes down on a write that actually happened, the same rule
    ``_send_get_targets`` follows for its own backoff.
    """
    if not budget.try_send():
        return False

    frame = Frame(
        msg_type=payloads.RESOLVE_CAPTURE,
        node_id=trap.node_id,
        payload=payloads.encode_resolve_capture(),
    )
    if not gateway.write_frame(frames.encode(frame)):
        return False

    trap.resolve_capture_sends_left -= 1
    return True


def send_due_commands(
    registry: Registry,
    *,
    store: CommandStore,
    gateway: CommandGateway,
    now: datetime,
    budget: TransmitBudget,
) -> list[int]:
    """One pass over every trap with a pending command, or an outstanding
    `GET_TARGETS` fetch, due for resend.

    Returns the node ids a frame was genuinely written for, in roster
    order. A command's own ``sent()`` (slice 8) -- which advances the
    capped backoff ``due_for_resend()`` reads next time -- is only called
    when the write(s) to the gateway actually succeeded; a dropped write
    must not look, to the backoff schedule, like a send that happened.
    ``PendingTargetsFetch.sent()`` follows the identical rule for its own
    backoff.

    **CRITICAL 3 (sdd-verify field-station-p4):** ``budget`` is checked
    once per trap actually due, *inside* this loop -- not once for the
    whole call -- because a single sweep can cover every trap in the
    roster in one pass (verify-report-2.md measured ten traps, all
    unconfirmed, driving 11.68% real airtime occupancy this way). A trap
    refused a token stays pending, unattempted, and due again on a later
    sweep; it is never dropped.

    ``SET_TARGETS`` can produce more than one frame per trap, so its own
    charge -- one token per part, at most ``SET_TARGETS_PARTS_PER_PASS``
    parts per sweep across all traps -- is made inside
    ``_send_set_targets`` itself, not here as a flat one-token gate.

    **A trap's pending command and its pending `GET_TARGETS` fetch are
    dispatched independently**, in the same pass: `Trap.pending_command`
    (an operator's intent) and `Trap.pending_targets_fetch` (the
    station's own automatic reconciliation, `Registry.
    _note_targets_mismatch`) are unrelated facts that may both be due, one,
    or neither, for the same trap at the same tick -- see
    `PendingTargetsFetch`'s own docstring for why they never share a slot.
    """
    sent_to: list[int] = []
    # SET_TARGETS parts still allowed this sweep, shared by every trap --
    # see `SET_TARGETS_PARTS_PER_PASS`. A list so `_send_set_targets` can
    # spend from it.
    allowance = [SET_TARGETS_PARTS_PER_PASS]
    for trap in registry.traps():
        sent = False

        # The operator is watching the trap for this one: before anything else.
        if _send_close(trap, registry=registry, gateway=gateway, now=now, budget=budget):
            sent = True

        command = trap.pending_command
        if command is not None and command.due_for_resend(now):
            if command.kind is CommandKind.SET_TARGETS:
                if _send_set_targets(
                    trap,
                    command,
                    store=store,
                    gateway=gateway,
                    now=now,
                    budget=budget,
                    allowance=allowance,
                ):
                    sent = True
            elif budget.try_send():
                msg_type = _WIRE_MSG_TYPE.get(command.kind)
                payload = _encode_single_frame(command)
                if msg_type is not None and payload is not None:
                    frame = Frame(msg_type=msg_type, node_id=trap.node_id, payload=payload)
                    if gateway.write_frame(frames.encode(frame)):
                        trap.pending_command = command.sent(now)
                        sent = True

        fetch = trap.pending_targets_fetch
        if (
            fetch is not None
            and fetch.due_for_resend(now)
            and _send_get_targets(trap, fetch, gateway=gateway, now=now, budget=budget)
        ):
            sent = True

        if _send_capture(trap, gateway=gateway, now=now, budget=budget):
            sent = True

        if trap.resolve_capture_sends_left > 0 and _send_resolve_capture(
            trap, gateway=gateway, budget=budget
        ):
            sent = True

        if sent:
            sent_to.append(trap.node_id)

    return sent_to
