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


def main() -> int:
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
    )
    webview.start()
    # 窗口关闭后停止服务
    server.should_exit = True
    thread.join(timeout=5)
    print("已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
