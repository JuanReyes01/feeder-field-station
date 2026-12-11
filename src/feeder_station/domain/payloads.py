"""Uplink and downlink payload bodies of the v1 node<->station protocol.

Defined once in the project's ``docs/protocol/messages.md``; this module holds
the payloads that ride inside a ``domain.frames.Frame`` after its header. The
header already carries ``msg_type`` and ``payload_len``, and ``frames.decode``
has already checked the declared length against what arrived, so a decoder
here only has to check its own type's fixed layout against what it was given.

``messages.md`` pins some field widths explicitly (timestamps are `uint32`,
`tag` is the reader's 7 raw bytes) and leaves others unstated. Where a width
is not pinned, this module picks one and says so in a comment, following
``frames.py``'s convention: little endian, an explicit length, no int wider
than the value plausibly needs. These are implementation assumptions, not the
protocol document's word — a future revision of ``messages.md`` that pins a
width explicitly wins over the comment.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .frames import HEADER_BYTES, PAYLOAD_MAX
from .traps import TrapState

# Uplink message types (docs/protocol/messages.md, "Uplink, node to station").
HELLO = 0x01
HEARTBEAT = 0x02
VISIT = 0x03
CAPTURED = 0x04
FAULT = 0x05
READS = 0x06
TARGETS = 0x07
CALIBRATION = 0x08
LINK_REPORT = 0x09
ACK = 0x7F

# Downlink message types (docs/protocol/messages.md, "Downlink, station to node").
ARM = 0x81
DISARM = 0x82
SET_TARGETS = 0x83
GET_STATE = 0x84
TIME_SYNC = 0x85
GET_BACKLOG = 0x86
GET_TARGETS = 0x87
RESOLVE_CAPTURE = 0x88
CALIBRATE = 0x89
# Added 2026-12-07 (messages.md): capture mode and the manual close.
SET_CAPTURE = 0x8A
CLOSE_NOW = 0x8B

# CALIBRATE actions, CALIBRATION results (docs/protocol/messages.md, added
# 2026-12-05): the latch calibrated from the station instead of over USB.
CALIBRATE_REPORT = 0
CALIBRATE_START = 1
CALIBRATE_MOVE = 2
CALIBRATE_SAVE = 3
CALIBRATE_END = 4
CALIBRATION_UNSOLICITED = 0xFF  # `action` of a report nothing asked for
CALIBRATION_NONE = 0xFF  # no angle
CALIBRATION_OK = 0
CALIBRATION_BAD_ANGLE = 1
CALIBRATION_BAD_GEOMETRY = 2
CALIBRATION_SAVE_FAILED = 3
CALIBRATION_UNKNOWN_ACTION = 4
# The firmware's TRAP_CYCLE_GEOMETRY_MIN_TRAVEL_DEG: released and armed closer
# than this are refused, on the trap and here before sending.
CALIBRATION_MIN_TRAVEL_DEG = 5

TAG_BYTES = 7

# SET_CAPTURE / HEARTBEAT capture fields (messages.md, added 2026-12-07).
CAPTURE_PAUSE = 0
CAPTURE_ON = 1
CAPTURE_KEEP = 0xFF  # SET_CAPTURE leaves the trap's capture mode as it is
PAUSE_AT_NONE = 0xFFFF  # no automatic daily pause
MINUTES_PER_DAY = 1440
HEARTBEAT_FLAG_CAPTURING = 0x01
# What the trap is doing that `state` cannot say (same byte, 2026-12-07):
# sweeping to armed or about to; in calibration; released for maintenance.
HEARTBEAT_FLAG_ARMING = 0x02
HEARTBEAT_FLAG_CALIBRATING = 0x04
HEARTBEAT_FLAG_MAINTENANCE = 0x08
HEARTBEAT_BYTES = 16
HEARTBEAT_WITH_CAPTURE_BYTES = 19

# CAPTURED.cause (messages.md, added 2026-12-07): why the trap released.
CAUSE_TARGET_LIST = 0
CAUSE_MANUAL = 1
CAPTURED_BYTES = 12
CAPTURED_WITH_CAUSE_BYTES = 13

# SET_TARGETS header: targets_version (2) + seq (2) + seq_total (2) + count (1).
_SET_TARGETS_HEADER_BYTES = 7
# How many tags one SET_TARGETS (or TARGETS) frame carries. Not (200-7)//7=27,
# messages.md's original arithmetic: a trap is reached through the gateway,
# which carries the WHOLE station frame, 9-byte header included, as the
# payload of one ESP-NOW link frame -- and that payload is also at most 200
# bytes. So the station frame must be 200 bytes in total: (200-9-7)//7 = 26.
# With 27, the first chunk of any list longer than 26 was a 205-byte frame the
# gateway could not encode and dropped without a word, so those lists never
# reached the trap (seen 2026-11-07: a 48-tag list resent for minutes).
TAGS_PER_SET_TARGETS_FRAME = (PAYLOAD_MAX - HEADER_BYTES - _SET_TARGETS_HEADER_BYTES) // TAG_BYTES

# How many SET_TARGETS parts a trap can reassemble: the firmware's
# TARGET_LIST_MAX_PARTS (feeder-node-firmware, components/target_list), one
# bit of its 32-bit received_mask per part. A list split into more parts is
# refused whole by the trap (FAULT TARGET_LIST_TOO_LARGE) and it keeps hunting
# its previous list, so the station refuses it first, at the edit. Change the
# two together. Was 5 (130 tags) on the trap and 3 (78) here before
# 2026-12-07, when the CICG needed lists in the hundreds.
NODE_MAX_TARGET_PARTS = 32

# The longest list of interest one trap can hold: 32 x 26 = 832 tags.
MAX_TARGET_TAGS = NODE_MAX_TARGET_PARTS * TAGS_PER_SET_TARGETS_FRAME

# A trap with firmware from before 2026-12-07 (it reports the 16-byte
# HEARTBEAT, without capture mode) reassembles 5 parts at most: 130 tags.
# Longer, it refuses the list whole and keeps the one it had, so the station
# holds such a trap to this until it is updated.
LEGACY_NODE_MAX_TARGET_PARTS = 5
LEGACY_MAX_TARGET_TAGS = LEGACY_NODE_MAX_TARGET_PARTS * TAGS_PER_SET_TARGETS_FRAME


class PayloadError(ValueError):
    """A payload that is not well-formed for its declared message type."""


def _require_len(payload: bytes, expected: int, name: str) -> None:
    """Check the length before any field is read.

    A short payload must never yield a partially-constructed value: the
    length is checked first, so a truncated frame fails loudly instead of
    reading past its own end (the same discipline ``frames.decode`` already
    applies to the header).
    """
    if len(payload) != expected:
        raise PayloadError(f"{name} payload of {len(payload)} bytes, expected exactly {expected}")


def _require_min_len(payload: bytes, minimum: int, name: str) -> None:
    if len(payload) < minimum:
        raise PayloadError(f"{name} payload of {len(payload)} bytes, expected at least {minimum}")


# HEARTBEAT.state and CAPTURED.state_after: matches TrapState's declaration
# order in adapters/store.py's `_WIRE_STATE_ORDER`. WARNING B (sdd-verify
# field-station-p4 batch 1): derived from `len(TrapState)`, not a
# hand-written `range(4)` -- a hardcoded literal stayed green through a
# mutation that shrank it to `range(3)`, silently rejecting a valid
# `state=3` (FAULT) heartbeat. A future TrapState member now widens this
# automatically instead of drifting out of sync in silence.
_VALID_STATE_VALUES = range(len(TrapState))


def _require_valid_state(value: int, field_name: str, payload_name: str) -> None:
    if value not in _VALID_STATE_VALUES:
        raise PayloadError(
            f"{payload_name} {field_name} byte {value} has no known TrapState (expected 0-3)"
        )


@dataclass(frozen=True)
class Hello:
    fw_version: tuple[int, int, int]
    app: int
    targets_version: int
    boot_count: int


def decode_hello(payload: bytes) -> Hello:
    # fw_version[3]: pinned by messages.md's bracket notation, same as tag[7].
    # app: 1 byte — assumption; a 2-value enum needs no more, matching flags/hops.
    # targets_version, boot_count: 2 bytes LE each — assumption; sized like the
    # header's node_id/msg_id rather than the header's 1-byte fields, because
    # both can plausibly exceed 255 over a node's lifetime.
    _require_len(payload, 8, "HELLO")
    return Hello(
        fw_version=(payload[0], payload[1], payload[2]),
        app=payload[3],
        targets_version=payload[4] | (payload[5] << 8),
        boot_count=payload[6] | (payload[7] << 8),
    )


@dataclass(frozen=True)
class Heartbeat:
    state: int
    battery_mv: int
    clock_epoch: int
    clock_source: int
    targets_version: int
    reads_today: int
    last_read_epoch: int
    # Added 2026-12-07: `None` from a trap built before capture mode existed
    # (a 16-byte HEARTBEAT), which fires on its list whenever it is armed.
    capturing: bool | None = None
    # UTC minute of the day the trap pauses itself at, `None` for no
    # automatic pause or a trap that predates it.
    pause_at_utc_min: int | None = None
    # The whole flags byte (HEARTBEAT_FLAG_*), `None` from a 16-byte one.
    flags: int | None = None


def decode_heartbeat(payload: bytes) -> Heartbeat:
    # state, clock_source: 1 byte each — assumption; small enums (0-3, 0-2)
    # matching the header's 1-byte flags/hops fields.
    # battery_mv: 2 bytes LE — assumption; millivolts needs more than a byte.
    # clock_epoch, last_read_epoch: 4 bytes LE uint32 — pinned by messages.md's
    # "Timestamps are UTC seconds since the Unix epoch, uint32".
    # targets_version, reads_today: 2 bytes LE each — assumption, as in HELLO.
    # flags (1), pause_at_utc_min (2 LE): pinned 2026-12-07; a trap built
    # before then sends the first 16 bytes only, and both are then `None`.
    if len(payload) not in (HEARTBEAT_BYTES, HEARTBEAT_WITH_CAPTURE_BYTES):
        raise PayloadError(
            f"HEARTBEAT payload of {len(payload)} bytes, expected "
            f"{HEARTBEAT_BYTES} or {HEARTBEAT_WITH_CAPTURE_BYTES}"
        )
    state = payload[0]
    _require_valid_state(state, "state", "HEARTBEAT")
    capturing: bool | None = None
    pause_at: int | None = None
    flags: int | None = None
    if len(payload) == HEARTBEAT_WITH_CAPTURE_BYTES:
        flags = payload[16]
        capturing = bool(flags & HEARTBEAT_FLAG_CAPTURING)
        raw_pause = payload[17] | (payload[18] << 8)
        pause_at = None if raw_pause == PAUSE_AT_NONE else raw_pause
    return Heartbeat(
        state=state,
        battery_mv=payload[1] | (payload[2] << 8),
        clock_epoch=(payload[3] | (payload[4] << 8) | (payload[5] << 16) | (payload[6] << 24)),
        clock_source=payload[7],
        targets_version=payload[8] | (payload[9] << 8),
        reads_today=payload[10] | (payload[11] << 8),
        last_read_epoch=(
            payload[12] | (payload[13] << 8) | (payload[14] << 16) | (payload[15] << 24)
        ),
        capturing=capturing,
        pause_at_utc_min=pause_at,
        flags=flags,
    )


@dataclass(frozen=True)
class Visit:
    tag: bytes
    start_epoch: int
    duration_s: int
    read_count: int


def decode_visit(payload: bytes) -> Visit:
    # tag[7]: pinned (the reader's 7 raw bytes).
    # start_epoch: 4 bytes LE uint32 — pinned (Timestamps convention above).
    # duration_s, read_count: 2 bytes LE each — assumption; a visit's duration
    # and read count can plausibly exceed 255.
    _require_len(payload, 15, "VISIT")
    tag = payload[0:7]
    return Visit(
        tag=tag,
        start_epoch=(payload[7] | (payload[8] << 8) | (payload[9] << 16) | (payload[10] << 24)),
        duration_s=payload[11] | (payload[12] << 8),
        read_count=payload[13] | (payload[14] << 8),
    )


@dataclass(frozen=True)
class Captured:
    tag: bytes
    epoch: int
    state_after: int
    # Added 2026-12-07: CAUSE_TARGET_LIST or CAUSE_MANUAL; `None` from a trap
    # built before then (12 bytes), which only ever released on its list.
    cause: int | None = None


def decode_captured(payload: bytes) -> Captured:
    # tag[7]: pinned. epoch: 4 bytes LE uint32 — pinned (Timestamps convention).
    # state_after: 1 byte — assumption; same small enum as HEARTBEAT.state.
    # cause: 1 byte, pinned 2026-12-07, absent from older traps.
    if len(payload) not in (CAPTURED_BYTES, CAPTURED_WITH_CAUSE_BYTES):
        raise PayloadError(
            f"CAPTURED payload of {len(payload)} bytes, expected "
            f"{CAPTURED_BYTES} or {CAPTURED_WITH_CAUSE_BYTES}"
        )
    state_after = payload[11]
    _require_valid_state(state_after, "state_after", "CAPTURED")
    tag = payload[0:7]
    return Captured(
        tag=tag,
        epoch=(payload[7] | (payload[8] << 8) | (payload[9] << 16) | (payload[10] << 24)),
        state_after=state_after,
        cause=payload[12] if len(payload) == CAPTURED_WITH_CAUSE_BYTES else None,
    )


@dataclass(frozen=True)
class Fault:
    code: int
    detail: bytes


def decode_fault(payload: bytes) -> Fault:
    # code: 1 byte — assumption, a status-code-sized enum.
    # detail: the rest of the payload — assumption; messages.md's "detail[..]"
    # bracket notation reads as a variable-length trailing field, with no
    # separate length prefix needed since the frame header's payload_len
    # already bounds the whole payload.
    _require_min_len(payload, 1, "FAULT")
    return Fault(code=payload[0], detail=bytes(payload[1:]))


_READS_HEADER_BYTES = 2  # count(1) + clock_trusted(1)
_READS_ENTRY_BYTES = TAG_BYTES + 4  # tag[7] + epoch(4) = 11


@dataclass(frozen=True)
class Read:
    tag: bytes
    epoch: int


@dataclass(frozen=True)
class Reads:
    count: int
    clock_trusted: bool
    reads: tuple[Read, ...]


def decode_reads(payload: bytes) -> Reads:
    """messages.md: count(1), clock_trusted(1), then count x [tag[7], epoch(4)].

    Unlike every other decoder in this module, these widths were not chosen
    here first. ``feeder-node-firmware/components/station_proto``'s own
    encoder (``station_encode_reads()``) shipped and ran on hardware before
    this decoder existed -- messages.md's own note on READS explains why the
    usual "the station picks the width, the firmware follows" order is
    reversed for this one message. This function's own test suite
    (``tests/domain/test_payloads.py``) ports the firmware's encoder test
    vectors (``test_station_proto.c``'s ``READS_SINGLE``/``READS_MULTI``/
    ``READS_UNTRUSTED`` byte arrays) rather than re-deriving them from
    messages.md's prose a second time -- the same cross-implementation
    discipline ``domain/frames.py`` already uses for the shared frame
    header, applied here in the direction messages.md itself calls for.

    ``count == 0`` is refused: a READS frame declaring zero reads is not a
    message ``reads_batch.h``'s own flush rules ever produce on the wire (a
    flush only ever fires while at least one read is pending), the same
    "not well-formed" reading ``station_encode_reads()`` gives it on the
    encode side.

    ``clock_trusted`` is read straight from its own byte and returned
    exactly as decoded -- never inferred from any entry's epoch. What an
    untrusted read's epoch becomes once it is turned into a stored row's own
    timestamp is ``domain/events.py::interpret_reads``'s decision, not this
    module's: every decoder here reports what the wire actually said, and
    nothing more.
    """
    _require_min_len(payload, _READS_HEADER_BYTES, "READS")
    count = payload[0]
    if count == 0:
        raise PayloadError("READS payload declares count=0, not a well-formed batch")
    clock_trusted = payload[1] != 0

    expected = _READS_HEADER_BYTES + count * _READS_ENTRY_BYTES
    _require_len(payload, expected, "READS")

    reads = []
    offset = _READS_HEADER_BYTES
    for _ in range(count):
        tag = payload[offset : offset + TAG_BYTES]
        e = offset + TAG_BYTES
        epoch = payload[e] | (payload[e + 1] << 8) | (payload[e + 2] << 16) | (payload[e + 3] << 24)
        reads.append(Read(tag=tag, epoch=epoch))
        offset += _READS_ENTRY_BYTES

    return Reads(count=count, clock_trusted=clock_trusted, reads=tuple(reads))


@dataclass(frozen=True)
class Ack:
    acked_msg_id: int
    status: int


def decode_ack(payload: bytes) -> Ack:
    # acked_msg_id: 2 bytes LE — pinned, the same width as the frame header's
    # own msg_id field.
    # status: 1 byte — assumption, a status-code-sized enum.
    _require_len(payload, 3, "ACK")
    return Ack(
        acked_msg_id=payload[0] | (payload[1] << 8),
        status=payload[2],
    )


def encode_arm(*, expires_epoch: int) -> bytes:
    # expires_epoch: 4 bytes LE uint32 — pinned; it is a timestamp, and
    # messages.md's "Timestamps are UTC seconds since the Unix epoch, uint32"
    # convention applies to every epoch field, not only the uplink ones.
    return bytes(
        [
            expires_epoch & 0xFF,
            (expires_epoch >> 8) & 0xFF,
            (expires_epoch >> 16) & 0xFF,
            (expires_epoch >> 24) & 0xFF,
        ]
    )


def encode_calibrate(*, action: int, angle: int = 0, released: int = 0, armed: int = 0) -> bytes:
    # action, angle, released, armed: 1 byte each (messages.md). MOVE reads
    # `angle`, SAVE reads `released`/`armed`; the rest go as 0.
    values = (action, angle, released, armed)
    if any(not 0 <= value <= 0xFF for value in values):
        raise ValueError(f"CALIBRATE fields must fit one byte each, got {values}")
    return bytes(values)


@dataclass(frozen=True)
class Calibration:
    """A trap's answer to `CALIBRATE`, or its unsolicited report after `HELLO`
    (`answers_msg_id` 0, `action` `CALIBRATION_UNSOLICITED`). Angles are
    ``None`` where the wire says `0xFF`: no MOVE yet, or nothing saved."""

    answers_msg_id: int
    action: int
    result: int
    calibrating: bool
    angle: int | None
    released: int | None
    armed: int | None


def decode_calibration(payload: bytes) -> Calibration:
    _require_len(payload, 8, "CALIBRATION")

    def angle(value: int) -> int | None:
        return None if value == CALIBRATION_NONE else value

    return Calibration(
        answers_msg_id=payload[0] | (payload[1] << 8),
        action=payload[2],
        result=payload[3],
        calibrating=payload[4] != 0,
        angle=angle(payload[5]),
        released=angle(payload[6]),
        armed=angle(payload[7]),
    )


# LINK_REPORT reasons (docs/protocol/messages.md, added 2026-12-05).
LINK_PERIODIC = 0
LINK_CHANGED = 1
_LINK_REPORT_HEADER_BYTES = 6
_LINK_REPORT_CHILD_BYTES = 5


def _dbm(value: int) -> int | None:
    """A signed-byte RSSI; 0 means the trap did not know."""
    if value == 0:
        return None
    return value - 256 if value >= 128 else value


@dataclass(frozen=True)
class LinkReport:
    """How a trap reaches the gateway, and which traps it relays for.
    ``parent`` is the relay's node_id, 0 for the gateway itself. Each child is
    ``(node_id, rssi, frames relayed since the previous report)``."""

    reason: int
    via_relay: bool
    parent: int
    parent_rssi: int | None
    children: tuple[tuple[int, int | None, int], ...]


def decode_link_report(payload: bytes) -> LinkReport:
    # reason (1), via_relay (1), parent (2), parent_rssi (1), child_count (1),
    # then child_count x [node_id (2), rssi (1), frames (2)] -- messages.md.
    _require_min_len(payload, _LINK_REPORT_HEADER_BYTES, "LINK_REPORT")
    count = payload[5]
    _require_len(
        payload, _LINK_REPORT_HEADER_BYTES + count * _LINK_REPORT_CHILD_BYTES, "LINK_REPORT"
    )
    children = []
    for i in range(count):
        at = _LINK_REPORT_HEADER_BYTES + i * _LINK_REPORT_CHILD_BYTES
        children.append(
            (
                payload[at] | (payload[at + 1] << 8),
                _dbm(payload[at + 2]),
                payload[at + 3] | (payload[at + 4] << 8),
            )
        )
    return LinkReport(
        reason=payload[0],
        via_relay=payload[1] != 0,
        parent=payload[2] | (payload[3] << 8),
        parent_rssi=_dbm(payload[4]),
        children=tuple(children),
    )


def encode_disarm() -> bytes:
    # DISARM has no payload (messages.md: "--").
    return b""


def encode_get_state() -> bytes:
    # GET_STATE has no payload; it is answered with HEARTBEAT (messages.md).
    return b""


def encode_get_targets() -> bytes:
    # GET_TARGETS has no payload; it is answered with TARGETS (messages.md).
    return b""


def encode_resolve_capture() -> bytes:
    # RESOLVE_CAPTURE has no payload and no answer (messages.md).
    return b""


def encode_set_capture(*, capture: int, pause_at_utc_min: int | None) -> bytes:
    # capture (1): CAPTURE_PAUSE, CAPTURE_ON or CAPTURE_KEEP. pause_at_utc_min
    # (2 LE): 0-1439, or PAUSE_AT_NONE for no automatic pause (messages.md,
    # added 2026-12-07).
    if capture not in (CAPTURE_PAUSE, CAPTURE_ON, CAPTURE_KEEP):
        raise ValueError(f"SET_CAPTURE capture must be 0, 1 or 0xFF, got {capture}")
    pause = PAUSE_AT_NONE if pause_at_utc_min is None else pause_at_utc_min
    if pause != PAUSE_AT_NONE and not 0 <= pause < MINUTES_PER_DAY:
        raise ValueError(f"SET_CAPTURE pause_at_utc_min must be 0-1439, got {pause}")
    return bytes([capture, pause & 0xFF, (pause >> 8) & 0xFF])


def encode_close_now(*, close_id: int) -> bytes:
    # close_id (2 LE), never 0: the trap closes once per id and answers a
    # repeat with the same CAPTURED (messages.md, added 2026-12-07).
    if not 1 <= close_id <= 0xFFFF:
        raise ValueError(f"CLOSE_NOW close_id must be 1-65535, got {close_id}")
    return bytes([close_id & 0xFF, (close_id >> 8) & 0xFF])


def encode_time_sync(*, epoch: int) -> bytes:
    # epoch: 4 bytes LE uint32 — pinned (Timestamps convention). No confidence
    # or refusal field: the protocol has none (D7); a station that must not
    # send TIME_SYNC withholds the frame entirely instead of encoding one.
    return bytes(
        [
            epoch & 0xFF,
            (epoch >> 8) & 0xFF,
            (epoch >> 16) & 0xFF,
            (epoch >> 24) & 0xFF,
        ]
    )


def encode_get_backlog(*, after_msg_id: int, max_events: int) -> bytes:
    # after_msg_id: 2 bytes LE — pinned, the same width as the frame header's
    # own msg_id field (same choice already made for ACK's acked_msg_id).
    # max_events: 2 bytes LE — assumption; a batch-size counter, sized like
    # reads_today/duration_s rather than a frame-bounded field, since nothing
    # in the protocol caps how many events a station may ask for in one turn.
    return bytes(
        [
            after_msg_id & 0xFF,
            (after_msg_id >> 8) & 0xFF,
            max_events & 0xFF,
            (max_events >> 8) & 0xFF,
        ]
    )


def encode_ack(*, acked_msg_id: int, status: int = 0) -> bytes:
    # acked_msg_id: 2 bytes LE, status: 1 byte — pinned, the exact mirror of
    # decode_ack's layout. messages.md lists `0x7F ACK` under *both* the
    # uplink and downlink catalogues with the identical payload shape: a
    # node ACKs a downlink command, and the station ACKs an uplink frame
    # that asked for one (ack_required, frame header flag bit0). Only the
    # decode half existed before this slice wired the station's own ACK
    # send (adapters/ingest.py, S9's ingest-and-ACK ordering).
    return bytes(
        [
            acked_msg_id & 0xFF,
            (acked_msg_id >> 8) & 0xFF,
            status & 0xFF,
        ]
    )


def _chunk_tags(tags: Sequence[bytes]) -> list[Sequence[bytes]]:
    """Split a tag list into groups no larger than one frame can carry.

    Always returns at least one chunk (possibly empty) so an empty target
    list still produces a single SET_TARGETS frame declaring `count=0`.
    """
    if not tags:
        return [()]
    return [
        tags[start : start + TAGS_PER_SET_TARGETS_FRAME]
        for start in range(0, len(tags), TAGS_PER_SET_TARGETS_FRAME)
    ]


def encode_set_targets(*, targets_version: int, tags: Sequence[bytes]) -> list[bytes]:
    # targets_version: 2 bytes LE — reused, not a fresh assumption: it is the
    # same value HEARTBEAT/HELLO report back, already fixed at that width.
    # seq, seq_total: 2 bytes LE each — assumption; counters sized like
    # reads_today/boot_count, since nothing bounds how many frames a very
    # long target list could need.
    # count: 1 byte — assumption; bounded by frame capacity (<=26, see
    # TAGS_PER_SET_TARGETS_FRAME above), mirroring frames.py's own
    # frame-bounded `payload_len` field rather than the open-ended counters.
    for tag in tags:
        _require_len(tag, TAG_BYTES, "SET_TARGETS tag")

    chunks = _chunk_tags(tags)
    seq_total = len(chunks)
    frames = []
    for seq, chunk in enumerate(chunks):
        header = bytes(
            [
                targets_version & 0xFF,
                (targets_version >> 8) & 0xFF,
                seq & 0xFF,
                (seq >> 8) & 0xFF,
                seq_total & 0xFF,
                (seq_total >> 8) & 0xFF,
                len(chunk),
            ]
        )
        frames.append(header + b"".join(chunk))
    return frames


@dataclass(frozen=True)
class Targets:
    """One chunk of a `TARGETS` uplink (messages.md) — the exact mirror of
    `encode_set_targets`'s own per-chunk header, read the other direction.
    `tags` is this chunk's own slice, never the whole reassembled list:
    completing that list across `seq`/`seq_total` is
    `domain/targets_reassembly.py`'s job, not this decoder's.
    """

    targets_version: int
    seq: int
    seq_total: int
    tags: tuple[bytes, ...]


def decode_targets(payload: bytes) -> Targets:
    """messages.md: `TARGETS` "mirrors `SET_TARGETS`'s own payload exactly" —
    `targets_version` (2), `seq` (2), `seq_total` (2), `count` (1), then
    `count` × `tag[7]`. Reusing `_SET_TARGETS_HEADER_BYTES` here, rather than
    a second literal `7`, is the same "read the header width once" discipline
    `TAGS_PER_SET_TARGETS_FRAME` already applies to the chunking arithmetic:
    a future width change only has one constant to update, not two decoders
    quietly agreeing by coincidence.
    """
    _require_min_len(payload, _SET_TARGETS_HEADER_BYTES, "TARGETS")
    targets_version = payload[0] | (payload[1] << 8)
    seq = payload[2] | (payload[3] << 8)
    seq_total = payload[4] | (payload[5] << 8)
    count = payload[6]
    expected = _SET_TARGETS_HEADER_BYTES + count * TAG_BYTES
    _require_len(payload, expected, "TARGETS")

    tags = tuple(
        bytes(
            payload[
                _SET_TARGETS_HEADER_BYTES + i * TAG_BYTES : _SET_TARGETS_HEADER_BYTES
                + (i + 1) * TAG_BYTES
            ]
        )
        for i in range(count)
    )
    return Targets(targets_version=targets_version, seq=seq, seq_total=seq_total, tags=tags)
