# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build definition for the Windows desktop shell (onedir).

Tracked on purpose: the build must be reproducible from the repository, and
what is - and is not - bundled is part of the security contract.

Bundled: the application package, the static dashboard, the seed config, and
the window icon.
Never bundled: `.env`, any database file, any cache file. Those belong to the
machine the app runs on, not to the artifact.

onedir rather than onefile: the app serves `static/` and opens a SQLite file,
and a plain folder keeps both predictable (no per-launch temporary
extraction). onefile stays a later decision.

Every build empties the output folder, so `UtilityDeck.lnk` -- the shortcut
meant for pinning to the taskbar -- is written again as the last step.
"""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

sys.path.insert(0, SPECPATH)
from app.desktop.taskbar import APP_USER_MODEL_ID
from scripts.windows_shortcut import create_shortcut

datas = [
    ("static", "static"),
    ("config", "config"),
    ("assets/utilitydeck.ico", "assets"),
]

hiddenimports = [
    *collect_submodules("app"),
    *collect_submodules("uvicorn"),
]

a = Analysis(
    ["app/desktop/__main__.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "pytest"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CloudLLMLimitChecker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="assets/utilitydeck.ico",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CloudLLMLimitChecker",
)

if sys.platform == "win32":
    output = Path(coll.name)
    create_shortcut(
        output / "UtilityDeck.lnk",
        output / "CloudLLMLimitChecker.exe",
        APP_USER_MODEL_ID,
        output / coll.contents_directory / "assets" / "utilitydeck.ico",
    )
