"""Updating a trap's or the gateway's firmware from the station, over USB.

Two parts:

- :class:`FirmwareCatalog` -- the firmware the station can install: the
  newest release of each kind on GitHub (feeder-node-firmware, public, so
  no token), downloaded once into ``<data folder>/firmware`` and kept there
  so it also works without internet, plus any .zip the operator gives it.
  Firmware and station are versioned apart; a package names the oldest
  station that understands it (``min_station``) and a newer one is skipped
  with a note rather than offered.
- :class:`FirmwareUpdater` -- one update at a time, in its own thread:
  connect, check it is the board the operator chose, read the board's
  memory (every data partition: calibration, capture mode, the list of
  interest) into a backup, write the three images, read the memory again
  and compare it byte for byte with the backup (writing the backup back if
  anything differs), restart the board, and wait to hear from it by radio.
  domain/firmware.py decides what may be written; this module only does it.

The gateway's own port is the station's radio link: updating the gateway
closes the link for the duration (``SerialGateway.suspend``) and opens it
again after.

Trap firmware never goes onto the gateway, nor gateway firmware onto a trap.
Which port is the gateway's comes from ``SerialGateway.known_port`` (the
open link, the configured port, or the USB port it was last heard on), and
what each board is from the board itself (domain/firmware.board_kind: its
firmware's header, a MAC this station has updated as its gateway, or a
trap's data in its NVS). When the station cannot tell which port is the
gateway, the Firmware screen recognises nothing on its own.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from feeder_station.adapters.esp_flasher import Connect, FlasherError, FlashSession, usb_ports
from feeder_station.domain import firmware as fw
from feeder_station.domain.versions import is_prerelease, parse_version

logger = logging.getLogger(__name__)

FIRMWARE_REPO = "JuanReyes01/feeder-node-firmware"
FIRMWARE_RELEASES_URL = f"https://api.github.com/repos/{FIRMWARE_REPO}/releases?per_page=20"
STATE_FILE = "catalogo.json"
# How far back the catalog looks for a package this station understands.
MAX_RELEASES_TRIED = 5
RADIO_WAIT_S = 90.0
GATEWAY_WAIT_S = 30.0


# --- the catalog ---------------------------------------------------------------------


@dataclass(frozen=True)
class CachedPackage:
    file: str
    package: fw.FirmwarePackage
    source: str  # "github" or "archivo"
    sha256: str
    release_url: str | None

    def view(self, station_version: str) -> dict[str, Any]:
        package = self.package
        return {
            "file": self.file,
            "kind": package.kind,
            "version": package.version,
            "min_station": package.min_station or None,
            "compatible": package.runs_on(station_version),
            "source": self.source,
            "release_url": self.release_url,
            "env": package.env,
            "app_version": package.app.version if package.app else None,
            "built": package.app.built if package.app else None,
        }


def _version_sort_key(version: str) -> tuple[int, Any]:
    key = parse_version(version)
    return (1, key) if key is not None else (0, version)


class FirmwareCatalog:
    """Every external effect (GitHub, the clock) is injected, so tests run
    it with no network."""

    def __init__(
        self,
        directory: Path,
        *,
        station_version: str,
        fetch: Callable[[], list[dict[str, Any]]],
        download: Callable[[str, Path], None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._dir = directory
        self._station = station_version
        self._fetch = fetch
        self._download = download
        self._clock = clock
        self._lock = threading.Lock()
        self._parsed: dict[str, tuple[float, int, CachedPackage | None]] = {}

    @property
    def directory(self) -> Path:
        return self._dir

    # -- state kept next to the packages --

    def _state(self) -> dict[str, Any]:
        try:
            data = json.loads((self._dir / STATE_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self, state: Mapping[str, Any]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        target = self._dir / STATE_FILE
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        temporary.replace(target)

    # -- what is on disk --

    def packages(self) -> list[CachedPackage]:
        """Every package in the folder, newest version first."""
        sources = self._state().get("sources", {})
        found: list[CachedPackage] = []
        if not self._dir.is_dir():
            return found
        for path in sorted(self._dir.glob("*.zip")):
            try:
                stat = path.stat()
            except OSError:
                continue
            cached = self._parsed.get(path.name)
            if cached is None or cached[:2] != (stat.st_mtime, stat.st_size):
                entry: CachedPackage | None
                try:
                    raw = path.read_bytes()
                    source = sources.get(path.name, {}) if isinstance(sources, dict) else {}
                    entry = CachedPackage(
                        file=path.name,
                        package=fw.read_package(raw),
                        source=str(source.get("source") or "archivo"),
                        sha256=hashlib.sha256(raw).hexdigest(),
                        release_url=source.get("release_url"),
                    )
                except (OSError, fw.FirmwareError) as exc:
                    logger.warning("firmware: ignoring %s: %s", path.name, exc)
                    entry = None
                cached = (stat.st_mtime, stat.st_size, entry)
                self._parsed[path.name] = cached
            if cached[2] is not None:
                found.append(cached[2])
        found.sort(key=lambda item: _version_sort_key(item.package.version), reverse=True)
        return found

    def get(self, file: str) -> CachedPackage:
        for cached in self.packages():
            if cached.file == file:
                return cached
        raise fw.FirmwareError("Ese firmware ya no está en la estación.")

    def newest(self, kind: str) -> CachedPackage | None:
        for cached in self.packages():
            if cached.package.kind == kind and cached.package.runs_on(self._station):
                return cached
        return None

    def view(self) -> dict[str, Any]:
        state = self._state()
        packages = self.packages()
        return {
            "station_version": self._station,
            "checked_at": state.get("checked_at"),
            "check_error": state.get("error"),
            "skipped": state.get("skipped", []),
            "folder": str(self._dir),
            "newest": {
                kind: (best.view(self._station) if (best := self.newest(kind)) else None)
                for kind in fw.KINDS
            },
            "packages": [cached.view(self._station) for cached in packages],
        }

    # -- adding --

    def _store(self, raw: bytes, name: str, source: str, release_url: str | None) -> CachedPackage:
        self._dir.mkdir(parents=True, exist_ok=True)
        target = self._dir / name
        temporary = target.with_suffix(".part")
        temporary.write_bytes(raw)
        temporary.replace(target)
        state = self._state()
        sources = state.get("sources")
        if not isinstance(sources, dict):
            sources = {}
        sources[name] = {"source": source, "release_url": release_url, "added": self._clock()}
        state["sources"] = sources
        self._save_state(state)
        return self.get(name)

    def add_file(self, raw: bytes) -> CachedPackage:
        """A .zip the operator chose: checked like any other, kept under the
        name a release would give it."""
        package = fw.read_package(raw)
        with self._lock:
            return self._store(raw, fw.asset_name(package.kind, package.version), "archivo", None)

    def check(self) -> dict[str, Any]:
        """Look at GitHub for the newest firmware of each kind this station
        understands, and download it unless it is already here."""
        with self._lock:
            state = self._state()
            try:
                releases = self._fetch()
                skipped = self._take_newest(releases)
            except (OSError, ValueError) as exc:
                state = self._state()
                state["error"] = f"No se pudo consultar GitHub: {exc}"
                state["checked_at"] = self._clock()
                self._save_state(state)
                return self.view()
            state = self._state()
            state["error"] = None
            state["skipped"] = skipped
            state["checked_at"] = self._clock()
            self._save_state(state)
        return self.view()

    def _take_newest(self, releases: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        allow_pre = is_prerelease(self._station)
        usable: list[tuple[Any, Mapping[str, Any]]] = []
        for release in releases:
            if release.get("draft") or (release.get("prerelease") and not allow_pre):
                continue
            key = parse_version(str(release.get("tag_name", "")))
            if key is not None:
                usable.append((key, release))
        usable.sort(key=lambda item: item[0], reverse=True)
        skipped: list[dict[str, Any]] = []
        for kind in fw.KINDS:
            tried = 0
            for _key, release in usable:
                asset = _asset_of(release, kind)
                if asset is None:
                    continue
                tried += 1
                if tried > MAX_RELEASES_TRIED:
                    break
                cached = self._fetch_asset(release, asset)
                if cached.package.runs_on(self._station):
                    break
                skipped.append(
                    {
                        "kind": kind,
                        "version": cached.package.version,
                        "min_station": cached.package.min_station,
                    }
                )
        return skipped

    def _fetch_asset(self, release: Mapping[str, Any], asset: Mapping[str, Any]) -> CachedPackage:
        name = str(asset["name"])
        digest = str(asset.get("digest") or "")
        expected = digest.removeprefix("sha256:") if digest.startswith("sha256:") else None
        existing = self._dir / name
        if existing.exists():
            for cached in self.packages():
                if cached.file == name and (expected is None or cached.sha256 == expected):
                    return cached
        self._dir.mkdir(parents=True, exist_ok=True)
        temporary = self._dir / (name + ".download")
        self._download(str(asset["browser_download_url"]), temporary)
        try:
            raw = temporary.read_bytes()
        finally:
            temporary.unlink(missing_ok=True)
        if expected is not None and hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"{name} llegó dañado (no coincide con el SHA-256 de GitHub)")
        try:
            fw.read_package(raw)
        except fw.FirmwareError as exc:
            raise ValueError(f"{name}: {exc}") from exc
        return self._store(raw, name, "github", str(release.get("html_url") or "") or None)


def _asset_of(release: Mapping[str, Any], kind: str) -> Mapping[str, Any] | None:
    for asset in release.get("assets") or []:
        if fw.kind_for_asset(str(asset.get("name", ""))) == kind:
            return asset  # type: ignore[no-any-return]
    return None


# --- the update ----------------------------------------------------------------------


class GatewayLink(Protocol):
    """What the updater needs from adapters/serial_gateway.SerialGateway."""

    def suspend(self, reason: str, *, timeout: float = 5.0) -> bool: ...

    def resume(self) -> None: ...

    @property
    def link_state(self) -> Any: ...

    def known_port(self) -> tuple[str | None, bool]: ...

    @property
    def heard(self) -> bool: ...


@dataclass
class Job:
    id: int
    kind: str
    device: str
    file: str
    version: str
    started: float
    # The operator was told the station cannot tell what this board is, and
    # went ahead (a new board, or an old one with nothing on it).
    unknown_ok: bool = False
    # Whether the port is the gateway's, as far as the station knows.
    on_gateway_port: bool = False
    node_id: int | None = None
    mac: str | None = None
    board_kind: str | None = None
    state: str = "running"  # running, done, failed
    phase: str = "Conectando con la placa"
    progress: float = 0.0
    message: str | None = None
    finished: float | None = None
    before: str | None = None
    backup: str | None = None
    # Started writing / finished writing and verified the images.
    wrote: bool = False
    written: bool = False
    restored: bool = False
    # Whether the trap could pause before and after (None: unknown).
    capture_before: bool | None = None
    capture_after: bool | None = None
    radio: str | None = None  # back, silent, None while waiting or n/a
    notes: list[str] = field(default_factory=list)
    # Its memory after the update: what was kept, and what the new
    # firmware's table added (empty until it uses it).
    kept: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "device": self.device,
            "file": self.file,
            "version": self.version,
            "started": self.started,
            "node_id": self.node_id,
            "mac": self.mac,
            "state": self.state,
            "phase": self.phase,
            "progress": round(self.progress, 3),
            "message": self.message,
            "finished": self.finished,
            "before": self.before,
            "backup": self.backup,
            "wrote": self.wrote,
            "written": self.written,
            "restored": self.restored,
            "capture_before": self.capture_before,
            "capture_after": self.capture_after,
            "radio": self.radio,
            "notes": list(self.notes),
            "board_kind": self.board_kind,
            "kept": list(self.kept),
            "added": list(self.added),
        }


# Share of the bar each step takes; writing dominates at 115200 baud.
_WEIGHTS = (
    ("connect", 0.04),
    ("backup", 0.08),
    ("write", 0.76),
    ("verify", 0.08),
    ("reset", 0.04),
)


def _span(step: str) -> tuple[float, float]:
    start = 0.0
    for name, weight in _WEIGHTS:
        if name == step:
            return start, weight
        start += weight
    raise KeyError(step)


_UNKNOWN = fw.BoardKind(None, "")


@dataclass(frozen=True)
class BoardInfo:
    device: str
    chip: str
    mac: bytes
    flash_size: int | None
    partitions: tuple[fw.Partition, ...] | None
    app: fw.AppInfo | None
    kind: fw.BoardKind = _UNKNOWN

    @property
    def node_id(self) -> int:
        return fw.node_id_from_mac(self.mac)

    def view(self) -> dict[str, Any]:
        app_part = fw.app_partition(self.partitions) if self.partitions else None
        if self.partitions is None:
            layout = "vacia"
        elif app_part is not None and app_part.offset == 0x10000:
            layout = "anterior"
        else:
            layout = "actual"
        return {
            "device": self.device,
            "chip": self.chip,
            "mac": fw.mac_text(self.mac),
            "node_id": self.node_id,
            "flash_mb": self.flash_size // (1024 * 1024) if self.flash_size else None,
            "layout": layout,
            "memory": [p.name for p in fw.memory(self.partitions)],
            "kind": self.kind.kind,
            "kind_why": self.kind.why,
            "firmware": (
                {
                    "version": self.app.version,
                    "project": self.app.project,
                    "built": self.app.built,
                    "idf": self.app.idf_version,
                }
                if self.app
                else None
            ),
        }


# Reading more than this of an NVS partition to learn its namespaces is not
# worth the time at 115200 baud (24 KB, the layouts' own size, is ~2 s).
_MAX_NVS_READ = 0x10000


def _read_board(
    session: FlashSession,
    device: str,
    *,
    gateway_macs: frozenset[bytes] = frozenset(),
    known_trap: Callable[[int], bool] = lambda node_id: False,
) -> BoardInfo:
    table_raw = session.read(fw.PARTITION_TABLE_OFFSET, fw.PARTITION_TABLE_SIZE, _ignore)
    partitions = fw.parse_partition_table(table_raw)
    app_part = fw.app_partition(partitions) if partitions else None
    app = None
    if app_part is not None:
        app = fw.parse_app_info(session.read(app_part.offset, fw.APP_HEAD_SIZE, _ignore))
    nvs = fw.default_nvs(partitions)
    namespaces = None
    if nvs is not None:
        namespaces = fw.nvs_namespaces(
            session.read(nvs.offset, min(nvs.size, _MAX_NVS_READ), _ignore)
        )
    mac = session.mac
    return BoardInfo(
        device=device,
        chip=session.chip,
        mac=mac,
        flash_size=session.flash_size,
        partitions=partitions,
        app=app,
        kind=fw.board_kind(
            app,
            namespaces,
            mac=mac,
            gateway_macs=gateway_macs,
            known_trap=known_trap(fw.node_id_from_mac(mac)),
        ),
    )


def _ignore(done: int, total: int) -> None:
    pass


class FirmwareUpdater:
    def __init__(
        self,
        *,
        catalog: FirmwareCatalog,
        connect: Connect,
        backups: Path,
        gateway: GatewayLink | None,
        trap_seen: Callable[[int], tuple[float | None, bool | None]],
        publish: Callable[[dict[str, Any]], None],
        known_trap: Callable[[int], bool] | None = None,
        gateway_macs: Callable[[], Sequence[bytes]] = lambda: (),
        remember_gateway: Callable[[bytes], None] = lambda mac: None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        list_ports: Callable[[], list[dict[str, Any]]] = usb_ports,
        run: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        self.catalog = catalog
        self._connect = connect
        self._backups = backups
        self._gateway = gateway
        self._trap_seen = trap_seen
        self._publish = publish
        # A node id the station knows as a trap (heard by radio, or set up).
        self._known_trap = known_trap or (lambda node_id: trap_seen(node_id)[0] is not None)
        self._gateway_macs = gateway_macs
        self._remember_gateway = remember_gateway
        self._clock = clock
        self._sleep = sleep
        self._list_ports = list_ports
        self._run = run or _in_thread
        self._lock = threading.Lock()
        self._job: Job | None = None
        self._next_id = 1
        self._last_publish = 0.0

    # -- what the page shows --

    def gateway_port(self) -> tuple[str | None, bool]:
        """The gateway's port, connected or not, and whether the station can
        tell which port that is (``SerialGateway.known_port``). A station
        started without a gateway has none to protect."""
        if self._gateway is None:
            return None, True
        return self._gateway.known_port()

    def gateway_device(self) -> str | None:
        return self.gateway_port()[0]

    def _link_holds(self, device: str) -> bool:
        """The station's radio link has this port open right now."""
        if self._gateway is None:
            return False
        state = self._gateway.link_state
        return bool(state.connected and state.device and _same_device(device, state.device))

    def _read(self, session: FlashSession, device: str) -> BoardInfo:
        return _read_board(
            session,
            device,
            gateway_macs=frozenset(self._gateway_macs()),
            known_trap=self._known_trap,
        )

    def busy(self) -> bool:
        job = self._job
        return job is not None and job.state == "running"

    def ports(self) -> dict[str, Any]:
        gateway, known = self.gateway_port()
        connected = bool(self._gateway is not None and self._gateway.link_state.connected)
        job = self._job
        ports = []
        for port in self._list_ports():
            port = dict(port)
            port["gateway"] = gateway is not None and _same_device(port["device"], gateway)
            port["in_use"] = bool(
                job and job.state == "running" and _same_device(job.device, port["device"])
            )
            ports.append(port)
        return {
            "gateway_device": gateway,
            # False: the link is down and nothing says which port is the
            # gateway's -- the screen must not reset any board on its own.
            "gateway_known": known,
            "gateway_connected": connected,
            "ports": ports,
        }

    def job_view(self) -> dict[str, Any] | None:
        job = self._job
        return job.view() if job else None

    # -- probing --

    def probe(self, device: str, baud: int = 115200) -> BoardInfo:
        """Who is on ``device``: resets the board into its bootloader, reads
        its MAC, partition table and app description, and restarts it."""
        if self.busy():
            raise fw.FirmwareError("Hay una actualización en curso: espera a que termine.")
        if self._link_holds(device):
            raise fw.FirmwareError(self._held_port_message())
        session = self._connect(device, baud)
        try:
            board = self._read(session, device)
            session.reset()
        finally:
            session.close()
        if board.chip != fw.CHIP:
            raise fw.FirmwareError(f"En {device} hay un {board.chip}, no un ESP32.")
        return board

    def _held_port_message(self) -> str:
        if self._gateway is not None and not self._gateway.heard:
            return (
                "La estación tiene abierto ese puerto como el de la gateway, pero no ha recibido "
                "nada por él. Si es una trampa, elige el puerto de la gateway en Estación › "
                "Gateway (o desconecta la trampa, conecta la gateway y vuelve a conectarla)."
            )
        return (
            "Ese es el puerto de la gateway de la estación: para actualizarla usa "
            "'Actualizar la gateway'."
        )

    # -- updating --

    def start(
        self, *, device: str, file: str, expect_mac: bytes | None, unknown_ok: bool = False
    ) -> Job:
        cached = self.catalog.get(file)
        package = cached.package
        gateway = self.gateway_device()
        on_gateway_port = gateway is not None and _same_device(device, gateway)
        if package.kind == fw.TRAP and self._link_holds(device):
            raise fw.FirmwareError(
                "Ese es el puerto de la gateway: el firmware de trampa no se escribe ahí."
                if self._gateway is None or self._gateway.heard
                else self._held_port_message()
            )
        if package.kind == fw.TRAP and expect_mac is None:
            raise fw.FirmwareError("Primero hay que reconocer la placa conectada.")
        with self._lock:
            if self.busy():
                raise fw.FirmwareError("Hay una actualización en curso: espera a que termine.")
            job = Job(
                id=self._next_id,
                kind=package.kind,
                device=device,
                file=cached.file,
                version=package.version,
                started=self._clock(),
                unknown_ok=unknown_ok,
                on_gateway_port=on_gateway_port,
            )
            self._next_id += 1
            self._job = job
        self._emit(force=True)
        self._run(lambda: self._update(job, package, expect_mac))
        return job

    def _emit(self, *, force: bool = False) -> None:
        now = self._clock()
        if not force and now - self._last_publish < 0.4:
            return
        self._last_publish = now
        self._publish({"type": "firmware_job"})

    def _set(self, job: Job, step: str, fraction: float, phase: str | None = None) -> None:
        start, weight = _span(step)
        job.progress = start + weight * max(0.0, min(1.0, fraction))
        if phase is not None:
            job.phase = phase
            self._emit(force=True)
        else:
            self._emit()

    def _update(
        self,
        job: Job,
        package: fw.FirmwarePackage,
        expect_mac: bytes | None,
    ) -> None:
        suspended = False
        session: FlashSession | None = None
        on_gateway_port = job.on_gateway_port
        try:
            if self._gateway is not None and (
                on_gateway_port or not self._gateway.link_state.connected
            ):
                # The gateway's own port, or a link that is down and could
                # otherwise grab this one: either way, hands off until done.
                reason = (
                    "Actualizando el firmware de la gateway"
                    if package.kind == fw.GATEWAY
                    else "En pausa mientras se actualiza una trampa por USB"
                )
                suspended = True
                if not self._gateway.suspend(reason) and on_gateway_port:
                    raise fw.FirmwareError("La estación no pudo soltar el puerto de la gateway.")
            self._set(job, "connect", 0.0, "Conectando con la placa")
            session = self._connect(job.device, package.baud)
            if session.chip != package.chip:
                raise fw.FirmwareError(f"En {job.device} hay un {session.chip}, no un ESP32.")
            if expect_mac is not None and session.mac != expect_mac:
                raise fw.FirmwareError(
                    f"La placa en {job.device} ya no es la que se reconoció "
                    f"({fw.mac_text(session.mac)}, no {fw.mac_text(expect_mac)}). "
                    "Vuelve a buscarla."
                )
            job.mac = fw.mac_text(session.mac)
            job.node_id = fw.node_id_from_mac(session.mac)
            if package.kind == fw.TRAP:
                job.capture_before = self._trap_seen(job.node_id)[1]
            board = self._read(session, job.device)
            job.before = board.app.version if board.app else None
            job.board_kind = board.kind.kind
            self._check_kind(job, package, board.kind)
            plan = fw.plan_update(package, board.partitions, session.flash_size)
            job.kept = [p.name for p in plan.keep]
            job.added = [p.name for p in plan.added]
            if plan.blank:
                job.notes.append(
                    "La placa no tenía firmware del CICG: no había memoria que guardar."
                )
            if plan.new_layout:
                job.notes.append(
                    "Firmware anterior al 7 de diciembre: la lista de interés pasa a su propia "
                    "partición en el primer arranque, sola."
                )
            self._set(job, "connect", 1.0)

            # 1. The board's memory, as it is now.
            self._set(job, "backup", 0.0, "Respaldando la memoria de la placa")
            kept = self._read_memory(job, session, plan.keep, "backup")
            job.backup = str(self._save_backup(job, package, board, kept))

            # 2. The firmware.
            self._set(job, "write", 0.0, f"Escribiendo el firmware {package.version}")
            job.wrote = True
            session.write(
                [(image.offset, image.data) for image in plan.images],
                lambda done, total: self._set(job, "write", done / total if total else 1.0),
            )
            job.written = True

            # 3. The memory again: it must be exactly what it was.
            self._set(job, "verify", 0.0, "Comprobando que la memoria quedó igual")
            after = self._read_memory(job, session, plan.keep, "verify")
            changed = [p for p in plan.keep if after[p.name] != kept[p.name]]
            if changed:
                names = ", ".join(p.name for p in changed)
                session.write([(p.offset, kept[p.name]) for p in changed], _ignore)
                again = self._read_memory(job, session, changed, "verify")
                if any(again[p.name] != kept[p.name] for p in changed):
                    raise fw.FirmwareError(
                        f"La memoria ({names}) cambió y no se pudo devolver como estaba. "
                        f"El respaldo está en {job.backup}."
                    )
                job.restored = True
                job.notes.append(f"La memoria ({names}) cambió y se devolvió desde el respaldo.")

            if package.kind == fw.GATEWAY:
                # From now on this board is known as a gateway, whatever
                # firmware it has later.
                self._remember_gateway(session.mac)

            # 4. Run it.
            self._set(job, "reset", 0.0, "Reiniciando la placa")
            session.reset()
            session.close()
            session = None
            reset_at = self._clock()
            self._set(job, "reset", 1.0)
            if suspended and self._gateway is not None:
                self._gateway.resume()
                suspended = False
            self._wait_for_radio(job, reset_at)
            job.state = "done"
            job.message = self._done_message(job, package)
        except (fw.FirmwareError, FlasherError) as exc:
            job.state = "failed"
            job.message = str(exc) + self._failure_note(job)
        except Exception as exc:  # the job must end, and say why
            logger.exception("firmware update failed")
            job.state = "failed"
            job.message = f"Error inesperado: {exc}." + self._failure_note(job)
        finally:
            if session is not None:
                session.close()
            if suspended and self._gateway is not None:
                self._gateway.resume()
            job.finished = self._clock()
            self._emit(force=True)

    @staticmethod
    def _check_kind(job: Job, package: fw.FirmwarePackage, kind: fw.BoardKind) -> None:
        """Trap firmware only on a trap, gateway firmware only on the
        gateway. A board that says nothing either way takes it only when the
        operator was told so and went ahead -- or, for the gateway's
        firmware, when it sits on the gateway's own port."""
        if kind.kind is not None and kind.kind != package.kind:
            raise fw.FirmwareError(
                f"Esta placa es {'la gateway' if kind.kind == fw.GATEWAY else 'una trampa'} "
                f"({kind.why}): no se le escribe firmware de {package.label}."
            )
        if kind.kind is not None:
            return
        if package.kind == fw.TRAP and job.on_gateway_port:
            raise fw.FirmwareError(
                f"Ese es el puerto de la gateway y la placa no dice si es una trampa ({kind.why}): "
                "no se le escribe firmware de trampa."
            )
        if package.kind == fw.GATEWAY and job.on_gateway_port:
            return
        if not job.unknown_ok:
            raise fw.FirmwareError(
                f"La estación no sabe si esta placa es una trampa o la gateway ({kind.why}). "
                "Reconócela de nuevo y confirma."
            )

    def _read_memory(
        self, job: Job, session: FlashSession, keep: Sequence[fw.Partition], step: str
    ) -> dict[str, bytes]:
        total = sum(p.size for p in keep) or 1
        done = 0
        read: dict[str, bytes] = {}
        for partition in keep:
            base = done

            def report(cur: int, of: int, base: int = base, size: int = partition.size) -> None:
                self._set(job, step, (base + (size * cur // of if of else 0)) / total)

            read[partition.name] = session.read(partition.offset, partition.size, report)
            done += partition.size
            self._set(job, step, done / total)
        return read

    def _save_backup(
        self,
        job: Job,
        package: fw.FirmwarePackage,
        board: BoardInfo,
        kept: Mapping[str, bytes],
    ) -> Path:
        stamp = datetime.fromtimestamp(self._clock(), tz=UTC).astimezone().strftime("%Y%m%d-%H%M%S")
        folder = self._backups / f"{package.kind}-{board.node_id:04X}-{stamp}"
        folder.mkdir(parents=True, exist_ok=True)
        partitions = []
        for partition in fw.memory(board.partitions):
            name = f"{partition.name}-0x{partition.offset:X}.bin"
            (folder / name).write_bytes(kept[partition.name])
            partitions.append(
                {
                    "name": partition.name,
                    "offset": partition.offset,
                    "size": partition.size,
                    "file": name,
                    "sha256": hashlib.sha256(kept[partition.name]).hexdigest(),
                }
            )
        info = {
            "mac": fw.mac_text(board.mac),
            "node_id": board.node_id,
            "port": job.device,
            "kind": package.kind,
            "firmware_before": board.app.version if board.app else None,
            "firmware_after": package.version,
            "partitions": partitions,
            "restore": (
                "Cada archivo vuelve a su dirección: esptool --chip esp32 --port <puerto> "
                "--baud 115200 write-flash <dirección> <archivo>"
            ),
        }
        (folder / "respaldo.json").write_text(
            json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return folder

    def _wait_for_radio(self, job: Job, reset_at: float) -> None:
        if job.kind == fw.TRAP and job.node_id is not None:
            job.phase = "Esperando que la trampa vuelva por radio"
            self._emit(force=True)
            deadline = reset_at + RADIO_WAIT_S
            while self._clock() < deadline:
                seen, supported = self._trap_seen(job.node_id)
                if seen is not None and seen >= reset_at:
                    job.radio = "back"
                    job.capture_after = supported
                    return
                self._sleep(1.0)
            job.radio = "silent"
        elif job.kind == fw.GATEWAY and self._gateway is not None:
            job.phase = "Esperando que la gateway vuelva"
            self._emit(force=True)
            deadline = reset_at + GATEWAY_WAIT_S
            while self._clock() < deadline:
                if self._gateway.link_state.connected:
                    job.radio = "back"
                    return
                self._sleep(1.0)
            job.radio = "silent"

    def _done_message(self, job: Job, package: fw.FirmwarePackage) -> str:
        what = f"Firmware {package.version} instalado"
        if job.kind == fw.TRAP:
            if job.radio == "back":
                paused = (
                    " Con este firmware la trampa arranca en pausa: dale Reanudar cuando esté en "
                    "su sitio."
                    if job.capture_after and not job.capture_before
                    else ""
                )
                return (
                    f"{what}; la trampa ya volvió por radio. La calibración y la lista quedaron "
                    f"como estaban.{paused}"
                )
            return (
                f"{what}, con la memoria intacta, pero la trampa no se ha oído por radio en "
                f"{int(RADIO_WAIT_S)} s. Revisa que la gateway esté conectada y la antena."
            )
        if job.radio == "back":
            return f"{what}; la gateway volvió a conectarse a la estación."
        return f"{what}, pero la estación no ha vuelto a abrir el puerto de la gateway."

    @staticmethod
    def _failure_note(job: Job) -> str:
        if not job.wrote:
            return " No se escribió nada: la placa quedó como estaba."
        if job.written:
            return " El firmware sí quedó escrito y verificado."
        return (
            " La escritura no terminó: la placa puede no arrancar hasta que se actualice de "
            "nuevo. Su memoria no está en la parte que se escribe; vuelve a intentarlo."
        )


def _in_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="feeder-station-firmware", daemon=True).start()


def _same_device(one: str, other: str) -> bool:
    if one == other:
        return True
    try:
        return Path(one).resolve() == Path(other).resolve()
    except OSError:
        return False
