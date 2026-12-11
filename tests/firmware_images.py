"""Small but real ESP32 flash images for the firmware tests: partition tables,
app images with an esp_app_desc_t, and packages laid out exactly as
feeder-node-firmware's tools/empaquetar_firmware.py writes them."""

from __future__ import annotations

import hashlib
import io
import json
import struct
import zipfile
from collections.abc import Sequence

MB = 1024 * 1024

# Name, type, subtype, offset, size -- the two layouts the field has.
OLD_LAYOUT = (  # ESP-IDF's default single-app table: firmware up to 5 Dec 2026
    ("nvs", 1, 0x02, 0x9000, 0x6000),
    ("phy_init", 1, 0x01, 0xF000, 0x1000),
    ("factory", 0, 0x00, 0x10000, 0x100000),
)
NEW_LAYOUT = (  # partitions.csv since 7 Dec 2026
    ("nvs", 1, 0x02, 0x9000, 0x6000),
    ("phy_init", 1, 0x01, 0xF000, 0x1000),
    ("nvs_tgt", 1, 0x02, 0x10000, 0x10000),
    ("factory", 0, 0x00, 0x20000, 0x1E0000),
)


def partition_table(layout: Sequence[tuple[str, int, int, int, int]]) -> bytes:
    body = b"".join(
        struct.pack("<2sBBII16sI", b"\xaa\x50", ptype, subtype, offset, size, name.encode(), 0)
        for name, ptype, subtype, offset, size in layout
    )
    # The format's own checksum entry.
    md5 = b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(body).digest()
    raw = body + md5
    return raw + b"\xff" * (0xC00 - len(raw))


def _image_header(chip_id: int = 0) -> bytes:
    header = struct.pack("<BBBBI", 0xE9, 1, 2, 0x10, 0x40080000)
    extended = struct.pack(
        "<B3sHBHH4sB", 0xEE, b"\x00\x00\x00", chip_id, 0, 0, 0xFFFF, b"\0" * 4, 1
    )
    return header + extended


def app_image(
    version: str = "v0.2.0-rc12", *, size: int = 4096, project: str = "CICG", chip_id: int = 0
) -> bytes:
    desc = struct.pack(
        "<II8s32s32s16s16s32s32s",
        0xABCD5432,
        0,
        b"\0" * 8,
        version.encode(),
        project.encode(),
        b"21:02:00",
        b"Dec  9 2026",
        b"v6.0.1",
        b"\x11" * 32,
    )
    segment = struct.pack("<II", 0x3F400020, size)
    raw = _image_header(chip_id) + segment + desc
    return raw + bytes((index * 7) & 0xFF for index in range(size - len(raw)))


def nvs_image(namespaces: Sequence[str], size: int = 0x6000) -> bytes:
    """An NVS partition as ESP-IDF leaves it: one active page holding a
    namespace entry per name (ns 0, type U8, the name as key), and every
    other page full of a pattern that is not NVS, so a test can still tell
    each byte apart."""
    page = bytearray(b"\xff" * 4096)
    struct.pack_into("<IIB", page, 0, 0xFFFFFFFE, 0, 0xFE)
    for index, name in enumerate(namespaces):
        page[32 + index // 4] &= ~(1 << ((index % 4) * 2)) & 0xFF  # 0b11 -> 0b10: written
        entry = struct.pack(
            "<BBBBI16s8s",
            0,
            0x01,
            1,
            0xFF,
            0x12345678,
            name.encode(),
            bytes([index + 1]) + b"\xff" * 7,
        )
        page[64 + index * 32 : 64 + (index + 1) * 32] = entry
    rest = bytes(((index * 31) & 0xFF) or 1 for index in range(size - 4096))
    return bytes(page) + rest


# What a trap's NVS holds, and a gateway's (only the radio's own data).
TRAP_NAMESPACES = ("nvs.net80211", "hello", "trapstate", "targets")
GATEWAY_NAMESPACES = ("nvs.net80211",)


def bootloader_image(size: int = 0x6000) -> bytes:
    raw = _image_header() + struct.pack("<II", 0x3FFF0000, size)
    return raw + bytes((index * 13) & 0xFF for index in range(size - len(raw)))


def package_zip(
    *,
    kind: str = "trap",
    version: str = "0.2.0-rc12",
    min_station: str = "0.2.0-rc12",
    layout: Sequence[tuple[str, int, int, int, int]] = NEW_LAYOUT,
    app: bytes | None = None,
    images: Sequence[tuple[str, int, bytes]] | None = None,
    manifest_changes: dict[str, object] | None = None,
    bad_sha: str | None = None,
) -> bytes:
    app_offset = next(offset for _n, ptype, _s, offset, _z in layout if ptype == 0)
    if images is None:
        images = (
            ("bootloader.bin", 0x1000, bootloader_image()),
            ("partitions.bin", 0x8000, partition_table(layout)),
            ("firmware.bin", app_offset, app if app is not None else app_image(f"v{version}")),
        )
    manifest: dict[str, object] = {
        "format": 1,
        "kind": kind,
        "version": version,
        "min_station": min_station,
        "chip": "ESP32",
        "baud": 115200,
        "env": "trap_pcb" if kind == "trap" else "gateway",
        "files": [
            {
                "name": name,
                "offset": offset,
                "sha256": "0" * 64 if name == bad_sha else hashlib.sha256(data).hexdigest(),
            }
            for name, offset, data in images
        ],
    }
    manifest.update(manifest_changes or {})
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for name, _offset, data in images:
            archive.writestr(name, data)
    return out.getvalue()


class FakeBoard:
    """An ESP32 with 2 MB of flash, as a FlashSession: what the updater
    writes lands in ``flash``, and every call is recorded."""

    chip = "ESP32"

    def __init__(
        self,
        *,
        mac: bytes = bytes([0xA8, 0x42, 0xE3, 0x11, 0x9A, 0xB4]),
        layout: Sequence[tuple[str, int, int, int, int]] | None = OLD_LAYOUT,
        version: str = "v0.2.0-rc11",
        flash_size: int = 2 * MB,
        namespaces: Sequence[str] = TRAP_NAMESPACES,
        project: str = "CICG",
    ) -> None:
        self.mac = mac
        self.flash_size: int | None = flash_size
        self.flash = bytearray(b"\xff" * flash_size)
        self.calls: list[str] = []
        self.fail_write_after: int | None = None
        self.corrupt_on_write: tuple[int, bytes] | None = None
        self.closed = False
        if layout is not None:
            self.put(0x1000, bootloader_image())
            self.put(0x8000, partition_table(layout))
            for name, ptype, _subtype, offset, size in layout:
                if name == "nvs":
                    self.put(offset, nvs_image(namespaces, size))
                elif ptype == 1:
                    self.put(offset, bytes((index * 31 + offset) & 0xFF for index in range(size)))
                else:
                    self.put(offset, app_image(version, project=project))

    def put(self, offset: int, data: bytes) -> None:
        self.flash[offset : offset + len(data)] = data

    def read(self, offset: int, size: int, progress: object) -> bytes:
        self.calls.append(f"read {offset:#x} {size:#x}")
        callback = progress  # type: ignore[assignment]
        callback(size, size)  # type: ignore[operator]
        return bytes(self.flash[offset : offset + size])

    def write(self, images: Sequence[tuple[int, bytes]], progress: object) -> None:
        total = sum(len(data) for _, data in images)
        done = 0
        for offset, data in images:
            if self.fail_write_after is not None and done >= self.fail_write_after:
                raise OSError("se desconectó")
            self.calls.append(f"write {offset:#x} {len(data):#x}")
            self.put(offset, data)
            done += len(data)
            progress(done, total)  # type: ignore[operator]
        if self.corrupt_on_write is not None:
            offset, data = self.corrupt_on_write
            self.corrupt_on_write = None
            self.put(offset, data)

    def reset(self) -> None:
        self.calls.append("reset")

    def close(self) -> None:
        self.closed = True
        self.calls.append("close")
