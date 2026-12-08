"""阿里云百炼录音识别配置。"""

import os
import re

from config.user_settings import load_user_settings, resolve_field

AUDIO_EXTENSIONS = {".mp3", ".m4a", ".wav"}
MAX_AUDIO_BYTES = 100 * 1024 * 1024
MAX_AUDIO_SECONDS = 2 * 60 * 60
TEXT_OUTPUT_TOKENS = 15000


def aliyun_credentials() -> tuple[str, str, str]:
    settings = load_user_settings().asr
    workspace = resolve_field(settings.workspace_id)
    if settings.workspace_id.mode == "value" and not workspace:
        workspace = os.getenv("DASHSCOPE_WORKSPACE_ID", "").strip()
    region = resolve_field(settings.region)
    if settings.region.mode == "value" and not region:
        region = os.getenv("DASHSCOPE_REGION", "cn-beijing").strip()
    key = resolve_field(settings.api_key)
    model = resolve_field(settings.model)
    if not key:
        raise ValueError("请在阿里云录音识别设置中填写 API Key，或配置所选的环境变量")
    if not workspace or not region:
        raise ValueError("请在阿里云录音识别设置中配置工作空间 ID 和地域")
    if not model:
        raise ValueError("请在阿里云录音识别设置中配置模型名")
    if not re.fullmatch(r"[a-z0-9-]+", workspace) or not re.fullmatch(r"[a-z0-9-]+", region):
        raise ValueError("阿里云工作空间或地域格式无效")
    return f"https://{workspace}.{region}.maas.aliyuncs.com", key, model
