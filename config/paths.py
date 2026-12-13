"""应用根目录解析（源码开发 vs 绿色版打包）。"""

from __future__ import annotations

import sys
from pathlib import Path


def is_packaged() -> bool:
    """PyInstaller 等冻结运行时为 True；打包绿色版不读 .env。"""
    return bool(getattr(sys, "frozen", False))


def get_project_root() -> Path:
    """软件根目录：绿色版为 exe 所在文件夹（可写：config/data/logs）；源码为仓库根。"""
    if is_packaged():
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "InterviewReview"
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_resource_root() -> Path:
    """只读资源根（web、prompts）。打包后可能在 _MEIPASS 或 _internal。"""
    if not is_packaged():
        return get_project_root()
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    internal = get_project_root() / "_internal"
    if internal.is_dir():
        return internal
    return get_project_root()
