# -*- mode: python ; coding: utf-8 -*-
# 酷联画布免费版 · PyInstaller 打包描述
from PyInstaller.utils.hooks import collect_submodules

SRC = "src"

datas = [
    (SRC + "/index.html", "."),
    (SRC + "/app.css", "."),
    (SRC + "/app.js", "."),
    (SRC + "/prompt-opt.js", "."),
    (SRC + "/free.css", "."),
    (SRC + "/free-setup.js", "."),
    (SRC + "/favicon.ico", "."),
    (SRC + "/logo.svg", "."),
]

a = Analysis(
    [SRC + "/free_app.py"],
    pathex=[SRC],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "server", "vendors", "jobs", "qa", "scriptio",
        "assets", "canvas_ops", "chat_store", "rc",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pydoc", "doctest", "test", "accounts", "licensekit"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="酷联画布免费版",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[SRC + "/favicon.ico"],
)
