import math
import struct
import wave
from pathlib import Path

import pytest

from src.pipeline import wizard
from src.services import aliyun_asr
from src.storage.session_store import SessionStore


def _response(payload, status=200):
    class Response:
        status_code = status
        is_success = status < 400

        def json(self):
            return payload

    return Response()


def _write_stereo_wav(path: Path) -> None:
    rate = 16000
    frames = bytearray()
    for index in range(rate):
        left = int(8000 * math.sin(2 * math.pi * 440 * index / rate))
        right = int(8000 * math.sin(2 * math.pi * 660 * index / rate))
        frames.extend(struct.pack("<hh", left, right))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(frames)


def test_prepare_mono_audio_mixes_channels_and_keeps_source(tmp_path):
    source = tmp_path / "interview.wav"
    target = tmp_path / "dialogue_asr_mono.m4a"
    _write_stereo_wav(source)
    original = source.read_bytes()
    assert aliyun_asr.inspect_audio(original, ".wav") is False

    aliyun_asr.prepare_mono_audio(source, target)

    assert source.read_bytes() == original
    assert aliyun_asr.inspect_audio(target.read_bytes(), ".m4a") is True
    assert aliyun_asr.prepare_mono_audio(source, target) == target


def test_recognize_always_requests_speaker_diarization(tmp_path, monkeypatch):
    audio = tmp_path / "dialogue.m4a"
    audio.write_bytes(b"mono-audio")
    monkeypatch.setattr(
        aliyun_asr, "aliyun_credentials",
        lambda: ("https://ws.cn-beijing.maas.aliyuncs.com", "key", "qwen-audio"),
    )
    captured = {}

    class Client:
        def __init__(self, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None, params=None):
            if url.endswith("/uploads"):
                return _response({
                    "data": {
                        "upload_dir": "uploads",
                        "oss_access_key_id": "id",
                        "signature": "sig",
                        "policy": "policy",
                        "x_oss_object_acl": "private",
                        "x_oss_forbid_overwrite": "true",
                        "upload_host": "https://oss.example.com",
                    }
                })
            if "/tasks/" in url:
                return _response({
                    "output": {
                        "task_status": "SUCCEEDED",
                        "results": [{
                            "subtask_status": "SUCCEEDED",
                            "transcription_url": "https://result.example.com/transcript.json",
                        }],
                    }
                })
            if url == "https://result.example.com/transcript.json":
                return _response({
                    "transcripts": [{"sentences": [
                        {"speaker_id": 0, "text": "请做自我介绍", "begin_time": 0, "end_time": 1000},
                        {"speaker_id": 1, "text": "我做过增长", "begin_time": 1000, "end_time": 2000},
                    ]}]
                })
            raise AssertionError(url)

        def post(self, url, headers=None, json=None, data=None, files=None, timeout=None):
            if url.endswith("/transcription"):
                captured["parameters"] = json["parameters"]
                return _response({"output": {"task_id": "task-1"}})
            return _response({})

    monkeypatch.setattr(aliyun_asr.httpx, "Client", Client)
    saved = []
    data = aliyun_asr.recognize(audio, task_id="", on_task=saved.append)

    assert captured["parameters"] == {
        "channel_id": [0], "language_hints": ["zh"], "diarization_enabled": True,
    }
    assert saved == ["task-1"]
    segments = aliyun_asr.transcript_segments(data)
    assert [item["speaker_id"] for item in segments] == [0, 1]
    rendered = aliyun_asr.render_raw_transcript(segments)
    assert "说话人 0：请做自我介绍" in rendered
    assert "说话人 1：我做过增长" in rendered
    assert aliyun_asr.speaker_notice(segments) is None


@pytest.mark.parametrize(("segments", "expected"), [
    ([{"speaker_id": 0, "text": "只有我在说"}], "只识别到 1 位说话人，请在确认转写时核对。"),
        (
            [{"speaker_id": 0, "text": "有编号"}, {"speaker_id": None, "text": "没编号"}],
            "有 1 个片段的说话人待确认，请在确认转写时校对。",
        ),
    (
        [{"speaker_id": 0, "text": "问"}, {"speaker_id": 1, "text": "答"}, {"speaker_id": None, "text": "短句"}],
        "有 1 个片段的说话人待确认，请在确认转写时校对。",
    ),
    (
        [{"speaker_id": None, "start_ms": None, "end_ms": None, "text": "全无编号"}],
        "未识别出说话人，请在确认转写时校对。",
    ),
])
def test_speaker_notice_allows_incomplete_diarization(segments, expected):
    assert aliyun_asr.speaker_notice(segments) == expected
    if segments[0]["speaker_id"] is None:
        assert aliyun_asr.render_raw_transcript(segments).startswith("说话人待确认：")


def test_transcript_segments_keep_numeric_speaker_ids_only():
    segments = aliyun_asr.transcript_segments({
        "transcripts": [{"sentences": [
            {"speaker_id": "0", "text": "数字字符串"},
            {"speaker_id": "spk-1", "text": "无法编号"},
            {"text": "缺少编号"},
        ]}]
    })
    assert [item["speaker_id"] for item in segments] == [0, None, None]


def _session_with_audio(tmp_path, filename):
    store = SessionStore(tmp_path)
    meta = store.create(dialogue_filename=filename, position="产品经理")
    path = store.uploads_dir(meta.session_id) / f"dialogue{Path(filename).suffix.lower()}"
    path.write_bytes(b"original-audio")
    return store, meta.session_id, path


def _two_speakers():
    return {"transcripts": [{"sentences": [
        {"speaker_id": 0, "text": "请介绍项目", "begin_time": 0, "end_time": 10},
        {"speaker_id": 1, "text": "我负责增长", "begin_time": 11, "end_time": 20},
    ]}]}


def test_multichannel_audio_is_mixed_before_recognition(tmp_path, monkeypatch):
    store, session_id, original = _session_with_audio(tmp_path, "interview.wav")
    seen = {}

    def prepare(source, target):
        assert source == original
        assert target.name == "dialogue_asr_mono.m4a"
        target.write_bytes(b"mono-copy")
        return target

    def recognize(path, *, task_id, on_task):
        seen["path"] = path
        seen["task_id"] = task_id
        return _two_speakers()

    monkeypatch.setattr(wizard, "prepare_mono_audio", prepare)
    monkeypatch.setattr(wizard, "recognize", recognize)
    raw, notice = wizard.ParseWizard(store)._read_or_recognize_audio(session_id, "interview.wav", False)

    assert seen["path"].name == "dialogue_asr_mono.m4a"
    assert seen["task_id"] == ""
    assert original.read_bytes() == b"original-audio"
    assert seen["path"].read_bytes() == b"mono-copy"
    assert "说话人 0：请介绍项目" in raw
    assert "说话人 1：我负责增长" in raw
    assert notice is None
    assert store.get_meta(session_id).workflow_step == "audio_uploading"


def test_mono_audio_skips_mix_and_still_recognizes(tmp_path, monkeypatch):
    store, session_id, original = _session_with_audio(tmp_path, "interview.m4a")

    def prepare(*args, **kwargs):
        raise AssertionError("单声道不应再混音")

    def recognize(path, *, task_id, on_task):
        assert path == original
        assert task_id == ""
        return _two_speakers()

    monkeypatch.setattr(wizard, "prepare_mono_audio", prepare)
    monkeypatch.setattr(wizard, "recognize", recognize)
    raw, notice = wizard.ParseWizard(store)._read_or_recognize_audio(session_id, "interview.m4a", True)

    assert "说话人 0" in raw and "说话人 1" in raw
    assert notice is None
    assert not (original.parent / "dialogue_asr_mono.m4a").exists()


def test_existing_recognition_task_is_not_resubmitted(tmp_path, monkeypatch):
    store, session_id, original = _session_with_audio(tmp_path, "interview.wav")
    store.save_text_artifact(session_id, "audio_asr_task.txt", "task-existing")

    def prepare(*args, **kwargs):
        raise AssertionError("已有任务时不重新混音")

    def recognize(path, *, task_id, on_task):
        assert path == original
        assert task_id == "task-existing"
        return _two_speakers()

    monkeypatch.setattr(wizard, "prepare_mono_audio", prepare)
    monkeypatch.setattr(wizard, "recognize", recognize)
    wizard.ParseWizard(store)._read_or_recognize_audio(session_id, "interview.wav", False)


def test_mix_failure_stays_on_conversion_stage(tmp_path, monkeypatch):
    store, session_id, original = _session_with_audio(tmp_path, "interview.wav")

    def prepare(source, target):
        raise RuntimeError("录音无法转换为单声道")

    monkeypatch.setattr(wizard, "prepare_mono_audio", prepare)
    with pytest.raises(RuntimeError, match="无法转换为单声道"):
        wizard.ParseWizard(store)._read_or_recognize_audio(session_id, "interview.wav", False)

    assert store.get_meta(session_id).workflow_step == "audio_preparing"
    assert original.read_bytes() == b"original-audio"
    assert not (original.parent / "dialogue_asr_mono.m4a").exists()


def test_prepare_only_exposes_conversion_only_for_multichannel(tmp_path):
    parser = wizard.ParseWizard(SessionStore(tmp_path))
    stereo = parser.start(
        dialogue_bytes=b"stereo", dialogue_filename="a.wav", position="产品经理",
        audio_mono=False, prepare_only=True,
    )
    mono = parser.start(
        dialogue_bytes=b"mono", dialogue_filename="b.m4a", position="产品经理",
        audio_mono=True, prepare_only=True,
    )
    store = parser.store
    assert stereo["workflow_step"] == "audio_preparing"
    assert store.get_meta(stereo["session_id"]).audio_needs_mono_conversion is True
    assert mono["workflow_step"] == "audio_uploading"
    assert store.get_meta(mono["session_id"]).audio_needs_mono_conversion is False


def test_cleanup_restores_raw_text_when_speaker_labels_change(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    session_id = store.create().session_id
    store.save_json_artifact(session_id, "audio_asr_result.json", _two_speakers())

    class Model:
        def chat(self, prompt, **kwargs):
            return "说话人 0：请介绍项目\n说话人 0：我负责增长"

    monkeypatch.setattr(wizard, "get_llm_client_for", lambda stage: Model())
    cleaned = wizard.ParseWizard(store)._clean_audio(session_id)
    assert "说话人 0：请介绍项目" in cleaned
    assert "说话人 1：我负责增长" in cleaned
