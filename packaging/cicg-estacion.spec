# PyInstaller spec for the station's single-file executable.
#
#   uv sync --frozen --no-dev
#   uv run --no-sync --with pyinstaller==6.22.3 pyinstaller --noconfirm packaging/cicg-estacion.spec
#
# Output: dist/cicg-estacion (Linux) or dist/cicg-estacion.exe (Windows).
# .github/workflows/release.yml runs exactly this on both systems for every
# v* tag and attaches the results to the GitHub release; on Windows it then
# wraps the .exe in an installer (cicg-estacion.iss).
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

a = Analysis(
    [os.path.join(SPECPATH, "run_station.py")],
    # static/index.html is read from next to app.py at import time.
    # esptool loads its flasher stubs (targets/stub_flasher/*/*.json) from
    # files next to its code: the firmware update over USB needs them.
    datas=collect_data_files("feeder_station")
    + collect_data_files("esptool")
    + collect_data_files("esp_pylib"),
    # uvicorn picks its protocol, loop and lifespan modules by name at
    # runtime, so the static import graph never sees them; esptool picks
    # each chip's module the same way.
    hiddenimports=collect_submodules("uvicorn") + collect_submodules("esptool.targets"),
    excludes=["tkinter"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    name="cicg-estacion",
    # A console window on purpose: closing it is how the station is stopped,
    # and it is where the address and any startup error are shown.
    console=True,
    upx=False,
    # Windows shows it on the .exe, the Start menu and the taskbar. Linux
    # binaries carry no icon: `--instalar` puts static/icon.png in the menu.
    icon=os.path.join(SPECPATH, "cicg-estacion.ico") if sys.platform == "win32" else None,
)
