"""The station's HTTP face.

Plain HTTP on the local network, no internet required (S8). Live updates go out
over Server-Sent Events: one-way, ordinary HTTP, and the browser reconnects on
its own. The push is only an accelerator — the state is always in the page, so
somebody opening the interface hours after a capture still sees it (S3).
"""

from __future__ import annotations

import asyncio
import bisect
import csv
import io
import itertools
import json
import logging
import random
import re
import sqlite3
import statistics
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from feeder_station import __version__
from feeder_station.adapters import updates as updates_adapter
from feeder_station.adapters.clock import Clock, StationClock
from feeder_station.adapters.esp_flasher import FlasherError, esptool_connect
from feeder_station.adapters.export import export_station
from feeder_station.adapters.firmware_update import (
    FIRMWARE_RELEASES_URL,
    FirmwareCatalog,
    FirmwareUpdater,
)
from feeder_station.adapters.serial_gateway import (
    AUTO_DEVICE,
    LinkState,
    SerialGateway,
    device_config_for,
)
from feeder_station.adapters.settings import load_settings, remember_gateway_mac, update_settings
from feeder_station.adapters.specimen_import import read_specimens
from feeder_station.adapters.store import (
    CaptureRecord,
    CaptureRow,
    SpecimenRow,
    Store,
    StoredEvent,
    TrapLocation,
)
from feeder_station.adapters.updates import UpdateChecker
from feeder_station.adapters.workers import FrameGateway, WorkerStatus, start_workers
from feeder_station.config import StationConfig
from feeder_station.domain import event_log, frames, payloads
from feeder_station.domain import firmware as fw
from feeder_station.domain.capture_control import (
    capture_day,
    format_local_time,
    local_to_utc_minute,
    parse_local_time,
    utc_to_local_minute,
)
from feeder_station.domain.commands import CommandKind
from feeder_station.domain.events import (
    OPERATOR_ARM,
    OPERATOR_CANCEL_COMMAND,
    OPERATOR_CAPTURE_ACKNOWLEDGED,
    OPERATOR_CLOSE,
    OPERATOR_DISARM,
    OPERATOR_SET_CAPTURE,
    OPERATOR_SET_TARGETS,
    StationEvent,
)
from feeder_station.domain.measures import CAPTURE_FIELDS, GROUPS, MEASURES, summarize
from feeder_station.domain.payloads import LEGACY_MAX_TARGET_TAGS, MAX_TARGET_TAGS, TAG_BYTES
from feeder_station.domain.tags import parse_tag, to_biomark
from feeder_station.domain.traps import Registry, Trap, TrapState
from feeder_station.domain.visits import DEFAULT_GAP_SECONDS, Reading, Visit, group_visits

# Deliberately one self-contained page: the station must work from a phone on
# a local network with no internet, so nothing is fetched from a CDN (S8,
# S10). It left `app.py` for `static/index.html` (DD1, slice 10) — a 400-line
# HTML string was not reviewable as Python. Hatchling ships this non-Python
# file inside the package (pyproject.toml), so this still works from an
# installed wheel, not only from a source checkout.
_STATIC_DIR = Path(__file__).parent / "static"
_INDEX_HTML = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")

_TAG_HEX_PATTERN = re.compile(rf"[0-9A-Fa-f]{{{TAG_BYTES * 2}}}")

# The longest list of interest one trap can hold (832 tags, 32 SET_TARGETS
# parts: `payloads.MAX_TARGET_TAGS`, mirroring the firmware's
# TARGET_LIST_MAX_PARTS). Refused here, at the edit, on every route that can
# lengthen a list, so the station never sends a list the trap would refuse
# whole. It used to be 3 parts (78 tags), tied to the send budget's burst
# size (`pacing.DEFAULT_CAPACITY`) because a split list had to be paid for all
# at once; since 2026-12-07 it goes out part by part
# (adapters/command_sender.py::_send_set_targets) and only the trap bounds it.
_MAX_TARGET_TAGS = MAX_TARGET_TAGS

# station/live-reads-view: how far back GET /api/reads looks. A page left
# open for hours must not have its view grow unbounded -- old reads simply
# roll off, the same "state that was true once" discipline every other
# operator-facing fact on this page already applies (docs/pending.md,
# "Operator-facing gaps"). This bounds the *query*, never a computed
# "visit" -- the operator's own "still here" grouping threshold (a client-
# side slider, design.md 3.2's amendment) is a separate, smaller number
# applied at render time, never sent here and never stored.
_READS_VIEW_WINDOW = timedelta(minutes=30)
_RECONCILE_INTERVAL_SECONDS = 5.0
_MAX_IMPORT_BYTES = 20 * 1024 * 1024
_LOG = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(UTC)


class ExportRequest(BaseModel):
    """11.10: the operator-facing half of ``export_station()`` (slice 11) —
    the destination is a path the runbook (``docs/deploy.md``) tells an
    operator to point at a mounted drive; this route does not enumerate
    mount points itself (design.md's own "the UI offers mount points"
    remains a follow-up, not this slice's scope).
    """

    dest_root: str


class TargetsRequest(BaseModel):
    """A new target-tag list from the operator (S1/S2's `SET_TARGETS`,
    slice 2's wire codec). Validated here, at the HTTP boundary, so a
    mistyped tag never reaches the registry as a silently-wrong version
    bump -- S13: a biologist typing a 14-character hex code by hand will
    mistype it sometimes, and the route must refuse clearly, not crash or
    guess.
    """

    tags: list[str]

    @field_validator("tags")
    @classmethod
    def _tags_are_well_formed(cls, tags: list[str]) -> list[str]:
        # Rejected before the version bump and the store write below: a
        # trap refuses a longer list whole and keeps hunting the old one.
        if len(tags) > _MAX_TARGET_TAGS:
            raise ValueError(
                f"tag list has {len(tags)} tags, more than the {_MAX_TARGET_TAGS} a trap can hold"
            )
        for tag in tags:
            if not _TAG_HEX_PATTERN.fullmatch(tag):
                raise ValueError(f"tag must be {TAG_BYTES * 2} hex characters, got {tag!r}")
        return tags


class InterestRequest(BaseModel):
    all_traps: bool = False
    node_ids: list[int] = []


class BulkInterestRequest(InterestRequest):
    tags: list[str]


class InterestChangeRequest(BaseModel):
    """Add or remove interest without touching where else a subject is wanted.

    ``node_id`` None means every trap. ``tags`` are hex, as the page lists them;
    ``entries`` are whatever the operator typed or pasted: a BioMark, a PIT in
    hex, a CICG code (``CICG_1441``) or a band number. A CICG code means the tag
    the bird wears now. A valid PIT nobody registered is registered on add.
    """

    action: Literal["add", "remove"]
    node_id: int | None = None
    tags: list[str] = []
    entries: list[str] = []


class LocationRequest(BaseModel):
    """Where a trap is: a place's name and its coordinates as a phone's GPS
    gives them (decimal degrees, WGS84), altitude in metres. ``since`` is the
    station's local time ("2026-12-07T09:12"), only for moving the trap or
    correcting when it moved."""

    place: str | None = Field(default=None, max_length=120)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    alt: float | None = Field(default=None, ge=-500, le=9000)
    since: str | None = None

    @field_validator("place")
    @classmethod
    def _strip_place(cls, value: str | None) -> str | None:
        return (value or "").strip() or None


class AutoPauseRequest(BaseModel):
    enabled: bool
    local_time: str | None = None
    # The hour the station resumes the traps, "HH:MM", or None: by hand.
    # Left out, it stays as it was.
    resume_local_time: str | None = None


class TrapProfileRequest(BaseModel):
    name: str | None = None
    has_latch: bool | None = None
    setup_done: bool | None = None
    # The CICG's number for the trap; null takes it away.
    number: int | None = Field(default=None, ge=1, le=999)


class CalibrationRequest(BaseModel):
    """One step of calibrating a trap's latch from the station."""

    action: Literal["report", "start", "move", "save", "end"]
    angle: int | None = Field(default=None, ge=0, le=180)
    released: int | None = Field(default=None, ge=0, le=180)
    armed: int | None = Field(default=None, ge=0, le=180)


_CALIBRATE_ACTIONS: dict[str, int] = {
    "report": payloads.CALIBRATE_REPORT,
    "start": payloads.CALIBRATE_START,
    "move": payloads.CALIBRATE_MOVE,
    "save": payloads.CALIBRATE_SAVE,
    "end": payloads.CALIBRATE_END,
}
# Every CALIBRATE is safe to resend (a MOVE is an absolute angle), so a lost
# frame or a lost answer costs one more try, not a stuck page.
_CALIBRATE_ATTEMPTS = 3
_CALIBRATE_WAIT_S = 1.5
_CALIBRATE_POLL_S = 0.05


def _calibration_view(store: Store, node_id: int) -> dict[str, Any]:
    """What the trap last said about its calibration, and what the station
    remembers: the last angles the trap ever reported, offered again when the
    trap no longer has them (``remembered``)."""
    latest, with_angles, saved = store.calibration_reports(node_id)
    if latest is None:
        return {
            "supported": False,
            "calibrating": False,
            "angle": None,
            "released": None,
            "armed": None,
            "reported_epoch": None,
            "saved_epoch": None,
            "remembered": None,
        }
    fields = latest.fields
    remembered = (
        None
        if with_angles is None
        else {
            "released": with_angles.fields.get("released"),
            "armed": with_angles.fields.get("armed"),
            "epoch": with_angles.received_epoch,
        }
    )
    return {
        "supported": True,
        "calibrating": bool(fields.get("calibrating")),
        "angle": fields.get("angle"),
        "released": fields.get("released"),
        "armed": fields.get("armed"),
        "reported_epoch": latest.received_epoch,
        "saved_epoch": None if saved is None else saved.received_epoch,
        "remembered": remembered,
    }


# A trap reports its link every 30 s (LINK_REPORT): older than this, the
# path it reported may no longer be the one it uses.
_LINK_FRESH_S = 90


def _link_view(store: Store, node_id: int, now_epoch: float) -> dict[str, Any] | None:
    """How this trap reaches the gateway, from its own last LINK_REPORT:
    directly or through a relay trap, with the signal it hears, and which
    traps it relays for. ``None`` from a trap that never sent one (firmware
    older than 2026-12-05)."""
    event = store.latest(node_id, payloads.LINK_REPORT)
    if event is None:
        return None
    fields = event.fields
    parent = fields.get("parent")
    children = fields.get("children")
    return {
        "via_relay": bool(fields.get("via_relay")),
        "parent": parent if fields.get("via_relay") and isinstance(parent, int) else None,
        "rssi": fields.get("parent_rssi"),
        "children": [
            {"node_id": child[0], "rssi": child[1], "frames": child[2]}
            for child in (children if isinstance(children, list) else [])
            if isinstance(child, list) and len(child) == 3
        ],
        "epoch": event.received_epoch,
        "fresh": now_epoch - event.received_epoch <= _LINK_FRESH_S,
    }


class FirmwareProbeRequest(BaseModel):
    device: str = Field(min_length=1, max_length=200)


class FirmwareUpdateRequest(BaseModel):
    device: str = Field(min_length=1, max_length=200)
    file: str = Field(min_length=1, max_length=200)
    # The board the operator saw when it was recognised; required for a
    # trap, so a board swapped in between is never written.
    mac: str | None = None
    # The operator was told the station cannot tell whether this board is
    # a trap or the gateway, and confirmed.
    unknown_ok: bool = False


class GatewayPortRequest(BaseModel):
    # A device path (/dev/ttyUSB0, COM3) or "auto".
    device: str


class NewSpecimenRequest(BaseModel):
    pit: str
    of_interest: bool = False
    species: str | None = None
    species_code: str | None = None
    sex: str | None = None
    age: str | None = None
    band_number: str | None = None


class SpecimenUpdateRequest(BaseModel):
    """station/specimen-roster (docs/pending.md, "The station has one kind
    of storage and needs two"): an edit to one roster row. Every field is
    optional -- ``PATCH /api/specimens/{tag}`` reads only the keys the
    request actually set (``.model_dump(exclude_unset=True)``, at the
    route), so omitting a field leaves it untouched, and an operator can
    submit ``{"species": "..."}`` alone without accidentally clearing
    ``band_number`` or ``of_interest``.

    ``species``/``band_number`` are the only reference fields pending.md
    names beyond the flag -- "keep the set small and obvious; do not invent
    a taxonomy."
    """

    species: str | None = None
    species_code: str | None = None
    sex: str | None = None
    age: str | None = None
    band_number: str | None = None
    cicg_id: str | None = None
    of_interest: bool | None = None
    registered: bool | None = None


class Broadcaster:
    """Fans one event out to every open browser."""

    def __init__(self) -> None:
        self._clients: set[asyncio.Queue[str]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Capture the running loop, once, at lifespan startup (DD11).

        Nothing publishes before the app has started
        serving, so binding here — rather than guessing a loop eagerly in
        `__init__`, before one necessarily exists — is safe.
        """
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[str]:
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=32)
        self._clients.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        self._clients.discard(queue)

    def publish(self, event: dict[str, Any]) -> None:
        """Safe from any thread (DD11). This is the only way to publish.

        Python's documentation is explicit: "This class [asyncio.Queue] is
        not thread safe." So the enqueue always happens on the loop, marshalled
        there by `call_soon_threadsafe` — the one piece of `asyncio` the
        documentation names as callable from any thread. Calling it from the
        loop's own thread is fine too, which is why there is a single path and
        not a choice.

        There used to be two methods, a fast one for "the loop thread" and a
        safe one for everything else, on the belief that every route handler
        ran on the loop. That belief was wrong: Starlette runs a plain `def`
        endpoint in a threadpool, so `arm()` and `acknowledge()` were already
        the unsafe case. A correctness rule nobody can get wrong beats a rule
        everybody is told to remember.
        """
        loop = self._loop
        if loop is None:
            # No loop bound yet — the lifespan has not started (for example
            # a bare `TestClient(create_app())` used without its own `with`
            # block). Publishing is never S9-critical (design.md section 3,
            # step 9): dropping it here is the same best-effort a slow
            # subscriber's own `QueueFull` already gets.
            return
        loop.call_soon_threadsafe(self._fan_out, json.dumps(event))

    def _fan_out(self, payload: str) -> None:
        """The actual enqueue. Runs on the loop thread, always."""
        for queue in list(self._clients):
            # A browser that cannot keep up is dropped from this event, never
            # blocked on: the state stays correct in the next page load.
            with suppress(asyncio.QueueFull):
                queue.put_nowait(payload)


def _record_operator_event(
    store: Store | None,
    clock: Clock,
    *,
    node_id: int,
    msg_type: int,
    fields: Mapping[str, object] | None = None,
) -> None:
    """The durable half of every operator action (event-store spec.md,
    "Capture persists until acknowledged": acknowledgement **MUST be a
    store write, not merely an in-memory flag** -- the same discipline
    this slice applies to arm, disarm and edit-targets too, not only
    acknowledge).

    Called before the registry changes and before the SSE publish -- the
    same S9 ordering `adapters/ingest.py` holds for an inbound frame
    (decode -> write+fsync -> ACK -> registry -> publish), mirrored for the
    outbound direction: a route must never announce "done" over SSE for
    something not yet durable.

    A no-op when this station has no store configured -- the identical
    degraded-but-honest shape `/api/export` already reports with a 503
    rather than a crash. Every route calling this stays 2xx either way: a
    `--no-gateway`, store-less station (or any pre-slice-13 test's bare
    `create_app()`) simply cannot promise a durability it has nowhere to
    put, and an operator working the interface in that mode still needs
    arm/disarm/acknowledge/edit-targets to work in memory.
    """
    if store is None:
        return
    event = StationEvent(
        source="operator",
        node_id=node_id,
        msg_type=msg_type,
        msg_id=None,
        node_epoch=None,
        tag=None,
        fields=fields or {},
        payload=None,
    )
    store.append(event, received_epoch=clock.now().timestamp(), clock_trust=clock.trust().value)


def _specimen_to_json(row: SpecimenRow) -> dict[str, Any]:
    return {
        "tag": row.tag.hex().upper(),
        "biomark": to_biomark(row.tag),
        "registered": row.registered,
        "all_traps": row.of_interest,
        "trap_ids": list(row.trap_ids),
        "species_code": row.species_code,
        "sex": row.sex,
        "age": row.age,
        "species": row.species,
        "band_number": row.band_number,
        "of_interest": row.of_interest,
        "times_seen": row.times_seen,
        "cicg_id": row.cicg_id,
        "replaced": row.replaced,
        "captures": [
            {"day": day, "project": project, "locality": locality}
            for day, project, locality in row.captures
        ],
        "capture_days": list(row.capture_days),
        # station/live-reads-view precedent: an ISO timestamp, never a raw
        # epoch, is what every other operator-facing time on this page uses.
        "last_seen": (
            datetime.fromtimestamp(row.last_seen_epoch, tz=UTC).isoformat()
            if row.last_seen_epoch is not None
            else None
        ),
    }


def _push_targets(
    store: Store, registry: Registry, clock: Clock, *, node_id: int, tags: Sequence[bytes]
) -> None:
    """Ask one trap to hold this list, durably first. Caller holds ``registry_lock``.

    A trap has one slot for a pending command. An arm, a disarm or a test fire
    in flight keeps it: the list waits (``desired_tags`` already says what is
    wanted) and :func:`reconcile_targets` sends it once that is confirmed. A
    list must never knock out an arm, or the trap is left released."""
    trap = registry.trap(node_id)
    pending = trap.pending_command
    if trap.rearm_after_test_fire or (
        pending is not None and pending.kind is not CommandKind.SET_TARGETS
    ):
        registry.restore_desired_tags(node_id, tags)
        return
    next_version = registry.next_targets_version(node_id)
    _record_operator_event(
        store,
        clock,
        node_id=node_id,
        msg_type=OPERATOR_SET_TARGETS,
        fields={"targets_version": next_version, "tags": [tag.hex() for tag in tags]},
    )
    registry.command_set_targets(node_id, targets_version=next_version, at=now(), tags=tags)


def _push_changed_targets(store: Store, registry: Registry, clock: Clock) -> None:
    """After an interest edit: send each trap its own list, only if it changed.
    Caller holds ``registry_lock``."""
    for trap in registry.traps():
        wanted = store.wanted_tags_for(trap.node_id)
        if set(trap.desired_tags or ()) != set(wanted):
            _push_targets(store, registry, clock, node_id=trap.node_id, tags=wanted)


def reconcile_targets(store: Store, registry: Registry, clock: Clock, at: datetime) -> list[int]:
    """Lists are sent on their own: bring every reachable trap whose reported
    list differs from what it should hunt back into line.

    This is what handles a trap that joins for the first time, or one holding an
    old list from an earlier test, with nobody having to notice. It only acts on
    a report that is current, and never while a command is outstanding, so it
    cannot loop: each push waits for its own confirmation and a fresh report
    before this looks at that trap again. Caller holds ``registry_lock``.
    """
    pushed: list[int] = []
    for trap in registry.traps():
        if not trap.is_reachable(at) or trap.pending_command is not None:
            continue
        if trap.rearm_after_test_fire:
            continue
        if trap.reported_tags is None or trap.pending_targets_fetch is not None:
            continue
        if trap.reported_targets_version != trap.targets_version:
            continue
        wanted = store.wanted_tags_for(trap.node_id)
        if set(wanted) != set(trap.reported_tags):
            _push_targets(store, registry, clock, node_id=trap.node_id, tags=wanted)
            pushed.append(trap.node_id)
    return pushed


def trap_code(node_id: int) -> str:
    """How a trap is named: its id in hex. A trap takes its id from its own
    MAC (firmware components/node_identity), so this is also what is written
    on the box."""
    return f"{node_id:04X}"


def _changed_interest(
    row: SpecimenRow | None,
    action: str,
    node_id: int | None,
    known_traps: set[int],
) -> InterestRequest:
    """Where a subject is wanted after adding or removing one trap (or all)."""
    all_traps = bool(row and row.of_interest)
    node_ids = set(row.trap_ids) if row else set()
    if action == "add":
        if node_id is None or all_traps:
            return InterestRequest(all_traps=True)
        return InterestRequest(node_ids=sorted(node_ids | {node_id}))
    if node_id is None:
        return InterestRequest()
    if all_traps:
        # Wanted everywhere but this one: the traps known now keep it.
        return InterestRequest(node_ids=sorted(known_traps - {node_id}))
    return InterestRequest(node_ids=sorted(node_ids - {node_id}))


def trap_label(node_id: int, number: int | None = None) -> str:
    """A trap's name: by the CICG's number once the operator gave it one
    ("Trampa 3"), by its code until then ("Trampa 9AB4")."""
    return f"Trampa {number}" if number is not None else f"Trampa {trap_code(node_id)}"


def _local_epoch(text: str) -> float:
    """The station's local time as an operator writes it ("2026-12-07T09:12")."""
    try:
        when = datetime.fromisoformat(text.strip())
    except ValueError:
        raise HTTPException(status_code=422, detail="La fecha no se entiende.") from None
    return when.timestamp() if when.tzinfo else when.astimezone().timestamp()


def _location_json(location: TrapLocation, until: float | None) -> dict[str, Any]:
    return {
        "id": location.id,
        "since": location.since,
        "until": until,
        "place": location.place,
        "lat": location.lat,
        "lon": location.lon,
        "alt": location.alt,
    }


class Locator:
    """Where each trap was at a moment: the newest location that started at
    or before it. A trap never located answers with its profile's place and
    no coordinates; a moment before a trap's first location, with nothing."""

    def __init__(self, locations: Iterable[TrapLocation], places: Mapping[int, str | None]):
        self._by_node: dict[int, list[TrapLocation]] = {}
        for location in locations:
            self._by_node.setdefault(location.node_id, []).append(location)
        for rows in self._by_node.values():
            rows.sort(key=lambda row: (row.since, row.id))
        self._starts = {
            node_id: [row.since for row in rows] for node_id, rows in self._by_node.items()
        }
        self._places = places

    def at(
        self, node_id: int, epoch: float
    ) -> tuple[str, float | None, float | None, float | None]:
        rows = self._by_node.get(node_id)
        if not rows:
            return (self._places.get(node_id) or "", None, None, None)
        index = bisect.bisect_right(self._starts[node_id], epoch) - 1
        if index < 0:
            return ("", None, None, None)
        row = rows[index]
        return (row.place or "", row.lat, row.lon, row.alt)

    def current(self, node_id: int) -> TrapLocation | None:
        rows = self._by_node.get(node_id)
        return rows[-1] if rows else None


def _locator(store: Store) -> Locator:
    profiles = store.trap_profiles()
    return Locator(store.trap_locations(), {n: p.name for n, p in profiles.items()})


def _coordinate(value: float | None) -> str:
    return "" if value is None else f"{value:.6f}"


def _trap_names(node_id: int, place: str | None, number: int | None = None) -> dict[str, Any]:
    return {
        "code": trap_code(node_id),
        "number": number,
        "place": place,
        "name": trap_label(node_id, number) + (f" · {place}" if place else ""),
    }


def finish_test_fires(
    store: Store | None, registry: Registry, clock: Clock, at: datetime
) -> list[int]:
    """Second half of a test fire: once the trap reports it is no longer armed,
    send ARM. Caller holds ``registry_lock``."""
    armed: list[int] = []
    for trap in registry.traps():
        pending = trap.pending_command
        # A list still in flight does not hold the trap released: the ARM
        # takes the slot and reconcile_targets sends the list again after.
        if not trap.rearm_after_test_fire or (
            pending is not None and pending.kind is not CommandKind.SET_TARGETS
        ):
            continue
        if not trap.is_reachable(at) or trap.state is TrapState.ARMED:
            continue
        trap.rearm_after_test_fire = False
        _record_operator_event(store, clock, node_id=trap.node_id, msg_type=OPERATOR_ARM)
        registry.command_arm(trap.node_id, at=at)
        armed.append(trap.node_id)
    return armed


def _traps_with_a_latch(store: Store, registry: Registry) -> list[Trap]:
    """Every trap that can capture: all but those set up as reader only (a
    trap not prepared yet may have a latch, so it counts)."""
    profiles = store.trap_profiles()
    return [
        trap
        for trap in registry.traps()
        if (profile := profiles.get(trap.node_id)) is None or profile.has_latch is not False
    ]


def _all_paused(traps: Sequence[Mapping[str, Any]]) -> bool:
    """Whether every trap that reports capture mode reports it is paused."""
    judged = [
        t for t in traps if t.get("capturing") is not None and t.get("has_latch") is not False
    ]
    return bool(judged) and not any(t["capturing"] for t in judged)


def station_utc_offset() -> timedelta:
    """The station computer's offset from UTC (Colombia: -5 h). The traps
    only know UTC, the operator only local time."""
    return now().astimezone().utcoffset() or timedelta(0)


def wanted_pause_at_utc_min(store: Store | None) -> int | None:
    """The automatic-pause minute every trap should hold, in UTC, or ``None``
    when it is off (domain/capture_control.py)."""
    local = store.auto_pause_local() if store is not None else None
    if local is None:
        return None
    try:
        minute = parse_local_time(local)
    except ValueError:
        return None
    return local_to_utc_minute(minute, station_utc_offset())


def wanted_resume_at_utc_min(store: Store | None) -> int | None:
    """The minute, in UTC, the station resumes every paused trap, or
    ``None``: by hand. Only with the automatic pause on, and never at the
    pause minute itself (domain/capture_control.py)."""
    pause = wanted_pause_at_utc_min(store)
    local = store.auto_resume_local() if store is not None else None
    if pause is None or local is None:
        return None
    try:
        minute = local_to_utc_minute(parse_local_time(local), station_utc_offset())
    except ValueError:
        return None
    return None if minute == pause else minute


def _command_capture(
    store: Store | None,
    registry: Registry,
    clock: Clock,
    *,
    node_id: int,
    capture: bool,
    all_traps: bool = False,
    expires_at: datetime | None = None,
) -> None:
    """Pause (``False``) or resume (``True``) one trap: stays armed either way
    (SET_CAPTURE, messages.md 2026-12-07), durably first. ``expires_at``: a
    resume on schedule, not sent past its pause hour. Caller holds
    ``registry_lock``."""
    pause_at = wanted_pause_at_utc_min(store)
    fields: dict[str, object] = {"capture": capture, "pause_at_utc_min": pause_at}
    if all_traps:
        fields["all"] = True
    if expires_at is not None:
        fields["schedule"] = True
        fields["expires_epoch"] = expires_at.timestamp()
    _record_operator_event(
        store, clock, node_id=node_id, msg_type=OPERATOR_SET_CAPTURE, fields=fields
    )
    registry.command_capture(
        node_id, capture=capture, pause_at_utc_min=pause_at, expires_at=expires_at
    )


def resume_on_schedule(
    store: Store | None, registry: Registry, clock: Clock, at: datetime
) -> list[int]:
    """Once per capture day, at its resume hour -- or as soon as the station
    is running within that day -- resume every paused trap, as "Reanudar
    todas" would. The resume expires at the day's pause hour. Caller holds
    ``registry_lock``."""
    pause = wanted_pause_at_utc_min(store)
    resume = wanted_resume_at_utc_min(store)
    if store is None or pause is None or resume is None:
        return []
    day = capture_day(at, pause_utc_min=pause, resume_utc_min=resume)
    if day is None or store.auto_resume_done() == day.resume_at.isoformat():
        return []
    store.set_auto_resume_done(day.resume_at.isoformat())
    resumed: list[int] = []
    for trap in _traps_with_a_latch(store, registry):
        if trap.capture_supported is False:
            continue
        if trap.capturing is True and trap.capture_command is None:
            continue
        _command_capture(
            store,
            registry,
            clock,
            node_id=trap.node_id,
            capture=True,
            all_traps=True,
            expires_at=day.pause_at,
        )
        resumed.append(trap.node_id)
    if resumed:
        _LOG.info("resumed %d traps on schedule", len(resumed))
    return resumed


def reconcile_capture_schedule(store: Store | None, registry: Registry, at: datetime) -> list[int]:
    """Every trap that can pause should hold the station's automatic-pause
    time. The trap never changes it on its own, so a reachable trap reporting
    another one is sent the station's (capture left as it is). Never while a
    capture decision is pending: that one already carries the schedule.
    Caller holds ``registry_lock``."""
    wanted = wanted_pause_at_utc_min(store)
    sent: list[int] = []
    for trap in registry.traps():
        if trap.capture_supported is not True or trap.capture_command is not None:
            continue
        if not trap.is_reachable(at) or trap.pause_at_utc_min == wanted:
            continue
        registry.command_capture(trap.node_id, capture=None, pause_at_utc_min=wanted)
        sent.append(trap.node_id)
    return sent


# Resends of one list version before giving it a new number. A trap that keeps
# answering heartbeats with the old version after this many has dropped that
# version (a list left half-received is never accepted again under the same
# number), so only a newer one can get through.
_LIST_SENDS_BEFORE_NEW_VERSION = 3
# ...and never sooner than this after the version first went out. The resends
# back off 1, 2, 4 s, so three of them alone take 3 s: without this floor a
# list that cannot get through (a frame the gateway drops, a trap at the edge
# of range) got a new number on every 5 s tick, each one spending airtime.
_LIST_SECONDS_BEFORE_NEW_VERSION = 60.0


def renumber_unconfirmed_lists(
    store: Store | None, registry: Registry, clock: Clock, at: datetime
) -> list[int]:
    """Give a new version to a list the trap keeps not confirming while it is
    plainly listening. Caller holds ``registry_lock``."""
    renumbered: list[int] = []
    if store is None:
        return renumbered
    for trap in registry.traps():
        command = trap.pending_command
        if command is None or command.kind is not CommandKind.SET_TARGETS:
            continue
        if command.attempts < _LIST_SENDS_BEFORE_NEW_VERSION or command.last_sent_at is None:
            continue
        first_sent = command.first_sent_at or command.last_sent_at
        if at - first_sent < timedelta(seconds=_LIST_SECONDS_BEFORE_NEW_VERSION):
            continue
        # It must have reported since the last send: silence means out of
        # range, where a new number would not help.
        if not trap.is_reachable(at) or trap.last_seen is None:
            continue
        if trap.last_seen <= command.last_sent_at:
            continue
        old_version = command.targets_version
        _push_targets(
            store, registry, clock, node_id=trap.node_id, tags=store.wanted_tags_for(trap.node_id)
        )
        _LOG.info(
            "trap %04X never confirmed list version %s; sent it as version %s",
            trap.node_id,
            old_version,
            registry.trap(trap.node_id).requested_targets_version,
        )
        renumbered.append(trap.node_id)
    return renumbered


def _reading_of(event: StoredEvent) -> Reading | None:
    if event.tag is None:
        return None
    return Reading(
        node_id=event.node_id,
        tag=event.tag,
        epoch=float(event.node_epoch) if event.node_epoch is not None else event.received_epoch,
        clock_trusted=event.node_epoch is not None,
    )


def _readings(events: Iterable[StoredEvent]) -> list[Reading]:
    return [reading for reading in map(_reading_of, events) if reading is not None]


def _subject_fields(row: SpecimenRow | None) -> dict[str, Any]:
    """How a tag reads to a person. A tag nobody registered is not a subject:
    every marked bird is on the list, so it is most likely a misread. A bird
    is named by its CICG code; ``lost_tag`` says the bird no longer wears it."""
    known = row is not None and row.registered
    return {
        "known": known,
        "species": row.species if row is not None and known else None,
        "label": (
            (row.species or "Sin especie") if row is not None and known else "Lectura desconocida"
        ),
        "cicg_id": row.cicg_id if row is not None and known else None,
        "lost_tag": bool(row is not None and known and row.replaced),
    }


def individual_key(row: SpecimenRow | None, tag: bytes) -> str:
    """One bird, whatever tag it wore: its CICG code, or the tag itself when
    it has none (a reading nobody registered, a bird added by hand)."""
    code = (row.cicg_id or "").strip().lower() if row is not None and row.registered else ""
    return f"cicg:{code}" if code else f"tag:{tag.hex().upper()}"


def _who(row: SpecimenRow | None, tag: bytes) -> str:
    """A tag as the log says it: the bird's code and species, or why not."""
    subject = _subject_fields(row)
    if not subject["known"]:
        return f"tag desconocido ({to_biomark(tag)})"
    code = subject["cicg_id"]
    if subject["lost_tag"]:
        return f"tag perdido de {code or subject['label']} ({to_biomark(tag)})"
    name = f"{code} · {subject['label']}" if code else subject["label"]
    return f"{name} ({to_biomark(tag)})"


def _local_day(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).astimezone().date().isoformat()


def _local_hour(epoch: float) -> int:
    return datetime.fromtimestamp(epoch, tz=UTC).astimezone().hour


# A period longer than this ("Todo") is drawn from its first visit, not its start.
_LONGEST_DRAWN_PERIOD_DAYS = 366


def visit_summary(
    visits: Sequence[Visit],
    specimens: Mapping[bytes, SpecimenRow],
    *,
    first_day: str | None = None,
) -> dict[str, Any]:
    """What the Visits page shows above the table: totals, when, who and
    where. Computed over every visit in the period, not the page's first rows.
    ``by_day`` runs from ``first_day`` (ISO), or the first visit, to today."""

    def known(tag: bytes) -> bool:
        row = specimens.get(tag)
        return row is not None and row.registered

    def bird(tag: bytes) -> str:
        return individual_key(specimens.get(tag), tag)

    def birds(listed: Iterable[Visit], *, only_known: bool = False) -> int:
        return len({bird(v.tag) for v in listed if known(v.tag) or not only_known})

    by_hour = [0] * 24
    days: dict[str, list[Visit]] = {}
    individuals: dict[str, list[Visit]] = {}
    labels: dict[str, list[Visit]] = {}
    nodes: dict[int, list[Visit]] = {}
    for visit in visits:
        by_hour[_local_hour(visit.start)] += 1
        days.setdefault(_local_day(visit.start), []).append(visit)
        individuals.setdefault(bird(visit.tag), []).append(visit)
        labels.setdefault(_subject_fields(specimens.get(visit.tag))["label"], []).append(visit)
        nodes.setdefault(visit.node_id, []).append(visit)

    by_day: list[dict[str, Any]] = []
    if visits:
        first = datetime.fromisoformat(min(first_day or min(days), min(days))).date()
        last = datetime.fromisoformat(max(_local_day(now().timestamp()), max(days))).date()
        day = first
        while day <= last:
            listed = days.get(day.isoformat(), [])
            by_day.append(
                {
                    "day": day.isoformat(),
                    "visits": len(listed),
                    "subjects": birds(listed, only_known=True),
                }
            )
            day += timedelta(days=1)

    def newest(listed: list[Visit]) -> Visit:
        return max(listed, key=lambda v: v.start)

    top = sorted(individuals.values(), key=lambda listed: (-len(listed), -newest(listed).start))
    unknown = [listed for listed in individuals.values() if not known(listed[0].tag)]
    return {
        "visits": len(visits),
        "subjects": len(individuals) - len(unknown),
        "unknown_tags": len(unknown),
        "unknown_visits": sum(len(listed) for listed in unknown),
        "reads": sum(v.reads for v in visits),
        "median_duration_s": statistics.median(v.duration for v in visits) if visits else None,
        "untrusted_visits": sum(1 for v in visits if not v.clock_trusted),
        "by_hour": by_hour,
        "by_day": by_day,
        "top": [
            {
                # The tag it was read with most recently names the bird.
                "tag": newest(listed).tag.hex().upper(),
                "biomark": to_biomark(newest(listed).tag),
                **_subject_fields(specimens.get(newest(listed).tag)),
                "individual": bird(newest(listed).tag),
                "visits": len(listed),
                "reads": sum(v.reads for v in listed),
                "last_epoch": newest(listed).start,
            }
            for listed in top[:10]
        ],
        "by_species": sorted(
            (
                {"label": label, "visits": len(listed), "subjects": birds(listed)}
                for label, listed in labels.items()
            ),
            key=lambda item: (-item["visits"], item["label"]),
        ),
        "by_node": sorted(
            (
                {
                    "node_id": node_id,
                    "visits": len(listed),
                    "subjects": birds(listed, only_known=True),
                }
                for node_id, listed in nodes.items()
            ),
            key=lambda item: -item["visits"],
        ),
    }


def bird_rows(row: SpecimenRow, rows: Iterable[SpecimenRow]) -> list[SpecimenRow]:
    """Every tag this bird has worn: the rows sharing its CICG code, or just
    this one when it has none. Oldest tag first."""
    code = (row.cicg_id or "").strip().lower()
    if not code:
        return [row]
    same = [r for r in rows if (r.cicg_id or "").strip().lower() == code]
    return sorted(same or [row], key=lambda r: (r.capture_days[:1] or ("9999",), r.tag))


def resolve_individual(ident: str, rows: Sequence[SpecimenRow]) -> SpecimenRow | None:
    """The row a page about ``ident`` stands on: ``ident`` is a CICG code, a
    BioMark or a tag in hex. Whatever tag it names, the bird's page is about
    the tag it wears now, so marking it never spends a slot on a lost tag."""
    text = ident.strip()
    tag = bytes.fromhex(text) if _TAG_HEX_PATTERN.fullmatch(text) else parse_tag(text)
    found = next((r for r in rows if r.tag == tag), None) if tag is not None else None
    if found is None:
        code = text.lower()
        found = next((r for r in rows if (r.cicg_id or "").strip().lower() == code), None)
    if found is None:
        return None
    in_use = [r for r in bird_rows(found, rows) if not r.replaced]
    if not in_use or found in in_use:
        return found
    return max(in_use, key=lambda r: (r.capture_days[-1:] or ("",), r.tag))


def _capture_json(record: CaptureRecord) -> dict[str, Any]:
    return {
        "day": record.day,
        "project": record.project,
        "locality": record.locality,
        "tag": record.tag.hex().upper(),
        "biomark": to_biomark(record.tag),
        "details": record.details,
    }


def specimen_detail(
    row: SpecimenRow,
    tags: Sequence[SpecimenRow],
    records: Sequence[CaptureRecord],
    visits: Sequence[Visit],
    trap_captures: Sequence[CaptureRow],
) -> dict[str, Any]:
    """One bird's page: what the CICG recorded at each capture, how its
    measures vary across them, and what the traps saw of it."""
    measures = []
    for spec in MEASURES:
        series = [
            (record.day, float(value))
            for record in records
            if isinstance(value := record.details.get(spec.key), (int, float))
            and not isinstance(value, bool)
        ]
        summary = summarize(series)
        if summary is None:
            continue
        measures.append(
            {
                "key": spec.key,
                "label": spec.label,
                "unit": spec.unit,
                "count": summary.count,
                "first": summary.first,
                "last": summary.last,
                "min": summary.minimum,
                "max": summary.maximum,
                "mean": summary.mean,
                "median": summary.median,
                "stdev": summary.stdev,
                "cv": summary.cv,
                "change": summary.change,
                "values": [
                    {"day": v.day, "value": v.value, "deviation": v.deviation}
                    for v in summary.values
                ],
            }
        )

    def capture_point(record: CaptureRecord | None) -> dict[str, Any] | None:
        return None if record is None else _capture_json(record)

    by_hour = [0] * 24
    by_node: dict[int, int] = {}
    for visit in visits:
        by_hour[_local_hour(visit.start)] += 1
        by_node[visit.node_id] = by_node.get(visit.node_id, 0) + 1
    oldest = min(visits, key=lambda v: v.start) if visits else None
    newest = max(visits, key=lambda v: v.end) if visits else None
    return {
        "specimen": _specimen_to_json(row),
        "individual": individual_key(row, row.tag),
        "in_use": [r.tag.hex().upper() for r in tags if not r.replaced],
        "tags": [
            {
                "tag": r.tag.hex().upper(),
                "biomark": to_biomark(r.tag),
                "replaced": r.replaced,
                "first_day": r.capture_days[0] if r.capture_days else None,
                "last_day": r.capture_days[-1] if r.capture_days else None,
                "times_seen": r.times_seen,
            }
            for r in tags
        ],
        "captures": [_capture_json(record) for record in records],
        "recaptures": max(len(records) - 1, 0),
        "marked": capture_point(records[0] if records else None),
        "last_capture": capture_point(records[-1] if records else None),
        "measures": measures,
        "fields": [
            {"key": f.key, "label": f.label, "group": f.group, "kind": f.kind, "unit": f.unit}
            for f in CAPTURE_FIELDS
        ],
        "groups": [{"key": key, "label": label} for key, label in GROUPS],
        "visits": {
            "count": len(visits),
            "reads": sum(v.reads for v in visits),
            "first_epoch": oldest.start if oldest else None,
            "first_node_id": oldest.node_id if oldest else None,
            "last_epoch": newest.end if newest else None,
            "last_node_id": newest.node_id if newest else None,
            "by_hour": by_hour,
            "by_node": [
                {"node_id": node_id, "visits": count}
                for node_id, count in sorted(by_node.items(), key=lambda item: -item[1])
            ],
        },
        "trap_captures": [
            {"node_id": c.node_id, "epoch": c.epoch, "result": c.result} for c in trap_captures
        ],
    }


def _local_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).astimezone().isoformat(timespec="seconds")


def _utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat(timespec="seconds")


def _start_of_today() -> float:
    return now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _csv_response(
    filename: str, header: Sequence[str], rows: Iterable[Sequence[object]]
) -> Response:
    """UTF-8 with a BOM, so Excel shows the accents right on a double click."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _run_reconcile_loop(
    store: Store,
    registry: Registry,
    lock: threading.Lock,
    clock: Clock,
    stop: threading.Event,
    publish: Any,
) -> None:
    while not stop.wait(_RECONCILE_INTERVAL_SECONDS):
        try:
            with lock:
                pushed = reconcile_targets(store, registry, clock, now())
                pushed += finish_test_fires(store, registry, clock, now())
                pushed += renumber_unconfirmed_lists(store, registry, clock, now())
                pushed += reconcile_capture_schedule(store, registry, now())
                pushed += resume_on_schedule(store, registry, clock, now())
            if pushed:
                publish({"type": "traps_changed"})
        except Exception:  # noqa: BLE001 - one bad pass must not end the loop for good
            _LOG.exception("could not reconcile target lists")


def _worker_health(thread: threading.Thread | None, status: WorkerStatus | None) -> dict[str, Any]:
    """One entry of ``/health``'s ``workers`` field (12.0c). ``enabled`` is
    ``False`` exactly when no ``store``/``gateway`` was ever passed to
    ``create_app`` — the pre-slice-12 shape every earlier test still uses —
    in which case there is no thread to be dead, so it never counts
    against ``ok``.
    """
    if thread is None or status is None:
        return {"enabled": False, "alive": False, "last_error": None}
    return {"enabled": True, "alive": thread.is_alive(), "last_error": status.last_error}


class _HealthReportingGateway(FrameGateway, Protocol):
    """``/health`` needs one thing neither ``adapters/workers.py`` call
    site does: a snapshot of the link itself. A narrow Protocol of its
    own, extending ``FrameGateway`` rather than widening it -- the same
    "one Protocol per consumer" discipline ``adapters/ingest.py``'s
    ``AckPort`` and this module's own ``FrameGateway`` already keep, so
    ``run_gateway_loop``'s own type does not have to know this route
    exists.
    """

    @property
    def link_state(self) -> LinkState: ...


def _firmware_updater(
    app: FastAPI, store: Store | None, gateway: _HealthReportingGateway | None
) -> FirmwareUpdater | None:
    """Firmware updates over USB (adapters/firmware_update.py). Packages and
    the memory backups live next to the station's own data, so they go with
    it to another computer and survive an update of the station."""
    if store is None:
        return None
    data = store.path.resolve().parent
    user_agent = f"cicg-estacion/{__version__}"
    registry: Registry = app.state.registry
    registry_lock: threading.Lock = app.state.registry_lock

    def trap_seen(node_id: int) -> tuple[float | None, bool | None]:
        with registry_lock:
            try:
                trap = registry.trap(node_id)
            except KeyError:
                return None, None
            seen = trap.last_seen.timestamp() if trap.last_seen is not None else None
            return seen, trap.capture_supported

    def known_trap(node_id: int) -> bool:
        """Heard by radio as a trap, or set up as one (a number, a name)."""
        if node_id in store.trap_profiles():
            return True
        with registry_lock:
            try:
                registry.trap(node_id)
            except KeyError:
                return False
            return True

    # Every board this station has updated as its gateway (adapters/
    # settings.py): kept on disk next to the database, and here for a
    # station whose settings have nowhere to go.
    gateway_macs: list[bytes] = []
    for text in load_settings(app.state.settings_path).gateway_macs:
        try:
            gateway_macs.append(fw.parse_mac(text))
        except fw.FirmwareError:
            continue

    def remember_gateway(mac: bytes) -> None:
        if mac in gateway_macs:
            gateway_macs.remove(mac)
        gateway_macs.append(mac)
        try:
            remember_gateway_mac(app.state.settings_path, fw.mac_text(mac))
        except OSError:
            _LOG.warning("could not save the gateway's MAC", exc_info=True)

    return FirmwareUpdater(
        catalog=FirmwareCatalog(
            data / "firmware",
            station_version=__version__,
            fetch=lambda: updates_adapter.fetch_releases(user_agent, FIRMWARE_RELEASES_URL),
            download=lambda url, target: updates_adapter.download(url, target, user_agent),
        ),
        connect=esptool_connect,
        backups=data / "respaldos" / "firmware",
        gateway=gateway if isinstance(gateway, SerialGateway) else None,
        trap_seen=trap_seen,
        publish=app.state.broadcaster.publish,
        known_trap=known_trap,
        gateway_macs=lambda: tuple(gateway_macs),
        remember_gateway=remember_gateway,
    )


def create_app(
    registry: Registry | None = None,
    config: StationConfig | None = None,
    clock: Clock | None = None,
    store: Store | None = None,
    gateway: _HealthReportingGateway | None = None,
    settings_path: Path | None = None,
    updates: UpdateChecker | None = None,
) -> FastAPI:
    resolved_config = config or StationConfig.load()
    resolved_clock: Clock = clock or StationClock()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # DD11: the loop only exists once the app actually starts serving —
        # capture it here, not at construction time.
        app.state.broadcaster.bind_loop(asyncio.get_running_loop())

        # CRITICAL 1 (sdd-verify, field-station-p4): design.md section 6,
        # "at boot, before the HTTP server accepts" -- before this, nothing
        # in `src/` ever called `store.rehydrate()` at all; `cli.build_app`
        # (the real ExecStart path) built an empty `Registry` and left it
        # empty for the life of the process. Must run before the worker
        # threads start below: `run_scheduler_loop` derives its node roster
        # from this same registry, so an unrehydrated registry silences the
        # scheduler too, not only `/api/traps`.
        if store is not None:
            store.rehydrate(app.state.registry)

        # 12.0a/12.0b: nothing before this slice ever started a thread. The
        # gateway is off by default (design.md section 7) so every test
        # that never passes `store`/`gateway` keeps running this lifespan
        # with no threads and no hardware, exactly as before.
        threads: list[threading.Thread] = []
        if store is not None and gateway is not None:
            gateway_thread, gateway_status, scheduler_thread, scheduler_status = start_workers(
                store=store,
                gateway=gateway,
                registry=app.state.registry,
                registry_lock=app.state.registry_lock,
                publish=app.state.broadcaster.publish,
                clock=resolved_clock,
                config=resolved_config,
                stop=app.state.stop_event,
            )
            app.state.gateway_thread = gateway_thread
            app.state.gateway_status = gateway_status
            app.state.scheduler_thread = scheduler_thread
            app.state.scheduler_status = scheduler_status
            reconcile_thread = threading.Thread(
                target=_run_reconcile_loop,
                args=(
                    store,
                    app.state.registry,
                    app.state.registry_lock,
                    resolved_clock,
                    app.state.stop_event,
                    app.state.broadcaster.publish,
                ),
                name="feeder-station-reconcile",
                daemon=True,
            )
            threads = [gateway_thread, scheduler_thread, reconcile_thread]
            for thread in threads:
                thread.start()

        try:
            yield
        finally:
            # design.md section 7's "Shutdown" row: stop flags, join both
            # threads with a timeout, `PRAGMA optimize`, close -- in that
            # order, so `store.close()` never races a thread still reading
            # or writing through its own connection.
            app.state.stop_event.set()
            for thread in threads:
                thread.join(timeout=5.0)
            if store is not None:
                store.optimize()
                store.close()

    app = FastAPI(title="CICG field station", lifespan=lifespan)
    app.state.registry = registry or Registry(silence_after=resolved_config.silence_after)
    app.state.broadcaster = Broadcaster()
    app.state.clock = resolved_clock
    app.state.config = resolved_config
    app.state.store = store
    app.state.gateway = gateway
    # Where the interface's own choices are saved (adapters/settings.py);
    # None keeps them for this run only.
    app.state.settings_path = settings_path
    # Only the packaged executable checks for new releases (cli.py).
    app.state.updates = updates
    # design.md section 7's concurrency table, "Registry" row: "One
    # threading.Lock, owned by the shell... because domain/ stays free of
    # concurrency primitives." Before this slice, exactly one thread (the
    # HTTP threadpool) ever touched the registry; this slice gives it two
    # more callers (the gateway and scheduler threads), so this lock stops
    # being theoretical.
    app.state.registry_lock = threading.Lock()
    app.state.stop_event = threading.Event()
    app.state.gateway_thread = None
    app.state.gateway_status = None
    app.state.scheduler_thread = None
    app.state.scheduler_status = None
    app.state.firmware = _firmware_updater(app, store, gateway)

    @app.get("/health")
    def health() -> dict[str, Any]:
        # S12/D7 (spec.md, "Clock trust states"): the operator UI's "clock
        # unset" banner and every scheduled TIME_SYNC read this same value —
        # never a separate, potentially-stale cache of it.
        workers = {
            "gateway": _worker_health(app.state.gateway_thread, app.state.gateway_status),
            "scheduler": _worker_health(app.state.scheduler_thread, app.state.scheduler_status),
        }
        # 12.0c: a worker that was started but is no longer alive must flip
        # `ok` -- the whole point is that this must be visible without an
        # operator having to know to look at a separate field. A worker
        # never enabled (no gateway configured) never counts against it.
        workers_ok = all(not w["enabled"] or w["alive"] for w in workers.values())

        # CRITICAL 5 (sdd-verify, field-station-p4): `SerialGateway.
        # link_state` had no reader anywhere in `src/` -- `/health` said
        # `ok: true` with the radio unplugged, the exact inversion of
        # radio-gateway/spec.md's "the gateway does not pretend the link is
        # up." `None` (never a fabricated `connected: True`) when this
        # station has no gateway configured at all (`--no-gateway`, or any
        # pre-slice-12 test's bare `create_app()`).
        gateway = app.state.gateway
        link: dict[str, Any] | None = None
        link_ok = True
        if gateway is not None:
            state = gateway.link_state
            link = {
                "transport": "serial",
                "connected": state.connected,
                "device": state.device,
                "since": state.since,
                "frames_in": state.frames_in,
                "frames_out": state.frames_out,
                "decode_errors": state.decode_errors,
                # WARNING C (sdd-verify field-station-p4 batch 1): a
                # payload-level decode failure, distinguishable from the
                # COBS-level `decode_errors` above.
                "payload_errors": state.payload_errors,
                "last_error": state.last_error,
            }
            # "fold connected into ok" (verify-report.md's own fix
            # wording): a station with no gateway configured never
            # counts against `ok` -- the same "never enabled, never
            # counts" discipline `workers_ok` already applies above.
            link_ok = bool(state.connected)

        # CRITICAL 2 (sdd-verify, field-station-p4): "surface it, don't
        # hide it" — the same convention `link`'s `decode_errors` already
        # sets. A row `store.rehydrate()` skipped at boot (adapters/
        # store.py::rehydrate) is real information for whoever is looking
        # at this station, even though it never crashes the boot any more.
        # `None` (never a fabricated `0`) when this station has no store at
        # all, the same "never enabled, never counts" discipline `link`
        # already applies for a station with no gateway configured.
        store = app.state.store
        rehydration_errors = None if store is None else store.rehydration_errors

        # WARNING K(b) (sdd-verify field-station-p4 batch 2,
        # verify-report-batch1-round2.md): `rehydration_errors` alone read
        # byte-identical for "one unreadable row, twenty otherwise-healthy
        # nodes" and "the roster query itself died, registry empty" -- the
        # second case used to crash the boot loudly; Batch 1's containment
        # made it silent. A registry that never got a chance to exist is a
        # degraded boot, not an error count: its own field, and folded into
        # `ok` -- the same "fold connected into ok" precedent `link_ok`
        # already sets, so neither a monitoring check nor a person glancing
        # at `ok` alone can read this as a healthy, merely quiet station.
        roster_lost = None if store is None else store.roster_lost

        # WARNING 4 (sdd-verify field-station-p4 batch 2 close-out,
        # verify-report-batch2.md): `roster_lost` only ever catches a
        # roster *query* that raises -- a query that succeeds while
        # returning fewer nodes than the store actually holds (a partial
        # write, a `node_cursor` row lost while its node's other rows
        # survive) read identically to a fully healthy boot. Compare the
        # two counts `Store.rehydrate` already keeps: a roster that comes
        # back short says so, the same "fold connected into ok" precedent
        # `link_ok`/`roster_lost` already set.
        roster_nodes_expected = None if store is None else store.roster_nodes_expected
        roster_nodes_rehydrated = None if store is None else store.roster_nodes_rehydrated
        roster_incomplete = (
            roster_nodes_expected is not None
            and roster_nodes_rehydrated is not None
            and roster_nodes_rehydrated < roster_nodes_expected
        )
        roster_ok = roster_lost is not True and not roster_incomplete

        return {
            "ok": workers_ok and link_ok and roster_ok,
            "clock": now().isoformat(),
            "clock_trust": app.state.clock.trust().value,
            "workers": workers,
            "link": link,
            "rehydration_errors": rehydration_errors,
            "roster_lost": roster_lost,
            "roster_nodes_expected": roster_nodes_expected,
            "roster_nodes_rehydrated": roster_nodes_rehydrated,
        }

    @app.get("/api/traps")
    def traps() -> list[dict[str, Any]]:
        with app.state.registry_lock:
            rows: list[dict[str, Any]] = app.state.registry.view(now=now())
        return rows

    @app.get("/api/reads")
    def reads() -> dict[str, list[dict[str, Any]]]:
        """station/live-reads-view: the raw, ungrouped rows the operator's
        live view groups by tag client-side, at render time (design.md
        3.2's amendment -- the "still here" gap is a viewer control, never
        computed or cached here). Partitioned by ``node_id`` here, once,
        so a tag seen at two feeders is never merged into one feeder's
        list downstream.

        An empty object, never a 503, when this station has no store
        configured -- the same "never enabled, never counts" honesty
        `/health`'s own `link`/`rehydration_errors` already apply: no
        durable log to read from is a degraded-but-normal shape, not an
        error.
        """
        store = app.state.store
        if store is None:
            return {}
        cutoff = now().timestamp() - _READS_VIEW_WINDOW.total_seconds()
        by_node: dict[str, list[dict[str, Any]]] = {}
        for event in store.recent_reads(since_epoch=cutoff):
            if event.tag is None:
                continue
            by_node.setdefault(str(event.node_id), []).append(
                {
                    "tag": event.tag.hex().upper(),
                    "node_epoch": event.node_epoch,
                    "received_epoch": event.received_epoch,
                }
            )
        return by_node

    # station/remote-arm-restored: `029b80c` removed this route ("remove
    # the remote arm affordance") because arming meant a person walking to
    # the trap and placing the cord by hand -- no downlink could do that,
    # settled by the hardware, not a preference. That comment's own
    # premise has since changed: the bench was rewired so one ESP32 is the
    # whole trap, and the firmware runs the arming sweep itself on a
    # remote `ARM` ("ahora todo se maneja desde la esp"). The other half of
    # `029b80c`'s reasoning is untouched and is exactly why this route is
    # safe to bring back now and not before: `034720b` made a `FAULT`
    # naming a refused command cancel it (`Registry.fault`, `domain/
    # commands.py::FAULT_CODE_REFUSES`), so an older node that still
    # refuses `ARM` with `ARM_REQUIRES_PRESENCE` gets this pending command
    # cancelled after one refusal, not retried forever burning the
    # airtime budget `TIME_SYNC` needs (the exact failure `034720b`'s own
    # commit message measured: nine `FAULT` rows for one `POST /arm`).
    #
    # Same shape as `disarm` below: only ever sets a pending command (S4)
    # -- never marks the trap `armed` from this route, since nothing here
    # has heard the trap say so yet. Durable before the registry changes
    # and the SSE publish, the same S9 ordering every operator route in
    # this module already holds (`_record_operator_event`'s own
    # docstring).
    #
    # The honest caveat this does not fix: firmware's `wall_reached()` is
    # still a placeholder (`docs/pending.md`, "Nothing knows whether the
    # arm actually reached the wall") -- a HEARTBEAT reporting `armed` only
    # means the commanded sweep finished, not that the cord is on the
    # mechanism. That is a hardware gap this route cannot close; what it
    # does not do is overstate it -- see `static/index.html`'s own arm
    # caveat, rendered from `armed_via_remote_command_at` below.
    def _set_capture_all(capture: bool) -> dict[str, Any]:
        """Pause or resume every trap that can capture and can be paused. A
        paused trap stays armed (SET_CAPTURE, messages.md 2026-12-07); a trap
        whose firmware predates that is listed apart, untouched, since the
        only way to stop it would be to release it."""
        store = _require_store()
        with app.state.registry_lock:
            traps = _traps_with_a_latch(store, app.state.registry)
            sent = [t for t in traps if t.capture_supported is not False]
            for trap in sent:
                _command_capture(
                    store,
                    app.state.registry,
                    app.state.clock,
                    node_id=trap.node_id,
                    capture=capture,
                    all_traps=True,
                )
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {
            "paused": not capture,
            "node_ids": [trap.node_id for trap in sent],
            "unsupported": [t.node_id for t in traps if t.capture_supported is False],
        }

    @app.post("/api/traps/pause")
    def pause_traps() -> dict[str, Any]:
        """Pause every trap: armed, not firing on its list, until resumed."""
        return _set_capture_all(False)

    @app.post("/api/traps/resume")
    def resume_traps() -> dict[str, Any]:
        """Resume every trap: firing on its list again."""
        return _set_capture_all(True)

    def _trap_or_404(node_id: int) -> Trap:
        try:
            trap: Trap = app.state.registry.trap(node_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown trap") from None
        return trap

    @app.post("/api/traps/{node_id}/capture")
    def set_capture(node_id: int, on: bool) -> dict[str, Any]:
        """Pause (``on=false``) or resume (``on=true``) one trap. It stays
        armed either way; the switch shows the trap's own report."""
        with app.state.registry_lock:
            trap = _trap_or_404(node_id)
            if trap.capture_supported is False:
                raise HTTPException(
                    status_code=409,
                    detail="Esta trampa tiene un firmware anterior: actualízala para poder pausarla.",
                )
            _command_capture(
                app.state.store, app.state.registry, app.state.clock, node_id=node_id, capture=on
            )
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {"node_id": node_id, "capture_pending": "capture" if on else "pause"}

    @app.post("/api/traps/{node_id}/close")
    def close_trap(node_id: int) -> dict[str, Any]:
        """Close the trap now, from the app (CLOSE_NOW, messages.md
        2026-12-07). Answered by a capture marked as manual, or a refusal the
        trap gives when it is not armed; given up after a minute."""
        store = _require_store()
        with app.state.registry_lock:
            trap = _trap_or_404(node_id)
            if trap.capture_supported is False:
                raise HTTPException(
                    status_code=409,
                    detail="Esta trampa tiene un firmware anterior: actualízala para cerrarla desde aquí.",
                )
            close_id = store.next_close_id()
            _record_operator_event(
                store,
                app.state.clock,
                node_id=node_id,
                msg_type=OPERATOR_CLOSE,
                fields={"close_id": close_id},
            )
            app.state.registry.command_close(node_id, close_id=close_id, at=now())
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {"node_id": node_id, "close_pending": True}

    @app.get("/api/settings/auto-pause")
    def get_auto_pause() -> dict[str, Any]:
        store = _require_store()
        local = store.auto_pause_local()
        return {
            "enabled": local is not None,
            "local_time": local,
            "utc_min": wanted_pause_at_utc_min(store),
            "resume_local_time": store.auto_resume_local() if local is not None else None,
            "resume_utc_min": wanted_resume_at_utc_min(store),
        }

    @app.put("/api/settings/auto-pause")
    def put_auto_pause(body: AutoPauseRequest) -> dict[str, Any]:
        """The hour every trap pauses itself, every day, even with the station
        off. Sent to each trap at once (capture left as it is); a pending
        pause or resume carries the new hour instead. With it, optionally,
        the hour the station resumes them (``resume_on_schedule``)."""
        store = _require_store()
        local: str | None = None
        if body.enabled:
            if body.local_time is None:
                raise HTTPException(status_code=422, detail="Falta la hora.")
            try:
                local = format_local_time(parse_local_time(body.local_time))
            except ValueError:
                raise HTTPException(status_code=422, detail="La hora debe ser HH:MM.") from None
        resume = store.auto_resume_local()
        if "resume_local_time" in body.model_fields_set:
            resume = None
            if body.resume_local_time is not None:
                try:
                    resume = format_local_time(parse_local_time(body.resume_local_time))
                except ValueError:
                    raise HTTPException(
                        status_code=422, detail="La hora de reanudar debe ser HH:MM."
                    ) from None
        if local is not None and resume == local:
            raise HTTPException(
                status_code=422, detail="La hora de reanudar debe ser distinta de la de pausa."
            )
        with app.state.registry_lock:
            store.set_auto_pause_local(local)
            store.set_auto_resume_local(resume)
            # A schedule set in the middle of a capture day starts with the
            # next one: saving it does not resume anything by itself.
            pause_min = wanted_pause_at_utc_min(store)
            resume_min = wanted_resume_at_utc_min(store)
            if pause_min is not None and resume_min is not None:
                day = capture_day(now(), pause_utc_min=pause_min, resume_utc_min=resume_min)
                if day is not None:
                    store.set_auto_resume_done(day.resume_at.isoformat())
            wanted = wanted_pause_at_utc_min(store)
            for trap in app.state.registry.traps():
                if trap.capture_supported is not True:
                    continue
                pending = trap.capture_command
                if pending is not None:
                    trap.capture_command = pending.with_schedule(wanted)
                elif trap.pause_at_utc_min != wanted:
                    app.state.registry.command_capture(
                        trap.node_id, capture=None, pause_at_utc_min=wanted
                    )
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {
            "enabled": local is not None,
            "local_time": local,
            "utc_min": wanted,
            "resume_local_time": resume if local is not None else None,
            "resume_utc_min": wanted_resume_at_utc_min(store),
        }

    @app.post("/api/traps/{node_id}/arm")
    def arm(node_id: int) -> dict[str, Any]:
        with app.state.registry_lock:
            _record_operator_event(
                app.state.store, app.state.clock, node_id=node_id, msg_type=OPERATOR_ARM
            )
            app.state.registry.command_arm(node_id, at=now())
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {"node_id": node_id, "pending_command": "arm"}

    @app.post("/api/traps/{node_id}/disarm")
    def disarm(node_id: int) -> dict[str, Any]:
        with app.state.registry_lock:
            _record_operator_event(
                app.state.store, app.state.clock, node_id=node_id, msg_type=OPERATOR_DISARM
            )
            app.state.registry.command_disarm(node_id, at=now())
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {"node_id": node_id, "pending_command": "disarm"}

    @app.post("/api/traps/{node_id}/test-fire")
    def test_fire(node_id: int) -> dict[str, Any]:
        """Release and re-arm, to check the latch: DISARM now, ARM once the
        trap reports it is released (``finish_test_fires``). No capture is
        recorded."""
        with app.state.registry_lock:
            try:
                trap = app.state.registry.trap(node_id)
            except KeyError:
                raise HTTPException(status_code=404, detail="unknown trap") from None
            _record_operator_event(
                app.state.store,
                app.state.clock,
                node_id=node_id,
                msg_type=OPERATOR_DISARM,
                fields={"test_fire": True},
            )
            app.state.registry.command_disarm(node_id, at=now())
            trap.rearm_after_test_fire = True
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {"node_id": node_id, "pending_command": "disarm"}

    @app.post("/api/traps/{node_id}/acknowledge")
    def acknowledge(node_id: int, result: str | None = None) -> dict[str, Any]:
        # event-store spec.md, "Capture persists until acknowledged":
        # acknowledgement MUST be a store write, not merely an in-memory
        # flag -- written before the registry changes (13.1/13.2).
        with app.state.registry_lock:
            _record_operator_event(
                app.state.store,
                app.state.clock,
                node_id=node_id,
                msg_type=OPERATOR_CAPTURE_ACKNOWLEDGED,
                fields={"result": result} if result in ("capturado", "sin_colibri") else None,
            )
            app.state.registry.acknowledge(node_id, at=now())
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {"node_id": node_id, "acknowledged": True}

    @app.post("/api/traps/{node_id}/cancel")
    def cancel_command(node_id: int) -> dict[str, Any]:
        """docs/pending.md, "There is no way to cancel a pending command":
        even with (3)'s fault-driven cancellation, a command the node
        never answers at all -- not confirmed, not refused -- has no way
        out short of an operator doing it directly. Unconditional, unlike
        `Registry.fault()`'s named-refusal check: any pending command may
        be cancelled, for any reason, the same way `acknowledge()` above
        does not special-case an unknown node either.
        """
        with app.state.registry_lock:
            _record_operator_event(
                app.state.store, app.state.clock, node_id=node_id, msg_type=OPERATOR_CANCEL_COMMAND
            )
            app.state.registry.cancel_command(node_id, at=now())
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {"node_id": node_id, "pending_command": None}

    @app.put("/api/traps/{node_id}/targets")
    def set_targets(node_id: int, body: TargetsRequest) -> dict[str, Any]:
        # The desired version is computed from the trap's own last *reported*
        # version (S4), never an operator-supplied number -- an unknown node
        # (never yet heard from) starts at 1, same as any first command.
        # `TargetsRequest`'s own validator already guarantees every tag is
        # exactly `TAG_BYTES * 2` hex characters, so `bytes.fromhex` here
        # cannot raise.
        tags = [bytes.fromhex(tag) for tag in body.tags]
        with app.state.registry_lock:
            next_version = app.state.registry.next_targets_version(node_id)

            # trap-commands spec.md: nothing anywhere stored what a trap is
            # hunting before this slice -- `encode_set_targets` had no
            # caller. The exact bytes, not only the version, are now a
            # store row `adapters/command_sender.py` reads back to build a
            # real frame (13.5-13.8).
            _record_operator_event(
                app.state.store,
                app.state.clock,
                node_id=node_id,
                msg_type=OPERATOR_SET_TARGETS,
                fields={
                    "targets_version": next_version,
                    "tags": [tag.hex() for tag in tags],
                },
            )
            app.state.registry.command_set_targets(
                node_id, targets_version=next_version, at=now(), tags=tags
            )
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {
            "node_id": node_id,
            "pending_command": "set_targets",
            "desired_targets_version": next_version,
        }

    @app.get("/api/specimens")
    def specimens() -> dict[str, Any]:
        """station/specimen-roster: what the operator's roster page lists.

        An empty roster, never a 503, when this station has no store
        configured -- the same "never enabled, never counts" honesty
        ``/api/reads``'s own no-store shape already applies.
        """
        store = app.state.store
        rows: list[SpecimenRow] = [] if store is None else store.specimens()
        seen = {} if store is None else store.last_seen_by_trap()
        return {
            "specimens": [
                {
                    **_specimen_to_json(row),
                    # Where each tag was last read, by trap: for "seen in the
                    # feeders" and "assign to the traps where it was seen".
                    "seen_at": {str(n): e for n, e in seen.get(row.tag, {}).items()},
                }
                for row in rows
            ],
            "of_interest_count": sum(1 for row in rows if row.of_interest),
            "of_interest_limit": _MAX_TARGET_TAGS,
        }

    @app.patch("/api/specimens/{tag_hex}")
    def update_specimen(tag_hex: str, body: SpecimenUpdateRequest) -> dict[str, Any]:
        """station/specimen-roster: mark a specimen wanted (or not), or
        record its species/band number. Only an edit that actually touches
        ``of_interest`` recomputes and re-pushes the shared target list
        (:func:`_push_changed_targets`) -- a species/band-number
        edit alone must never bump any trap's ``targets_version``.

        A specimen is never created here -- pending.md: "the roster grows
        from the data", read the other way round: nothing may be
        pre-registered through this door either (404 for an unknown tag).
        """
        if app.state.store is None:
            raise HTTPException(status_code=503, detail="no store configured for this station")
        if not _TAG_HEX_PATTERN.fullmatch(tag_hex):
            raise HTTPException(
                status_code=422,
                detail=f"tag must be {TAG_BYTES * 2} hex characters, got {tag_hex!r}",
            )
        tag = bytes.fromhex(tag_hex)
        updates = body.model_dump(exclude_unset=True)

        with app.state.registry_lock:
            rows = app.state.store.specimens()
            existing = next((row for row in rows if row.tag == tag), None)
            if existing is None:
                raise HTTPException(status_code=404, detail="unknown specimen")

            # pending.md: "dissolves the 81-tag-per-trap ceiling into a
            # selection over a roster" -- dissolves, not removes. One
            # shared SET_TARGETS still cannot outgrow what a trap can hold
            # (`_MAX_TARGET_TAGS`, the same bound `TargetsRequest` already
            # enforces per edit). Checked only when this edit would *add* a
            # new tag to the wanted set -- turning one off, or editing
            # species/band number, can never make the list longer.
            if updates.get("of_interest") is True and not existing.of_interest:
                already_wanted = sum(1 for row in rows if row.of_interest)
                if already_wanted >= _MAX_TARGET_TAGS:
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            f"{already_wanted} specimens are already of interest, the most "
                            f"{_MAX_TARGET_TAGS} a trap can hold -- unmark one before adding "
                            "another"
                        ),
                    )

            app.state.store.update_specimen(tag, updates)

            if "of_interest" in updates:
                _push_changed_targets(app.state.store, app.state.registry, app.state.clock)

            updated_row = next(row for row in app.state.store.specimens() if row.tag == tag)

        app.state.broadcaster.publish({"type": "traps_changed"})
        return _specimen_to_json(updated_row)

    def _require_store() -> Store:
        store = app.state.store
        if store is None:
            raise HTTPException(status_code=503, detail="no store configured for this station")
        result: Store = store
        return result

    def _tag_from_path(tag_hex: str) -> bytes:
        if not _TAG_HEX_PATTERN.fullmatch(tag_hex):
            raise HTTPException(status_code=422, detail="tag must be 14 hex characters")
        return bytes.fromhex(tag_hex)

    def _check_list_limit(store: Store, changes: Mapping[bytes, InterestRequest]) -> None:
        """No trap may end up hunting more than one SET_TARGETS can carry,
        including one that connects later and gets only the "every trap" part.
        A change may name a subject not registered yet; it counts too."""
        rows = store.specimens()
        listed = {row.tag for row in rows}
        new = [change for tag, change in changes.items() if tag not in listed]
        known = app.state.registry.traps()
        known_traps = {trap.node_id for trap in known}
        # A trap still on firmware from before 2026-12-07 takes 130 at most.
        legacy = {trap.node_id for trap in known if trap.capture_supported is False}
        named = known_traps | {n for c in changes.values() for n in c.node_ids}
        # None stands for a trap that connects later.
        traps: list[int | None] = [*sorted(named), None]
        numbers = {n: p.number for n, p in store.trap_profiles().items()}
        for node_id in traps:
            count = 0
            for row in rows:
                change = changes.get(row.tag)
                if change is not None:
                    count += change.all_traps or node_id in change.node_ids
                else:
                    count += row.of_interest or node_id in row.trap_ids
            count += sum(1 for change in new if change.all_traps or node_id in change.node_ids)
            limit = LEGACY_MAX_TARGET_TAGS if node_id in legacy else _MAX_TARGET_TAGS
            if count > limit:
                which = (
                    "una trampa nueva"
                    if node_id is None
                    else "la " + trap_label(node_id, numbers.get(node_id))
                )
                admits = (
                    f"con su firmware anterior admite hasta {limit}; actualízala para llegar "
                    f"a {_MAX_TARGET_TAGS}"
                    if node_id in legacy
                    else f"una trampa admite hasta {limit}"
                )
                raise HTTPException(
                    status_code=422,
                    detail=f"Así {which} quedaría con {count} tags de interés; {admits}.",
                )

    @app.get("/api/overview")
    def overview() -> dict[str, Any]:
        """Everything the home page shows about every trap, in one read."""
        with app.state.registry_lock:
            traps: list[dict[str, Any]] = app.state.registry.view(now=now())
        store = app.state.store
        if store is None:
            for trap in traps:
                trap.update(**_trap_names(trap["node_id"], None), has_latch=None, setup_done=False)
            return {
                "traps": traps,
                "visits_today": 0,
                "subjects_today": 0,
                "captures_today": 0,
                "paused": False,
            }

        today = _start_of_today()
        visits = group_visits(_readings(store.reads_between(since_epoch=today)))
        visits_by_node: dict[int, int] = {}
        for visit in visits:
            visits_by_node[visit.node_id] = visits_by_node.get(visit.node_id, 0) + 1
        profiles = store.trap_profiles()
        specimens = {row.tag: row for row in store.specimens()}
        locator = _locator(store)

        for trap in traps:
            node_id = trap["node_id"]
            profile = profiles.get(node_id)
            current_location = locator.current(node_id)
            heartbeat = store.latest(node_id, payloads.HEARTBEAT)
            clock_epoch = heartbeat.fields.get("clock_epoch") if heartbeat else None
            wanted = store.wanted_tags_for(node_id)
            trap.update(
                **_trap_names(
                    node_id,
                    profile.name if profile else None,
                    profile.number if profile else None,
                ),
                has_latch=profile.has_latch if profile else None,
                setup_done=profile.setup_done if profile else False,
                clock_epoch=clock_epoch,
                clock_source=heartbeat.fields.get("clock_source") if heartbeat else None,
                clock_offset_s=(
                    clock_epoch - heartbeat.received_epoch
                    if heartbeat and isinstance(clock_epoch, int) and clock_epoch > 0
                    else None
                ),
                visits_today=visits_by_node.get(node_id, 0),
                location=(_location_json(current_location, None) if current_location else None),
                # Firmware from before 2026-12-07 takes 130 tags, newer 832.
                list_limit=(
                    LEGACY_MAX_TARGET_TAGS
                    if trap.get("capture_supported") is False
                    else _MAX_TARGET_TAGS
                ),
                # The trap's own schedule, in the station's local time.
                pause_at_local=(
                    format_local_time(
                        utc_to_local_minute(trap["pause_at_utc_min"], station_utc_offset())
                    )
                    if trap["pause_at_utc_min"] is not None
                    else None
                ),
                calibration=_calibration_view(store, node_id),
                link=_link_view(store, node_id, now().timestamp()),
                wanted=[
                    {
                        "tag": tag.hex().upper(),
                        "biomark": to_biomark(tag),
                        **_subject_fields(specimens.get(tag)),
                    }
                    for tag in wanted
                ],
                reported=(
                    None
                    if trap["reported_targets"] is None
                    else [
                        {
                            "tag": tag,
                            "biomark": to_biomark(bytes.fromhex(tag)),
                            **_subject_fields(specimens.get(bytes.fromhex(tag))),
                        }
                        for tag in trap["reported_targets"]
                    ]
                ),
            )
        # By the CICG's number, then the traps still without one.
        traps.sort(key=lambda t: (t["number"] is None, t["number"] or 0, t["node_id"]))
        return {
            "traps": traps,
            "visits_today": len(visits),
            "subjects_today": len(
                {
                    individual_key(r, v.tag)
                    for v in visits
                    if (r := specimens.get(v.tag)) and r.registered
                }
            ),
            "captures_today": sum(1 for c in store.captures() if c.epoch >= today),
            # Every trap that can pause reports it is paused (it says so in
            # its own heartbeat); False with none to judge.
            "paused": _all_paused(traps),
            "auto_pause_local": store.auto_pause_local(),
            "auto_resume_local": (
                store.auto_resume_local() if store.auto_pause_local() is not None else None
            ),
        }

    @app.patch("/api/traps/{node_id}/profile")
    def update_trap_profile(node_id: int, body: TrapProfileRequest) -> dict[str, Any]:
        updates = body.model_dump(exclude_unset=True)
        store = _require_store()
        try:
            store.update_trap_profile(node_id, updates)
        except sqlite3.IntegrityError:
            number = updates.get("number")
            holder = next(
                (p.node_id for p in store.trap_profiles().values() if p.number == number),
                None,
            )
            who = "otra trampa" if holder is None else f"la trampa de código {trap_code(holder)}"
            raise HTTPException(
                status_code=409, detail=f"El número {number} ya lo tiene {who}."
            ) from None
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {"node_id": node_id, **updates}

    # --- Where each trap is (trap_location, SCHEMA_VERSION 10) --------------

    def _sync_place(store: Store, node_id: int) -> None:
        """The trap's name says where it is now: "Trampa 4 · Caseta exterior"."""
        rows = store.trap_locations(node_id)
        store.update_trap_profile(node_id, {"name": rows[-1].place if rows else None})

    def _first_epoch(store: Store, node_id: int) -> float:
        """Since when a trap's first location holds: its first message."""
        first = store.first_received_epoch(node_id)
        return first if first is not None else now().timestamp()

    def _checked_coordinates(body: LocationRequest) -> None:
        if (body.lat is None) != (body.lon is None):
            raise HTTPException(
                status_code=422, detail="Faltan la latitud o la longitud: van las dos."
            )

    @app.get("/api/traps/{node_id}/locations")
    def trap_locations(node_id: int) -> dict[str, Any]:
        """Where the trap has been, newest first, with the visits it had in
        each place."""
        store = _require_store()
        rows = store.trap_locations(node_id)
        starts = [row.since for row in rows]
        visits = [0] * len(rows)
        if rows:
            reads = [
                e for e in store.reads_between(since_epoch=rows[0].since) if e.node_id == node_id
            ]
            for visit in group_visits(_readings(reads)):
                index = bisect.bisect_right(starts, visit.start) - 1
                if index >= 0:
                    visits[index] += 1
        located = [
            {
                **_location_json(row, rows[i + 1].since if i + 1 < len(rows) else None),
                "visits": visits[i],
            }
            for i, row in enumerate(rows)
        ]
        return {"locations": located[::-1]}

    @app.put("/api/traps/{node_id}/location")
    def correct_trap_location(node_id: int, body: LocationRequest) -> dict[str, Any]:
        """The "Corregir" button: fixes where the trap is now, without
        starting a new place. A trap with no location yet gets its first, from its first
        message on."""
        store = _require_store()
        _checked_coordinates(body)
        fields = body.model_dump(include={"place", "lat", "lon", "alt"})
        rows = store.trap_locations(node_id)
        if rows:
            store.update_trap_location(rows[-1].id, fields)
        else:
            store.add_trap_location(node_id, _first_epoch(store, node_id), **fields)
        _sync_place(store, node_id)
        app.state.broadcaster.publish({"type": "traps_changed"})
        return trap_locations(node_id)

    @app.post("/api/traps/{node_id}/locations")
    def move_trap(node_id: int, body: LocationRequest) -> dict[str, Any]:
        """The "Mover la trampa" button: the place it was ends and a new one
        starts at ``since`` (now when not given)."""
        store = _require_store()
        _checked_coordinates(body)
        since = _local_epoch(body.since) if body.since else now().timestamp()
        rows = store.trap_locations(node_id)
        if rows and since <= rows[-1].since:
            raise HTTPException(
                status_code=422,
                detail="La fecha tiene que ser después de la llegada al lugar donde está ahora.",
            )
        if since > now().timestamp() + 300:
            raise HTTPException(status_code=422, detail="La fecha no puede ser futura.")
        store.add_trap_location(
            node_id, since, **body.model_dump(include={"place", "lat", "lon", "alt"})
        )
        _sync_place(store, node_id)
        app.state.broadcaster.publish({"type": "traps_changed"})
        return trap_locations(node_id)

    @app.patch("/api/traps/{node_id}/locations/{location_id}")
    def edit_trap_location(node_id: int, location_id: int, body: LocationRequest) -> dict[str, Any]:
        """Fix a past location: its place, coordinates or when it started,
        always between the location before it and the one after."""
        store = _require_store()
        _checked_coordinates(body)
        rows = store.trap_locations(node_id)
        index = next((i for i, row in enumerate(rows) if row.id == location_id), None)
        if index is None:
            raise HTTPException(status_code=404, detail="Esa ubicación no es de esta trampa.")
        fields: dict[str, object] = body.model_dump(
            include={"place", "lat", "lon", "alt"}, exclude_unset=True
        )
        if body.since:
            since = _local_epoch(body.since)
            after = rows[index - 1].since if index > 0 else None
            before = rows[index + 1].since if index + 1 < len(rows) else None
            if (after is not None and since <= after) or (before is not None and since >= before):
                raise HTTPException(
                    status_code=422,
                    detail="La fecha tiene que quedar entre la ubicación anterior y la siguiente.",
                )
            fields["since"] = since
        store.update_trap_location(location_id, fields)
        _sync_place(store, node_id)
        app.state.broadcaster.publish({"type": "traps_changed"})
        return trap_locations(node_id)

    # msg_ids for CALIBRATE, echoed back in CALIBRATION. Random start: an
    # answer to the previous run's msg_id is also refused by its age.
    calibrate_ids = itertools.count(random.randrange(1, 0xF000))
    calibrate_ids_lock = threading.Lock()

    @app.post("/api/traps/{node_id}/calibration")
    def calibrate_trap(node_id: int, body: CalibrationRequest) -> dict[str, Any]:
        """One calibration step, sent over the radio and answered by the trap
        (CALIBRATE/CALIBRATION, docs/protocol/messages.md). Waits for the
        answer, resending, so the page shows what the trap did, not what was
        asked."""
        store = _require_store()
        gateway = app.state.gateway
        if gateway is None:
            raise HTTPException(status_code=503, detail="No hay gateway conectada a la estación.")
        angle = released = armed = 0
        if body.action == "move":
            if body.angle is None:
                raise HTTPException(status_code=422, detail="Falta el ángulo.")
            angle = body.angle
        elif body.action == "save":
            if body.released is None or body.armed is None:
                raise HTTPException(
                    status_code=422, detail="Faltan los ángulos de suelto y armado."
                )
            if abs(body.released - body.armed) < payloads.CALIBRATION_MIN_TRAVEL_DEG:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "Suelto y armado deben diferir en al menos "
                        f"{payloads.CALIBRATION_MIN_TRAVEL_DEG}°."
                    ),
                )
            released, armed = body.released, body.armed

        with calibrate_ids_lock:
            msg_id = next(calibrate_ids) % 0xFFFF + 1
        raw = frames.encode(
            frames.Frame(
                msg_type=payloads.CALIBRATE,
                node_id=node_id,
                msg_id=msg_id,
                payload=payloads.encode_calibrate(
                    action=_CALIBRATE_ACTIONS[body.action],
                    angle=angle,
                    released=released,
                    armed=armed,
                ),
            )
        )
        sent_at = time.time() - 1.0  # tolerate the station and store clocks a second apart
        answer: StoredEvent | None = None
        for _ in range(_CALIBRATE_ATTEMPTS):
            if not gateway.write_frame(raw):
                raise HTTPException(status_code=503, detail="La gateway no está conectada.")
            deadline = time.monotonic() + _CALIBRATE_WAIT_S
            while answer is None and time.monotonic() < deadline:
                answer = store.calibration_answer(node_id, msg_id, since_epoch=sent_at)
                if answer is None:
                    time.sleep(_CALIBRATE_POLL_S)
            if answer is not None:
                break
        if answer is None:
            raise HTTPException(
                status_code=504,
                detail=(
                    "La trampa no respondió. Revisa que esté prendida y al alcance de la "
                    "gateway. Si su firmware es anterior al 5 de diciembre, calibra por USB."
                ),
            )
        app.state.broadcaster.publish({"type": "traps_changed", "node_id": node_id})
        result = answer.fields.get("result")
        if result != payloads.CALIBRATION_OK:
            raise HTTPException(
                status_code=422,
                detail=f"La trampa no lo aceptó: {event_log.calibration_refusal(result)}.",
            )
        return _calibration_view(store, node_id)

    @app.post("/api/specimens")
    def add_specimen(body: NewSpecimenRequest) -> dict[str, Any]:
        store = _require_store()
        tag = parse_tag(body.pit)
        if tag is None:
            raise HTTPException(status_code=422, detail="El PIT no es válido.")
        fields = {
            key: value
            for key, value in body.model_dump(exclude={"pit", "of_interest"}).items()
            if value is not None
        }
        with app.state.registry_lock:
            if body.of_interest:
                _check_list_limit(store, {tag: InterestRequest(all_traps=True)})
            store.register_specimens({tag: fields})
            if body.of_interest:
                store.set_interest(tag, all_traps=True, node_ids=[])
                _push_changed_targets(store, app.state.registry, app.state.clock)
        app.state.broadcaster.publish({"type": "traps_changed"})
        return _specimen_to_json(next(r for r in store.specimens() if r.tag == tag))

    @app.put("/api/specimens/{tag_hex}/interest")
    def set_interest(tag_hex: str, body: InterestRequest) -> dict[str, Any]:
        store = _require_store()
        tag = _tag_from_path(tag_hex)
        with app.state.registry_lock:
            _check_list_limit(store, {tag: body})
            if not store.set_interest(tag, all_traps=body.all_traps, node_ids=body.node_ids):
                raise HTTPException(status_code=404, detail="unknown specimen")
            _push_changed_targets(store, app.state.registry, app.state.clock)
        app.state.broadcaster.publish({"type": "traps_changed"})
        return _specimen_to_json(next(r for r in store.specimens() if r.tag == tag))

    @app.post("/api/specimens/interest")
    def set_interest_for_many(body: BulkInterestRequest) -> dict[str, Any]:
        store = _require_store()
        tags = [_tag_from_path(tag) for tag in body.tags]
        with app.state.registry_lock:
            _check_list_limit(store, {tag: body for tag in tags})
            for tag in tags:
                store.set_interest(tag, all_traps=body.all_traps, node_ids=body.node_ids)
            _push_changed_targets(store, app.state.registry, app.state.clock)
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {"updated": len(tags)}

    @app.post("/api/specimens/interest/change")
    def change_interest(body: InterestChangeRequest) -> dict[str, Any]:
        """Mark or unmark many subjects for one trap or all, by tag or by
        whatever the operator typed. Says what it could not find."""
        store = _require_store()
        rows = {row.tag: row for row in store.specimens()}
        by_band: dict[str, list[bytes]] = {}
        by_code: dict[str, list[bytes]] = {}
        for listed in rows.values():
            if listed.band_number:
                by_band.setdefault(listed.band_number.strip().lower(), []).append(listed.tag)
            if listed.cicg_id and not listed.replaced:
                by_code.setdefault(listed.cicg_id.strip().lower(), []).append(listed.tag)

        tags: list[bytes] = [_tag_from_path(tag) for tag in body.tags]
        missing: list[str] = []
        ambiguous: list[str] = []
        for entry in body.entries:
            text = entry.strip()
            if not text:
                continue
            tag = parse_tag(text)
            if tag is not None and (tag in rows or body.action == "add"):
                tags.append(tag)
                continue
            worn = by_code.get(text.lower())
            if worn:
                # A CICG code is the bird: every tag it wears now.
                tags.extend(worn)
                continue
            matches = by_band.get(text.lower(), [])
            if len(matches) == 1:
                tags.append(matches[0])
            elif matches:
                ambiguous.append(text)
            else:
                missing.append(text)

        with app.state.registry_lock:
            known_traps = {trap.node_id for trap in app.state.registry.traps()}
            changes: dict[bytes, InterestRequest] = {}
            unchanged = 0
            for tag in dict.fromkeys(tags):
                row = rows.get(tag)
                change = _changed_interest(row, body.action, body.node_id, known_traps)
                current = (bool(row and row.of_interest), sorted(row.trap_ids) if row else [])
                if (change.all_traps, sorted(change.node_ids)) == current:
                    unchanged += 1
                    continue
                changes[tag] = change
            _check_list_limit(store, changes)
            created = [tag for tag in changes if tag not in rows]
            if created:
                store.register_specimens({tag: {} for tag in created})
            for tag, change in changes.items():
                store.set_interest(tag, all_traps=change.all_traps, node_ids=change.node_ids)
            _push_changed_targets(store, app.state.registry, app.state.clock)
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {
            "changed": len(changes),
            # So the page can offer "Deshacer": each tag goes back to where it was.
            "changed_tags": [tag.hex().upper() for tag in changes],
            "unchanged": unchanged,
            "created": [to_biomark(tag) for tag in created],
            "missing": missing,
            "ambiguous": ambiguous,
        }

    @app.post("/api/specimens/import")
    async def import_specimens(request: Request, filename: str = "lista.xlsx") -> dict[str, Any]:
        """The file arrives as the raw request body, so the station needs no
        multipart dependency for this one upload."""
        store = _require_store()
        data = await request.body()
        if len(data) > _MAX_IMPORT_BYTES:
            raise HTTPException(status_code=413, detail="El archivo es demasiado grande.")
        table = await asyncio.to_thread(read_specimens, filename, data)
        created, updated = await asyncio.to_thread(
            store.register_specimens,
            table.specimens,
            {tag: list(days.values()) for tag, days in table.captures.items()},
            table.replaced,
        )
        await asyncio.to_thread(
            store.record_import,
            {
                "epoch": now().timestamp(),
                "filename": filename,
                "sheet": table.sheet,
                "tags": len(table.specimens),
                "individuals": len(
                    {
                        (f.get("cicg_id") or tag.hex()).strip().lower()
                        for tag, f in table.specimens.items()
                    }
                ),
                "warnings": len(table.warnings),
            },
        )
        app.state.broadcaster.publish({"type": "traps_changed"})
        return {
            "sheet": table.sheet,
            "created": created,
            "updated": updated,
            "dated": len(table.captures),
            "replaced": len(table.replaced or ()),
            "without_tag": table.without_tag,
            "errors": table.errors[:50],
            "error_count": len(table.errors),
            "warnings": table.warnings[:50],
            "warning_count": len(table.warnings),
        }

    def _visit_to_json(
        visit: Visit, specimens: Mapping[bytes, SpecimenRow], at: float
    ) -> dict[str, Any]:
        return {
            "node_id": visit.node_id,
            "tag": visit.tag.hex().upper(),
            "biomark": to_biomark(visit.tag),
            **_subject_fields(specimens.get(visit.tag)),
            "start_epoch": visit.start,
            "duration_s": visit.duration,
            "reads": visit.reads,
            "clock_trusted": visit.clock_trusted,
            "open": at - visit.end <= DEFAULT_GAP_SECONDS,
        }

    @app.get("/api/visits")
    def visits(
        node_id: int | None = None,
        tag: str | None = None,
        days: int = 1,
        limit: int = 300,
        individual: str | None = None,
    ) -> dict[str, Any]:
        """``individual`` (a CICG code, BioMark or tag) is every tag the bird wore."""
        store = app.state.store
        if store is None:
            return {"visits": [], "gap_seconds": DEFAULT_GAP_SECONDS}
        since = _start_of_today() - (max(days, 1) - 1) * 86400
        readings = _readings(store.reads_between(since_epoch=since))
        rows = store.specimens()
        specimens = {row.tag: row for row in rows}
        grouped = group_visits(readings)
        if node_id is not None:
            grouped = [v for v in grouped if v.node_id == node_id]
        if tag is not None:
            wanted_tag = _tag_from_path(tag)
            grouped = [v for v in grouped if v.tag == wanted_tag]
        if individual is not None:
            found = resolve_individual(individual, rows)
            worn = {r.tag for r in bird_rows(found, rows)} if found is not None else set()
            grouped = [v for v in grouped if v.tag in worn]
        at = now().timestamp()
        return {
            "visits": [_visit_to_json(v, specimens, at) for v in grouped[:limit]],
            "gap_seconds": DEFAULT_GAP_SECONDS,
        }

    @app.get("/api/visits/summary")
    def visits_summary(node_id: int | None = None, days: int = 1) -> dict[str, Any]:
        store = app.state.store
        since = _start_of_today() - (max(days, 1) - 1) * 86400
        first_day = _local_day(since) if days <= _LONGEST_DRAWN_PERIOD_DAYS else None
        if store is None:
            return visit_summary([], {}, first_day=first_day)
        grouped = group_visits(_readings(store.reads_between(since_epoch=since)))
        if node_id is not None:
            grouped = [v for v in grouped if v.node_id == node_id]
        specimens = {row.tag: row for row in store.specimens()}
        return visit_summary(grouped, specimens, first_day=first_day)

    def _individual_page(ident: str) -> dict[str, Any]:
        store = _require_store()
        rows = store.specimens()
        row = resolve_individual(ident, rows)
        if row is None:
            raise HTTPException(status_code=404, detail="unknown specimen")
        worn = bird_rows(row, rows)
        tags = {r.tag for r in worn}
        visits = group_visits(_readings(store.reads_of(tags)))
        released = [c for c in store.captures() if c.tag in tags]
        page = specimen_detail(row, worn, store.capture_records(tags), visits, released)
        page["opened"] = ident
        return page

    @app.get("/api/individuals/{ident}/detail")
    def individual_page(ident: str) -> dict[str, Any]:
        """One bird by its CICG code, a BioMark or a tag in hex."""
        return _individual_page(ident)

    @app.get("/api/specimens/{tag_hex}/detail")
    def specimen_page(tag_hex: str) -> dict[str, Any]:
        return _individual_page(_tag_from_path(tag_hex).hex().upper())

    @app.get("/api/captures")
    def captures() -> dict[str, Any]:
        store = app.state.store
        if store is None:
            return {"captures": []}
        specimens = {row.tag: row for row in store.specimens()}
        return {
            "captures": [
                {
                    "node_id": row.node_id,
                    "biomark": to_biomark(row.tag) if row.tag else None,
                    **_subject_fields(specimens.get(row.tag) if row.tag else None),
                    "epoch": row.epoch,
                    "result": row.result,
                }
                for row in store.captures()
            ]
        }

    @app.get("/api/log")
    def log(kind: str = "all", node_id: int | None = None, limit: int = 100) -> dict[str, Any]:
        store = app.state.store
        if store is None:
            return {"events": []}
        if kind == "all":
            msg_types = event_log.LOGGED_MSG_TYPES
        elif kind in event_log.KIND_MSG_TYPES:
            msg_types = event_log.KIND_MSG_TYPES[kind]
        else:
            raise HTTPException(status_code=422, detail=f"unknown kind {kind!r}")
        specimens = {row.tag: row for row in store.specimens()}
        rows: list[dict[str, Any]] = []
        for event in store.log_events(msg_types, limit=min(limit, 500), node_id=node_id):
            who = "" if event.tag is None else _who(specimens.get(event.tag), event.tag)
            entry = event_log.describe(event.msg_type, event.fields, who)
            if entry is not None:
                rows.append(
                    {
                        "seq": event.seq,
                        "node_id": event.node_id,
                        "kind": entry.kind,
                        "text": entry.text,
                        "epoch": event.received_epoch,
                    }
                )
        return {"events": rows}

    @app.get("/api/export/reads.csv")
    def export_reads() -> Response:
        store = _require_store()
        specimens = {row.tag: row for row in store.specimens()}
        profiles = store.trap_profiles()
        numbers = {node_id: p.number for node_id, p in profiles.items()}
        locator = _locator(store)

        def rows() -> Iterable[Sequence[object]]:
            for event in store.reads_between():
                if event.tag is None:
                    continue
                row = specimens.get(event.tag)
                known = row is not None and row.registered
                epoch = event.node_epoch if event.node_epoch is not None else event.received_epoch
                place, lat, lon, alt = locator.at(event.node_id, epoch)
                yield (
                    _local_iso(epoch),
                    _utc_iso(epoch),
                    "si" if event.node_epoch is not None else "no",
                    trap_code(event.node_id),
                    numbers.get(event.node_id) or "",
                    place,
                    _coordinate(lat),
                    _coordinate(lon),
                    "" if alt is None else round(alt),
                    to_biomark(event.tag),
                    event.tag.hex().upper(),
                    "registrado" if known else "lectura desconocida",
                    (row.species or "") if row and known else "",
                    (row.species_code or "") if row and known else "",
                    (row.sex or "") if row and known else "",
                    (row.age or "") if row and known else "",
                    (row.band_number or "") if row and known else "",
                    (row.cicg_id or "") if row and known else "",
                    ("no" if row.replaced else "si") if row and known else "",
                )

        stamp = now().astimezone().strftime("%Y%m%d-%H%M")
        return _csv_response(
            f"lecturas-cicg-{stamp}.csv",
            (
                "fecha_hora_local",
                "fecha_hora_utc",
                "hora_confiable",
                "trampa",
                "numero_trampa",
                "lugar",
                "latitud",
                "longitud",
                "altitud_m",
                "biomark",
                "tag_hex",
                "clasificacion",
                "especie",
                "codigo_especie",
                "sexo",
                "edad",
                "anillo",
                "codigo_cicg",
                "tag_en_uso",
            ),
            rows(),
        )

    @app.get("/api/export/visits.csv")
    def export_visits() -> Response:
        store = _require_store()
        specimens = {row.tag: row for row in store.specimens()}
        profiles = store.trap_profiles()
        numbers = {node_id: p.number for node_id, p in profiles.items()}
        locator = _locator(store)

        def rows() -> Iterable[Sequence[object]]:
            for visit in group_visits(_readings(store.reads_between())):
                row = specimens.get(visit.tag)
                known = row is not None and row.registered
                place, lat, lon, alt = locator.at(visit.node_id, visit.start)
                yield (
                    _local_iso(visit.start),
                    round(visit.duration, 1),
                    visit.reads,
                    "si" if visit.clock_trusted else "no",
                    trap_code(visit.node_id),
                    numbers.get(visit.node_id) or "",
                    place,
                    _coordinate(lat),
                    _coordinate(lon),
                    "" if alt is None else round(alt),
                    to_biomark(visit.tag),
                    "registrado" if known else "lectura desconocida",
                    (row.species or "") if row and known else "",
                    (row.cicg_id or "") if row and known else "",
                    ("no" if row.replaced else "si") if row and known else "",
                )

        stamp = now().astimezone().strftime("%Y%m%d-%H%M")
        return _csv_response(
            f"visitas-cicg-{stamp}.csv",
            (
                "inicio_local",
                "duracion_s",
                "lecturas",
                "hora_confiable",
                "trampa",
                "numero_trampa",
                "lugar",
                "latitud",
                "longitud",
                "altitud_m",
                "biomark",
                "clasificacion",
                "especie",
                "codigo_cicg",
                "tag_en_uso",
            ),
            rows(),
        )

    @app.post("/api/export")
    def export(body: ExportRequest) -> dict[str, Any]:
        # 11.10: `export_station()` (slice 11) was fully built and tested
        # with nothing calling it. `store` is `None` exactly when
        # `create_app` was never given one (every pre-slice-12 test, and
        # any deployment started with `--no-gateway` but no `--db-path`
        # either) -- a clear 503 beats a crash or a silent no-op.
        if app.state.store is None:
            raise HTTPException(status_code=503, detail="no store configured for this station")
        folder = export_station(app.state.store, body.dest_root, now=now())
        return {"folder": str(folder)}

    @app.get("/api/events")
    async def events() -> StreamingResponse:
        queue = app.state.broadcaster.subscribe()

        async def stream() -> AsyncIterator[bytes]:
            try:
                yield b": connected\n\n"
                while True:
                    try:
                        payload = await asyncio.wait_for(queue.get(), timeout=20)
                    except TimeoutError:
                        yield b": keepalive\n\n"  # keeps proxies and phones from hanging up
                        continue
                    yield f"data: {payload}\n\n".encode()
            finally:
                app.state.broadcaster.unsubscribe(queue)

        return StreamingResponse(stream(), media_type="text/event-stream")

    def _gateway_json(gateway: SerialGateway) -> dict[str, Any]:
        config = gateway.config
        state = gateway.link_state
        return {
            "enabled": True,
            "configured": AUTO_DEVICE if config.auto else config.explicit_path,
            "connected": state.connected,
            "device": state.device,
            "last_error": state.last_error,
            "ports": [
                {"device": device, "description": description, "usb": usb}
                for device, description, usb in gateway.available_ports()
            ],
        }

    @app.get("/api/gateway")
    def gateway_port() -> dict[str, Any]:
        """Which port the gateway is on, and every port it could be on."""
        gateway = app.state.gateway
        if not isinstance(gateway, SerialGateway):
            return {
                "enabled": False,
                "configured": None,
                "connected": False,
                "device": None,
                "last_error": None,
                "ports": [],
            }
        return _gateway_json(gateway)

    @app.put("/api/gateway")
    def set_gateway_port(body: GatewayPortRequest) -> dict[str, Any]:
        """The operator picks the gateway's port; it is tried at once and
        remembered for the next start (unless ``--serial-device`` is given
        then, which still wins)."""
        gateway = app.state.gateway
        if not isinstance(gateway, SerialGateway):
            raise HTTPException(
                status_code=409, detail="La estación arrancó sin gateway (--no-gateway)."
            )
        device = body.device.strip()
        if not device:
            raise HTTPException(status_code=422, detail="Elige un puerto.")
        gateway.reconfigure(device_config_for(device))
        try:
            update_settings(app.state.settings_path, serial_device=device)
        except OSError as exc:
            raise HTTPException(
                status_code=500, detail=f"Se usa el puerto, pero no se pudo guardar: {exc}"
            ) from exc
        app.state.broadcaster.publish({"type": "traps_changed"})
        return _gateway_json(gateway)

    # --- firmware over USB (adapters/firmware_update.py) -------------------------

    def _firmware() -> FirmwareUpdater:
        updater: FirmwareUpdater | None = app.state.firmware
        if updater is None:
            raise HTTPException(status_code=503, detail="La estación arrancó sin base de datos.")
        return updater

    def _firmware_view(updater: FirmwareUpdater, catalog: dict[str, Any]) -> dict[str, Any]:
        gateway, known = updater.gateway_port()
        return {
            **catalog,
            "job": updater.job_view(),
            "gateway_device": gateway,
            "gateway_known": known,
        }

    @app.get("/api/firmware")
    def firmware_overview() -> dict[str, Any]:
        """The firmware the station can install, and the update under way."""
        updater = _firmware()
        return _firmware_view(updater, updater.catalog.view())

    @app.post("/api/firmware/check")
    async def firmware_check() -> dict[str, Any]:
        """Look at GitHub now for newer firmware (and download it)."""
        updater = _firmware()
        catalog = await asyncio.to_thread(updater.catalog.check)
        return _firmware_view(updater, catalog)

    @app.post("/api/firmware/upload")
    async def firmware_upload(request: Request) -> dict[str, Any]:
        """A firmware .zip the operator picked, as the raw request body."""
        updater = _firmware()
        data = await request.body()
        try:
            await asyncio.to_thread(updater.catalog.add_file, data)
        except fw.FirmwareError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _firmware_view(updater, updater.catalog.view())

    @app.get("/api/firmware/ports")
    def firmware_ports() -> dict[str, Any]:
        return _firmware().ports()

    def _board_trap(node_id: int) -> dict[str, Any] | None:
        store = app.state.store
        profile = store.trap_profiles().get(node_id) if store is not None else None
        with app.state.registry_lock:
            try:
                trap = app.state.registry.trap(node_id)
            except KeyError:
                trap = None
        if profile is None and trap is None:
            return None
        return {
            "node_id": node_id,
            "number": profile.number if profile else None,
            "name": profile.name if profile else None,
            "capture_supported": trap.capture_supported if trap else None,
        }

    @app.post("/api/firmware/probe")
    async def firmware_probe(body: FirmwareProbeRequest) -> dict[str, Any]:
        """Who is plugged in on this port: resets it into its bootloader,
        reads its MAC, partition table and firmware, and restarts it."""
        updater = _firmware()
        try:
            board = await asyncio.to_thread(updater.probe, body.device)
        except fw.FirmwareError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FlasherError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        view = board.view()
        view["trap"] = _board_trap(board.node_id)
        return view

    @app.post("/api/firmware/update", status_code=202)
    def firmware_update(body: FirmwareUpdateRequest) -> dict[str, Any]:
        """Start writing a firmware: one at a time, followed on /api/firmware/job."""
        updater = _firmware()
        try:
            mac = fw.parse_mac(body.mac) if body.mac else None
            job = updater.start(
                device=body.device, file=body.file, expect_mac=mac, unknown_ok=body.unknown_ok
            )
        except fw.FirmwareError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return job.view()

    @app.get("/api/firmware/job")
    def firmware_job() -> dict[str, Any] | None:
        return _firmware().job_view()

    def _backup_root(store: Store) -> Path:
        return store.path.resolve().parent / "respaldos"

    @app.get("/api/station")
    def station_info() -> dict[str, Any]:
        """What the Estación page shows about this copy and its data."""
        store = app.state.store
        return {
            "version": __version__,
            "updates": app.state.updates is not None,
            "db_path": str(store.path.resolve()) if store is not None else None,
            "backup_folder": str(_backup_root(store)) if store is not None else None,
            "last_import": store.last_import() if store is not None else None,
            "clock_trust": app.state.clock.trust().value,
            "windows": sys.platform == "win32",
        }

    @app.post("/api/backup")
    def backup() -> dict[str, Any]:
        """A full copy of the station's data (the database, its CSV and a
        README) in the data folder's ``respaldos``, one folder per copy."""
        store = _require_store()
        folder = export_station(store, _backup_root(store), now=now())
        return {"folder": str(folder)}

    @app.post("/api/update/check")
    def check_updates() -> dict[str, Any]:
        """The "Buscar actualizaciones" button: ask GitHub now."""
        checker = app.state.updates
        if checker is None:
            return {"enabled": False, "available": False}
        status: dict[str, Any] = checker.check_now()
        return status

    @app.get("/api/update")
    def update_status() -> dict[str, Any]:
        """Whether a newer release exists; the first call of the day asks
        GitHub in the background, so this never waits on the network."""
        checker = app.state.updates
        if checker is None:
            return {"enabled": False, "available": False}
        status: dict[str, Any] = checker.status()
        return status

    @app.post("/api/update")
    def start_update() -> dict[str, Any]:
        """The "Actualizar" button of an installed copy."""
        checker = app.state.updates
        if checker is None:
            raise HTTPException(status_code=409, detail="Esta copia no se actualiza sola.")
        try:
            status: dict[str, Any] = checker.start_update()
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return status

    @app.get("/favicon.png", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(_STATIC_DIR / "favicon.png", media_type="image/png")

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return _INDEX_HTML

    return app
