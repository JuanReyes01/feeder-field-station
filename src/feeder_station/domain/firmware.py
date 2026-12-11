"""Firmware for the traps and the gateway, as the station installs it over
USB: the package format, what a board's flash says about itself, and the one
rule that matters most -- an update never touches the board's memory.

A package is the .zip the firmware repository publishes on every release
(feeder-node-firmware, tools/empaquetar_firmware.py): ``manifest.json`` plus
the three images PlatformIO builds -- bootloader, partition table and app --
each with the flash offset it goes to and its SHA-256.

"Memory" is every data partition the board has now: ``nvs`` (latch
calibration, capture mode, Wi-Fi keys and, on firmware before 7 Dec 2026,
the list of interest), ``phy_init`` and, on newer firmware, ``nvs_tgt`` (the
list of interest). :func:`plan_update` refuses a package that would write
over any of them, or whose partition table would move or resize one, so
whatever the board knows survives the update byte for byte. The station
also reads those bytes before writing and compares them after
(adapters/firmware_update.py); this module only decides.

Which kind of board is plugged in -- a trap or the gateway -- is decided
here too (:func:`board_kind`), from what the board says about itself, so a
trap's firmware never goes onto the gateway, nor the other way round.

Pure: no I/O, no clock (tests/domain/test_architecture_purity.py).
"""

from __future__ import annotations

import hashlib
import io
import itertools
import json
import struct
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from feeder_station.domain.versions import parse_version

# --- what goes where on an ESP32's flash ----------------------------------------

BOOTLOADER_OFFSET = 0x1000
PARTITION_TABLE_OFFSET = 0x8000
# ESP-IDF's partition table sector holds up to 95 entries plus the MD5 one.
PARTITION_TABLE_SIZE = 0xC00
# Enough of an app image to reach the end of its esp_app_desc_t.
APP_HEAD_SIZE = 0x100
# The firmware writes the 2 MB layout (sdkconfig.*, partitions.csv).
CHIP = "ESP32"

TRAP = "trap"
GATEWAY = "gateway"
KINDS = (TRAP, GATEWAY)
KIND_LABEL = {TRAP: "trampa", GATEWAY: "gateway"}
# Release asset names, the same ones tools/empaquetar_firmware.py writes.
ASSET_PREFIX = {TRAP: "FirmwareTrampa-", GATEWAY: "FirmwareGateway-"}
MANIFEST_NAME = "manifest.json"
MANIFEST_FORMAT = 1
MAX_PACKAGE_BYTES = 8 * 1024 * 1024

_PARTITION_MAGIC = b"\xaa\x50"
_PARTITION_MD5_MAGIC = b"\xeb\xeb"
_PARTITION_ENTRY = struct.Struct("<2sBBII16sI")
_DATA = 0x01
_APP = 0x00
_NVS_SUBTYPE = 0x02
_IMAGE_MAGIC = 0xE9
_APP_DESC_MAGIC = 0xABCD5432
_APP_DESC_AT = 0x20  # 24-byte image header + the first 8-byte segment header
_ESP32_CHIP_ID = 0x0000


class FirmwareError(Exception):
    """A package or a board the station will not go ahead with. The message
    is written for the operator."""


def asset_name(kind: str, version: str) -> str:
    return f"{ASSET_PREFIX[kind]}{version}.zip"


# --- partition table ------------------------------------------------------------


@dataclass(frozen=True)
class Partition:
    name: str
    type: int
    subtype: int
    offset: int
    size: int

    @property
    def end(self) -> int:
        return self.offset + self.size

    @property
    def is_data(self) -> bool:
        return self.type == _DATA

    @property
    def is_app(self) -> bool:
        return self.type == _APP


def parse_partition_table(raw: bytes) -> tuple[Partition, ...] | None:
    """The partitions an ESP-IDF table lists, or None when ``raw`` is not a
    table at all (erased flash reads 0xFF; a board that never ran ESP-IDF)."""
    entries: list[Partition] = []
    for at in range(0, len(raw) - _PARTITION_ENTRY.size + 1, _PARTITION_ENTRY.size):
        chunk = raw[at : at + _PARTITION_ENTRY.size]
        magic = chunk[:2]
        if magic == _PARTITION_MAGIC:
            _, ptype, subtype, offset, size, label, _flags = _PARTITION_ENTRY.unpack(chunk)
            name = label.split(b"\x00", 1)[0].decode("ascii", "replace")
            entries.append(Partition(name, ptype, subtype, offset, size))
        elif magic in (_PARTITION_MD5_MAGIC, b"\xff\xff"):
            break
        else:
            return None
    return tuple(entries) if entries else None


def app_partition(table: Sequence[Partition]) -> Partition | None:
    """Where the app the board boots lives: the factory partition (the only
    app partition this project's layouts have), else the first app one."""
    apps = [p for p in table if p.is_app]
    for partition in apps:
        if partition.name == "factory":
            return partition
    return apps[0] if apps else None


def memory(table: Sequence[Partition] | None) -> tuple[Partition, ...]:
    """Every data partition: what an update must leave exactly as it is."""
    return tuple(p for p in table or () if p.is_data)


def default_nvs(table: Sequence[Partition] | None) -> Partition | None:
    """The NVS partition every ESP-IDF app opens by default (``nvs``)."""
    for partition in table or ():
        if partition.is_data and partition.subtype == _NVS_SUBTYPE and partition.name == "nvs":
            return partition
    return None


# --- app description --------------------------------------------------------------


@dataclass(frozen=True)
class AppInfo:
    """esp_app_desc_t, at the start of every ESP-IDF app image."""

    version: str
    project: str
    built: str
    idf_version: str


def _text(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()


def parse_app_info(head: bytes) -> AppInfo | None:
    """What the first bytes of an app image say about it; None for anything
    that is not an ESP-IDF app (erased flash, another image)."""
    if len(head) < _APP_DESC_AT + 176 or head[0] != _IMAGE_MAGIC:
        return None
    (magic,) = struct.unpack_from("<I", head, _APP_DESC_AT)
    if magic != _APP_DESC_MAGIC:
        return None
    desc = head[_APP_DESC_AT:]
    date, time = _text(desc[96:112]), _text(desc[80:96])
    return AppInfo(
        version=_text(desc[16:48]),
        project=_text(desc[48:80]),
        built=f"{date} {time}".strip(),
        idf_version=_text(desc[112:144]),
    )


# --- trap or gateway ------------------------------------------------------------------

# From firmware 0.2.0-rc12 on the app's own header says which board it is
# for: feeder-node-firmware's CMakeLists.txt names the project per
# PlatformIO environment. Older firmware says just "CICG", for both.
PROJECT_NAME = {TRAP: "CICG-trampa", GATEWAY: "CICG-gateway"}
# NVS namespaces only a trap's firmware writes (apps/reader/main.c and
# components/trap_calibration): "hello" on every boot (its boot count, since
# before 0.2.0-rc11), "trapstate" the latch calibration, "targets" the list
# of interest, "capture" the capture mode. The gateway keeps nothing in NVS.
TRAP_NAMESPACES = frozenset({"hello", "trapstate", "targets", "capture"})


def kind_from_project(project: str | None) -> str | None:
    for kind, name in PROJECT_NAME.items():
        if project == name:
            return kind
    return None


# ESP-IDF's NVS layout: 4 KB pages, a 32-byte header, a 32-byte bitmap with
# two bits of state per entry, then 126 entries of 32 bytes. A namespace is
# an entry in namespace 0, of type U8, whose key is the namespace's name.
_NVS_PAGE = 4096
_NVS_BITMAP_AT = 32
_NVS_ENTRIES_AT = 64
_NVS_ENTRY = 32
_NVS_ENTRY_COUNT = 126
# Active, full, being freed: the pages that hold live entries.
_NVS_LIVE_PAGES = frozenset({0xFFFFFFFE, 0xFFFFFFFC, 0xFFFFFFF8})
_NVS_WRITTEN = 0b10
_NVS_U8 = 0x01


def nvs_namespaces(raw: bytes) -> frozenset[str]:
    """The namespaces an NVS partition's bytes hold. Anything that is not
    NVS (erased flash, other data) holds none."""
    names: set[str] = set()
    for page_at in range(0, len(raw) - _NVS_PAGE + 1, _NVS_PAGE):
        page = raw[page_at : page_at + _NVS_PAGE]
        (state,) = struct.unpack_from("<I", page, 0)
        if state not in _NVS_LIVE_PAGES:
            continue
        index = 0
        while index < _NVS_ENTRY_COUNT:
            bits = (page[_NVS_BITMAP_AT + index // 4] >> ((index % 4) * 2)) & 0b11
            at = _NVS_ENTRIES_AT + index * _NVS_ENTRY
            entry = page[at : at + _NVS_ENTRY]
            if bits != _NVS_WRITTEN:
                index += 1
                continue
            if entry[0] == 0 and entry[1] == _NVS_U8:
                key = entry[8:24].split(b"\x00", 1)[0]
                if key and all(0x20 < byte < 0x7F for byte in key):
                    names.add(key.decode("ascii"))
            index += max(1, entry[2])
    return frozenset(names)


@dataclass(frozen=True)
class BoardKind:
    """A trap, the gateway, or None when nothing on the board says; ``why``
    is the reason in the operator's words."""

    kind: str | None
    why: str


def board_kind(
    app: AppInfo | None,
    namespaces: frozenset[str] | None,
    *,
    mac: bytes,
    gateway_macs: frozenset[bytes] = frozenset(),
    known_trap: bool = False,
) -> BoardKind:
    """What the board is, from the strongest evidence it gives: the header
    of its firmware (0.2.0-rc12 on), the MAC of a board this station has
    updated as its gateway, its memory (only a trap's firmware leaves
    "hello", "trapstate", "targets" or "capture" in NVS), or a station that
    has heard it by radio as a trap."""
    from_header = kind_from_project(app.project) if app is not None else None
    if from_header is not None:
        return BoardKind(from_header, f"su firmware es el de {KIND_LABEL[from_header]}")
    if mac in gateway_macs:
        return BoardKind(GATEWAY, "es una placa que esta estación actualizó como gateway")
    if namespaces and namespaces & TRAP_NAMESPACES:
        return BoardKind(TRAP, "su memoria tiene datos de trampa")
    if known_trap:
        return BoardKind(TRAP, "la estación la ha oído por radio como trampa")
    if app is None:
        return BoardKind(None, "no tiene firmware del CICG")
    return BoardKind(
        None, "su firmware no dice si es trampa o gateway y su memoria no tiene datos de trampa"
    )


def _image_chip_id(image: bytes) -> int | None:
    if len(image) < 24 or image[0] != _IMAGE_MAGIC:
        return None
    (chip_id,) = struct.unpack_from("<H", image, 12)
    return int(chip_id)


# --- which board ---------------------------------------------------------------------


def node_id_from_mac(mac: bytes) -> int:
    """The id a trap takes from its own MAC, exactly as the firmware does
    (components/node_identity): the last two bytes, unless they fall outside
    0x0010..0xFFFE."""
    first, last = 0x0010, 0xFFFE
    node_id = (mac[4] << 8) | mac[5]
    if first <= node_id <= last:
        return node_id
    node_id = (mac[3] << 8) | mac[5]
    if first <= node_id <= last:
        return node_id
    return 0x1000 | mac[5]


def mac_text(mac: bytes) -> str:
    return ":".join(f"{byte:02x}" for byte in mac)


def parse_mac(text: str) -> bytes:
    parts = text.replace("-", ":").split(":")
    if len(parts) != 6:
        raise FirmwareError(f"MAC no válida: {text!r}.")
    try:
        return bytes(int(part, 16) for part in parts)
    except ValueError as exc:
        raise FirmwareError(f"MAC no válida: {text!r}.") from exc


# --- the package -------------------------------------------------------------------


@dataclass(frozen=True)
class FlashImage:
    name: str
    offset: int
    data: bytes

    @property
    def end(self) -> int:
        return self.offset + len(self.data)


@dataclass(frozen=True)
class FirmwarePackage:
    kind: str
    version: str
    # The oldest station that understands this firmware's messages.
    min_station: str
    chip: str
    baud: int
    env: str
    images: tuple[FlashImage, ...]
    partitions: tuple[Partition, ...]
    app: AppInfo | None

    @property
    def label(self) -> str:
        return KIND_LABEL[self.kind]

    def runs_on(self, station_version: str) -> bool:
        """Whether a station at ``station_version`` understands this
        firmware. A version either side that is not a release version (a
        bench build) does not block."""
        need, have = parse_version(self.min_station), parse_version(station_version)
        return need is None or have is None or have >= need


def _manifest(archive: zipfile.ZipFile) -> dict[str, Any]:
    try:
        raw = archive.read(MANIFEST_NAME)
    except KeyError as exc:
        raise FirmwareError("El .zip no trae manifest.json: no es un firmware del CICG.") from exc
    try:
        manifest = json.loads(raw)
    except ValueError as exc:
        raise FirmwareError("El manifest.json del firmware está dañado.") from exc
    if not isinstance(manifest, dict):
        raise FirmwareError("El manifest.json del firmware está dañado.")
    return manifest


def _required(manifest: dict[str, Any], key: str, kind: type) -> Any:
    value = manifest.get(key)
    if not isinstance(value, kind) or isinstance(value, bool):
        raise FirmwareError(f"Al manifest.json del firmware le falta '{key}'.")
    return value


def read_package(raw: bytes) -> FirmwarePackage:
    """Open and check a firmware .zip. Everything the station later writes
    comes from what this returns, so every image is checked against its
    SHA-256 and the layout against itself here."""
    if len(raw) > MAX_PACKAGE_BYTES:
        raise FirmwareError("El archivo es demasiado grande para ser un firmware.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise FirmwareError("No es un .zip válido.") from exc
    with archive:
        manifest = _manifest(archive)
        if manifest.get("format") != MANIFEST_FORMAT:
            raise FirmwareError(
                "Este firmware es de un formato más nuevo que esta estación: actualiza la estación."
            )
        kind = _required(manifest, "kind", str)
        if kind not in KINDS:
            raise FirmwareError(f"Tipo de firmware desconocido: {kind!r}.")
        chip = _required(manifest, "chip", str)
        if chip != CHIP:
            raise FirmwareError(f"Este firmware es para {chip}, no para ESP32.")
        images: list[FlashImage] = []
        files = _required(manifest, "files", list)
        for entry in files:
            if not isinstance(entry, dict):
                raise FirmwareError("El manifest.json del firmware está dañado.")
            name = _required(entry, "name", str)
            offset = _required(entry, "offset", int)
            digest = _required(entry, "sha256", str)
            try:
                data = archive.read(name)
            except KeyError as exc:
                raise FirmwareError(f"Al .zip le falta {name}.") from exc
            if hashlib.sha256(data).hexdigest() != digest.lower():
                raise FirmwareError(f"{name} no coincide con su SHA-256: el archivo está dañado.")
            images.append(FlashImage(name, offset, data))
    package_images = tuple(sorted(images, key=lambda image: image.offset))
    partitions = _check_layout(package_images)
    app = app_partition(partitions)
    app_image = next(image for image in package_images if app and image.offset == app.offset)
    app_info = parse_app_info(app_image.data[:APP_HEAD_SIZE])
    built_for = kind_from_project(app_info.project) if app_info else None
    if built_for is not None and built_for != kind:
        raise FirmwareError(
            f"El paquete dice ser firmware de {KIND_LABEL[kind]}, pero el firmware que trae es "
            f"el de {KIND_LABEL[built_for]}. No se instala."
        )
    return FirmwarePackage(
        kind=kind,
        version=_required(manifest, "version", str),
        min_station=str(manifest.get("min_station") or ""),
        chip=chip,
        baud=int(manifest.get("baud") or 115200),
        env=str(manifest.get("env") or ""),
        images=package_images,
        partitions=partitions,
        app=app_info,
    )


def _check_layout(images: Sequence[FlashImage]) -> tuple[Partition, ...]:
    """Exactly a bootloader, a partition table and one app, each where it
    belongs, none overlapping, and the app inside its own partition."""
    by_offset = {image.offset: image for image in images}
    if len(by_offset) != len(images):
        raise FirmwareError("El firmware trae dos imágenes en la misma dirección.")
    for previous, following in itertools.pairwise(images):
        if previous.end > following.offset:
            raise FirmwareError(f"{previous.name} y {following.name} se pisan.")
    bootloader = by_offset.get(BOOTLOADER_OFFSET)
    table_image = by_offset.get(PARTITION_TABLE_OFFSET)
    if bootloader is None or table_image is None:
        raise FirmwareError("Al firmware le falta el bootloader o la tabla de particiones.")
    partitions = parse_partition_table(table_image.data)
    if partitions is None:
        raise FirmwareError("La tabla de particiones del firmware está dañada.")
    app = app_partition(partitions)
    if app is None or app.offset not in by_offset:
        raise FirmwareError("El firmware no trae la app donde su tabla de particiones la pone.")
    if len(images) != 3:
        raise FirmwareError("El firmware debe traer bootloader, tabla de particiones y app.")
    app_image = by_offset[app.offset]
    if len(app_image.data) > app.size:
        raise FirmwareError("La app no cabe en su partición.")
    for image in (bootloader, app_image):
        if _image_chip_id(image.data) != _ESP32_CHIP_ID:
            raise FirmwareError(f"{image.name} no es una imagen para ESP32.")
    if table_image.end > PARTITION_TABLE_OFFSET + PARTITION_TABLE_SIZE:
        raise FirmwareError("La tabla de particiones del firmware es demasiado grande.")
    for image in images:
        for partition in memory(partitions):
            if _overlaps(image.offset, image.end, partition.offset, partition.end):
                raise FirmwareError(
                    f"El firmware escribiría {image.name} sobre la memoria '{partition.name}'."
                )
    return partitions


def _overlaps(start: int, end: int, other_start: int, other_end: int) -> bool:
    return start < other_end and other_start < end


# --- the update itself ------------------------------------------------------------------


@dataclass(frozen=True)
class UpdatePlan:
    """What the station writes, and the memory it reads before and compares
    after: the board's own data partitions, as its current table lists
    them."""

    images: tuple[FlashImage, ...]
    keep: tuple[Partition, ...]
    # Data partitions the new table adds (empty until the firmware uses them).
    added: tuple[Partition, ...]
    # The board had no partition table: nothing on it to keep.
    blank: bool
    # Older firmware with the layout from before 7 Dec 2026 (app at 0x10000):
    # the update moves the app up and the list into its own partition.
    new_layout: bool


def plan_update(
    package: FirmwarePackage, current: Sequence[Partition] | None, flash_size: int | None
) -> UpdatePlan:
    """Refuses anything that would lose what the board knows: a write over
    any data partition it has now, or a table that moves, resizes or drops
    one of them. Partitions the new table adds are fine (``nvs_tgt`` on a
    board coming from before 7 Dec 2026: the firmware formats it on its
    first boot and moves the list there itself)."""
    if flash_size is not None:
        needed = max([image.end for image in package.images] + [p.end for p in package.partitions])
        if needed > flash_size:
            raise FirmwareError(
                f"La placa tiene {flash_size // (1024 * 1024)} MB de flash y este firmware "
                "necesita más."
            )
    keep = memory(current)
    new_by_name = {p.name: p for p in package.partitions}
    for partition in keep:
        moved = new_by_name.get(partition.name)
        if moved is None or (moved.offset, moved.size, moved.type, moved.subtype) != (
            partition.offset,
            partition.size,
            partition.type,
            partition.subtype,
        ):
            raise FirmwareError(
                f"Este firmware movería la memoria '{partition.name}' de la placa: "
                "se perdería lo que tiene guardado (calibración, lista). No se instala."
            )
        for image in package.images:
            if _overlaps(image.offset, image.end, partition.offset, partition.end):
                raise FirmwareError(
                    f"El firmware escribiría {image.name} sobre la memoria '{partition.name}' "
                    "de la placa. No se instala."
                )
    current_app = app_partition(current) if current else None
    new_app = app_partition(package.partitions)
    kept_names = {p.name for p in keep}
    return UpdatePlan(
        images=package.images,
        keep=keep,
        added=tuple(p for p in memory(package.partitions) if p.name not in kept_names),
        blank=not current,
        new_layout=bool(current_app and new_app and current_app.offset != new_app.offset),
    )


def kind_for_asset(name: str) -> str | None:
    for kind, prefix in ASSET_PREFIX.items():
        if name.startswith(prefix) and name.endswith(".zip"):
            return kind
    return None


def asset_version(name: str) -> str | None:
    kind = kind_for_asset(name)
    if kind is None:
        return None
    return name[len(ASSET_PREFIX[kind]) : -len(".zip")]
