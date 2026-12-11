"""The serial transport to the ESP32 USB-CDC modem (S5, S11).

Pure COBS framing lives in ``domain/serial_framing.py``; everything that can
fail against a real device — device resolution, the reconnect loop, and link
state — lives here (design.md section 4, DD9).

**Device resolution, in order, and re-run on every reconnect attempt, never
cached across one:** a replugged USB-CDC device is not guaranteed to come
back under the same ``/dev/ttyUSBn`` name.

1. An explicit configured path.
2. ``/dev/serial/by-id/*`` matching a configured substring.
3. VID:PID through ``serial.tools.list_ports``.
4. Automatic: the one USB serial port there is, on any OS (``COM3`` on
   Windows). With several, the one that matches the gateway the station
   last heard (:class:`PortIdentity`, kept in the settings next to the
   database); otherwise nothing is guessed at: the link stays down and
   ``last_error`` says which ports it saw.
5. Nothing matched: the link is down. The gateway never pretends otherwise.

**Remembering the gateway.** The first frame that arrives on a newly opened
port proves it is the gateway's: its USB identity (VID:PID, serial number,
the USB socket it is plugged into) is remembered then (``on_identity``), and
:meth:`SerialGateway.known_port` uses it to say which port is the gateway
even while the link is down -- so the Firmware screen never takes the
gateway for a trap (adapters/firmware_update.py).

**Reconnect.** A ``SerialException`` on open, read, or write closes the port,
marks the link down, and backs off: 1, 2, 4, 8, 16, 30 seconds, capped at 30.
``sleep`` and ``open_port`` are both injected (DD9's own reasoning: the
blocking read is pyserial's supported shape, not ``pyserial-asyncio`` or
``loop.add_reader``), so the whole state machine runs in milliseconds under
test instead of real seconds.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import serial
import serial.tools.list_ports

from feeder_station.domain.serial_framing import DELIMITER, FrameStream, cobs_encode

logger = logging.getLogger(__name__)

# exploration.md and messages.md do not pin a baud rate for the ESP32's
# USB-CDC link; a virtual COM port ignores it in practice, but pyserial's API
# still requires a value. Documented assumption, same spirit as
# domain/payloads.py's own unpinned-width notes.
DEFAULT_BAUDRATE = 115_200

# design.md section 4: "sleep 1, 2, 4, 8, 16, 30... seconds capped at 30".
# Index past the end of this tuple reuses its last element, which is the cap.
BACKOFF_SCHEDULE_S: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)


class SerialPort(Protocol):
    """The subset of pyserial's ``Serial`` the gateway actually uses."""

    def read(self, size: int) -> bytes: ...
    def write(self, data: bytes) -> int | None: ...
    def close(self) -> None: ...


class ListedPort(Protocol):
    """The subset of ``serial.tools.list_ports_common.ListPortInfo`` used
    here. ``serial_number`` and ``location`` are read with ``getattr``: a
    port listed without them is simply not recognised by them."""

    device: str
    vid: int | None
    pid: int | None


# A serial number this short is a USB chip's default, shared by every board
# that carries it (a CP2102 says "0001"): it does not tell two boards apart.
_MIN_UNIQUE_SERIAL = 6


def _unique_serial(serial_number: str | None) -> bool:
    return serial_number is not None and len(serial_number.strip()) >= _MIN_UNIQUE_SERIAL


@dataclass(frozen=True)
class PortIdentity:
    """How to know the gateway's USB port again, whatever name the OS gives
    it next time: the USB chip (VID:PID) plus either a serial number that
    is the board's own, or the USB socket it is plugged into (``location``,
    e.g. ``1-2:1.0``; the same socket and the same kind of chip). A chip
    default serial such as a CP2102's "0001" does not count on its own."""

    vid: int
    pid: int | None
    serial_number: str | None = None
    location: str | None = None
    device: str | None = None  # where it was last seen, for the operator

    def matches(self, port: ListedPort) -> bool:
        if port.vid != self.vid or port.pid != self.pid:
            return False
        serial_number = getattr(port, "serial_number", None)
        if _unique_serial(self.serial_number) and serial_number == self.serial_number:
            return True
        location = getattr(port, "location", None)
        return self.location is not None and location == self.location

    def as_dict(self) -> dict[str, Any]:
        return {
            "vid": self.vid,
            "pid": self.pid,
            "serial_number": self.serial_number,
            "location": self.location,
            "device": self.device,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> PortIdentity | None:
        """None for anything that is not one (a settings file from an older
        station, or edited by hand)."""
        if not isinstance(raw, Mapping):
            return None
        vid, pid = raw.get("vid"), raw.get("pid")
        if not isinstance(vid, int) or not (pid is None or isinstance(pid, int)):
            return None

        def text(key: str) -> str | None:
            value = raw.get(key)
            return value if isinstance(value, str) and value else None

        return cls(vid, pid, text("serial_number"), text("location"), text("device"))

    @classmethod
    def of(cls, port: ListedPort) -> PortIdentity | None:
        if port.vid is None:
            return None
        return cls(
            port.vid,
            port.pid,
            getattr(port, "serial_number", None) or None,
            getattr(port, "location", None) or None,
            port.device,
        )

    def recognisable(self) -> bool:
        """Whether this identity can tell the port apart at all."""
        return _unique_serial(self.serial_number) or self.location is not None


@dataclass(frozen=True)
class DeviceConfig:
    """What the operator told the station about finding its own radio.

    Every field is optional; an all-``None`` config resolves to nothing, and
    the gateway reports the link as down (step 4) rather than guessing.
    """

    explicit_path: str | None = None
    by_id_substring: str | None = None
    vid: int | None = None
    pid: int | None = None
    # Step 4: take the only USB serial port, if there is exactly one.
    auto: bool = False


def _default_by_id_entries(
    by_id_dir: Path = Path("/dev/serial/by-id"),
) -> list[tuple[str, str]]:
    """List ``(symlink name, resolved target)`` pairs under ``by_id_dir``.

    An empty list — never an exception — when the directory does not exist,
    which is the normal case on a machine with no USB-serial device attached
    at all.
    """
    if not by_id_dir.is_dir():
        return []
    entries: list[tuple[str, str]] = []
    for entry in sorted(by_id_dir.iterdir()):
        try:
            target = str(entry.resolve())
        except OSError:
            continue
        entries.append((entry.name, target))
    return entries


def _default_list_ports() -> list[ListedPort]:
    return list(serial.tools.list_ports.comports())


def resolve_device(
    config: DeviceConfig,
    *,
    by_id_entries: Callable[[], Iterable[tuple[str, str]]] = _default_by_id_entries,
    list_ports: Callable[[], Iterable[ListedPort]] = _default_list_ports,
    remembered: PortIdentity | None = None,
) -> str | None:
    """The 4-step device-resolution order, evaluated fresh every call.

    Returns the resolved device path, or ``None`` when nothing matches
    (step 4 — the link is down). ``remembered`` only decides between
    several USB ports in automatic mode.
    """
    if config.explicit_path is not None:
        return config.explicit_path

    if config.by_id_substring is not None:
        for name, target in by_id_entries():
            if config.by_id_substring in name:
                return target

    if config.vid is not None and config.pid is not None:
        for port in list_ports():
            if port.vid == config.vid and port.pid == config.pid:
                return port.device

    if config.auto:
        listed = [port for port in list_ports() if port.vid is not None]
        if len(listed) == 1:
            return listed[0].device
        return remembered_port(remembered, listed)

    return None


def remembered_port(remembered: PortIdentity | None, listed: Iterable[ListedPort]) -> str | None:
    """The one listed port that is the remembered gateway, or None when none
    is, or when more than one could be (two boards with the same chip in
    sockets the station cannot tell apart)."""
    if remembered is None:
        return None
    matches = sorted(port.device for port in listed if remembered.matches(port))
    return matches[0] if len(matches) == 1 else None


AUTO_DEVICE = "auto"


def device_config_for(serial_device: str | None) -> DeviceConfig:
    """``--serial-device`` or the interface's port choice: a path wins
    outright; ``auto`` (or nothing) asks for the only USB serial port."""
    if serial_device is None or serial_device == AUTO_DEVICE:
        return DeviceConfig(auto=True)
    return DeviceConfig(explicit_path=serial_device)


def usb_serial_ports(list_ports: Callable[[], Iterable[ListedPort]]) -> list[str]:
    """Device names of the serial ports that sit on USB -- the only kind a
    gateway can be. A port with no VID is a built-in UART or a Bluetooth
    one, never the gateway."""
    return sorted(port.device for port in list_ports() if port.vid is not None)


def open_failure_reason(device: str, exc: serial.SerialException) -> str:
    """Why ``device`` would not open, in words an operator can act on; the
    original error stays at the end for whoever has to dig further."""
    text = str(exc)
    code = getattr(exc, "errno", None)
    if code == 2 or "FileNotFoundError" in text:
        hint = f"el puerto {device} no existe: ¿está conectada la gateway?"
    elif code == 16 or "busy" in text.lower():
        hint = f"el puerto {device} está ocupado por otro programa (¿un monitor serial abierto?)"
    elif code == 13 or "PermissionError" in text:
        hint = (
            f"sin permiso para abrir {device}: en Windows suele ser otro programa usándolo; "
            "en Linux, agrega tu usuario al grupo dialout"
        )
    else:
        return text
    return f"{hint} ({text})"


def unresolved_reason(config: DeviceConfig, list_ports: Callable[[], Iterable[ListedPort]]) -> str:
    """What the operator should be told when :func:`resolve_device` finds
    nothing. Spanish where an operator of the executable reads it."""
    if not config.auto:
        return "no serial device matched the configured resolution rules"
    candidates = usb_serial_ports(list_ports)
    if not candidates:
        return "no hay ningún puerto USB: conecta la gateway"
    shown = ", ".join(candidates)
    return (
        f"hay varios puertos USB ({shown}) y la estación no reconoce la gateway entre "
        "ellos: elige su puerto en Estación › Gateway, o deja conectada solo la gateway"
    )


def _default_open_port(device: str) -> SerialPort:
    return serial.Serial(device, baudrate=DEFAULT_BAUDRATE, timeout=1.0)


@dataclass(frozen=True)
class LinkState:
    """Everything /health and the UI need to show about the radio link.

    Never partial: a caller reads one consistent snapshot rather than
    several fields that could have changed between reads.
    """

    connected: bool
    device: str | None
    since: float | None
    frames_in: int
    frames_out: int
    decode_errors: int
    # WARNING C (sdd-verify field-station-p4 batch 1): a payload-level
    # decode failure (adapters/ingest.py), kept separate from the
    # COBS-level `decode_errors` above so the two causes stay
    # distinguishable in /health.
    payload_errors: int
    last_error: str | None


class SerialGateway:
    """Owns the one open serial port, its reconnect loop, and its link state.

    ``open_port`` and ``sleep`` are both injected so the reconnect/backoff
    state machine can be driven in a test without a real device or a real
    clock (design.md section 4).
    """

    def __init__(
        self,
        config: DeviceConfig,
        *,
        open_port: Callable[[str], SerialPort] = _default_open_port,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] = time.time,
        by_id_entries: Callable[[], Iterable[tuple[str, str]]] = _default_by_id_entries,
        list_ports: Callable[[], Iterable[ListedPort]] = _default_list_ports,
        remembered: PortIdentity | None = None,
        on_identity: Callable[[PortIdentity], None] | None = None,
    ) -> None:
        self._config = config
        self._open_port = open_port
        # The default backoff sleep wakes early when reconfigure() is called,
        # so a newly chosen port is tried at once, not after up to 30 s.
        self._wake = threading.Event()
        self._sleep = sleep if sleep is not None else self._interruptible_sleep
        self._config_lock = threading.Lock()
        self._pending_config: DeviceConfig | None = None
        self._clock = clock
        self._by_id_entries = by_id_entries
        self._list_ports = list_ports

        self._port: SerialPort | None = None
        self._frame_stream = FrameStream()
        self._device: str | None = None
        self._since: float | None = None
        self._frames_in = 0
        self._frames_out = 0
        self._payload_errors = 0
        self._last_error: str | None = None
        # design.md section 7's concurrency table, "Serial writes" row: one
        # lock around `port.write()` -- slice 12 is the first slice that
        # ever gives this gateway two callers (the gateway thread's own ACK
        # writes and the scheduler thread's GET_BACKLOG/command writes); a
        # queue was rejected there for the same reason it is not the answer
        # here either (it would turn "sent after the commit" into "queued
        # after the commit"). Only `write_frame` needs this: reads happen on
        # the gateway thread alone.
        self._write_lock = threading.Lock()
        # Set while something else needs the port (the gateway's own
        # firmware update, adapters/firmware_update.py): the port stays
        # closed, with this as the reason, until resume().
        self._suspended: str | None = None
        self._released = threading.Event()
        # The port it was on when suspend() closed it: still the gateway's.
        self._suspended_device: str | None = None
        # The gateway's USB identity, as last proven by a frame arriving
        # (module docstring). ``_heard``: a frame arrived since this port
        # was opened.
        self._remembered = remembered
        self._on_identity = on_identity
        self._heard = False

    @property
    def config(self) -> DeviceConfig:
        """How this gateway was told to find its radio, including a change
        the gateway thread has not picked up yet."""
        with self._config_lock:
            return self._pending_config or self._config

    def reconfigure(self, config: DeviceConfig) -> None:
        """Point the gateway at another port, from the interface. Safe from
        any thread: the gateway thread applies it on its next read (within
        the port's 1 s read timeout), or at once while it is waiting to
        reconnect."""
        with self._config_lock:
            self._pending_config = config
        self._wake.set()

    def available_ports(self) -> list[tuple[str, str, bool]]:
        """Every serial port the OS lists: device, description, and whether
        it is on USB (the only kind a gateway can be)."""
        return [
            (port.device, str(getattr(port, "description", "") or ""), port.vid is not None)
            for port in sorted(self._list_ports(), key=lambda listed: listed.device)
        ]

    def suspend(self, reason: str, *, timeout: float = 5.0) -> bool:
        """Close the port and keep it closed until :meth:`resume`, so another
        program can open it. Safe from any thread: the gateway thread
        closes it within its 1 s read timeout. True once it is closed."""
        self._released.clear()
        with self._config_lock:
            if self._suspended is None:
                self._suspended_device = self._device
            self._suspended = reason
        self._wake.set()
        return self._released.wait(timeout)

    def resume(self) -> None:
        with self._config_lock:
            self._suspended = None
            self._suspended_device = None
        self._last_error = None
        self._wake.set()

    @property
    def remembered(self) -> PortIdentity | None:
        return self._remembered

    @property
    def heard(self) -> bool:
        """A frame has arrived since the open port was opened: it really is
        the gateway's (automatic mode opens the only USB port there is,
        which can be a trap's while the gateway is unplugged)."""
        return self._port is not None and self._heard

    def known_port(self) -> tuple[str | None, bool]:
        """Which port is the gateway's, connected or not, and whether the
        station can tell at all. ``(None, True)``: it knows the gateway is
        not plugged in. ``(None, False)``: the link is down and nothing says
        which of the ports it is (automatic mode, with nothing remembered
        that matches) -- any of them could be the gateway."""
        if self._port is not None and self._device is not None:
            return self._device, True
        with self._config_lock:
            if self._suspended is not None and self._suspended_device is not None:
                return self._suspended_device, True
            config = self._pending_config or self._config
        if not config.auto:
            return (
                resolve_device(
                    config, by_id_entries=self._by_id_entries, list_ports=self._list_ports
                ),
                True,
            )
        listed = [port for port in self._list_ports() if port.vid is not None]
        found = remembered_port(self._remembered, listed)
        if found is not None:
            return found, True
        return None, not listed

    @property
    def suspended(self) -> str | None:
        return self._suspended

    def _hold_if_suspended(self) -> bool:
        """On the gateway thread: close the port while suspended."""
        if self._suspended is None:
            return False
        if self._port is not None or not self._released.is_set():
            self._disconnect(self._suspended)
            self._released.set()
        self._last_error = self._suspended
        return True

    def _apply_pending_config(self) -> bool:
        with self._config_lock:
            pending = self._pending_config
            self._pending_config = None
        if pending is None:
            return False
        self._config = pending
        self._disconnect(None)
        self._last_error = None
        return True

    def _interruptible_sleep(self, seconds: float) -> None:
        self._wake.wait(seconds)
        self._wake.clear()

    @property
    def link_state(self) -> LinkState:
        return LinkState(
            connected=self._port is not None,
            device=self._device,
            since=self._since,
            frames_in=self._frames_in,
            frames_out=self._frames_out,
            decode_errors=self._frame_stream.decode_errors,
            payload_errors=self._payload_errors,
            last_error=self._last_error,
        )

    def record_payload_error(self) -> None:
        """WARNING C: called by ``adapters/ingest.py::ingest_frame`` on a
        payload-level decode failure (see :class:`LinkState`).
        """
        self._payload_errors += 1

    def resolve(self) -> str | None:
        """Run the 4-step resolution fresh — never cache it across calls."""
        return resolve_device(
            self._config,
            by_id_entries=self._by_id_entries,
            list_ports=self._list_ports,
            remembered=self._remembered,
        )

    def _remember_port(self) -> None:
        """A frame arrived on this port: it is the gateway's. Remember how
        to recognise it, and say so if that changed."""
        self._heard = True
        device = self._device
        if device is None:
            return
        try:
            listed = list(self._list_ports())
        except Exception:  # listing ports must never take the link down
            logger.debug("could not list serial ports", exc_info=True)
            return
        found = next((port for port in listed if _same_port(port.device, device)), None)
        identity = PortIdentity.of(found) if found is not None else None
        if identity is None or not identity.recognisable() or identity == self._remembered:
            return
        self._remembered = identity
        if self._on_identity is not None:
            try:
                self._on_identity(identity)
            except Exception:  # a settings file that will not save is not a link error
                logger.warning("could not save the gateway's port", exc_info=True)

    def connect_once(self) -> bool:
        """Resolve and open the port exactly once. No sleep, no retry."""
        device = self.resolve()
        if device is None:
            self._disconnect(unresolved_reason(self._config, self._list_ports))
            return False
        try:
            port = self._open_port(device)
        except serial.SerialException as exc:
            self._disconnect(open_failure_reason(device, exc))
            return False

        self._port = port
        self._device = device
        self._since = self._clock()
        self._last_error = None
        self._heard = False
        return True

    def _disconnect(self, error: str | None) -> None:
        if self._port is not None:
            try:
                self._port.close()
            except serial.SerialException:
                pass
        self._port = None
        self._device = None
        self._since = None
        if error is not None:
            self._last_error = error

    def ensure_connected(self, *, stop: Callable[[], bool] = lambda: False) -> bool:
        """Block, retrying with capped exponential backoff, until connected.

        Returns ``False`` only when ``stop()`` becomes true before a
        connection succeeds — by default this call retries forever, exactly
        as a long-running gateway thread should.
        """
        if self._port is not None:
            return True

        attempt = 0
        while not stop():
            if self._apply_pending_config():
                attempt = 0
            if self._hold_if_suspended():
                self._sleep(1.0)
                attempt = 0
                continue
            if self.connect_once():
                return True
            delay = BACKOFF_SCHEDULE_S[min(attempt, len(BACKOFF_SCHEDULE_S) - 1)]
            self._sleep(delay)
            attempt += 1
        return False

    def read_frames(self, *, size: int = 4096) -> list[bytes]:
        """Read up to ``size`` bytes and return whatever frames they complete.

        A ``SerialException`` here is exactly what design.md's reconnect
        rule is about: close, mark down, and let the caller's next
        ``ensure_connected()`` re-resolve and retry. Nothing is raised
        upward — the link going down is reported through ``link_state``,
        never as an exception the ingest loop must catch.
        """
        if self._apply_pending_config():
            return []
        if self._hold_if_suspended():
            return []
        if self._port is None:
            return []
        try:
            chunk = self._port.read(size)
        except serial.SerialException as exc:
            self._disconnect(str(exc))
            return []
        if not chunk:
            return []
        blocks = self._frame_stream.feed(chunk)
        self._frames_in += len(blocks)
        if blocks and not self._heard:
            self._remember_port()
        return blocks

    def write_frame(self, raw_frame: bytes) -> bool:
        """COBS-encode and write one frame. ``False`` when nothing is connected
        or the write itself drops the link — never raises.

        Holds ``self._write_lock`` for the whole call: two threads writing
        to the same port at once could interleave their bytes into one
        corrupt block on the wire, which no amount of COBS framing on the
        receiving end could recover from.
        """
        with self._write_lock:
            if self._port is None:
                return False
            block = cobs_encode(raw_frame) + bytes([DELIMITER])
            try:
                self._port.write(block)
            except serial.SerialException as exc:
                self._disconnect(str(exc))
                return False
            self._frames_out += 1
            return True

    def close(self) -> None:
        """Close the port, if any, without recording it as a link error."""
        self._disconnect(None)


def _same_port(one: str, other: str) -> bool:
    """``/dev/serial/by-id/...`` and the ``/dev/ttyUSB0`` it points to are
    the same port."""
    if one == other:
        return True
    try:
        return Path(one).resolve() == Path(other).resolve()
    except OSError:
        return False
