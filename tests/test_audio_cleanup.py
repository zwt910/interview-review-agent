import pytest

from src.pipeline import wizard
from src.storage.session_store import SessionStore


def test_audio_cleanup_includes_actual_recognition_segments(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    session_id = store.create().session_id
    store.save_json_artifact(session_id, "audio_asr_result.json", {
        "transcripts": [{"sentences": [{"speaker_id": 1, "text": "这场测试录音有实际内容。"}]}],
    })

    class Model:
        def chat(self, prompt, **kwargs):
            assert "这场测试录音有实际内容。" in prompt
            assert "{segments_json}" not in prompt
            return "说话人 1：这场测试录音有实际内容。"

    monkeypatch.setattr(wizard, "get_llm_client_for", lambda stage: Model())
    assert wizard.ParseWizard(store)._clean_audio(session_id) == "说话人 1：这场测试录音有实际内容。"


@pytest.mark.parametrize("response", [
    "请提供 `{segments_json}` 对应的 JSON 片段内容，我才能整理文稿。",
    "抱歉，未收到实际的 `{segments_json}`，请提供 JSON 片段。",
])
def test_audio_cleanup_rejects_model_requests_for_input(tmp_path, monkeypatch, response):
    store = SessionStore(tmp_path)
    session_id = store.create().session_id
    store.save_json_artifact(session_id, "audio_asr_result.json", {
        "transcripts": [{"sentences": [{"text": "这场测试录音有实际内容。"}]}],
    })

    class Model:
        def chat(self, prompt, **kwargs):
            return response

    monkeypatch.setattr(wizard, "get_llm_client_for", lambda stage: Model())
    with pytest.raises(RuntimeError, match="未返回可校对"):
        wizard.ParseWizard(store)._clean_audio(session_id)
    assert not (store.artifacts_dir(session_id) / "cleaned_transcript.txt").exists()
