"""百炼异步录音识别及结果转换。"""

from __future__ import annotations

import io
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import httpx
from mutagen import File as open_audio
from mutagen import MutagenError

from config.asr_config import MAX_AUDIO_SECONDS, aliyun_credentials
from config.paths import get_resource_root, is_packaged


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


def _ffmpeg_executable() -> str:
    if is_packaged():
        bundled = sorted(path for path in (get_resource_root() / "audio_tools").glob("ffmpeg*")
                         if path.is_file())
        if bundled:
            return str(bundled[0])
        raise RuntimeError("发行包缺少录音转换工具")
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        return get_ffmpeg_exe()
    except (ImportError, RuntimeError) as error:
        raise RuntimeError("无法找到录音转换工具，请安装应用依赖") from error


def prepare_mono_audio(source: Path, target: Path) -> Path:
    """把同一音轨的各个声道混为单声道，保留原音频。"""
    if target.is_file():
        return target
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".m4a", delete=False) as file:
        temporary = Path(file.name)
    try:
        subprocess.run(
            [
                _ffmpeg_executable(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-i", str(source), "-map", "0:a:0", "-vn",
                "-ac", "1", "-ar", "24000", "-c:a", "aac", "-b:a", "64k", str(temporary),
            ],
            check=True,
            timeout=300,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if not inspect_audio(temporary.read_bytes(), ".m4a"):
            raise ValueError("输出仍含多个声道")
        temporary.replace(target)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise RuntimeError("录音无法转换为单声道") from error
    finally:
        temporary.unlink(missing_ok=True)
    return target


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
    task_id: str,
    on_task: Callable[[str], None],
) -> dict:
    base, key, model = aliyun_credentials()
    headers = {"Authorization": f"Bearer {key}"}
    with httpx.Client(timeout=60) as client:
        if not task_id:
            file_url = _upload(client, path, headers, model)
            parameters = {
                "channel_id": [0], "language_hints": ["zh"], "diarization_enabled": True,
            }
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
                speaker = sentence.get("speaker_id")
                speaker = int(speaker) if str(speaker).isdecimal() else None
                segments.append({
                    "start_ms": sentence.get("begin_time"),
                    "end_ms": sentence.get("end_time"),
                    "speaker_id": speaker,
                    "text": content,
                })
    return segments


def render_raw_transcript(segments: list[dict]) -> str:
    lines = []
    for item in segments:
        speaker = speaker_label(item["speaker_id"])
        timecode = ""
        if item["start_ms"] is not None and item["end_ms"] is not None:
            timecode = f"[{item['start_ms']}–{item['end_ms']} ms] "
        lines.append(f"{timecode}{speaker}：{item['text']}")
    return "\n".join(lines)


def speaker_label(speaker_id: int | str | None) -> str:
    return "说话人待确认" if speaker_id is None else f"说话人 {speaker_id}"


def speaker_notice(segments: list[dict]) -> str | None:
    speakers = {str(item["speaker_id"]) for item in segments if item["speaker_id"] is not None}
    missing = sum(item["speaker_id"] is None for item in segments)
    if not speakers:
        return "未识别出说话人，请在确认转写时校对。"
    if missing:
        return f"有 {missing} 个片段的说话人待确认，请在确认转写时校对。"
    if len(speakers) == 1:
        return "只识别到 1 位说话人，请在确认转写时核对。"
    return None
