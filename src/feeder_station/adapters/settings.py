"""Station settings that must survive a restart: which serial port the
gateway is on (chosen in the interface), and what the station has learned
about its gateway on its own -- the USB port it was last heard on
(adapters/serial_gateway.PortIdentity) and the MAC of every board that has
been its gateway (adapters/firmware_update.py, when it updates one) -- so
the Firmware screen never takes the gateway for a trap.

Kept in a small JSON file next to the database (``campo.db`` ->
``campo.settings.json``), so a station's settings travel with its data and
two databases on one machine never share them. A missing or unreadable file
is the defaults, never an error: the station must start either way.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

# The gateway thread and an update's thread can both learn something at
# once; one read-modify-write at a time.
_LOCK = threading.Lock()
# Enough for a spare gateway or two; the oldest goes first.
MAX_GATEWAY_MACS = 4


@dataclass(frozen=True)
class StationSettings:
    # A device path (/dev/ttyUSB0, COM3) or "auto"; None: never chosen.
    serial_device: str | None = None
    # PortIdentity.as_dict() of the port the gateway was last heard on.
    gateway_port: dict[str, Any] | None = None
    # "aa:bb:cc:dd:ee:ff" of each board that has been this station's
    # gateway, newest last.
    gateway_macs: tuple[str, ...] = ()


def settings_path_for(db_path: str) -> Path | None:
    """Where the settings for the database at ``db_path`` live, or None for
    a database that is not a plain file (SQLite's ``:memory:``)."""
    if db_path == ":memory:" or db_path.startswith("file:"):
        return None
    path = Path(db_path)
    return path.with_name(path.stem + ".settings.json")


def load_settings(path: Path | None) -> StationSettings:
    if path is None:
        return StationSettings()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return StationSettings()
    if not isinstance(raw, dict):
        return StationSettings()
    device = raw.get("serial_device")
    port = raw.get("gateway_port")
    macs = raw.get("gateway_macs")
    return StationSettings(
        serial_device=device if isinstance(device, str) and device else None,
        gateway_port=port if isinstance(port, dict) else None,
        gateway_macs=tuple(
            mac for mac in (macs if isinstance(macs, list) else []) if isinstance(mac, str)
        )[-MAX_GATEWAY_MACS:],
    )


def save_settings(path: Path | None, settings: StationSettings) -> None:
    """Written to a temporary file and renamed over the old one, so a power
    cut mid-write leaves either the old settings or the new, never half."""
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(asdict(settings), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def update_settings(path: Path | None, **changes: Any) -> StationSettings:
    """Change some settings and keep the rest as they are on disk."""
    with _LOCK:
        settings = replace(load_settings(path), **changes)
        save_settings(path, settings)
        return settings


def remember_gateway_mac(path: Path | None, mac: str) -> StationSettings:
    with _LOCK:
        current = load_settings(path)
        macs = tuple(m for m in current.gateway_macs if m != mac) + (mac,)
        settings = replace(current, gateway_macs=macs[-MAX_GATEWAY_MACS:])
        save_settings(path, settings)
        return settings
