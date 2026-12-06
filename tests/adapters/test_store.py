"""The event store: WAL, `synchronous=FULL`, dedup, cursors, rehydration.

Every scenario here traces to `openspec/changes/field-station-p4/specs/
event-store/spec.md`. The crash-consistency proxy at the bottom is named
explicitly as a proxy, not a hardware gate: see its own docstring.
"""

from __future__ import annotations

import logging
import random
import sqlite3
import subprocess
import sys
import threading
from dataclasses import replace as dataclasses_replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from feeder_station.adapters.ingest import _apply_to_registry
from feeder_station.adapters.store import Store, trap_state_from_wire
from feeder_station.domain import payloads
from feeder_station.domain.commands import Command, CommandKind
from feeder_station.domain.events import (
    OPERATOR_ARM,
    OPERATOR_CANCEL_COMMAND,
    OPERATOR_CAPTURE_ACKNOWLEDGED,
    OPERATOR_DISARM,
    OPERATOR_SET_TARGETS,
    StationEvent,
)
from feeder_station.domain.traps import Registry, TrapState

TAG = bytes([0x03, 0x84, 0x19, 0x9C, 0x87, 0xEC, 0x06])


def _node_event(
    *, node_id: int, msg_id: int, msg_type: int = payloads.HEARTBEAT, tag: bytes | None = None
) -> StationEvent:
    return StationEvent(
        source="node",
        node_id=node_id,
        msg_type=msg_type,
        msg_id=msg_id,
        node_epoch=None,
        tag=tag,
        fields={},
        payload=b"",
    )


# --- 4.5/4.6: the PRAGMA set --------------------------------------------------


def test_every_opened_connection_has_the_full_pragma_set(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    conn = store._conn

    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == 4194304
    assert conn.execute("PRAGMA trusted_schema").fetchone()[0] == 0


def test_a_freshly_reopened_connection_also_has_the_full_pragma_set(tmp_path: Path) -> None:
    """Not just the connection that created the file — every connection."""
    db_path = tmp_path / "station.db"
    Store(db_path).close()

    reopened = Store(db_path)
    conn = reopened._conn

    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


# --- 12.0b: one connection per thread, not one shared across all of them ------


def test_a_second_thread_gets_its_own_connection_not_the_first_threads(tmp_path: Path) -> None:
    """design.md section 7's own concurrency table: "SQLite connections |
    One per thread, created lazily... `check_same_thread` exists for a
    reason." Before slice 12, exactly one thread (whichever constructed
    the `Store`) ever called into it. Slice 12 is the first to hand the
    same `Store` to more than one thread (the gateway thread, the
    scheduler thread, and the existing HTTP threadpool) -- this is the
    regression proof: a second thread must be able to `append()` at all,
    which sqlite3's own `check_same_thread` default would otherwise refuse
    outright for a naively-shared single connection.
    """
    store = Store(tmp_path / "station.db")
    store.append(_node_event(node_id=1, msg_id=1), received_epoch=1.0, clock_trust="unset")

    errors: list[BaseException] = []

    def _append_from_another_thread() -> None:
        try:
            store.append(_node_event(node_id=2, msg_id=1), received_epoch=2.0, clock_trust="unset")
        except BaseException as exc:  # noqa: BLE001 -- the test asserts on this directly
            errors.append(exc)

    thread = threading.Thread(target=_append_from_another_thread)
    thread.start()
    thread.join(timeout=5.0)

    assert not errors, errors
    assert store.cursor(1) is not None
    assert store.cursor(2) is not None


# --- 4.7/4.8: write and fsync precede acknowledgement -------------------------


def test_write_and_fsync_precede_acknowledgement(tmp_path: Path) -> None:
    """`append()` is a plain blocking call: by the time it returns, the row
    is committed and visible. There is no queue and no background thread a
    caller could be handed a "go ahead and ACK" signal from any earlier.
    """
    store = Store(tmp_path / "station.db")
    event = _node_event(node_id=1, msg_id=1)

    appended = store.append(event, received_epoch=1.0, clock_trust="unset")

    assert appended.duplicate_of is None
    assert store.latest(1, payloads.HEARTBEAT) is not None


# --- 4.9/4.10: msg_id wraps without dropping or duplicating (D5) -------------


def test_msg_id_wraps_without_dropping_or_duplicating(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")

    for msg_id in (0xFFFE, 0xFFFF, 0x0000, 0x0001):
        appended = store.append(
            _node_event(node_id=1, msg_id=msg_id), received_epoch=float(msg_id), clock_trust="unset"
        )
        assert appended.duplicate_of is None

    stored = store.events_since(node_id=1, after_seq=0)
    assert [e.msg_id for e in stored] == [0xFFFE, 0xFFFF, 0x0000, 0x0001]


# --- 4.11/4.12: repeat within the window is deduplicated (DD8) ---------------


def test_repeat_within_the_window_is_deduplicated(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    event = _node_event(node_id=1, msg_id=5)

    first = store.append(event, received_epoch=1.0, clock_trust="unset")
    second = store.append(event, received_epoch=2.0, clock_trust="unset")

    assert first.duplicate_of is None
    assert second.duplicate_of == first.seq
    assert len(store.events_since(node_id=1, after_seq=0)) == 1


# --- Store.append_batch(): a READS batch is many rows sharing one msg_id ----
#
# messages.md's READS batches count reads (up to 17) inside one frame, so
# they all share one wire msg_id (D5's own "the pair (node_id, msg_id)
# identifies a message"). `Store.append()`'s dedup keys on exactly that
# pair -- correct for one event per message, but a batch's second read
# would then read as a duplicate of its own first read. `append_batch()`
# exists so the dedup check runs once per frame while every read still
# lands as its own row (domain/events.py::interpret_reads's own docstring
# has the full argument).


def _read_event(
    *, node_id: int, msg_id: int, tag: bytes, node_epoch: int | None, payload: bytes = b""
) -> StationEvent:
    return StationEvent(
        source="node",
        node_id=node_id,
        msg_type=payloads.READS,
        msg_id=msg_id,
        node_epoch=node_epoch,
        tag=tag,
        fields={},
        payload=payload,
    )


TAG_B = bytes([0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF, 0x00])
TAG_C = bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77])


def test_a_naive_per_event_loop_would_lose_sixteen_of_seventeen_reads(tmp_path: Path) -> None:
    """The exact silent-loss failure `append_batch` exists to avoid,
    demonstrated directly against the store's own existing dedup: routing
    a batch of reads through `Store.append()` once per read, the way a
    caller might naively try to reuse the single-event path, silently
    drops every read after the first as a duplicate of it (same node_id,
    same msg_id) -- no error, no log line, just 16 of 17 rows never
    written. This is why `append_batch` (below) must exist as its own
    method rather than a loop over `append`.
    """
    store = Store(tmp_path / "station.db")
    reads = [
        _read_event(node_id=1, msg_id=99, tag=bytes([i] * 7), node_epoch=1_735_000_000 + i)
        for i in range(17)
    ]

    for event in reads:
        store.append(event, received_epoch=1.0, clock_trust="rtc")

    assert len(store.events_since(node_id=1, after_seq=0)) == 1


def test_append_batch_stores_every_read_as_its_own_row(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    batch = [
        _read_event(node_id=1, msg_id=5, tag=TAG, node_epoch=1_735_000_000),
        _read_event(node_id=1, msg_id=5, tag=TAG_B, node_epoch=1_735_000_600),
        _read_event(node_id=1, msg_id=5, tag=TAG_C, node_epoch=1_735_000_900),
    ]

    result = store.append_batch(batch, received_epoch=1.0, clock_trust="rtc")

    assert result.duplicate_of is None
    assert len(result.seqs) == 3
    assert len(set(result.seqs)) == 3  # each row got its own store seq

    stored = store.events_since(node_id=1, after_seq=0)
    assert [e.tag for e in stored] == [TAG, TAG_B, TAG_C]
    assert [e.node_epoch for e in stored] == [1_735_000_000, 1_735_000_600, 1_735_000_900]
    assert all(e.msg_id == 5 for e in stored)


def test_append_batch_shares_one_node_seq_across_the_batch_not_one_per_row(
    tmp_path: Path,
) -> None:
    """The dedup window (`DEDUP_WINDOW`'s own comment) is sized in
    messages, not rows: a 17-read batch must cost the per-node dedup
    counter exactly 1 step, the same as any other single message, or the
    "2x margin against msg_id wraparound aliasing" that comment describes
    shrinks by up to 17x for no reason connected to how many distinct
    messages actually arrived.
    """
    store = Store(tmp_path / "station.db")
    batch = [
        _read_event(node_id=1, msg_id=5, tag=TAG, node_epoch=1),
        _read_event(node_id=1, msg_id=5, tag=TAG_B, node_epoch=2),
        _read_event(node_id=1, msg_id=5, tag=TAG_C, node_epoch=3),
    ]

    result = store.append_batch(batch, received_epoch=1.0, clock_trust="rtc")
    assert result.node_seq == 1

    next_result = store.append(
        _node_event(node_id=1, msg_id=6, msg_type=payloads.HEARTBEAT),
        received_epoch=2.0,
        clock_trust="rtc",
    )
    assert next_result.node_seq == 2  # advanced by exactly one message, not by three rows


def test_append_batch_updates_node_cursor_to_the_batchs_last_row(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    batch = [
        _read_event(node_id=1, msg_id=5, tag=TAG, node_epoch=1),
        _read_event(node_id=1, msg_id=5, tag=TAG_B, node_epoch=2),
    ]

    result = store.append_batch(batch, received_epoch=1.0, clock_trust="rtc")

    cursor = store.cursor(1)
    assert cursor is not None
    assert cursor.last_msg_id == 5
    assert cursor.last_seq == result.seqs[-1]
    assert cursor.last_node_seq == result.node_seq


def test_a_redelivered_batch_is_recognized_as_one_duplicate_and_inserts_nothing(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "station.db")
    batch = [
        _read_event(node_id=1, msg_id=5, tag=TAG, node_epoch=1),
        _read_event(node_id=1, msg_id=5, tag=TAG_B, node_epoch=2),
        _read_event(node_id=1, msg_id=5, tag=TAG_C, node_epoch=3),
    ]

    first = store.append_batch(batch, received_epoch=1.0, clock_trust="rtc")
    second = store.append_batch(batch, received_epoch=2.0, clock_trust="rtc")

    assert first.duplicate_of is None
    assert second.duplicate_of == first.seqs[0]
    assert second.seqs == ()
    assert len(store.events_since(node_id=1, after_seq=0)) == 3  # still just the first delivery


def test_append_batch_is_all_or_nothing_when_one_row_fails_to_insert(tmp_path: Path) -> None:
    """Kill: committing each row as it is inserted, instead of once at the
    end of the transaction, would leave the two good rows durably stored
    even though the batch as a whole failed -- "seventeen rows or none"
    means a caller must never observe a half-stored batch.
    """
    store = Store(tmp_path / "station.db")
    corrupt = _read_event(node_id=1, msg_id=5, tag=TAG_C, node_epoch=3)
    corrupt = dataclasses_replace(corrupt, msg_type=None)  # type: ignore[arg-type]  # deliberately corrupt: violates event.msg_type NOT NULL
    batch = [
        _read_event(node_id=1, msg_id=5, tag=TAG, node_epoch=1),
        _read_event(node_id=1, msg_id=5, tag=TAG_B, node_epoch=2),
        corrupt,
    ]

    with pytest.raises(sqlite3.IntegrityError):
        store.append_batch(batch, received_epoch=1.0, clock_trust="rtc")

    assert store.events_since(node_id=1, after_seq=0) == []
    assert store.cursor(1) is None


def test_append_batch_rejects_an_empty_sequence(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")

    with pytest.raises(ValueError, match="at least one event"):
        store.append_batch([], received_epoch=1.0, clock_trust="rtc")


def test_append_batch_rejects_events_that_do_not_share_one_frame(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    mismatched = [
        _read_event(node_id=1, msg_id=5, tag=TAG, node_epoch=1),
        _read_event(node_id=1, msg_id=6, tag=TAG_B, node_epoch=2),  # different msg_id
    ]

    with pytest.raises(ValueError, match="one \\(node_id, msg_id\\) frame"):
        store.append_batch(mismatched, received_epoch=1.0, clock_trust="rtc")


# --- Store.recent_reads(): the live-reads-view's own query (station/
# live-reads-view) -----------------------------------------------------------
#
# The raw, ungrouped rows the operator's grouped-by-tag display groups
# client-side (design.md 3.2's amendment: the gap that ends a visit is a
# viewer control, never computed or cached here). One row per read, across
# every node in the roster -- app.py partitions the result by node_id itself.


def test_recent_reads_returns_only_rows_at_or_after_the_given_epoch(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    store.append_batch(
        [_read_event(node_id=1, msg_id=5, tag=TAG, node_epoch=1_735_000_000)],
        received_epoch=10.0,
        clock_trust="rtc",
    )
    store.append_batch(
        [_read_event(node_id=1, msg_id=6, tag=TAG_C, node_epoch=1_735_001_000)],
        received_epoch=20.0,
        clock_trust="rtc",
    )

    rows = store.recent_reads(since_epoch=15.0)

    assert [r.tag for r in rows] == [TAG_C]


def test_recent_reads_orders_oldest_first(tmp_path: Path) -> None:
    """Kill: returning `seq DESC` (the newest-first order every other
    `event_by_type`-indexed query in this module uses) would hand the
    client a batch already backwards -- `groupReadsByTag`'s own gap walk
    needs oldest-first to compute forward-moving gaps correctly.
    """
    store = Store(tmp_path / "station.db")
    store.append_batch(
        [_read_event(node_id=1, msg_id=5, tag=TAG, node_epoch=100)],
        received_epoch=1.0,
        clock_trust="rtc",
    )
    store.append_batch(
        [_read_event(node_id=1, msg_id=6, tag=TAG_B, node_epoch=200)],
        received_epoch=2.0,
        clock_trust="rtc",
    )

    rows = store.recent_reads(since_epoch=0.0)

    assert [r.tag for r in rows] == [TAG, TAG_B]


def test_recent_reads_never_returns_a_non_reads_row(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    store.append(
        _node_event(node_id=1, msg_id=1, msg_type=payloads.HEARTBEAT),
        received_epoch=1.0,
        clock_trust="rtc",
    )
    store.append_batch(
        [_read_event(node_id=1, msg_id=2, tag=TAG, node_epoch=100)],
        received_epoch=2.0,
        clock_trust="rtc",
    )

    rows = store.recent_reads(since_epoch=0.0)

    assert [r.msg_type for r in rows] == [payloads.READS]


def test_recent_reads_spans_every_node_not_just_one(tmp_path: Path) -> None:
    """The mutation this kills: scoping the query to a single `node_id`
    (the same shape `events_since` takes) instead of the whole roster --
    the live view covers every feeder at once; `app.py` is the one that
    partitions this result by `node_id`, not this query.
    """
    store = Store(tmp_path / "station.db")
    store.append_batch(
        [_read_event(node_id=1, msg_id=1, tag=TAG, node_epoch=100)],
        received_epoch=1.0,
        clock_trust="rtc",
    )
    store.append_batch(
        [_read_event(node_id=2, msg_id=1, tag=TAG, node_epoch=200)],
        received_epoch=2.0,
        clock_trust="rtc",
    )

    rows = store.recent_reads(since_epoch=0.0)

    assert {r.node_id for r in rows} == {1, 2}


def test_recent_reads_preserves_a_masked_node_epoch_as_none(tmp_path: Path) -> None:
    """interpret_reads (domain/events.py) masks `node_epoch` to `None`
    whenever the batch's clock was untrusted -- never a fabricated `0`.
    The live view must not invent a time either (station/live-reads-view);
    proven at the query the view actually reads from, not only at the
    decoder that first masked it.
    """
    store = Store(tmp_path / "station.db")
    store.append_batch(
        [_read_event(node_id=1, msg_id=1, tag=TAG, node_epoch=None)],
        received_epoch=5.0,
        clock_trust="rtc",
    )

    rows = store.recent_reads(since_epoch=0.0)

    assert rows[0].node_epoch is None
    assert rows[0].received_epoch == 5.0


# --- 4.13/4.14: unacknowledged capture survives a restart --------------------


def test_unacknowledged_capture_survives_a_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    capture = _node_event(node_id=7, msg_id=1, msg_type=payloads.CAPTURED, tag=TAG)
    store.append(capture, received_epoch=1.0, clock_trust="unset")
    store.close()

    reopened = Store(db_path)
    latest = reopened.latest(node_id=7, msg_type=payloads.CAPTURED)

    assert latest is not None
    assert latest.tag == TAG


# --- 4.15/4.16: cursor query returns events oldest-first ---------------------


def test_cursor_query_returns_events_oldest_first(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    for msg_id in (1, 2, 3):
        store.append(
            _node_event(node_id=1, msg_id=msg_id), received_epoch=float(msg_id), clock_trust="unset"
        )

    everything = store.events_since(node_id=1, after_seq=0)
    after_first = store.events_since(node_id=1, after_seq=everything[0].seq)

    assert [e.seq for e in after_first] == [everything[1].seq, everything[2].seq]


# --- 4.17/4.18: registry reflects last known state after restart ------------


def test_registry_reflects_last_known_state_after_restart(tmp_path: Path) -> None:
    """`Store.rehydrate()`'s own mechanics, called directly -- the "at
    startup" half of this scenario (that production ever calls
    `rehydrate()` at all, CRITICAL 1) is proven through the real boot path
    in `tests/test_cli.py::test_rehydration_runs_through_the_real_boot_path`
    instead; this test predates that one and calling `rehydrate()` itself
    is exactly what sdd-verify flagged it for, hence the split.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)

    heartbeat = StationEvent(
        source="node",
        node_id=7,
        msg_type=payloads.HEARTBEAT,
        msg_id=1,
        node_epoch=None,
        tag=None,
        fields={"state": 1, "battery_mv": 3900, "targets_version": 2},  # 1 -> ARMED
        payload=b"",
    )
    store.append(heartbeat, received_epoch=1000.0, clock_trust="unset")

    capture = StationEvent(
        source="node",
        node_id=7,
        msg_type=payloads.CAPTURED,
        msg_id=2,
        node_epoch=None,
        tag=TAG,
        fields={"state_after": 2},
        payload=b"",
    )
    store.append(capture, received_epoch=1001.0, clock_trust="unset")
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(7)
    assert trap.battery_mv == 3900
    assert trap.targets_version == 2
    # CRITICAL 1 (sdd-verify, field-station-p4 batch 2 — verify-report-2.md
    # Part 1.2, ordering B): `state` is whichever of HEARTBEAT/CAPTURED/
    # FAULT is the node's most recent REPORT by store `seq`, never "the
    # heartbeat, always" -- trap-commands/spec.md's S4 ("displayed state
    # MUST always be whatever its own most recent report said") makes no
    # exception for report type. Here the CAPTURED row (seq 2) is newer
    # than the HEARTBEAT (seq 1), and its own `state_after` field is the
    # source (WARNING 7), so the answer is FIRED.
    #
    # This assertion previously read `TrapState.ARMED` -- edited from
    # `FIRED` by an earlier fix pass that made `_rehydrate_capture` never
    # touch `state` at all, correct only for the mirror ordering (capture
    # older than the heartbeat) and, per verify-report-2.md, "exactly what
    # hid ordering B". Not simply flipped back: `test_registry_prefers_a_
    # newer_heartbeat_over_an_older_capture` below pins that mirror
    # ordering explicitly in the same file, so the two directions cannot
    # trade places silently again (task 2.4, option (b): a narrow
    # store-level guard alongside `test_cli.py`'s boot-level property
    # test, not a replacement for it -- this exercises `Store.rehydrate()`
    # directly, a layer the property test does not reach on its own).
    assert trap.state is TrapState.FIRED
    assert trap.capture is not None
    assert trap.capture.tag == TAG
    assert trap.capture.acknowledged is False


def test_registry_prefers_a_newer_heartbeat_over_an_older_capture(tmp_path: Path) -> None:
    """CRITICAL 1's other direction, in the same file as the test above
    (task 2.4, option (b)): a `CAPTURED` row older than the latest
    `HEARTBEAT` must not win the state race, mirroring `test_cli.py::
    test_an_older_capture_does_not_regress_a_newer_heartbeats_state`'s
    boot-level proof at the `Store.rehydrate()` unit level.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)

    capture = StationEvent(
        source="node",
        node_id=7,
        msg_type=payloads.CAPTURED,
        msg_id=1,
        node_epoch=None,
        tag=TAG,
        fields={"state_after": 2},  # 2 -> FIRED, but older than the heartbeat below
        payload=b"",
    )
    store.append(capture, received_epoch=1000.0, clock_trust="unset")

    heartbeat = StationEvent(
        source="node",
        node_id=7,
        msg_type=payloads.HEARTBEAT,
        msg_id=2,
        node_epoch=None,
        tag=None,
        fields={"state": 0, "battery_mv": 4000, "targets_version": 1},  # 0 -> IDLE
        payload=b"",
    )
    store.append(heartbeat, received_epoch=1001.0, clock_trust="unset")
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(7)
    assert trap.state is TrapState.IDLE  # the newer heartbeat wins, not the older capture
    assert trap.capture is not None  # S3: still surfaced regardless of which fact won the race
    assert trap.capture.tag == TAG


def test_a_winning_captured_row_reads_its_own_state_after_not_a_hardcoded_fired(
    tmp_path: Path,
) -> None:
    """WARNING 7 / task 2.2: `state_after` is decoded and now load-bearing
    for a winning CAPTURED row, not assumed to always be `FIRED`. Every
    other test in this file happens to use `state_after=2` (FIRED), which
    would let a hardcoded `TrapState.FIRED` pass unnoticed -- this one
    uses a different value specifically so a mutation that hardcodes the
    answer instead of reading the field is caught (verified by hand: a
    `state=TrapState.FIRED` hardcode in `_rehydrate_capture` survives
    every other test in this suite and is killed only by this one).

    CRITICAL A (verify-report-batch2a.md): **before that fix, this test
    asserted only the rehydrated half** (`ARMED`) -- correct alone, but
    never checked against the live path, whose `Registry.captured()`
    hardcoded `FIRED` for this exact log; the test pinned one side of a
    divergence it never looked at. **After: both paths are asserted and
    both must read `ARMED`** -- CRITICAL 1's own rule (rehydrated equals
    live), extended from the ordering axis to CRITICAL A's content axis.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    capture = StationEvent(
        source="node",
        node_id=7,
        msg_type=payloads.CAPTURED,
        msg_id=1,
        node_epoch=None,
        tag=TAG,
        fields={"state_after": 1},  # 1 -> ARMED, not FIRED
        payload=b"",
    )
    store.append(capture, received_epoch=1000.0, clock_trust="unset")
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    live_registry = Registry(silence_after=timedelta(minutes=15))
    _apply_to_registry(live_registry, capture, at=datetime.fromtimestamp(1000.0, tz=UTC))

    trap = registry.trap(7)
    live_trap = live_registry.trap(7)
    assert trap.state is TrapState.ARMED  # state_after's own value, never a hardcoded FIRED
    assert live_trap.state is TrapState.ARMED  # CRITICAL A: the live path must read it too


def test_a_backlog_replayed_report_does_not_win_the_state_race_by_the_nodes_own_older_clock(
    tmp_path: Path,
) -> None:
    """WARNING A (verify-report-batch2a.md): the state race in
    `rehydrate()`'s `max(facts, key=lambda fact: fact.seq)` is decided by
    **store arrival**, never the node's own self-reported `node_epoch`
    (persisted, never read by the race). Pinned deliberately: `GET_BACKLOG`
    lets a node replay whatever it buffered while the link was down
    (`radio-gateway/spec.md`), so a stale report arriving late is
    designed-for, not exotic.

    Here the node raised a `FAULT` at its own clock-time 18:37:20 but could
    not send it until the link came back, by which point it had already
    sent a live `HEARTBEAT` (`armed`) at 18:45:20 -- eight minutes *later*
    by its own clock. The `FAULT` still arrives at the station last (`seq`
    2) once the backlog is pulled.

    **Correction (verify-report-batch2.md, WARNING 5): `received_epoch` is
    given a stepped-back value on purpose, not merely a later one.** The
    fixture used to give the FAULT a *later* `received_epoch` (2060.0) than
    the HEARTBEAT's (2000.0), which made `key=seq` and `key=at` agree on
    every ordering this fixture could produce -- the mutation this test
    exists to kill (`max(..., key=lambda fact: fact.seq)` -> `key=lambda
    fact: fact.at`) survived the whole 748-test suite despite this test's
    presence. `_ReportedFact.at` is `_epoch_to_datetime(row.received_epoch)`
    -- the station's own wall clock (`Clock.now()` is `system_now()`,
    `clock.py`), which is *not* guaranteed monotonic with `seq`: it is
    exactly the clock `clock_trust.py` exists because the station may not
    trust, pre-sync (S12), and chrony/timesyncd may step it *backward* once
    a real sync lands. The FAULT below arrives with a station clock reading
    that has since been stepped back below the HEARTBEAT's own -- `seq`
    (an autoincrement primary key, never revisited) still orders it last;
    `received_epoch` no longer agrees. Trusting `node_epoch` instead would
    mean trusting the *node's* clock, which the station has even less
    reason to -- the same "must not depend on the clock" reasoning
    `DEDUP_WINDOW`'s own comment already gives for count-bounded, not
    time-bounded, dedup. Switching to `node_epoch` is a real option but a
    bigger one (it would have to reckon with per-event `clock_trust`), not
    a one-line key swap -- so arrival-by-`seq` is the decision made and
    pinned here, not deferred silently, and it is now pinned against both
    alternatives this fixture can reach.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)

    heartbeat = StationEvent(
        source="node",
        node_id=7,
        msg_type=payloads.HEARTBEAT,
        msg_id=1,
        node_epoch=1_000_000,  # the node's own clock: 18:45:20 in the report's own scenario
        tag=None,
        fields={"state": 1, "battery_mv": 3900, "targets_version": 2},  # 1 -> ARMED
        payload=b"",
    )
    store.append(heartbeat, received_epoch=2000.0, clock_trust="rtc")

    fault = StationEvent(
        source="node",
        node_id=7,
        msg_type=payloads.FAULT,
        msg_id=2,
        node_epoch=999_520,  # 8 minutes OLDER than the heartbeat above, by the node's own clock
        tag=None,
        fields={"code": 1, "detail": ""},
        payload=b"",
    )
    # Buffered on the node while the link was down, pulled later by
    # GET_BACKLOG -- arrives at the station last by seq (2, after the
    # heartbeat's 1), even though the node raised it first by its own
    # clock AND even though the station's own wall clock, stepped back by
    # chrony between the two appends, now reads it as *earlier* than the
    # heartbeat (1000.0 < 2000.0). key=seq and key=at now disagree.
    store.append(fault, received_epoch=1000.0, clock_trust="rtc")
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(7)
    # Arrival (seq) wins: FAULT arrived last (seq 2), even though by the
    # node's own node_epoch it is the older report AND by the station's own
    # (stepped-back) received_epoch it now reads as the older one too.
    assert trap.state is TrapState.FAULT
    assert trap.last_seen == datetime.fromtimestamp(1000.0, tz=UTC)


def test_rehydrate_reflects_a_heartbeat_when_no_capture_exists(tmp_path: Path) -> None:
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    heartbeat = StationEvent(
        source="node",
        node_id=9,
        msg_type=payloads.HEARTBEAT,
        msg_id=1,
        node_epoch=None,
        tag=None,
        fields={"state": 0, "battery_mv": 4100, "targets_version": 1},  # 0 -> IDLE
        payload=b"",
    )
    store.append(heartbeat, received_epoch=500.0, clock_trust="unset")
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(9)
    assert trap.state is TrapState.IDLE
    assert trap.capture is None


def test_rehydrate_still_shows_the_state_of_an_already_acknowledged_capture(
    tmp_path: Path,
) -> None:
    """CRITICAL 1 (sdd-verify, field-station-p4 batch 2 — verify-report-2.md):
    this test previously asserted no trap existed at all for node 4, on
    the reasoning that an already-acknowledged capture leaves "nothing
    reported anything left to rehydrate". That reasoning is exactly the
    misreading verify-report-2.md's CRITICAL 1 names: *"S4's fact is the
    trap's most recent report — and a CAPTURED ... is a report, made by
    the node, about itself"* — and acknowledging one clears the capture
    *object* alone (`Registry.acknowledge()` only ever sets `trap.capture
    = None`), never the reported state. The live registry would show
    `state=fired` for this exact log whether or not the operator ever
    acknowledged it; rehydration must agree.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    capture = StationEvent(
        source="node",
        node_id=4,
        msg_type=payloads.CAPTURED,
        msg_id=1,
        node_epoch=None,
        tag=TAG,
        fields={"state_after": 2},  # 2 -> FIRED
        payload=b"",
    )
    store.append(capture, received_epoch=1.0, clock_trust="unset")
    acknowledgement = StationEvent(
        source="operator",
        node_id=4,
        msg_type=OPERATOR_CAPTURE_ACKNOWLEDGED,
        msg_id=None,
        node_epoch=None,
        tag=None,
        fields={},
        payload=None,
    )
    store.append(acknowledgement, received_epoch=2.0, clock_trust="unset")
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(4)
    assert trap.state is TrapState.FIRED
    assert trap.capture is None  # acknowledged: the capture object itself does not resurface


# --- CRITICAL 2 (sdd-verify, field-station-p4): rehydrate is total ----------


def test_rehydrate_skips_and_counts_an_unreadable_row_without_blocking_other_nodes(
    tmp_path: Path,
) -> None:
    """The rule, not the example: an unreadable row must be skipped and
    counted (not merely "not crash the whole boot") *and* it must not cost
    any other node its own, perfectly readable state. `state=7` is written
    directly through `Store.append`, bypassing `payloads.decode_heartbeat`'s
    now-fixed decode boundary (task 1.2) — the row shape a pre-1.2 bit-flip,
    or any future row the boundary did not anticipate, would still produce.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    corrupt = StationEvent(
        source="node",
        node_id=7,
        msg_type=payloads.HEARTBEAT,
        msg_id=1,
        node_epoch=None,
        tag=None,
        fields={"state": 7, "battery_mv": 4000, "targets_version": 1},  # 7: no known TrapState
        payload=b"",
    )
    store.append(corrupt, received_epoch=1000.0, clock_trust="unset")
    healthy = StationEvent(
        source="node",
        node_id=9,
        msg_type=payloads.HEARTBEAT,
        msg_id=1,
        node_epoch=None,
        tag=None,
        fields={"state": 1, "battery_mv": 4100, "targets_version": 1},  # 1 -> ARMED
        payload=b"",
    )
    store.append(healthy, received_epoch=1001.0, clock_trust="unset")
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))

    reopened.rehydrate(registry)  # must not raise

    assert reopened.rehydration_errors == 1
    assert 7 not in {trap.node_id for trap in registry.traps()}  # the unreadable row, skipped
    assert registry.trap(9).state is TrapState.ARMED  # another node's row, unaffected


def test_a_skipped_row_is_logged_at_error_with_the_node_id_and_a_traceback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """WARNING K(a) (verify-report-batch1-round2.md): `except Exception`
    was accepted as a broad catch specifically because every skip is
    logged with its node id and a traceback -- the *counted* half
    (`rehydration_errors`) is pinned five ways; the *logged* half was
    pinned by nobody, and mutation testing proved it: downgrading this log
    to `logger.debug("rehydrate: skipped a row")`, dropping both the node
    id and the traceback, left all 729 tests green.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.HEARTBEAT,
            msg_id=1,
            node_epoch=None,
            tag=None,
            fields={"state": 7, "battery_mv": 4000, "targets_version": 1},  # 7: no known TrapState
            payload=b"",
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    registry = Registry(silence_after=timedelta(minutes=15))

    with caplog.at_level(logging.DEBUG, logger="feeder_station.adapters.store"):
        store.rehydrate(registry)

    skip_records = [r for r in caplog.records if "skipping an unreadable row" in r.getMessage()]
    assert len(skip_records) == 1
    record = skip_records[0]
    assert record.levelno == logging.ERROR  # not downgraded to DEBUG
    assert "7" in record.getMessage()  # the node id -- not dropped
    assert record.exc_info is not None  # the traceback -- not dropped


def test_a_skipped_desired_command_row_is_logged_at_error_with_the_node_id_and_a_traceback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """WARNING 3 (verify-report-batch2.md): the test above only ever
    drives the state-race loop's own skip log (`store.py`, inside
    `for state_step in (...)`) -- `_rehydrate_desired_command`'s own skip
    log (a separate `try/except` around it, later in `rehydrate()`) emits
    the exact same message text, so a fixture that never corrupts an
    operator-sourced row never proves that second site is pinned.
    Measured: downgrading only that second site to `logger.debug` left the
    whole 748-test suite green. Corrupt an `OPERATOR_ARM` row's
    `received_epoch` the same way CRITICAL A's own `OverflowError` fixture
    does, with no heartbeat to satisfy the command, so
    `_rehydrate_desired_command` is the only step that raises for this
    node.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="operator",
            node_id=7,
            msg_type=OPERATOR_ARM,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={},
            payload=None,
        ),
        received_epoch=1e20,  # unreadable: OverflowError inside _epoch_to_datetime
        clock_trust="unset",
    )
    registry = Registry(silence_after=timedelta(minutes=15))

    with caplog.at_level(logging.DEBUG, logger="feeder_station.adapters.store"):
        store.rehydrate(registry)

    skip_records = [r for r in caplog.records if "skipping an unreadable row" in r.getMessage()]
    assert len(skip_records) == 1
    record = skip_records[0]
    assert record.levelno == logging.ERROR  # not downgraded to DEBUG
    assert "7" in record.getMessage()  # the node id -- not dropped
    assert record.exc_info is not None  # the traceback -- not dropped


def test_rehydration_errors_resets_each_call_not_accumulating(tmp_path: Path) -> None:
    """SUGGESTION E: three calls against one bad row must read 1, 1, 1,
    never 1, 2, 3.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.HEARTBEAT,
            msg_id=1,
            node_epoch=None,
            tag=None,
            fields={"state": 7, "battery_mv": 4000, "targets_version": 1},  # 7: no known TrapState
            payload=b"",
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    registry = Registry(silence_after=timedelta(minutes=15))

    store.rehydrate(registry)
    store.rehydrate(registry)
    store.rehydrate(registry)

    assert store.rehydration_errors == 1  # not 3 -- each call starts fresh


# --- WARNING C (verify-report-batch2a.md), WARNING J's own residual --------
# WARNING J closed "no readable state row at all" (`state` honestly `None`).
# It left open "the *newest* state-bearing row is unreadable, an older one
# is not" -- the older, readable report still wins the race and is shown as
# current, with nothing saying a fresher one existed and could not be read.


def test_a_skipped_newer_row_flags_the_older_survivor_as_possibly_stale(
    tmp_path: Path,
) -> None:
    """Two-row node: a readable HEARTBEAT (`ARMED`) first, then a FAULT
    whose `received_epoch` cannot be turned into a `datetime` (the same
    `OverflowError` CRITICAL A's own corruption technique produces) --
    the node's actual latest word, unreadable. The HEARTBEAT still wins
    the state race (WARNING J: a real, older report beats nothing at
    all) but the winner must now say it might not be current, not
    present `armed` as a plain fact the way `test_fault_uplink_updates_
    reported_state_to_fault` shows a *readable* FAULT would.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.HEARTBEAT,
            msg_id=1,
            node_epoch=None,
            tag=None,
            fields={"state": 1, "battery_mv": 4000, "targets_version": 1},  # 1 -> ARMED
            payload=b"",
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.FAULT,
            msg_id=2,
            node_epoch=None,
            tag=None,
            fields={},
            payload=b"",
        ),
        received_epoch=1e20,  # unreadable: OverflowError inside _epoch_to_datetime
        clock_trust="unset",
    )
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(7)
    # the older, readable report -- still the best fact there is
    assert trap.state is TrapState.ARMED
    assert trap.state_may_be_stale is True  # ... but a newer one existed and could not be read
    assert reopened.rehydration_errors == 1


def test_a_fresh_live_report_clears_the_possibly_stale_flag(tmp_path: Path) -> None:
    """The flag is a rehydration-time hedge, not a permanent mark: once the
    node reports again live, that report is by definition the newest thing
    the station has heard, so there is nothing left to be stale about.
    """
    registry = Registry(silence_after=timedelta(minutes=15))
    registry.restore_reported_state(7, TrapState.ARMED, at=datetime.now(UTC))
    registry.mark_state_possibly_stale(7)
    assert registry.trap(7).state_may_be_stale is True

    registry.heartbeat(7, state=TrapState.IDLE, at=datetime.now(UTC))

    assert registry.trap(7).state_may_be_stale is False


# --- WARNING 1 (verify-report-batch2.md): WARNING C's own fix only counts
# the module's `except`-raising not-readable path (`store.py:553-559`). Two
# `isinstance` guards (`_rehydrate_heartbeat`, `_rehydrate_capture`) return
# `None` for a present-but-wrong-typed field *without* raising -- a row that
# cannot be read, read silently as "no fact", never counted, never flagged: a
# false all-clear strictly worse than the case the flag was added for. -------


def test_a_captured_rows_non_int_state_after_counts_as_unreadable_not_silent(
    tmp_path: Path,
) -> None:
    """Measured (verify-report-batch2.md, WARNING 1, case B): before this
    fix, a newest `CAPTURED` row whose `state_after` is present but not an
    `int` (a corruption shape `decode_captured` could never itself
    produce, the same simulated-corruption technique WARNING J's own test
    already uses) returned `None` from `_rehydrate_capture` without
    raising -- the older, readable `HEARTBEAT` won the state race with
    nothing saying a fresher, unreadable report existed. `rehydration_errors`
    stayed `0` and `state_may_be_stale` stayed `False`: a silent, uncounted
    false all-clear, one corruption shape over from the case WARNING C was
    raised to fix.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.HEARTBEAT,
            msg_id=1,
            node_epoch=None,
            tag=None,
            fields={"state": 1, "battery_mv": 4000, "targets_version": 1},  # 1 -> ARMED
            payload=b"",
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.CAPTURED,
            msg_id=2,
            node_epoch=None,
            tag=TAG,
            fields={"state_after": "CORRUPT"},  # present, wrong type -- never raises today
            payload=b"",
        ),
        received_epoch=1500.0,
        clock_trust="unset",
    )
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(7)
    assert (
        trap.state is TrapState.ARMED
    )  # the older, readable report -- still the best fact there is
    assert trap.state_may_be_stale is True  # ... but a newer one existed and could not be read
    assert reopened.rehydration_errors == 1  # counted, not silent


def test_a_heartbeats_non_int_state_counts_as_unreadable_not_silent(tmp_path: Path) -> None:
    """Measured (verify-report-batch2.md, WARNING 1, case C): the mirror of
    the case above -- the newest row (`HEARTBEAT`, `state=None`) is the one
    that cannot be read, and an older `CAPTURED` wins the race. Same false
    all-clear, opposite report-type direction.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.CAPTURED,
            msg_id=1,
            node_epoch=None,
            tag=TAG,
            fields={"state_after": 0},  # 0 -> IDLE
            payload=b"",
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.HEARTBEAT,
            msg_id=2,
            node_epoch=None,
            tag=None,
            fields={"state": None, "battery_mv": 4000, "targets_version": 1},  # present, wrong type
            payload=b"",
        ),
        received_epoch=1500.0,
        clock_trust="unset",
    )
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(7)
    assert trap.state is TrapState.IDLE  # the older, readable CAPTURED report
    assert trap.state_may_be_stale is True
    assert reopened.rehydration_errors == 1


# --- WARNING 1 (verify-report-batch2c.md): three more silent, uncounted ------
# not-readable paths, one field over from the two guards fixed above. Every
# guard below now raises through the same `_unreadable` helper (unified, not
# a third bespoke `raise`), so all three feed the same `except Exception` in
# `rehydrate()` -- counted, logged with a traceback, never a plausible default.


def test_a_captured_rows_null_tag_counts_as_unreadable_not_silent(tmp_path: Path) -> None:
    """Case D: a real CAPTURED frame always carries a tag (`decode_captured`
    requires one), so a newest CAPTURED row with `tag` NULL is a corruption
    shape the wire decoder could never itself produce -- before this fix,
    `_rehydrate_capture` read `captured is None or captured.tag is None` as
    one case and answered "no fact" for both, silently: not counted, not
    flagged, losing both the capture object (S3) and this row's state-race
    candidate. The older, readable HEARTBEAT still wins the race (WARNING J:
    a real report beats nothing at all) but must now say a fresher,
    unreadable one existed.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.HEARTBEAT,
            msg_id=1,
            node_epoch=None,
            tag=None,
            fields={"state": 1, "battery_mv": 4000, "targets_version": 1},  # 1 -> ARMED
            payload=b"",
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.CAPTURED,
            msg_id=2,
            node_epoch=None,
            tag=None,  # corrupt: a real CAPTURED frame always carries a tag
            fields={"state_after": 2},
            payload=b"",
        ),
        received_epoch=1500.0,
        clock_trust="unset",
    )
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(7)
    assert trap.state is TrapState.ARMED  # the older, readable report -- still the best fact
    assert trap.state_may_be_stale is True  # ... but a newer one existed and could not be read
    assert reopened.rehydration_errors == 1  # counted, not silent
    assert trap.capture is None  # nothing readable to restore either


def test_a_corrupt_targets_version_counts_as_unreadable_instead_of_dropping_the_command(
    tmp_path: Path,
) -> None:
    """Case E: a `SET_TARGETS` row whose `targets_version` is present but
    not an `int` used to make `_rehydrate_desired_command` `return` early,
    silently -- the whole pending command dropped, not counted, not logged,
    while `desired_tags` (restored independently, S2/13.11-13.12) still
    shows the edit as if it had been accepted. No heartbeat: the node has
    never reported, so nothing else could satisfy or explain the command.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="operator",
            node_id=7,
            msg_type=OPERATOR_SET_TARGETS,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={"targets_version": "CORRUPT", "tags": ["0384199C87EC06"]},
            payload=None,
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    registry = Registry(silence_after=timedelta(minutes=15))

    reopened = Store(db_path)
    reopened.rehydrate(registry)

    trap = registry.trap(7)
    assert trap.pending_command is None  # unreadable version -- never fabricated as confirmed
    assert trap.desired_tags == (bytes.fromhex("0384199C87EC06"),)  # restored independently (S2)
    assert reopened.rehydration_errors == 1  # counted, not silent


def test_a_corrupt_tags_list_counts_as_unreadable_instead_of_fabricating_an_empty_list(
    tmp_path: Path,
) -> None:
    """Case F: a `SET_TARGETS` row with a well-formed `targets_version` but
    a `tags` field that is not a list used to fall through
    `_tags_from_fields(...) or ()`, fabricating an *empty* desired list --
    a trap configured to hunt specific tags silently becomes a trap
    configured to hunt none, with nothing saying the real list could not be
    read. The wire is protected (`command_sender._stored_tags` refuses to
    send an empty list), so the practical effect was a command that never
    resolves rather than a wrong send -- but the row is still not counted.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="operator",
            node_id=7,
            msg_type=OPERATOR_SET_TARGETS,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={"targets_version": 5, "tags": "CORRUPT"},  # not a list
            payload=None,
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    registry = Registry(silence_after=timedelta(minutes=15))

    reopened = Store(db_path)
    reopened.rehydrate(registry)

    # unreadable tags must never be replaced by a fabricated empty list -- no
    # command is ever installed for this node, the same "no fact" discipline
    # WARNING J already applies to `state`
    assert 7 not in {trap.node_id for trap in registry.traps()}
    assert reopened.rehydration_errors == 1  # counted, not silent


def test_trap_state_from_wire_maps_every_valid_byte_to_the_right_state() -> None:
    """WARNING B: the wire-order mapping, pinned end to end."""
    assert [trap_state_from_wire(v) for v in range(len(TrapState))] == [
        TrapState.IDLE,
        TrapState.ARMED,
        TrapState.FIRED,
        TrapState.FAULT,
    ]


# --- BEHAVIOUR 2 (verify-report-batch2d.md, Batch 2e): a negative stored
# state byte fabricated a valid TrapState instead of being rejected. -------


def test_trap_state_from_wire_rejects_a_negative_value() -> None:
    """BEHAVIOUR 2: Python's own negative indexing let `-1`/`-2`/`-3`/`-4`
    silently resolve to `FAULT`/`FIRED`/`ARMED`/`IDLE` -- a corruption
    shape `payloads._require_valid_state` already rejects on the wire
    path, reachable here only through a corrupted `fields` column.
    """
    with pytest.raises(ValueError):
        trap_state_from_wire(-1)


def test_trap_state_from_wire_rejects_the_first_out_of_range_high_value() -> None:
    """PROOF 4 (verify-report-batch2d.md): the mapping test above widens
    silently with `_WIRE_STATE_ORDER` since it iterates
    `range(len(TrapState))` -- pin the boundary explicitly so a fifth
    entry cannot survive unnoticed. Already correct before this batch
    (the wire path never produced `4`); pinned now so it stays that way.
    """
    with pytest.raises(ValueError):
        trap_state_from_wire(4)


def test_a_negative_stored_state_byte_counts_as_unreadable_not_a_fabricated_idle(
    tmp_path: Path,
) -> None:
    """BEHAVIOUR 2, at the store level: a stored HEARTBEAT whose real
    report was `FAULT` (`3`), corrupted in place to `-4`
    (`3 - len(_WIRE_STATE_ORDER)`), must render as unreadable -- never as
    a confident, calm `idle`, which is what `_WIRE_STATE_ORDER[-4]` used
    to fabricate.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.HEARTBEAT,
            msg_id=1,
            node_epoch=None,
            tag=None,
            fields={"state": -4, "battery_mv": 4000, "targets_version": 1},
            payload=b"",
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    assert 7 not in {trap.node_id for trap in registry.traps()}
    assert reopened.rehydration_errors == 1


# --- BEHAVIOUR 3 (verify-report-batch2d.md, Batch 2e): a corrupt
# battery_mv/targets_version was coerced to None and never counted. -------


@pytest.mark.parametrize("corrupt_field", ["battery_mv", "targets_version"])
def test_a_corrupt_heartbeat_numeric_field_counts_as_unreadable_not_a_fabricated_none(
    tmp_path: Path, corrupt_field: str
) -> None:
    """BEHAVIOUR 3: `decode_heartbeat` always emits `battery_mv` and
    `targets_version` as ints from fixed byte offsets (payloads.py) -- a
    stored row holding a non-int for either is the same corruption class
    `state` two lines above it already raises for. Coercing to `None`
    read identically to a node the station has never heard a battery
    reading from, uncounted -- on a battery-powered field system.
    """
    fields: dict[str, object] = {"state": 1, "battery_mv": 4000, "targets_version": 1}
    fields[corrupt_field] = "CORRUPT"

    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.HEARTBEAT,
            msg_id=1,
            node_epoch=None,
            tag=None,
            fields=fields,
            payload=b"",
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    # the state candidate lives in the same row (`_rehydrate_heartbeat`'s
    # own "one row, one atomic attempt" contract) -- a corrupt sibling
    # field drops the whole row, not only the field that was actually bad.
    assert 7 not in {trap.node_id for trap in registry.traps()}
    assert reopened.rehydration_errors == 1


# --- BEHAVIOUR 1 (verify-report-batch2d.md, Batch 2e): the second `tags`
# read in `_rehydrate_desired_command` was never routed through
# `_unreadable()`. ------------------------------------------------------


def test_a_corrupt_desired_tags_list_counts_as_unreadable_even_when_a_later_arm_wins(
    tmp_path: Path,
) -> None:
    """BEHAVIOUR 1: `_rehydrate_desired_command` reads `tags` from the
    latest `OPERATOR_SET_TARGETS` row at *two* sites -- the desired-tags
    restore (`:813-815`, this test) and the winning command's own tags
    (case F, above, `:857-864`). Case F's guard only runs when SET_TARGETS
    is itself the winning command by `seq`; an operator's `PUT /targets`
    followed by a later `POST /arm` makes ARM win that race instead, so a
    corrupt `tags` field on the superseded SET_TARGETS row never reached
    case F's guard at all -- read here and silently dropped, uncounted.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="operator",
            node_id=77,
            msg_type=OPERATOR_SET_TARGETS,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={"targets_version": 5, "tags": "CORRUPT"},  # not a list
            payload=None,
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    store.append(
        StationEvent(
            source="operator",
            node_id=77,
            msg_type=OPERATOR_ARM,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={},
            payload=None,
        ),
        received_epoch=1500.0,
        clock_trust="unset",
    )
    registry = Registry(silence_after=timedelta(minutes=15))

    reopened = Store(db_path)
    reopened.rehydrate(registry)

    assert reopened.rehydration_errors == 1  # counted, not silent
    # the whole desired-command step is one atomic attempt (matching case
    # E/F's own granularity): a corrupt sibling row drops the ARM replay
    # too, rather than resending a command built from a half-read state.
    assert 77 not in {trap.node_id for trap in registry.traps()}


# --- docs/pending.md, "There is no way to cancel a pending command" -------
#
# `OPERATOR_CANCEL_COMMAND` is not one of `_OPERATOR_COMMAND_MSG_TYPES`'s
# three kinds -- it is the *absence* of one. Without its own place in the
# "latest wins" race, an operator's cancel would appear to work until the
# next restart replayed the older ARM/DISARM/SET_TARGETS row as though the
# cancel had never happened -- the same "state that was true once,
# presented as true now" defect this project keeps finding.


def test_a_cancel_after_a_command_leaves_nothing_pending_after_a_restart(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="operator",
            node_id=77,
            msg_type=OPERATOR_ARM,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={},
            payload=None,
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    store.append(
        StationEvent(
            source="operator",
            node_id=77,
            msg_type=OPERATOR_CANCEL_COMMAND,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={},
            payload=None,
        ),
        received_epoch=1500.0,
        clock_trust="unset",
    )
    registry = Registry(silence_after=timedelta(minutes=15))

    reopened = Store(db_path)
    reopened.rehydrate(registry)

    # Nothing else ever reported on this node, and the one command it was
    # ever given was cancelled before any report could confirm it -- the
    # same honest "no entry at all" a node the station has truly never
    # heard from gets, not a fabricated pending command reinstated from a
    # stale row.
    assert 77 not in {trap.node_id for trap in registry.traps()}


def test_a_cancel_older_than_a_later_command_does_not_erase_it(tmp_path: Path) -> None:
    """A cancel is only "the latest word" if it really is the latest row --
    an operator who cancels, then issues a *new* command afterwards, must
    still see that new command survive a restart.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="operator",
            node_id=77,
            msg_type=OPERATOR_ARM,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={},
            payload=None,
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    store.append(
        StationEvent(
            source="operator",
            node_id=77,
            msg_type=OPERATOR_CANCEL_COMMAND,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={},
            payload=None,
        ),
        received_epoch=1500.0,
        clock_trust="unset",
    )
    store.append(
        StationEvent(
            source="operator",
            node_id=77,
            msg_type=OPERATOR_DISARM,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={},
            payload=None,
        ),
        received_epoch=2000.0,
        clock_trust="unset",
    )
    registry = Registry(silence_after=timedelta(minutes=15))

    reopened = Store(db_path)
    reopened.rehydrate(registry)

    assert registry.trap(77).pending_command == Command(kind=CommandKind.DISARM)


# --- 4.19/4.20: the kill -9 crash-consistency proxy --------------------------


def test_kill_minus_9_crash_proxy(tmp_path: Path) -> None:
    """A CI proxy for S9, not the hardware gate itself.

    This proves OUR code's crash-consistency: that `Store.append`'s
    `BEGIN IMMEDIATE` plus WAL plus `synchronous=FULL` leaves a recoverable
    file no matter when the process is killed mid-write, and that every
    event this harness saw "acknowledged" (printed by the writer subprocess
    right after `append()` returned) is actually present afterwards. It does
    NOT prove the SD card's controller honours fsync — that needs a physical
    power-pull rig that does not exist yet (design.md, "What cannot be
    verified without hardware"). A green run here is evidence about this
    code, not a claim about the storage medium.
    """
    db_path = tmp_path / "station.db"
    writer = Path(__file__).parent / "_crash_writer.py"
    total_events = 40

    for _trial in range(3):
        db_path.unlink(missing_ok=True)
        Path(f"{db_path}-wal").unlink(missing_ok=True)
        Path(f"{db_path}-shm").unlink(missing_ok=True)

        process = subprocess.Popen(
            [sys.executable, str(writer), str(db_path), str(total_events)],
            stdout=subprocess.PIPE,
            text=True,
        )
        assert process.stdout is not None

        kill_after = random.randint(1, total_events - 1)
        acknowledged: set[int] = set()
        for _ in range(kill_after):
            line = process.stdout.readline()
            if not line:
                break
            acknowledged.add(int(line.strip()))

        process.kill()  # SIGKILL
        process.wait(timeout=5)

        conn = sqlite3.connect(db_path)
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        assert integrity == "ok"

        stored_msg_ids = {
            row[0] for row in conn.execute("SELECT msg_id FROM event WHERE node_id = 1")
        }
        conn.close()

        assert acknowledged <= stored_msg_ids


# --- SCHEMA_VERSION 4: node_cursor gains reported_targets_version/tags -----
#
# docs/protocol/messages.md, GET_TARGETS/TARGETS: the trap's last completed
# `TARGETS` reassembly, cached on `node_cursor` (`Store.
# record_reported_targets`/`Store.reported_targets`) the same way `boot_count`
# already is (SCHEMA_VERSION 3).


def _write_pre_reported_targets_database(path: Path) -> None:
    """A ``station.db`` exactly as ``SCHEMA_VERSION`` 3 would have left it --
    ``node_cursor`` with ``boot_count`` but neither of the two new columns,
    holding a real row, the same shape live bench data is in today.
    """
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE event (
            seq            INTEGER PRIMARY KEY AUTOINCREMENT,
            node_seq       INTEGER,
            source         TEXT    NOT NULL,
            node_id        INTEGER NOT NULL,
            msg_type       INTEGER NOT NULL,
            msg_id         INTEGER,
            received_epoch REAL    NOT NULL,
            clock_trust    TEXT    NOT NULL,
            node_epoch     INTEGER,
            tag            BLOB,
            fields         TEXT    NOT NULL,
            payload        BLOB
        );
        CREATE TABLE node_cursor (
            node_id       INTEGER PRIMARY KEY,
            last_msg_id   INTEGER NOT NULL,
            last_seq      INTEGER NOT NULL,
            last_node_seq INTEGER NOT NULL,
            boot_count    INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE specimen (
            tag         BLOB PRIMARY KEY,
            species     TEXT,
            band_number TEXT,
            of_interest INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '3')")
    conn.execute(
        "INSERT INTO event (node_seq, source, node_id, msg_type, msg_id, received_epoch, "
        "clock_trust, node_epoch, tag, fields, payload) VALUES "
        "(1, 'node', 7, ?, 1, 1000.0, 'rtc', NULL, NULL, "
        "'{\"state\": 1, \"battery_mv\": 4000, \"targets_version\": 3}', NULL)",
        (payloads.HEARTBEAT,),
    )
    conn.execute(
        "INSERT INTO node_cursor (node_id, last_msg_id, last_seq, last_node_seq, boot_count) "
        "VALUES (7, 1, 1, 1, 1)"
    )
    conn.commit()
    conn.close()


def test_migration_adds_reported_targets_columns_to_an_existing_node_cursor_row(
    tmp_path: Path,
) -> None:
    """A migration proven only on an empty database is not proven -- this
    one runs against a file a schema-version-3 station already wrote a real
    ``node_cursor`` row into, the same shape live bench data is in today.
    """
    db_path = tmp_path / "station.db"
    _write_pre_reported_targets_database(db_path)

    store = Store(db_path)  # today's Store, opened against yesterday's file

    assert store.reported_targets(7) is None  # NULL/NULL on a pre-existing row -- "never reported"
    cursor = store.cursor(7)
    assert cursor is not None
    assert cursor.last_msg_id == 1  # untouched by the migration

    version = store._conn.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()[0]
    from feeder_station.adapters.store import SCHEMA_VERSION

    assert int(version) == SCHEMA_VERSION


def test_reopening_a_reported_targets_migrated_database_does_not_re_run_the_migration(
    tmp_path: Path,
) -> None:
    """Once ``schema_version`` reaches 4, ``ALTER TABLE ... ADD COLUMN`` must
    not run again -- a second attempt to add a column that already exists
    raises ``sqlite3.OperationalError``, which would otherwise crash every
    boot after the first migrated one.
    """
    db_path = tmp_path / "station.db"
    _write_pre_reported_targets_database(db_path)

    Store(db_path).close()
    reopened = Store(db_path)  # must not raise

    assert reopened.reported_targets(7) is None


def test_a_pre_existing_row_can_record_reported_targets_after_the_migration(
    tmp_path: Path,
) -> None:
    """The migrated columns are not just present but usable: a row this
    migration only added ``NULL`` to can still be updated by
    ``record_reported_targets`` afterwards, the same as a brand-new row.
    """
    db_path = tmp_path / "station.db"
    _write_pre_reported_targets_database(db_path)
    store = Store(db_path)

    store.record_reported_targets(7, targets_version=3, tags=[TAG])

    assert store.reported_targets(7) == (3, (TAG,))


# --- Store.record_reported_targets / Store.reported_targets -----------------


def test_reported_targets_round_trips_through_record_reported_targets(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    store.append(
        _node_event(node_id=7, msg_id=1), received_epoch=1000.0, clock_trust="rtc"
    )  # seeds the node_cursor row record_reported_targets updates

    store.record_reported_targets(7, targets_version=5, tags=[TAG, bytes([0xAA] * 7)])

    assert store.reported_targets(7) == (5, (TAG, bytes([0xAA] * 7)))


def test_reported_targets_returns_none_for_a_node_never_reported(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")

    assert store.reported_targets(99) is None


def test_record_reported_targets_overwrites_the_previous_completed_reply(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    store.append(_node_event(node_id=7, msg_id=1), received_epoch=1000.0, clock_trust="rtc")

    store.record_reported_targets(7, targets_version=3, tags=[TAG])
    store.record_reported_targets(7, targets_version=4, tags=[])

    assert store.reported_targets(7) == (4, ())


# --- Rehydration: the trap's last completed TARGETS reply survives a restart


def test_rehydrate_restores_a_completed_targets_reply_and_settles_the_fetch(
    tmp_path: Path,
) -> None:
    """The full boot path: a `HEARTBEAT` reporting `targets_version=3` and a
    completed `TARGETS` reply for that same version must rehydrate to a
    trap with no `GET_TARGETS` outstanding -- exactly as the live path
    would settle, not re-armed from scratch after every restart.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.HEARTBEAT,
            msg_id=1,
            node_epoch=None,
            tag=None,
            fields={"state": 1, "battery_mv": 4000, "targets_version": 3},
            payload=b"",
        ),
        received_epoch=1000.0,
        clock_trust="rtc",
    )
    store.record_reported_targets(7, targets_version=3, tags=[TAG])
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(7)
    assert trap.targets_version == 3
    assert trap.reported_targets_version == 3
    assert trap.reported_tags == (TAG,)
    assert trap.pending_targets_fetch is None  # settled -- no fetch needed


def test_rehydrate_re_arms_a_targets_fetch_when_the_reported_version_is_stale(
    tmp_path: Path,
) -> None:
    """A node whose `HEARTBEAT` has since moved past the version its last
    completed `TARGETS` reply answered must rehydrate with a `GET_TARGETS`
    fetch armed again -- the exact "no reported list I trust" case this
    whole feature exists for, surviving a restart.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.HEARTBEAT,
            msg_id=1,
            node_epoch=None,
            tag=None,
            fields={"state": 1, "battery_mv": 4000, "targets_version": 5},
            payload=b"",
        ),
        received_epoch=1000.0,
        clock_trust="rtc",
    )
    store.record_reported_targets(7, targets_version=3, tags=[TAG])  # stale, pre-dates version 5
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(7)
    assert trap.targets_version == 5
    assert trap.reported_targets_version == 3  # the last real reply, reported honestly
    assert trap.pending_targets_fetch is not None  # re-armed: 3 != 5


def test_rehydrate_arms_a_targets_fetch_for_a_heartbeat_with_no_targets_reply_at_all(
    tmp_path: Path,
) -> None:
    """No `TARGETS` reply has ever been recorded for this node -- the "no
    reported list for that node" trigger, re-evaluated the same way after a
    restart as it would be live.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="node",
            node_id=7,
            msg_type=payloads.HEARTBEAT,
            msg_id=1,
            node_epoch=None,
            tag=None,
            fields={"state": 1, "battery_mv": 4000, "targets_version": 2},
            payload=b"",
        ),
        received_epoch=1000.0,
        clock_trust="rtc",
    )
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    trap = registry.trap(7)
    assert trap.reported_targets_version is None
    assert trap.pending_targets_fetch is not None


def test_rehydrate_does_not_seed_a_trap_purely_to_check_a_targets_mismatch(
    tmp_path: Path,
) -> None:
    """`_rehydrate_reported_targets` must never conjure a `Trap` into
    existence on its own -- the same "no fact, no fabricated entry"
    discipline every other rehydrate step in this module already holds
    (WARNING J and its siblings). A node with nothing but an unrelated
    operator action on file (never heard from, no HEARTBEAT/CAPTURED/FAULT,
    no ARM/DISARM/SET_TARGETS) must still rehydrate to no trap at all.
    """
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.append(
        StationEvent(
            source="operator",
            node_id=42,
            msg_type=OPERATOR_CAPTURE_ACKNOWLEDGED,
            msg_id=None,
            node_epoch=None,
            tag=None,
            fields={},
            payload=None,
        ),
        received_epoch=1000.0,
        clock_trust="unset",
    )
    store.close()

    reopened = Store(db_path)
    registry = Registry(silence_after=timedelta(minutes=15))
    reopened.rehydrate(registry)

    assert 42 not in {trap.node_id for trap in registry.traps()}


# --- SCHEMA_VERSION 9: trap_profile gains the CICG's number for the trap -----


def test_migration_gives_an_existing_trap_profile_a_number_column(tmp_path: Path) -> None:
    """A station that already named a place keeps it, and its traps start with
    no number until the operator gives one."""
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.update_trap_profile(0x9AB4, {"name": "Jardín", "has_latch": True})
    conn = store._conn
    conn.execute("DROP INDEX trap_profile_number")
    conn.execute("ALTER TABLE trap_profile DROP COLUMN number")
    conn.execute("UPDATE meta SET value = '8' WHERE key = 'schema_version'")
    conn.commit()
    store.close()

    migrated = Store(db_path)
    profile = migrated.trap_profiles()[0x9AB4]
    assert (profile.name, profile.has_latch, profile.number) == ("Jardín", True, None)
    migrated.update_trap_profile(0x9AB4, {"number": 3})
    assert migrated.trap_profiles()[0x9AB4].number == 3
    migrated.close()
    Store(db_path).close()  # reopening does not run the migration again


def test_two_traps_never_share_a_number(tmp_path: Path) -> None:
    store = Store(tmp_path / "station.db")
    store.update_trap_profile(1, {"number": 3})
    with pytest.raises(sqlite3.IntegrityError):
        store.update_trap_profile(2, {"number": 3})
    assert 2 not in store.trap_profiles()  # the failed change left nothing behind
    store.update_trap_profile(1, {"number": None})
    store.update_trap_profile(2, {"number": 3})
    assert (store.trap_profiles()[1].number, store.trap_profiles()[2].number) == (None, 3)


def test_a_database_an_older_station_opened_in_between_still_opens(tmp_path: Path) -> None:
    """rc10 writes schema_version 8 back over a 9; the number column is still
    there and the next open must not try to add it again."""
    db_path = tmp_path / "station.db"
    store = Store(db_path)
    store.update_trap_profile(1, {"number": 2})
    store._conn.execute("UPDATE meta SET value = '8' WHERE key = 'schema_version'")
    store._conn.commit()
    store.close()
    assert Store(db_path).trap_profiles()[1].number == 2
