"""
应用内设置（config/settings.json）。

每个字段支持 mode=value（手填）或 mode=env（填环境变量名后读取）。
打包版以本文件为主；源码开发时可回退 .env / 进程环境变量。
"""

from __future__ import annotations

import json
import os
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from config.paths import get_project_root

LLMStageName = Literal["resume", "dialogue", "analysis"]
FieldMode = Literal["value", "env"]

STAGES: tuple[LLMStageName, ...] = ("resume", "dialogue", "analysis")
STAGE_LABELS: dict[str, str] = {
    "resume": "简历摘要",
    "dialogue": "对话整理",
    "analysis": "逐题分析",
}
# 设置页可配字段（temperature / max_tokens 可选）
STAGE_FIELDS: tuple[str, ...] = (
    "base_url",
    "api_key",
    "model",
    "temperature",
    "max_tokens",
)

_DEFAULT_BASE_URL = "https://api.deepseek.com"
_DEFAULT_API_KEY_ENV = "interview"
_DEFAULT_MODELS: dict[str, str] = {
    "resume": "deepseek-flash",
    "dialogue": "deepseek-flash",
    "analysis": "deepseek-v4-pro",
}

_lock = threading.RLock()
_cache: Optional["UserSettingsFile"] = None


class FieldSetting(BaseModel):
    mode: FieldMode = "value"
    value: str = ""
    env_name: str = ""


class StageSetting(BaseModel):
    base_url: FieldSetting = Field(default_factory=FieldSetting)
    api_key: FieldSetting = Field(default_factory=FieldSetting)
    model: FieldSetting = Field(default_factory=FieldSetting)
    temperature: FieldSetting = Field(default_factory=FieldSetting)
    max_tokens: FieldSetting = Field(default_factory=FieldSetting)


class ASRSettings(BaseModel):
    workspace_id: FieldSetting = Field(default_factory=lambda: FieldSetting(
        value="llm-qd2nr90muva866v0",
    ))
    region: FieldSetting = Field(default_factory=lambda: FieldSetting(value="cn-beijing"))
    api_key: FieldSetting = Field(default_factory=lambda: FieldSetting(
        mode="env", env_name="QWEN_API_KEY",
    ))
    model: FieldSetting = Field(default_factory=lambda: FieldSetting(
        value="qwen-audio-3.0-asr-flash-filetrans",
    ))

    @model_validator(mode="before")
    @classmethod
    def migrate_flat_settings(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        values = dict(data)
        for name in ("workspace_id", "region"):
            if isinstance(values.get(name), str):
                if values[name].strip():
                    values[name] = {"mode": "value", "value": values[name]}
                else:
                    del values[name]
        if "api_key" not in values and values.get("api_key_env"):
            values["api_key"] = {"mode": "env", "env_name": values["api_key_env"]}
        return values


class UserSettingsFile(BaseModel):
    version: int = 1
    stages: dict[str, StageSetting] = Field(default_factory=dict)
    asr: ASRSettings = Field(default_factory=ASRSettings)


def settings_path() -> Path:
    return get_project_root() / "config" / "settings.json"


def _default_api_key_field() -> FieldSetting:
    """API Key 默认走环境变量名 interview（三环节共用历史名）。"""
    return FieldSetting(mode="env", value="", env_name=_DEFAULT_API_KEY_ENV)


def default_settings() -> UserSettingsFile:
    """空模板：带默认 URL/模型名；API Key 默认变量名 interview，不写明文 Key。"""
    stages: dict[str, StageSetting] = {}
    for name in STAGES:
        stages[name] = StageSetting(
            base_url=FieldSetting(mode="value", value=_DEFAULT_BASE_URL),
            api_key=_default_api_key_field(),
            model=FieldSetting(mode="value", value=_DEFAULT_MODELS[name]),
            temperature=FieldSetting(mode="value", value=""),
            max_tokens=FieldSetting(mode="value", value=""),
        )
    return UserSettingsFile(version=1, stages=stages)


def _ensure_stage(data: UserSettingsFile, stage: str) -> StageSetting:
    if stage not in data.stages:
        data.stages[stage] = StageSetting(
            base_url=FieldSetting(mode="value", value=_DEFAULT_BASE_URL),
            api_key=_default_api_key_field(),
            model=FieldSetting(
                mode="value", value=_DEFAULT_MODELS.get(stage, "deepseek-v4-pro")
            ),
        )
    return data.stages[stage]


def _migrate_empty_api_keys_to_env(data: UserSettingsFile) -> bool:
    """手填且 value 为空的 API Key → 改为变量名 interview；已填明文 Key 不改。"""
    changed = False
    for name in STAGES:
        st = _ensure_stage(data, name)
        key = st.api_key
        if key.mode == "value" and not (key.value or "").strip():
            st.api_key = _default_api_key_field()
            changed = True
    return changed


def load_user_settings(*, force_reload: bool = False) -> UserSettingsFile:
    global _cache
    with _lock:
        if _cache is not None and not force_reload:
            return _cache
        path = settings_path()
        if not path.is_file():
            _cache = default_settings()
            return _cache
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            data = UserSettingsFile.model_validate(raw)
        except Exception:
            data = default_settings()
        for name in STAGES:
            _ensure_stage(data, name)
        if _migrate_empty_api_keys_to_env(data):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps(data.model_dump(), ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            except OSError:
                pass
        _cache = data
        return _cache


def save_user_settings(data: UserSettingsFile) -> UserSettingsFile:
    global _cache
    with _lock:
        for name in STAGES:
            _ensure_stage(data, name)
        path = settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = data.model_dump()
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _cache = data
        return data


def resolve_field(field: FieldSetting) -> Optional[str]:
    """解析单个字段；无有效值时返回 None（交给回退链）。"""
    if field.mode == "env":
        name = (field.env_name or "").strip()
        if not name:
            return None
        val = os.environ.get(name)
        if val is None:
            return None
        text = str(val).strip()
        return text if text else None
    text = (field.value or "").strip()
    return text if text else None


def resolve_stage_overrides(stage: LLMStageName) -> dict[str, Any]:
    """返回该环节已由设置页解析出的覆盖项（仅含非空）。

    尚未落盘 settings.json 时不覆盖，以便源码开发继续走 .env / 环境变量。
    """
    if not settings_path().is_file():
        return {}
    data = load_user_settings()
    st = _ensure_stage(data, stage)
    out: dict[str, Any] = {}
    for key in STAGE_FIELDS:
        field: FieldSetting = getattr(st, key)
        resolved = resolve_field(field)
        if resolved is None:
            continue
        if key == "temperature":
            try:
                out[key] = float(resolved)
            except ValueError:
                continue
        elif key == "max_tokens":
            try:
                out[key] = int(float(resolved))
            except ValueError:
                continue
        else:
            out[key] = resolved
    return out


def settings_public_dict() -> dict[str, Any]:
    """供 GET API：完整可编辑结构 + 元数据。"""
    data = load_user_settings()
    for name in STAGES:
        _ensure_stage(data, name)
    return {
        "path": str(settings_path()),
        "stages": {k: data.stages[k].model_dump() for k in STAGES},
        "asr": data.asr.model_dump(),
        "meta": {
            "stage_labels": STAGE_LABELS,
            "fields": list(STAGE_FIELDS),
            "defaults": {
                "base_url": _DEFAULT_BASE_URL,
                "models": dict(_DEFAULT_MODELS),
            },
        },
    }


def apply_settings_payload(payload: dict[str, Any]) -> UserSettingsFile:
    """校验并保存前端提交的 stages。"""
    stages_raw = payload.get("stages") or {}
    current = deepcopy(load_user_settings())
    for name in STAGES:
        raw = stages_raw.get(name)
        if not isinstance(raw, dict):
            continue
        stage = _ensure_stage(current, name)
        for key in STAGE_FIELDS:
            if key not in raw or not isinstance(raw[key], dict):
                continue
            item = raw[key]
            mode = item.get("mode", "value")
            if mode not in ("value", "env"):
                mode = "value"
            setattr(
                stage,
                key,
                FieldSetting(
                    mode=mode,
                    value=str(item.get("value") or ""),
                    env_name=str(item.get("env_name") or ""),
                ),
            )
    asr_raw = payload.get("asr")
    if isinstance(asr_raw, dict):
        asr_updates = ASRSettings.model_validate(asr_raw)
        values = current.asr.model_dump()
        values.update(asr_updates.model_dump(exclude_unset=True))
        current.asr = ASRSettings.model_validate(values)
    return save_user_settings(current)


def any_stage_has_api_key() -> bool:
    """设置页或回退链之前：任一环节能否解析到 Key（仅看设置页解析）。"""
    for name in STAGES:
        ov = resolve_stage_overrides(name)  # type: ignore[arg-type]
        if ov.get("api_key"):
            return True
    return False
