"""凭记忆复盘。全部使用假模型，不调用真实 API。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from src.models.session import SessionStatus
from src.services.memory_review import MemoryReviewService, latest_success
from src.storage.resume_file_history import ResumeFileHistory
from src.storage.session_store import SessionStore


class FakeModel:
    def __init__(self):
        self.prompts: list[str] = []

    async def achat(self, prompt, **kwargs):
        self.prompts.append(prompt)
        if "失败题标记" in prompt and "请**只**分析这道面试题的「问题考察点」" in prompt:
            raise RuntimeError("模型不可用")
        if "请**只**分析这道面试题的「问题考察点」" in prompt:
            return "### 1. 问题考察点\n1. 看结果口径"
        if "不是录音原文" in prompt:
            return "### 1. 不妥之处\n- 没有给出指标"
        if "请按用户的修改要求，只重写这道题的「建议回答」" in prompt:
            return "### 1. 建议回答\n修订后的建议"
        if "请按用户的修改要求" in prompt:
            return "### 1. 合理回答\n修订后的合理回答"
        if "候选人这道题没有写下回忆回答" in prompt:
            return "### 1. 建议回答\n先说结论再补口径"
        if "不要阅读、不要复述" in prompt:
            return "### 1. 合理回答\n结合简历说明口径"
        raise AssertionError(prompt[:240])


def _assessment_prompts(fake: FakeModel) -> list[str]:
    return [prompt for prompt in fake.prompts if "请**只**分析这道面试题的「问题考察点」" in prompt]


def _issues_prompts(fake: FakeModel) -> list[str]:
    return [prompt for prompt in fake.prompts if "不是录音原文" in prompt]


def _suggested_prompts(fake: FakeModel) -> list[str]:
    return [prompt for prompt in fake.prompts if "候选人这道题没有写下回忆回答" in prompt]


@pytest.fixture
def store(tmp_path, monkeypatch):
    session_store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("src.services.memory_review.get_session_store", lambda: session_store)
    monkeypatch.setattr("src.api.memory_routes.get_session_store", lambda: session_store)
    from src.services import memory_review as memory_module

    memory_module._inflight.clear()
    return session_store


def _service(store) -> MemoryReviewService:
    return MemoryReviewService(store)


def _use_fake(monkeypatch) -> FakeModel:
    fake = FakeModel()
    monkeypatch.setattr("src.services.memory_review.get_llm_client_for", lambda _stage: fake)
    return fake


async def _analyze(service: MemoryReviewService, session_id: str, mode: str = "confirm") -> list[dict]:
    events = []
    async for event in service.analyze_events(session_id, mode):
        events.append(event)
    return events


def test_blank_position_is_rejected_before_write(store):
    service = _service(store)
    with pytest.raises(ValueError, match="面试岗位"):
        service.start(position="  ")
    with pytest.raises(ValueError, match="面试岗位"):
        store.create(kind="memory", position=" \n ")
    meta = store.create(kind="memory", position="后端工程师")
    assert meta.kind == "memory"
    assert meta.position == "后端工程师"
    assert meta.title.startswith("凭记忆复盘 · 后端工程师 · ")
    assert not (store.artifacts_dir(meta.session_id) / "dialogue_raw.txt").exists()


def test_empty_stem_blocks_analysis_and_keeps_cards(store):
    service = _service(store)
    created = service.start(position="后端工程师")
    session_id = created["session_id"]
    service.save_cards(session_id, [
        {"question": "怎么看结果？", "recall": "我说还行"},
        {"question": "   ", "recall": "这张也写了"},
    ])
    with pytest.raises(ValueError, match="题干为空不能进入分析"):
        service.confirm(session_id)
    state = service.read(session_id)
    assert len(state.cards) == 2
    assert state.cards[1].recall == "这张也写了"
    assert state.confirmed is False


def test_recall_and_unanswered_together_are_rejected(store):
    service = _service(store)
    session_id = service.start(position="后端工程师")["session_id"]
    service.save_cards(session_id, [{"question": "先保留", "recall": ""}])
    with pytest.raises(ValueError, match="没答上来"):
        service.save_cards(session_id, [{
            "question": "怎么看结果？",
            "recall": "我说还行",
            "unanswered": True,
        }])
    state = service.read(session_id)
    assert [card.question for card in state.cards] == ["先保留"]


def test_recall_diagnosis_reuses_assessment_and_revision_keeps_issues(store, monkeypatch):
    fake = _use_fake(monkeypatch)
    service = _service(store)
    session_id = service.start(position="后端工程师")["session_id"]
    service.save_cards(session_id, [
        {"id": "M1", "question": "怎么看结果？", "recall": "回忆哨兵RECALL"},
        {"id": "M2", "question": "只有题目", "recall": "  ", "unanswered": True},
    ])
    confirmed = service.confirm(session_id)
    assert confirmed["recalled_count"] == 1
    assert confirmed["question_only_count"] == 1

    events = asyncio.run(_analyze(service, session_id))
    assert events[0]["type"] == "progress"
    assert any(event["type"] == "card_done" for event in events)
    assert events[-1]["type"] == "done"
    state = service.read(session_id)
    recalled = state.cards[0]
    quiet = state.cards[1]
    recalled_version = latest_success(recalled)
    quiet_version = latest_success(quiet)
    assert recalled_version is not None and quiet_version is not None
    assert recalled_version.answer_kind == "reasonable"
    assert recalled_version.issues == ["没有给出指标"]
    assert recalled_version.revealed is False
    assert quiet_version.answer_kind == "suggested"
    assert quiet_version.issues == []
    assert quiet.unanswered is True
    assert any("回忆哨兵RECALL" in prompt for prompt in _issues_prompts(fake))
    assert all("回忆哨兵RECALL" not in prompt for prompt in _assessment_prompts(fake))
    assert all("回忆哨兵RECALL" not in prompt for prompt in fake.prompts if "不要阅读、不要复述" in prompt)
    assert all("无简历参照" not in prompt and "简历摘要" not in prompt for prompt in _issues_prompts(fake))
    assert any("无简历参照，改进回答受限" in prompt for prompt in fake.prompts if "不要阅读、不要复述" in prompt)
    assert _suggested_prompts(fake)
    assert not any("不妥之处" in prompt and "候选人这道题没有写下回忆回答" in prompt and "回忆哨兵" in prompt for prompt in fake.prompts)

    assessment_calls = len(_assessment_prompts(fake))
    same_stem = asyncio.run(service.correct(
        session_id, "M1", question="怎么看结果？", recall="新的回忆文字",
    ))
    updated = latest_success(same_stem.cards[0])
    assert len(same_stem.cards[0].versions) == 2
    assert updated.assessment_point == recalled_version.assessment_point
    assert len(_assessment_prompts(fake)) == assessment_calls
    assert any("新的回忆文字" in prompt for prompt in _issues_prompts(fake))
    assert updated.issues == ["没有给出指标"]
    assert updated.answer_kind == "reasonable"

    revised = asyncio.run(service.revise(session_id, "M1", feedback="更短一点", base_version=updated.version))
    latest = revised.cards[0].versions[-1]
    assert latest.assessment_point == updated.assessment_point
    assert latest.issues == updated.issues
    assert latest.answer_text == "修订后的合理回答"
    assert latest.revealed is False
    assert latest.recall == "新的回忆文字"
    assert revised.cards[0].recall == "新的回忆文字"
    assert revised.cards[0].question == "怎么看结果？"

    assessment_calls = len(_assessment_prompts(fake))
    changed = asyncio.run(service.correct(
        session_id, "M1", question="题干已经换成另一道", recall="新的回忆文字",
    ))
    changed_version = latest_success(changed.cards[0])
    assert len(_assessment_prompts(fake)) == assessment_calls + 1
    assert changed_version.question == "题干已经换成另一道"

    assessment_calls = len(_assessment_prompts(fake))
    cleared = asyncio.run(service.correct(
        session_id, "M1", question="题干已经换成另一道", recall="", unanswered=True,
    ))
    cleared_version = latest_success(cleared.cards[0])
    assert len(_assessment_prompts(fake)) == assessment_calls
    assert cleared_version.answer_kind == "suggested"
    assert cleared_version.issues == []
    assert cleared_version.unanswered is True
    assert cleared.cards[0].recall == ""


def test_one_question_failure_keeps_the_others_and_history_does_not_call_model(store, monkeypatch):
    fake = _use_fake(monkeypatch)
    service = _service(store)
    session_id = service.start(position="后端工程师")["session_id"]
    service.save_cards(session_id, [
        {"question": "失败题标记：这题会失败", "recall": "我当时含糊过去了"},
        {"question": "这题正常", "recall": "我说了指标"},
    ])
    service.confirm(session_id)
    events = asyncio.run(_analyze(service, session_id))
    assert events[-1]["type"] == "done"
    state = service.read(session_id)
    failed, ok = state.cards
    assert failed.question.startswith("失败题标记")
    assert failed.status == "failed"
    assert latest_success(failed) is None
    assert failed.recall == "我当时含糊过去了"
    assert latest_success(ok) is not None
    assert latest_success(ok).answer_text == "结合简历说明口径"

    def _explode(*_args, **_kwargs):
        raise AssertionError("打开历史或导出不应调用模型")

    monkeypatch.setattr("src.services.memory_review.get_llm_client_for", _explode)
    detail = store.get_detail(session_id)
    assert detail.memory is not None
    assert detail.memory.cards[1].question == "这题正常"
    exported, _position = service.export_markdown(session_id)
    assert exported.startswith("# 凭记忆复盘 · 后端工程师\n\n本记录根据回忆整理，只覆盖写下的题。")
    assert "结合简历说明口径" in exported
    assert "我当时含糊过去了" in exported
    failed_section = exported.split("## 2.")[0]
    assert "结合简历说明口径" not in failed_section
    assert fake.prompts  # 分析阶段确实用过假模型


def test_memory_session_does_not_write_shared_resume_history_or_dialogue(store, monkeypatch):
    added = []
    monkeypatch.setattr(ResumeFileHistory, "add", lambda self, filename, data, session_id: added.append(session_id))
    service = _service(store)
    created = service.start(
        position="后端工程师",
        resume_bytes=b"not-a-real-pdf",
        resume_filename="resume.pdf",
    )
    session_id = created["session_id"]
    assert added == []
    assert any("简历解析失败" in item for item in created["warnings"])
    artifacts = store.artifacts_dir(session_id)
    assert not (artifacts / "dialogue_raw.txt").exists()
    assert not (artifacts / "qa_items.json").exists()
    assert not (artifacts / "analyses.json").exists()
    assert not (artifacts / "interview_review.md").exists()
    assert store.get_meta(session_id).kind == "memory"
    assert ResumeFileHistory(store).list_items()["items"] == []
    service.save_cards(session_id, [{"question": "还记得的题", "recall": "大概这么答"}])
    service.confirm(session_id)
    exported, _position = MemoryReviewService(store).export_markdown(session_id)
    assert "根据回忆整理" in exported.splitlines()[2]
    assert "只覆盖写下的题" in exported
    assert not (artifacts / "dialogue_raw.txt").exists()


def test_pause_does_not_start_the_next_card_until_resume(store, monkeypatch):
    fake = _use_fake(monkeypatch)
    service = _service(store)
    session_id = service.start(position="后端工程师")["session_id"]
    service.save_cards(session_id, [
        {"question": "第一题怎么看结果", "recall": "先说了个大概"},
        {"question": "第二题怎么协作", "recall": "我说了对齐"},
    ])
    service.confirm(session_id)

    async def run():
        seen = []
        async for event in service.analyze_events(session_id, "confirm"):
            seen.append(event["type"])
            if event["type"] == "card_done" and event["card_id"] == "M1":
                service.pause(session_id)
            if event["type"] == "paused":
                assert not any("第二题怎么协作" in prompt for prompt in fake.prompts)
                service.resume(session_id)
        return seen

    seen = asyncio.run(run())
    assert "paused" in seen
    assert seen[-1] == "done"
    state = service.read(session_id)
    assert latest_success(state.cards[0]) is not None
    assert latest_success(state.cards[1]) is not None
    assert not (store.artifacts_dir(session_id) / "dialogue_raw.txt").exists()
    assert isinstance(store.root, Path)
