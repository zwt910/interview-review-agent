# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for the Windows portable app and macOS bundle."""

import os
import sys
from pathlib import Path

from imageio_ffmpeg import get_ffmpeg_exe

block_cipher = None
ROOT = Path(SPECPATH).resolve().parent
MAC = sys.platform == "darwin"
SIGNING_IDENTITY = os.environ.get("MAC_SIGNING_IDENTITY") if MAC else None

datas = [
    (str(ROOT / "web"), "web"),
    (str(ROOT / "prompts"), "prompts"),
]
if MAC:
    activation_config = Path(os.environ["MAC_ACTIVATION_CONFIG"])
    datas.append((str(activation_config), "config"))

hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "multipart",
    "pdfplumber",
    "fitz",
    "docx",
    "openai",
    "mutagen.mp3",
    "mutagen.mp4",
    "mutagen.wave",
    "pydantic_settings",
    "webview",
]

a = Analysis(
    [str(ROOT / "run_desktop.py")],
    pathex=[str(ROOT)],
    binaries=[(get_ffmpeg_exe(), "audio_tools")],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="InterviewReview",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=not MAC,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=SIGNING_IDENTITY,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=not MAC,
    upx_exclude=["ffmpeg*.exe"],
    name="InterviewReview",
)

if MAC:
    app = BUNDLE(
        coll,
        name="InterviewReview.app",
        bundle_identifier="cn.interviewreview.assistant",
        version=(ROOT / "packaging" / "VERSION").read_text(encoding="utf-8").strip(),
        info_plist={"CFBundleDisplayName": "面试复盘助手"},
    )
