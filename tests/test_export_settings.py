"""下载导出设置与同名改名。"""

from __future__ import annotations

from pathlib import Path

from config.user_settings import (
    ExportSettings,
    apply_settings_payload,
    default_settings,
    settings_public_dict,
)
from run_desktop import _unique_export_path


def test_default_export_prefs():
    data = default_settings()
    assert data.export.ask_before_download is True
    assert data.export.download_dir == ""
    pub = settings_public_dict()
    assert "export" in pub
    assert pub["export"]["ask_before_download"] is True


def test_apply_export_payload_partial(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))  # unused but harmless
    # 指向临时 settings 路径
    settings_file = tmp_path / "config" / "settings.json"
    settings_file.parent.mkdir(parents=True, exist_ok=True)

    import config.user_settings as us

    monkeypatch.setattr(us, "settings_path", lambda: settings_file)
    us._cache = None
    apply_settings_payload(
        {
            "export": {
                "download_dir": str(tmp_path / "out"),
                "ask_before_download": False,
            }
        }
    )
    us._cache = None
    data = us.load_user_settings(force_reload=True)
    assert data.export.download_dir.endswith("out")
    assert data.export.ask_before_download is False
    apply_settings_payload({"export": {"last_download_dir": str(tmp_path / "last")}})
    us._cache = None
    data = us.load_user_settings(force_reload=True)
    assert data.export.last_download_dir.endswith("last")
    assert data.export.ask_before_download is False


def test_unique_export_path(tmp_path):
    p = tmp_path / "面试复盘-测试.md"
    p.write_text("a", encoding="utf-8")
    p1 = _unique_export_path(p)
    assert p1.name == "面试复盘-测试（1）.md"
    p1.write_text("b", encoding="utf-8")
    p2 = _unique_export_path(p)
    assert p2.name == "面试复盘-测试（2）.md"
