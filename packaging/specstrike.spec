# PyInstaller spec for SpecStrike.exe; run through build.ps1, which stages build/stage first.
# -*- mode: python -*-
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

HERE = Path(SPECPATH)
REPO = HERE.parent
STAGE = HERE / "build" / "stage"

datas = [
    (str(REPO / "orchestrator" / "atg" / "web"), "atg/web"),
    (str(REPO / "agent"), "agent"),
    (str(STAGE / "template"), "template"),
]
# The Agent SDK's bundled Claude Code CLI (hundreds of MB) stays out: the app's default is an API key, and
# developer mode uses a Claude Code installed on the computer.
datas += [(src, dst) for src, dst in collect_data_files("claude_agent_sdk") if "_bundled" not in dst]
datas += collect_data_files("webview")

hiddenimports = (collect_submodules("uvicorn") + collect_submodules("atg")
                 + ["keyring.backends.Windows", "webview.platforms.winforms", "webview.platforms.edgechromium"])

a = Analysis(
    [str(HERE / "specstrike_main.py")],
    pathex=[str(REPO / "orchestrator")],
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "pytest", "PyInstaller"],
    noarchive=False,
)
a.datas = [d for d in a.datas if "claude_agent_sdk/_bundled" not in d[0].replace("\\", "/")]
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="SpecStrike",
    icon=str(STAGE / "specstrike.ico"),
    console=False,
    version=str(STAGE / "version.txt"),
)
coll = COLLECT(exe, a.binaries, a.datas, name="SpecStrike")
