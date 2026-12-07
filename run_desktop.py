"""
Windows 桌面入口：本地 API + 独立窗口（pywebview）。

用法（开发）：
    python run_desktop.py

绿色版由 PyInstaller 打包本入口；关闭窗口即退出并释放端口。
"""

from __future__ import annotations

import argparse
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _disable_console_quick_edit() -> None:
    """关掉 Windows 控制台的“快速编辑”。

    黑窗口里点一下或拖选文字，标题会变成“选择…”，进程再往控制台打印就会一直卡住。
    桌面窗口还在，但接口不再返回：侧边栏是空的，设置会停在“加载设置…”。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        if not handle or handle == -1:
            return
        mode = ctypes.c_uint()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return
        enable_quick_edit = 0x0040
        enable_extended_flags = 0x0080
        kernel32.SetConsoleMode(
            handle, (mode.value | enable_extended_flags) & ~enable_quick_edit
        )
    except Exception:
        return


def _pick_port(host: str, preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, preferred))
            return preferred
        except OSError:
            s.bind((host, 0))
            return int(s.getsockname()[1])


def _wait_ready(host: str, port: int, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.15)
    return False


def _copy_text_win32(text: str) -> None:
    """写入 Windows 系统剪贴板（Unicode 文本）。"""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    # 64 位下必须声明原型，否则句柄被截断导致 GlobalLock 失败
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.restype = wintypes.BOOL

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    if not user32.OpenClipboard(None):
        raise OSError("OpenClipboard failed")
    try:
        user32.EmptyClipboard()
        payload = str(text or "").encode("utf-16-le") + b"\x00\x00"
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
        if not handle:
            raise OSError("GlobalAlloc failed")
        locked = kernel32.GlobalLock(handle)
        if not locked:
            kernel32.GlobalFree(handle)
            raise OSError("GlobalLock failed")
        try:
            ctypes.memmove(locked, payload, len(payload))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            raise OSError("SetClipboardData failed")
        # 成功后句柄归系统所有，不可 GlobalFree
    finally:
        user32.CloseClipboard()


def _default_downloads_dir() -> Path:
    home = Path.home()
    for name in ("Downloads", "下载"):
        p = home / name
        if p.is_dir():
            return p
    return home


def _unique_export_path(path: Path) -> Path:
    """同名则在文件名后加（1）、（2）…（不含扩展名）。"""
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    n = 1
    while True:
        candidate = path.with_name(f"{stem}（{n}）{suffix}")
        if not candidate.exists():
            return candidate
        n += 1


class _DesktopJsApi:
    """供页面调用的桌面桥：剪贴板、选目录、按路径写文件（同名自动改名）。"""

    def copy_text(self, text: str) -> dict:
        try:
            if sys.platform == "win32":
                _copy_text_win32(str(text or ""))
            else:
                import tkinter as tk

                root = tk.Tk()
                root.withdraw()
                root.clipboard_clear()
                root.clipboard_append(str(text or ""))
                root.update()
                root.destroy()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_downloads_dir(self) -> dict:
        try:
            return {"ok": True, "path": str(_default_downloads_dir())}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def pick_directory(self, initial: str = "") -> dict:
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            init = (initial or "").strip() or str(_default_downloads_dir())
            chosen = filedialog.askdirectory(initialdir=init, mustexist=True)
            root.destroy()
            if not chosen:
                return {"ok": False, "cancelled": True}
            return {"ok": True, "path": str(Path(chosen))}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def save_text_file(self, directory: str, filename: str, content: str) -> dict:
        """写入 UTF-8 文本；若目标已存在则自动改名为 name（1）.ext。"""
        try:
            folder = Path(str(directory or "").strip())
            if not folder.is_absolute():
                return {"ok": False, "error": "请提供绝对路径目录"}
            folder.mkdir(parents=True, exist_ok=True)
            raw_name = Path(str(filename or "导出.md").strip()).name
            if not raw_name:
                raw_name = "导出.md"
            # 去掉路径穿越
            safe = raw_name.replace("\\", "_").replace("/", "_")
            target = _unique_export_path(folder / safe)
            target.write_text(str(content or ""), encoding="utf-8")
            return {
                "ok": True,
                "path": str(target),
                "directory": str(target.parent),
                "filename": target.name,
            }
        except Exception as e:
            return {"ok": False, "error": str(e)}


def main() -> int:
    _disable_console_quick_edit()
    parser = argparse.ArgumentParser(description="启动面试复盘助手桌面窗口")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    from config.llm_config import (
        clear_config_caches,
        get_llm_config,
        get_settings,
        resolved_api_key,
    )
    from config.paths import get_project_root, is_packaged
    from src.utils.logging_setup import setup_logging

    clear_config_caches()
    settings = get_settings()
    log_dir = setup_logging(
        level=settings.log_level,
        log_dir=settings.log_dir,
        max_bytes=settings.log_max_bytes,
        backup_count=settings.log_backup_count,
        force=True,
    )

    host = args.host
    port = _pick_port(host, args.port)
    root = get_project_root()

    key = resolved_api_key()
    if key:
        print(f"已配置 API Key（长度 {len(key)}）")
    else:
        print("提示：尚未配置 API Key，请在侧边栏底部「设置」中填写。")
        if not is_packaged():
            cfg = get_llm_config()
            if not cfg.api_key:
                print("源码开发也可在 .env 中配置 interview 作为回退。")

    import uvicorn

    config = uvicorn.Config(
        "src.api.app:app",
        host=host,
        port=port,
        log_level=(settings.log_level or "info").lower(),
        reload=False,
    )
    server = uvicorn.Server(config)

    def _run() -> None:
        server.run()

    thread = threading.Thread(target=_run, name="uvicorn", daemon=True)
    thread.start()

    if not _wait_ready(host, port):
        print("错误：本地服务未能在时限内启动", file=sys.stderr)
        server.should_exit = True
        return 1

    url = f"http://{host}:{port}/"
    print(f"面试复盘助手桌面版已启动：{url}")
    print(f"软件根目录：{root}")
    print(f"日志目录：{log_dir}")

    try:
        import webview
    except ImportError:
        print("缺少 pywebview，请执行: pip install pywebview", file=sys.stderr)
        server.should_exit = True
        return 1

    window = webview.create_window(
        "面试复盘助手",
        url,
        width=1280,
        height=860,
        min_size=(900, 600),
        text_select=True,  # 设置页等输入框可操作；分析正文仍由 CSS 禁止拖选
        js_api=_DesktopJsApi(),
    )
    webview.start()
    # 窗口关闭后停止服务
    server.should_exit = True
    thread.join(timeout=5)
    print("已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
