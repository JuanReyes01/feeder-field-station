# feeder-field-station

The field station of the CICG feeder project: the app "Estación CICG". It runs on a PC at the study
site, installed from the Linux or Windows installer on this repository's Releases page (see "The
executable" below), and is the only always-on part of the network. It is the gateway to the feeder
nodes, the local UI for configuring traps and their lists of interest, and the place alerts come
from. As of 2026-12-12 it runs the five traps delivered to CICG on 2026-12-11.

A Raspberry Pi was the original plan, and parts of this repository still describe it:
`docs/deploy.md` (the systemd runbook, never run on a real Pi) and the Pi notes in
`docs/requirements.md`. They are kept for the day the station moves to one; the delivered station
does not use them.

**Status: shipped and running.** The station serves the SQLite event store, the serial gateway to the
nodes, the command sender, clock trust, the operator UI at `/`, CSV + snapshot export and the
specimen roster. `docs/requirements.md` holds the acceptance criteria, `docs/deploy.md` is the install
runbook, and `openspec/changes/field-station-p4/` is the change that built it. The contracts below are
what must not drift.

This paragraph read **"Nothing is implemented yet"** until 2026-09-27. It was written on 2026-09-22
and stayed there through 117 commits while the service was built underneath it — by then this same
file's own "## Running it" block was already telling you to run `uv run feeder-station`. That is not a
harmless stale line: whoever believes it either starts a second implementation of the store, the
gateway and the roster UI, or writes the whole file off as obsolete and loses the two boundaries below
with it.

## Where the rest of the project is documented

- [Design](https://github.com/JuanReyes01/cicg-feeder-project/blob/main/docs/design.md)
  — requirements, architecture and roadmap, including what this station owns and, just as
  important, what it must not do
- [Node ↔ station protocol](https://github.com/JuanReyes01/cicg-feeder-project/blob/main/docs/protocol/messages.md)
  — the frames it exchanges with the nodes

Two boundaries are worth repeating here because breaking them is easy and expensive: the station
**never decides when a trap fires**, and it **is not the scientific record**. The raw per-reading CSV
layout [feeder-analysis](https://github.com/JuanReyes01/feeder-analysis) ingests, and its parity gate,
are a contract between the *node* and the analysis app (design.md §3.7, R8): the node writes it to its
own SD card and it is collected by hand. The station exports only what it witnessed — visits, captures,
trap-state changes — as CSV in its own labelled format, alongside a consistent-snapshot copy of the
whole database (S6, re-scoped 2026-09-23 by design decision D1; `docs/requirements.md` S6,
`adapters/export.py`). It must never try to synthesise the raw-ingest file, because the radio carries
only collapsed events and never an individual reader pass.

This used to read that the station "never invents a data format" and writes the layout
`feeder-analysis` already ingests. It was wrong for this repo even before D1: it took a node-level
sentence out of design.md §3.7 and pinned it on the station, which is not in the parity loop at all.
Left standing it is actionable in both directions — feed `station-export-*/events.csv` to the parity
gate and file a bug when it will not load, or "fix" `adapters/export.py` back to the per-reading
layout and reopen a ruling that exists because the radio has no message for a single reader pass.

## Settled

- **Language and stack.** Python 3.13, FastAPI, SQLite (`pyproject.toml`). Python keeps it close to
  the analysis app and the people who maintain it.
- **The link to the nodes.** The station uses no radio of its own. A gateway ESP32 sits on a USB serial
  cable at 115200 baud — `--transport serial`, which is the only choice the flag has — and the trap
  reaches that gateway over ESP-NOW. `config.py`'s `SERIAL_*` block carries the airtime arithmetic,
  and `cli.py`'s `--transport` help carries the reason the Wi-Fi/TCP uplink was removed: associating
  with an AP drags an ESP32's radio onto the AP's channel, the same radio ESP-NOW needs.

Both of those sat under **Open decisions** until 2026-09-27, long after they were built and measured.
Presented as open, the link layer reads as unbuilt and unbought — which invites someone to size or
order a LoRa hat and design a second gateway path around a serial gateway that already works, and
hides that the channel budget in `config.py` is a cable's throughput, not a radio duty cycle.

## Open decisions

- Whether LoRa is bought at all — P5's range survey decides that, and design.md is explicit that no
  LoRa is bought yet — and if it is, whether the module sits on a Pi hat or on the gateway ESP32.
  `config.py`'s `DEFAULT_CHANNEL_BUDGET_FRAMES_PER_S_LORA` exists for that case; today's default
  budget is `..._SERIAL`, the cable's own throughput.
- How an alert reaches a person when nobody is looking at the screen. `docs/requirements.md` records
  this gap deliberately rather than pretending SSE closes it.

## Running it

```bash
uv sync
uv run feeder-station          # serves on 0.0.0.0:8000
uv run pytest -q               # the tests
```

Open `http://<the station's address>:8000` from a phone on the same network.

Which port the gateway is on: `--serial-device` when given; otherwise the
port last chosen in the interface (Estación › Gateway, saved next to the
database as `<db>.settings.json`); otherwise `auto`, the one USB serial port
there is. With several boards plugged in (the bench: gateway plus a trap on
USB) `auto` takes the port it last heard the gateway on -- the same USB
chip and either the board's own serial number or the same USB socket,
remembered in the settings file when the first frame arrives -- and
otherwise does not guess: choose the port in Estación › Gateway, or pass
`--serial-device /dev/ttyUSB0` / `COM3`.

## The executable (Windows and Linux)

Every `v*` tag publishes four files on that GitHub release
(`.github/workflows/release.yml`), named so the station's own update notice
can find them:

| | Install (recommended) | Portable |
|---|---|---|
| Windows | `EstacionCICG-<v>-Windows-Instalador.exe` | `EstacionCICG-<v>-Windows-Portable.exe` |
| Linux | `EstacionCICG-<v>-Linux-Instalador.tar.gz` | `EstacionCICG-<v>-Linux-Portable` |

- Windows installer (`packaging/cicg-estacion.iss`, Inno Setup): per user, no
  administrator; Start menu, optional desktop icon, uninstaller.
- Linux installer: the binary plus `instalar.sh`, which runs
  `cicg-estacion --instalar`: copied to `~/.local/bin`, "Estación CICG" in the
  application menu. `--desinstalar` takes it out; the data stays.
- Portable: the same program, opened in place.

Started from the menu or double-clicked, with no flags, it keeps the
database in `CICG/estacion.db` in the user's home folder, finds the gateway
(see above), opens the interface in the browser, and leaves the console
window open on a startup error so it can be read. Closing that window stops
the station.

**Updates.** The executable asks GitHub, at most once a day, whether a newer
release exists (`adapters/updates.py`; the repository must be public). An
installed copy shows "Actualizar": it downloads the new installer (Windows,
then shuts itself down so the installer can replace it) or the new binary
(Linux, which reinstalls itself), checked against GitHub's SHA-256 digest of
the file. A portable copy shows "Descargar", a link to the new portable file.
A pre-release is offered only to a copy that is itself a pre-release. The
data folder is never touched.

On Windows the first start asks to let it through the firewall (it serves
the LAN, for phones) and SmartScreen warns that the file is unsigned:
"Más información" -> "Ejecutar de todas formas". Without the Linux kernel's
NTP status, the station checks its clock against a time server (SNTP)
before it hands time to the traps.

**Firmware for the traps and the gateway.** The station installs it over
USB from its Firmware screen (`adapters/firmware_update.py`,
`adapters/esp_flasher.py` on esptool, `domain/firmware.py`): plug a trap
into this computer, the station recognises it (port, MAC, which trap, which
firmware) and writes the newest package it has. Packages come from the
releases of `feeder-node-firmware` (public; `FirmwareTrampa-<v>.zip`,
`FirmwareGateway-<v>.zip`), downloaded into `CICG/firmware` so they also
work offline, or from a .zip the operator picks. Firmware and station are
versioned apart; a package names the oldest station that understands it and
a newer one is not offered. Nothing is ever written over a board's data
partitions (calibration, capture mode, the list of interest): the station
refuses a package that would, copies that memory to
`CICG/respaldos/firmware/` before writing and compares it byte for byte
after. Updating the gateway closes the station's own link to it for the
minute it takes. Trap firmware never goes onto the gateway, nor the other
way round: each board says what it is (its firmware's header from
0.2.0-rc12 on, a MAC the station has updated as its gateway, or a trap's
namespaces in its NVS), a board that says nothing needs the operator's
word, and while the station cannot tell which port is the gateway's (link
down, nothing remembered matches) the screen recognises no board on its
own. On Linux the user needs the `dialout` group, as for the gateway
itself.

To cut a release:

1. Set `__version__` in `src/feeder_station/__init__.py` (`0.3.0`, or
   `0.3.0-rc1` for a test build) and add its section to `CHANGELOG.md`; the
   release text comes from there (`packaging/release_notes.py`).
2. Commit, then `git tag v0.3.0 && git push origin main v0.3.0`. The
   workflow refuses a tag that does not match `__version__`.

To build one locally:

```bash
uv sync --frozen --no-dev
uv run --no-sync --with pyinstaller==6.22.3 pyinstaller --noconfirm packaging/cicg-estacion.spec
```

## Layout

```
src/feeder_station/
  domain/              pure logic: frames, payloads, serial framing, traps,
                       commands, backlog, pacing, clock trust, events
  adapters/store.py    the append-only event log and its schema; every trap
                       state is derived from it, never stored (DD2, S9)
  adapters/ingest.py   the only place that knows the S9 order:
                       write + fsync -> ACK -> registry -> SSE
  adapters/serial_gateway.py  COBS transport to the ESP32 USB-CDC modem
  adapters/workers.py  the gateway and scheduler threads, and their wiring
  adapters/command_sender.py  pending commands -> real downlink frames
  adapters/scheduler.py  backlog rotation -> GET_BACKLOG frames
  adapters/clock.py    DS3231 / NTP trust (SNTP off Linux), and the gate on
                       TIME_SYNC
  adapters/export.py   the event record copied to removable media
  adapters/firmware_update.py  trap/gateway firmware: GitHub catalog, USB
                       update with memory backup and check (esp_flasher.py)
  config.py            values that must not be literals inside other modules
  app.py               HTTP routes and Server-Sent Events; the page itself is
                       static/index.html
  static/index.html    the operator page (DD1, slice 10 — a 400-line HTML
                       string in app.py was not reviewable as Python)
  cli.py               entry point; also where the gateway is turned on
packaging/             the PyInstaller spec for the executable
.github/workflows/     CI on every push; the release build on every v* tag
```

`domain/` is pure logic with no FastAPI and no I/O, which is what makes it
testable without a radio, a trap or a browser.

This map listed four files until 2026-09-27, and the one pointer it gave for the UI sent you to
`app.py`. That is the expensive kind of wrong: a markup change made there comes back as a Python HTML
string, which is exactly what DD1 removed.

**The frame tests use the firmware's own byte vectors.** Two languages implement
one contract; `tests/domain/test_frames.py` is what stops them drifting apart.
