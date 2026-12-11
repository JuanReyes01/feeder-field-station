"""Release versions as the project writes them: ``0.2.0``, ``v0.2.0-rc12``,
``0.2.0rc12``. Shared by the station's own update notice
(adapters/updates.py) and the firmware it offers (domain/firmware.py), which
are versioned independently but compared the same way."""

from __future__ import annotations

import re

_VERSION = re.compile(r"^v?(\d+(?:\.\d+)*)(?:[-.]?(a|b|rc)\.?(\d+))?$", re.IGNORECASE)
_STAGE = {"a": 0, "b": 1, "rc": 2}

VersionKey = tuple[tuple[int, ...], tuple[int, int]]


def parse_version(text: str) -> VersionKey | None:
    """``0.2.0`` / ``v0.2.0-rc2`` / ``0.2.0rc2`` -> a sortable key; a final
    release sorts after every pre-release of the same numbers. None when
    the text is not a version at all."""
    match = _VERSION.match(text.strip())
    if match is None:
        return None
    numbers = tuple(int(part) for part in match.group(1).split("."))
    numbers = numbers + (0,) * (3 - len(numbers)) if len(numbers) < 3 else numbers
    if match.group(2) is None:
        return numbers, (9, 0)
    return numbers, (_STAGE[match.group(2).lower()], int(match.group(3)))


def is_prerelease(version: str) -> bool:
    parsed = parse_version(version)
    return parsed is not None and parsed[1][0] != 9
