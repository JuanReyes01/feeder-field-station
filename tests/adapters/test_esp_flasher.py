"""The esptool wrapper, with esptool's own functions replaced: no board here,
but every call the wrapper makes goes through esptool's real module and
signatures, so an esptool release that renames or drops one fails here, not
in the field."""

from __future__ import annotations

import inspect
from typing import Any

import pytest
from esptool import cmds

from feeder_station.adapters import esp_flasher


class _Port:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _Esp:
    CHIP_NAME = "ESP32"

    def __init__(self) -> None:
        self._port = _Port()

    def read_mac(self) -> tuple[int, ...]:
        return (0xA8, 0x42, 0xE3, 0x11, 0x9A, 0xB4)


@pytest.fixture
def fake_esptool(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    calls: dict[str, Any] = {"writes": [], "resets": []}
    esp = _Esp()

    def detect_chip(port: str, baud: int, connect_mode: str) -> _Esp:
        calls["detect"] = (port, baud, connect_mode)
        return esp

    def read_flash(target: _Esp, address: int, size: int, output: str | None = None) -> bytes:
        from esptool.logger import log

        log.progress_bar(size, size)
        return b"\xab" * size

    def write_flash(target: _Esp, addr_data: list[tuple[int, bytes]], **kwargs: Any) -> None:
        calls["writes"].append((addr_data, kwargs))

    monkeypatch.setattr(cmds, "detect_chip", detect_chip)
    monkeypatch.setattr(cmds, "run_stub", lambda target: target)
    monkeypatch.setattr(cmds, "attach_flash", lambda target: None)
    monkeypatch.setattr(cmds, "detect_flash_size", lambda target: "2MB")
    monkeypatch.setattr(cmds, "read_flash", read_flash)
    monkeypatch.setattr(cmds, "write_flash", write_flash)
    monkeypatch.setattr(cmds, "reset_chip", lambda target, mode: calls["resets"].append(mode))
    calls["esp"] = esp
    return calls


def test_the_esptool_functions_used_still_take_these_arguments() -> None:
    assert {"port", "baud", "connect_mode"} <= set(inspect.signature(cmds.detect_chip).parameters)
    assert {"address", "size", "output"} <= set(inspect.signature(cmds.read_flash).parameters)
    params = inspect.signature(cmds.write_flash).parameters
    assert {"addr_data", "flash_freq", "flash_mode", "flash_size"} <= set(params)
    assert "reset_mode" in inspect.signature(cmds.reset_chip).parameters
    for name in ("run_stub", "attach_flash", "detect_flash_size"):
        assert callable(getattr(cmds, name))


def test_a_session_reads_writes_and_resets_through_esptool(fake_esptool: dict[str, Any]) -> None:
    from esp_pylib.logger import EspLog

    before = EspLog.instance
    session = esp_flasher.EsptoolSession("/dev/ttyUSB1", 115200)
    assert fake_esptool["detect"] == ("/dev/ttyUSB1", 115200, "default-reset")
    assert (session.chip, session.mac, session.flash_size) == (
        "ESP32",
        bytes.fromhex("a842e3119ab4"),
        2 * 1024 * 1024,
    )
    seen: list[tuple[int, int]] = []
    assert session.read(0x9000, 16, lambda done, total: seen.append((done, total))) == b"\xab" * 16
    assert seen == [(16, 16)]
    progress: list[tuple[int, int]] = []
    session.write(
        [(0x1000, b"a" * 10), (0x8000, b"b" * 30)],
        lambda done, total: progress.append((done, total)),
    )
    writes = fake_esptool["writes"]
    assert [addr_data for addr_data, _ in writes] == [[(0x1000, b"a" * 10)], [(0x8000, b"b" * 30)]]
    for _addr_data, kwargs in writes:
        assert kwargs == {
            "flash_freq": "keep",
            "flash_mode": "keep",
            "flash_size": "keep",
            "compress": True,
        }
    assert progress[-1] == (40, 40)
    session.reset()
    assert fake_esptool["resets"] == ["hard-reset"]
    session.close()
    assert fake_esptool["esp"]._port.closed
    assert EspLog.instance is before  # esptool's own logger is back


def test_a_board_that_does_not_answer_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    def detect_chip(port: str, baud: int, connect_mode: str) -> None:
        raise OSError("Failed to connect to ESP32: No serial data received.")

    monkeypatch.setattr(cmds, "detect_chip", detect_chip)
    with pytest.raises(esp_flasher.FlasherError, match="modo de programación"):
        esp_flasher.EsptoolSession("/dev/ttyUSB1", 115200)
    # The lock is free again: a second attempt is not stuck.
    with pytest.raises(esp_flasher.FlasherError):
        esp_flasher.EsptoolSession("/dev/ttyUSB1", 115200)


def test_only_usb_ports_are_listed() -> None:
    class _Listed:
        def __init__(self, device: str, vid: int | None) -> None:
            self.device, self.vid, self.pid = device, vid, 0x7523 if vid else None
            self.description = "USB Serial" if vid else "ttyS0"
            self.serial_number = None

    ports = esp_flasher.usb_ports(
        lambda: [_Listed("/dev/ttyS0", None), _Listed("/dev/ttyUSB1", 0x1A86)]
    )  # type: ignore[arg-type,list-item]
    assert [port["device"] for port in ports] == ["/dev/ttyUSB1"]
