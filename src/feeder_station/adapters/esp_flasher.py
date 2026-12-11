"""Talking to an ESP32's ROM bootloader over USB, through esptool.

Only what adapters/firmware_update.py needs, behind :class:`FlashSession`,
so everything above it runs in tests against a fake board. One session is
one connection: esptool resets the board into its bootloader on connect
(the same DTR/RTS dance ``pio run -t upload`` does), and :meth:`reset`
starts the firmware again.

Writes use esptool's own defaults for an upload -- compressed, each image
checked against its MD5 after writing -- with the flash mode, frequency and
size left as the bootloader image says ("keep"), and never ``erase_all``.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from feeder_station.adapters.serial_gateway import ListedPort

logger = logging.getLogger(__name__)

# Bytes done, bytes in all.
Progress = Callable[[int, int], None]

_SIZES = {"1MB": 1, "2MB": 2, "4MB": 4, "8MB": 8, "16MB": 16, "32MB": 32, "64MB": 64, "128MB": 128}


class FlasherError(Exception):
    """The board could not be reached or did not do what was asked; the
    message is for the operator."""


class FlashSession(Protocol):
    chip: str
    mac: bytes
    flash_size: int | None

    def read(self, offset: int, size: int, progress: Progress) -> bytes: ...

    def write(self, images: Sequence[tuple[int, bytes]], progress: Progress) -> None: ...

    def reset(self) -> None: ...

    def close(self) -> None: ...


Connect = Callable[[str, int], FlashSession]


def usb_ports(list_ports: Callable[[], list[ListedPort]] | None = None) -> list[dict[str, Any]]:
    """Every serial port on USB, which is where a trap or a gateway shows up."""
    if list_ports is None:
        import serial.tools.list_ports

        listed: list[Any] = list(serial.tools.list_ports.comports())
    else:
        listed = list(list_ports())
    ports = []
    for port in sorted(listed, key=lambda item: item.device):
        if port.vid is None:
            continue
        ports.append(
            {
                "device": port.device,
                "description": str(getattr(port, "description", "") or ""),
                "vid": port.vid,
                "pid": port.pid,
                "serial_number": getattr(port, "serial_number", None),
            }
        )
    return ports


# --- esptool --------------------------------------------------------------------------

# esptool reports through one process-wide logger; a session installs its own
# for as long as it runs, and only one runs at a time.
_ESPTOOL_LOCK = threading.Lock()


def _logger_class() -> type:
    from esptool.logger import TemplateLogger

    class _Logger(TemplateLogger):  # type: ignore[misc]
        def __init__(self) -> None:
            self.progress: Callable[[int, int], None] | None = None
            self.lines: list[str] = []

        def print(self, *args: Any, **kwargs: Any) -> None:
            text = " ".join(str(arg) for arg in args).strip()
            if text:
                self.lines.append(text)
                del self.lines[:-40]

        def note(self, message: str) -> None:
            self.print(message)

        def warning(self, message: str) -> None:
            self.print(f"Aviso: {message}")

        def error(self, message: str) -> None:
            self.print(f"Error: {message}")

        def stage(self, finish: bool = False) -> None:
            pass

        def progress_bar(
            self,
            cur_iter: int,
            total_iters: int,
            prefix: str = "",
            suffix: str = "",
            bar_length: int = 30,
        ) -> None:
            if self.progress is not None:
                self.progress(cur_iter, total_iters)

        def set_verbosity(self, verbosity: str) -> None:
            pass

    return _Logger


class EsptoolSession:
    """A connection to one board through esptool's library API (5.x)."""

    def __init__(self, port: str, baud: int) -> None:
        from esp_pylib.logger import EspLog
        from esptool import cmds
        from esptool.logger import log

        self._cmds = cmds
        _ESPTOOL_LOCK.acquire()
        self._holds_lock = True
        self._previous_logger = EspLog.instance
        self._logger = _logger_class()()
        log.set_logger(self._logger)
        self._esp: Any = None
        try:
            esp = cmds.detect_chip(port, baud=baud, connect_mode="default-reset")
            esp = cmds.run_stub(esp)
            cmds.attach_flash(esp)
            self._esp = esp
            self.chip = str(esp.CHIP_NAME)
            self.mac = bytes(esp.read_mac())
            size = cmds.detect_flash_size(esp)
            self.flash_size = _SIZES[size] * 1024 * 1024 if size in _SIZES else None
        except Exception as exc:
            self.close()
            raise FlasherError(_explain(exc, port)) from exc

    @property
    def log(self) -> list[str]:
        return list(self._logger.lines)

    def read(self, offset: int, size: int, progress: Progress) -> bytes:
        self._logger.progress = progress
        try:
            data = self._cmds.read_flash(self._esp, offset, size, output=None)
        except Exception as exc:
            raise FlasherError(f"No se pudo leer la flash de la placa: {exc}") from exc
        finally:
            self._logger.progress = None
        if not isinstance(data, bytes) or len(data) != size:
            raise FlasherError("La placa devolvió una lectura incompleta.")
        return data

    def write(self, images: Sequence[tuple[int, bytes]], progress: Progress) -> None:
        total = sum(len(data) for _, data in images)
        done = 0

        def one_image(size: int) -> Progress:
            def report(cur: int, of: int) -> None:
                progress(done + (size * cur // of if of else 0), total)

            return report

        try:
            # One call per image, so the progress adds up across them.
            for offset, data in images:
                self._logger.progress = one_image(len(data))
                self._cmds.write_flash(
                    self._esp,
                    [(offset, data)],
                    flash_freq="keep",
                    flash_mode="keep",
                    flash_size="keep",
                    compress=True,
                )
                done += len(data)
                progress(done, total)
        except Exception as exc:
            raise FlasherError(f"No se pudo escribir el firmware: {exc}") from exc
        finally:
            self._logger.progress = None

    def reset(self) -> None:
        try:
            self._cmds.reset_chip(self._esp, "hard-reset")
        except Exception as exc:
            raise FlasherError(f"No se pudo reiniciar la placa: {exc}") from exc

    def close(self) -> None:
        try:
            port = getattr(self._esp, "_port", None)
            if port is not None:
                port.close()
        except OSError as exc:  # SerialException is one; closing must never raise
            logger.debug("esptool: closing the port: %s", exc)
        finally:
            if self._holds_lock:
                from esp_pylib.logger import EspLog

                self._holds_lock = False
                EspLog.instance = self._previous_logger
                _ESPTOOL_LOCK.release()


def _explain(exc: Exception, port: str) -> str:
    text = str(exc)
    lowered = text.lower()
    if "permission denied" in lowered:
        return (
            f"Sin permiso para abrir {port}. En Linux, el usuario debe estar en el grupo "
            "'dialout' (y volver a iniciar sesión)."
        )
    if "busy" in lowered or "multiple access" in lowered or "resource" in lowered:
        return f"{port} está ocupado por otro programa (un monitor serial, PlatformIO). Ciérralo."
    if "failed to connect" in lowered or "no serial data" in lowered or "timed out" in lowered:
        return (
            f"La placa en {port} no entró en modo de programación. Prueba otro cable USB "
            "(algunos solo cargan) o mantén presionado BOOT mientras se conecta."
        )
    if "could not open" in lowered or "no such file" in lowered:
        return f"No está {port}: ¿se desconectó la placa?"
    return f"No se pudo hablar con la placa en {port}: {text}"


def esptool_connect(port: str, baud: int) -> FlashSession:
    return EsptoolSession(port, baud)
