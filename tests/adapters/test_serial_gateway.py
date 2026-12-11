"""Serial gateway: device resolution, reconnect backoff, and link state.

Protocol-fake tier (DD16). Every scenario here drives a fake ``SerialPort``
implementing the ``read``/``write``/``close`` protocol and injects ``sleep``,
so the full backoff schedule (1, 2, 4, 8, 16, 30 s, capped) runs in
microseconds — a test that actually waited 30 seconds is a test nobody runs.
A "closed loopback" (design.md's own phrasing, radio-gateway spec.md) is
simulated here by the fake raising ``serial.SerialException`` on read or
open, mirroring what pyserial itself raises when a real device is unplugged
mid-operation. This tier proves the state machine — resolution order,
backoff schedule, link-state bookkeeping — not real bytes moving through a
real port; see ``test_serial_gateway_pty.py`` for that half, and its own
docstring for what even a real pty still cannot prove.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import serial

from feeder_station.adapters.serial_gateway import (
    DeviceConfig,
    PortIdentity,
    SerialGateway,
    SerialPort,
    device_config_for,
    open_failure_reason,
    resolve_device,
    unresolved_reason,
)


class _FakePort:
    """A minimal ``SerialPort`` double: bytes in, bytes out, no OS involved."""

    def __init__(self, *, to_read: bytes = b"") -> None:
        self._to_read = bytearray(to_read)
        self.written: list[bytes] = []
        self.closed = False

    def read(self, size: int) -> bytes:
        chunk = bytes(self._to_read[:size])
        del self._to_read[: len(chunk)]
        return chunk

    def write(self, data: bytes) -> int:
        self.written.append(bytes(data))
        return len(data)

    def close(self) -> None:
        self.closed = True


@dataclass
class _ListedPort:
    device: str
    vid: int | None
    pid: int | None
    serial_number: str | None = None
    location: str | None = None


BY_ID_ENTRIES = [("usb-Silicon_Labs_CP2102-if00", "/dev/ttyUSB3")]
LIST_PORTS = [_ListedPort("/dev/ttyUSB7", vid=0x10C4, pid=0xEA60)]


def _resolve(config: DeviceConfig) -> str | None:
    return resolve_device(
        config, by_id_entries=lambda: BY_ID_ENTRIES, list_ports=lambda: LIST_PORTS
    )


# --- 5.1/5.2: device resolution order -----------------------------------------


def test_resolves_explicit_path_then_by_id_then_vid_pid_then_down() -> None:
    full_config = DeviceConfig(
        explicit_path="/dev/ttyACM0",
        by_id_substring="CP2102",
        vid=0x10C4,
        pid=0xEA60,
    )

    # Step 1 wins even when every other step would also match.
    assert _resolve(full_config) == "/dev/ttyACM0"

    # Step 1 absent: step 2 (by-id substring) wins over step 3.
    no_explicit = replace(full_config, explicit_path=None)
    assert _resolve(no_explicit) == "/dev/ttyUSB3"

    # Step 2 configured but its substring matches nothing: falls through to
    # step 3, it does not stop at "configured but not found".
    by_id_no_match = replace(no_explicit, by_id_substring="not-a-real-device")
    assert _resolve(by_id_no_match) == "/dev/ttyUSB7"

    # Steps 1 and 2 both absent: step 3 (VID:PID) wins.
    no_by_id = replace(no_explicit, by_id_substring=None)
    assert _resolve(no_by_id) == "/dev/ttyUSB7"

    # Nothing configured or nothing matches at all: step 4, the link is down.
    nothing_left = replace(no_by_id, vid=None, pid=None)
    assert _resolve(nothing_left) is None


# --- step 4: automatic, for the executable a biologist double-clicks ----------


def _auto(ports: list[_ListedPort]) -> str | None:
    return resolve_device(DeviceConfig(auto=True), by_id_entries=list, list_ports=lambda: ports)


def test_auto_takes_the_only_usb_serial_port() -> None:
    ports = [_ListedPort("COM1", vid=None, pid=None), _ListedPort("COM4", vid=0x10C4, pid=0xEA60)]
    assert _auto(ports) == "COM4"  # COM1 is a built-in UART, never the gateway


def test_auto_does_not_guess_between_several_ports() -> None:
    ports = [
        _ListedPort("COM4", vid=0x10C4, pid=0xEA60),
        _ListedPort("COM7", vid=0x1A86, pid=0x7523),
    ]
    assert _auto(ports) is None
    reason = unresolved_reason(DeviceConfig(auto=True), lambda: ports)
    assert "COM4, COM7" in reason
    assert "Estación › Gateway" in reason


def test_auto_with_no_port_says_to_connect_the_gateway() -> None:
    assert _auto([]) is None
    assert "conecta la gateway" in unresolved_reason(DeviceConfig(auto=True), list)


def test_an_explicit_device_still_wins_over_auto() -> None:
    ports = [_ListedPort("COM4", vid=0x10C4, pid=0xEA60)]
    config = DeviceConfig(explicit_path="COM9", auto=True)
    assert resolve_device(config, by_id_entries=list, list_ports=lambda: ports) == "COM9"


def test_device_config_for_maps_the_flag_and_the_interface_choice() -> None:
    assert device_config_for(None) == DeviceConfig(auto=True)
    assert device_config_for("auto") == DeviceConfig(auto=True)
    assert device_config_for("COM3") == DeviceConfig(explicit_path="COM3")


def test_a_port_that_will_not_open_is_explained_in_words_an_operator_can_act_on() -> None:
    missing = serial.SerialException(2, "could not open port /dev/ttyUSB0: No such file")
    assert open_failure_reason("/dev/ttyUSB0", missing).startswith(
        "el puerto /dev/ttyUSB0 no existe"
    )
    busy = serial.SerialException(16, "could not open port /dev/ttyUSB0: Device or resource busy")
    assert "ocupado" in open_failure_reason("/dev/ttyUSB0", busy)
    windows = serial.SerialException(
        "could not open port 'COM3': PermissionError(13, 'Acceso denegado.')"
    )
    assert "sin permiso para abrir COM3" in open_failure_reason("COM3", windows)
    other = serial.SerialException("something else")
    assert open_failure_reason("COM3", other) == "something else"


# --- choosing the port from the interface --------------------------------------


def test_reconfigure_moves_a_connected_gateway_to_the_new_port() -> None:
    opened: list[str] = []
    ports: dict[str, _FakePort] = {}

    def open_port(device: str) -> _FakePort:
        opened.append(device)
        ports[device] = _FakePort()
        return ports[device]

    gateway = SerialGateway(
        DeviceConfig(explicit_path="/dev/ttyUSB0"), open_port=open_port, sleep=lambda _s: None
    )
    assert gateway.ensure_connected()

    gateway.reconfigure(DeviceConfig(explicit_path="/dev/ttyUSB1"))
    assert gateway.config == DeviceConfig(explicit_path="/dev/ttyUSB1")  # before it applies

    assert gateway.read_frames() == []  # the gateway thread's next read applies it
    assert ports["/dev/ttyUSB0"].closed
    assert gateway.link_state.connected is False
    assert gateway.link_state.last_error is None

    assert gateway.ensure_connected()
    assert opened == ["/dev/ttyUSB0", "/dev/ttyUSB1"]
    assert gateway.link_state.device == "/dev/ttyUSB1"


def test_reconfigure_reaches_a_gateway_that_is_waiting_to_reconnect() -> None:
    ports = [
        _ListedPort("COM4", vid=0x10C4, pid=0xEA60),
        _ListedPort("COM7", vid=0x1A86, pid=0x7523),
    ]
    gateway = SerialGateway(
        DeviceConfig(auto=True), open_port=lambda _d: _FakePort(), list_ports=lambda: ports
    )
    # Two USB ports: auto does not guess, so the default (interruptible)
    # backoff sleep is where the gateway thread would be waiting.
    gateway.reconfigure(DeviceConfig(explicit_path="COM7"))
    assert gateway.ensure_connected()
    assert gateway.link_state.device == "COM7"


def test_available_ports_lists_every_port_and_says_which_are_usb() -> None:
    ports = [_ListedPort("COM7", vid=0x1A86, pid=0x7523), _ListedPort("COM1", vid=None, pid=None)]
    gateway = SerialGateway(DeviceConfig(auto=True), list_ports=lambda: ports)
    assert gateway.available_ports() == [("COM1", "", False), ("COM7", "", True)]


# --- 5.3/5.4: reconnect with backoff -------------------------------------------


def test_reconnects_with_backoff_after_serial_exception_and_re_resolves_every_attempt() -> None:
    # The by-id symlink resolves to a different target on the third lookup —
    # standing in for a device that came back under a new name (design.md:
    # "a replugged USB-CDC device is not guaranteed to return under the same
    # name"). If the gateway cached the first resolution it would keep
    # retrying the dead path forever instead of noticing the new one.
    by_id_lookups: list[list[tuple[str, str]]] = [
        [("usb-node", "/dev/ttyUSB0")],
        [("usb-node", "/dev/ttyUSB0")],
        [("usb-node", "/dev/ttyUSB5")],
    ]
    calls = {"n": 0}

    def by_id_entries() -> list[tuple[str, str]]:
        entries = by_id_lookups[min(calls["n"], len(by_id_lookups) - 1)]
        calls["n"] += 1
        return entries

    opened: list[str] = []

    def open_port(device: str) -> SerialPort:
        opened.append(device)
        if device != "/dev/ttyUSB5":
            raise serial.SerialException("no such device")
        return _FakePort()

    sleeps: list[float] = []
    gateway = SerialGateway(
        DeviceConfig(by_id_substring="usb-"),
        open_port=open_port,
        sleep=sleeps.append,
        by_id_entries=by_id_entries,
        list_ports=list,
    )

    assert gateway.ensure_connected() is True

    assert opened == ["/dev/ttyUSB0", "/dev/ttyUSB0", "/dev/ttyUSB5"]
    assert calls["n"] == 3, "device resolution must re-run on every attempt, not be cached"
    assert sleeps == [1.0, 2.0]
    assert gateway.link_state.connected is True
    assert gateway.link_state.device == "/dev/ttyUSB5"


def test_backoff_is_capped_at_30_seconds_once_the_schedule_is_exhausted() -> None:
    attempts = {"n": 0}

    def open_port(device: str) -> SerialPort:
        attempts["n"] += 1
        if attempts["n"] <= 7:
            raise serial.SerialException("still gone")
        return _FakePort()

    sleeps: list[float] = []
    gateway = SerialGateway(
        DeviceConfig(explicit_path="/dev/ttyUSB0"),
        open_port=open_port,
        sleep=sleeps.append,
    )

    assert gateway.ensure_connected() is True
    assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


# --- 5.5/5.6: link state, including a dropped link -----------------------------


def test_link_drop_is_reflected_in_the_gateways_own_link_state() -> None:
    """The `SerialGateway`-level half of radio-gateway spec.md's "link drop
    surfaces in `/health`" scenario: a "closed loopback" (the spec's own
    wording) is simulated by the fake port's ``read`` raising
    ``SerialException`` -- what pyserial itself raises when the underlying
    device vanishes mid-read -- and ``link_state`` must reflect it.

    Renamed (sdd-verify, field-station-p4, CRITICAL 5): this test never
    touched `/health` at all despite its former name -- the real,
    `/health`-issuing proof now lives in
    `tests/test_app.py::test_link_drop_surfaces_in_health`.
    """
    port = _FakePort(to_read=b"\x01\x02\x00")
    gateway = SerialGateway(
        DeviceConfig(explicit_path="/dev/ttyUSB0"),
        open_port=lambda _device: port,
    )
    assert gateway.ensure_connected() is True
    assert gateway.link_state.connected is True

    def read_then_raise(size: int) -> bytes:
        raise serial.SerialException("device reports readiness to read but returned no data")

    port.read = read_then_raise  # type: ignore[method-assign]

    frames = gateway.read_frames()

    assert frames == []
    state = gateway.link_state
    assert state.connected is False
    assert state.device is None
    assert state.last_error == "device reports readiness to read but returned no data"


def test_link_state_counts_frames_in_and_out_and_decode_errors() -> None:
    from feeder_station.domain import frames as domain_frames
    from feeder_station.domain.serial_framing import DELIMITER, cobs_encode

    raw = domain_frames.encode(domain_frames.Frame(msg_type=domain_frames.PING, payload=b"hi"))
    wire = cobs_encode(raw) + bytes([DELIMITER])
    # A byte sequence that cannot decode: a length code claiming more bytes
    # than the block has, immediately followed by the delimiter.
    corrupt = bytes([0xFA, 0x01, 0x02, 0x03, DELIMITER])

    port = _FakePort(to_read=corrupt + wire)
    gateway = SerialGateway(DeviceConfig(explicit_path="/dev/ttyUSB0"), open_port=lambda _d: port)
    assert gateway.ensure_connected() is True

    decoded = gateway.read_frames(size=1024)
    assert decoded == [raw]

    state = gateway.link_state
    assert state.frames_in == 1
    assert state.decode_errors == 1

    assert gateway.write_frame(raw) is True
    assert port.written == [wire]
    assert gateway.link_state.frames_out == 1


def test_record_payload_error_is_counted_separately_from_decode_errors() -> None:
    """WARNING C (sdd-verify field-station-p4, verify-report-batch1.md): a
    payload-level failure (adapters/ingest.py) must be distinguishable
    from a COBS-level one (above) -- the whole point of the finding.
    """
    gateway = SerialGateway(DeviceConfig())

    gateway.record_payload_error()

    assert gateway.link_state.payload_errors == 1
    assert gateway.link_state.decode_errors == 0


def test_suspend_closes_the_port_until_resume_and_says_why() -> None:
    """The gateway's own firmware update needs its port: the station lets
    go of it, stays off it, and takes it back when told."""
    import threading

    opened: list[_FakePort] = []

    def open_port(device: str) -> _FakePort:
        opened.append(_FakePort())
        return opened[-1]

    gateway = SerialGateway(DeviceConfig(explicit_path="/dev/ttyUSB0"), open_port=open_port)
    assert gateway.ensure_connected()
    stop = threading.Event()

    def gateway_thread() -> None:
        while not stop.is_set():
            if not gateway.ensure_connected(stop=stop.is_set):
                return
            gateway.read_frames()

    worker = threading.Thread(target=gateway_thread, daemon=True)
    worker.start()
    assert gateway.suspend("Actualizando el firmware de la gateway", timeout=2.0)
    assert opened[0].closed
    state = gateway.link_state
    assert (state.connected, state.last_error) == (False, "Actualizando el firmware de la gateway")
    assert gateway.suspended == "Actualizando el firmware de la gateway"
    assert len(opened) == 1  # stays off the port meanwhile

    gateway.resume()
    for _ in range(200):
        if gateway.link_state.connected:
            break
        threading.Event().wait(0.01)
    assert gateway.link_state.connected
    assert len(opened) == 2
    stop.set()
    worker.join(timeout=3)


# --- remembering the gateway's port ---------------------------------------------

# Juan's bench: the gateway on a CP2102 that says "0001", like every CP2102,
# and a trap's DevKit on a CH340 with no serial number at all.
GATEWAY_PORT = _ListedPort("/dev/ttyUSB0", 0x10C4, 0xEA60, serial_number="0001", location="1-2:1.0")
TRAP_PORT = _ListedPort("/dev/ttyUSB1", 0x1A86, 0x7523, location="1-1:1.0")
GATEWAY_FRAME = b"\x02\x01\x00"  # any COBS block: the station heard something


def _remembered() -> PortIdentity:
    identity = PortIdentity.of(GATEWAY_PORT)
    assert identity is not None
    return identity


def test_the_port_a_frame_arrives_on_is_remembered_as_the_gateways() -> None:
    saved: list[PortIdentity] = []
    port = _FakePort(to_read=GATEWAY_FRAME)
    gateway = SerialGateway(
        DeviceConfig(auto=True),
        open_port=lambda device: port,
        list_ports=lambda: [GATEWAY_PORT],
        on_identity=saved.append,
    )
    assert gateway.ensure_connected()
    assert not gateway.heard
    assert len(gateway.read_frames()) == 1
    assert gateway.heard
    assert saved == [_remembered()]
    assert saved[0].as_dict() == {
        "vid": 0x10C4,
        "pid": 0xEA60,
        "serial_number": "0001",
        "location": "1-2:1.0",
        "device": "/dev/ttyUSB0",
    }
    assert PortIdentity.from_dict(saved[0].as_dict()) == saved[0]


def test_a_port_nothing_arrives_on_is_not_remembered() -> None:
    saved: list[PortIdentity] = []
    gateway = SerialGateway(
        DeviceConfig(auto=True),
        open_port=lambda device: _FakePort(to_read=b"I (312) boot: ESP-IDF"),
        list_ports=lambda: [TRAP_PORT],
        on_identity=saved.append,
    )
    assert gateway.ensure_connected()
    gateway.read_frames()
    assert saved == [] and not gateway.heard


def test_auto_picks_the_remembered_gateway_among_several_ports() -> None:
    ports = [TRAP_PORT, GATEWAY_PORT]
    config = DeviceConfig(auto=True)
    found = resolve_device(
        config, by_id_entries=list, list_ports=lambda: ports, remembered=_remembered()
    )
    assert found == "/dev/ttyUSB0"
    # The gateway came back as /dev/ttyUSB2 in the same socket: still it.
    moved = replace(GATEWAY_PORT, device="/dev/ttyUSB2")
    found = resolve_device(
        config, by_id_entries=list, list_ports=lambda: [TRAP_PORT, moved], remembered=_remembered()
    )
    assert found == "/dev/ttyUSB2"


def test_a_chip_default_serial_alone_does_not_make_a_port_the_gateway() -> None:
    # Another CP2102 "0001" in another socket: not the remembered gateway.
    other = _ListedPort("/dev/ttyUSB3", 0x10C4, 0xEA60, serial_number="0001", location="1-4:1.0")
    assert not _remembered().matches(other)
    # A serial number that is the board's own is enough, in any socket.
    own = PortIdentity(0x0403, 0x6001, serial_number="A50285BI", location="1-2:1.0")
    assert own.matches(_ListedPort("/dev/ttyUSB5", 0x0403, 0x6001, "A50285BI", "1-9:1.0"))
    assert not own.matches(_ListedPort("/dev/ttyUSB5", 0x0403, 0x6001, "B11111", "1-9:1.0"))


def test_known_port_while_the_link_is_down() -> None:
    def gateway_with(ports: list[_ListedPort], config: DeviceConfig) -> SerialGateway:
        return SerialGateway(config, list_ports=lambda: ports, remembered=_remembered())

    auto = DeviceConfig(auto=True)
    # The remembered gateway is plugged in: that port, known.
    assert gateway_with([TRAP_PORT, GATEWAY_PORT], auto).known_port() == ("/dev/ttyUSB0", True)
    # A port is listed but none is the remembered gateway: cannot tell.
    assert gateway_with([TRAP_PORT], auto).known_port() == (None, False)
    # No USB port at all: certainly not plugged in.
    assert gateway_with([], auto).known_port() == (None, True)
    # Nothing remembered and two ports: cannot tell.
    nothing = SerialGateway(auto, list_ports=lambda: [TRAP_PORT, GATEWAY_PORT])
    assert nothing.known_port() == (None, False)
    # A configured port is the gateway's even while it is down.
    fixed = gateway_with([TRAP_PORT], DeviceConfig(explicit_path="/dev/serial/by-id/gw"))
    assert fixed.known_port() == ("/dev/serial/by-id/gw", True)


def test_known_port_while_connected_and_while_suspended() -> None:
    gateway = SerialGateway(
        DeviceConfig(explicit_path="/dev/ttyUSB0"),
        open_port=lambda device: _FakePort(),
        list_ports=lambda: [GATEWAY_PORT, TRAP_PORT],
    )
    assert gateway.ensure_connected()
    assert gateway.known_port() == ("/dev/ttyUSB0", True)
    gateway._suspended_device = "/dev/ttyUSB0"  # what suspend() records
    gateway._suspended = "Actualizando el firmware de la gateway"
    gateway._disconnect("Actualizando el firmware de la gateway")
    assert gateway.known_port() == ("/dev/ttyUSB0", True)


def test_from_dict_ignores_what_is_not_an_identity() -> None:
    assert PortIdentity.from_dict(None) is None
    assert PortIdentity.from_dict({"vid": "x"}) is None
    assert PortIdentity.from_dict({"vid": 0x10C4, "pid": None}) == PortIdentity(0x10C4, None)
