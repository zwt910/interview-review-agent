"""百炼异步录音识别及结果转换。"""

from __future__ import annotations

import io
import time
import uuid
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import httpx
from mutagen import File as open_audio
from mutagen import MutagenError

from config.asr_config import MAX_AUDIO_SECONDS, aliyun_credentials


def inspect_audio(data: bytes, suffix: str) -> bool:
    """校验音频格式和时长，返回是否为单声道。"""
    try:
        audio = open_audio(io.BytesIO(data))
        mime = {".mp3": "audio/mp3", ".m4a": "audio/mp4", ".wav": "audio/wav"}[suffix]
        if audio is None or mime not in audio.mime or not audio.info.length > 0:
            raise ValueError("录音内容与文件格式不符")
    except (MutagenError, OSError, AttributeError, EOFError) as exc:
        raise ValueError("无法读取录音，请检查文件是否损坏") from exc
    if audio.info.length > MAX_AUDIO_SECONDS:
        raise ValueError("录音时长不能超过 2 小时")
    return audio.info.channels == 1


def _response_json(response: httpx.Response, stage: str) -> dict:
    if not response.is_success:
        raise RuntimeError(f"{stage}失败（HTTP {response.status_code}）")
    return response.json()


def _https(url: str) -> str:
    if not isinstance(url, str) or urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
        raise RuntimeError("阿里云返回的资源地址无效")
    return url


def _upload(client: httpx.Client, path: Path, headers: dict[str, str], model: str) -> str:
    policy = _response_json(
        client.get(
            "https://dashscope.aliyuncs.com/api/v1/uploads",
            headers=headers,
            params={"action": "getPolicy", "model": model},
        ),
        "申请临时上传凭证",
    )["data"]
    filename = uuid.uuid4().hex + path.suffix
    key = f"{policy['upload_dir']}/{filename}"
    fields = {
        "OSSAccessKeyId": policy["oss_access_key_id"],
        "Signature": policy["signature"],
        "policy": policy["policy"],
        "x-oss-object-acl": policy["x_oss_object_acl"],
        "x-oss-forbid-overwrite": policy["x_oss_forbid_overwrite"],
        "key": key,
        "success_action_status": "200",
    }
    with path.open("rb") as stream:
        response = client.post(
            _https(policy["upload_host"]), data=fields, files={"file": (filename, stream)},
            timeout=180,
        )
    if not response.is_success:
        raise RuntimeError(f"录音上传至百炼失败（HTTP {response.status_code}）")
    return f"oss://{key}"


class RecognitionFailed(RuntimeError):
    """服务端任务已失败，可重新提交。"""


def recognize(
    path: Path,
    *,
    mono: bool,
    task_id: str,
    on_task: Callable[[str], None],
) -> dict:
    base, key, model = aliyun_credentials()
    headers = {"Authorization": f"Bearer {key}"}
    with httpx.Client(timeout=60) as client:
        if not task_id:
            file_url = _upload(client, path, headers, model)
            parameters = {"channel_id": [0], "language_hints": ["zh"]}
            if mono:
                parameters["diarization_enabled"] = True
            submitted = _response_json(
                client.post(
                    f"{base}/api/v1/services/audio/asr/transcription",
                    headers={
                        **headers,
                        "X-DashScope-Async": "enable",
                        "X-DashScope-OssResourceResolve": "enable",
                    },
                    json={"model": model, "input": {"file_urls": [file_url]}, "parameters": parameters},
                ),
                "提交阿里识别任务",
            )
            task_id = submitted.get("output", {}).get("task_id")
            if not task_id:
                raise RuntimeError("阿里云未返回识别任务 ID")
            on_task(task_id)

        deadline = time.monotonic() + MAX_AUDIO_SECONDS
        while time.monotonic() < deadline:
            response = client.get(f"{base}/api/v1/tasks/{task_id}", headers=headers)
            if response.status_code in {404, 410}:
                raise RecognitionFailed("阿里识别任务已失效，可以重新提交")
            output = _response_json(response, "查询阿里识别任务").get("output", {})
            status = output.get("task_status")
            if status == "SUCCEEDED":
                results = output.get("results") or []
                if not results or results[0].get("subtask_status") != "SUCCEEDED":
                    raise RecognitionFailed("阿里识别任务未产生可用结果")
                return _response_json(
                    client.get(_https(results[0].get("transcription_url"))), "下载识别结果"
                )
            if status not in {"PENDING", "RUNNING"}:
                raise RecognitionFailed("阿里识别任务失败或已失效")
            time.sleep(5)
    raise TimeoutError("等待语音识别超时，可以重试查询")


def transcript_segments(data: dict) -> list[dict]:
    segments = []
    for transcript in data.get("transcripts", []):
        sentences = transcript.get("sentences") or [transcript]
        for sentence in sentences:
            content = (sentence.get("text") or "").strip()
            if content:
                segments.append({
                    "start_ms": sentence.get("begin_time"),
                    "end_ms": sentence.get("end_time"),
                    "speaker_id": sentence.get("speaker_id"),
                    "text": content,
                })
    return segments


def render_raw_transcript(segments: list[dict]) -> str:
    lines = []
    for item in segments:
        speaker_id = item["speaker_id"]
        speaker = "说话人待确认" if speaker_id is None else f"说话人 {speaker_id}"
        timecode = ""
        if item["start_ms"] is not None and item["end_ms"] is not None:
            timecode = f"[{item['start_ms']}–{item['end_ms']} ms] "
        lines.append(f"{timecode}{speaker}：{item['text']}")
    return "\n".join(lines)
