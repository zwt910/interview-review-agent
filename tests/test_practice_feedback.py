import asyncio

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.api import insight_routes as routes
from src.models.schemas import QAItem
from src.models.session import SessionStatus
from src.services import review_insights as insights
from src.storage.session_store import SessionStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    monkeypatch.setattr(routes, "get_session_store", lambda: store)
    return store


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_activation] = lambda: None
    with TestClient(app) as client:
        yield client


def test_sources_mark_duplicates_and_reject_both_generation_routes(store, client):
    for sid, raw in [
        ("old", "面试官：\n结果呢？  我：不错。"),
        ("new", "面试官: 结果呢? 我:不错。"),
        ("other", "面试官：另一个项目呢？"),
        ("missing", None),
        ("empty", " \n "),
    ]:
        store.create(session_id=sid, position="产品经理")
        store.update_meta_fields(sid, status=SessionStatus.COMPLETED)
        store.save_qa_items(sid, [QAItem(id="q1", question="结果呢？", answer="不错。")])
        if raw:
            store.save_text_artifact(sid, "dialogue_raw.txt", raw)
    response = client.get("/api/v1/cross-review/sources")
    groups = {item["session_id"]: item["duplicate_group"] for item in response.json()["sources"]}
    assert groups["old"] and groups["old"] == groups["new"]
    assert not any(groups[sid] for sid in ("other", "missing", "empty"))
    for suffix in ("", "/stream"):
        result = client.post("/api/v1/cross-review" + suffix, json={"session_ids": ["old", "new", "other"]})
        assert result.status_code == 400
        assert "相同的面试原文" in result.json()["detail"]
    ids = ["new", "other", "missing", "empty"]
    assert routes.validate_cross_sources(store, routes.CrossReviewRequest(session_ids=ids)) == ids


@pytest.fixture
def practice(store):
    cross_id = store.save_cross_review({"sources": [], "training": []}).session_id
    cycle = {
        "cycle_id": "cycle",
        "focus_snapshot": {
            "gap_summary": "缺少依据",
            "practice": "说明指标",
            "answer_framework": ["给结论", "说指标", "讲依据"],
            "evidence": [{
                "evidence_id": "ev",
                "question": "结果如何？",
                "original_answer_snapshot": "效果很好",
            }],
        },
        "selected_evidence_id": "ev",
        "status": "awaiting_validation",
        "active_attempt_id": "v1",
        "practice_attempts": [{
            "version": 1, "attempt_id": "v1", "answer_text": "指标是转人工率", "completed_at": "2026-01-01",
        }],
    }
    store.save_cross_training_state(cross_id, {"active_cycle_id": "cycle", "cycles": [cycle]})
    return cross_id


body = {"cycle_id": "cycle", "attempt_id": "v1"}


def _response(output_type, quote="转人工率"):
    return output_type(
        covered=[{"point": "说明了指标", "quote": quote}],
        missing=["缺少分母"],
        next_step="解释指标口径",
    )


def test_invalid_citation_and_model_error_leave_answer_retryable(store, client, practice, monkeypatch):
    url = f"/api/v1/cross-review/{practice}/training/feedback"
    calls = []

    async def ask(prompt, data, output_type):
        calls.append(data)
        if len(calls) == 1:
            return _response(output_type, "效果很好")  # 只在原回答出现
        if len(calls) == 2:
            raise RuntimeError("服务异常")
        return _response(output_type)

    monkeypatch.setattr(insights, "ask_model", ask)
    for _ in range(2):
        assert client.post(url, json=body).status_code == 502
        cycle = store.load_cross_training_state(practice)["cycles"][0]
        assert cycle["status"] == "awaiting_validation"
        assert "feedback" not in cycle["practice_attempts"][0]
    result = client.post(url, json=body)
    assert result.status_code == 200
    assert result.json()["feedback"]["covered"][0]["quote"] == "转人工率"
    assert client.post(url, json=body).json() == result.json()
    assert len(calls) == 3
    assert calls[-1]["answer_text"] == "指标是转人工率"
    assert calls[-1]["original_answer"] == "效果很好"
    assert calls[-1]["practice"] == "说明指标"
    assert client.post(url, json={**body, "cycle_id": "missing"}).status_code == 404


def test_concurrent_feedback_keeps_new_draft_and_prevents_duplicate_model_calls(store, practice, monkeypatch):
    request = routes.TrainingFeedbackRequest(**body)

    async def ask(prompt, data, output_type):
        with pytest.raises(HTTPException) as duplicate:
            await routes.check_training_attempt(practice, request)
        assert duplicate.value.status_code == 409
        await routes.save_training_draft(practice, routes.TrainingDraftRequest(
            **body, evidence_id="ev", base_updated_at=None, answer_text="第二版草稿",
        ))
        return _response(output_type)

    monkeypatch.setattr(insights, "ask_model", ask)
    result = asyncio.run(routes.check_training_attempt(practice, request))
    cycle = store.load_cross_training_state(practice)["cycles"][0]
    old, new = cycle["practice_attempts"]
    assert old["feedback"] == result["feedback"]
    assert cycle["status"] == "practicing"
    assert new["answer_text"] == "第二版草稿"
    assert "feedback" not in new
    with pytest.raises(HTTPException) as draft:
        asyncio.run(routes.check_training_attempt(practice, routes.TrainingFeedbackRequest(
            cycle_id="cycle", attempt_id=new["attempt_id"],
        )))
    assert draft.value.status_code == 409


def test_feedback_rechecks_original_attempt_before_save(store, practice, monkeypatch):
    async def ask(prompt, data, output_type):
        state = store.load_cross_training_state(practice)
        state["cycles"][0]["practice_attempts"][0]["answer_text"] = "已修改"
        store.save_cross_training_state(practice, state)
        return _response(output_type)

    monkeypatch.setattr(insights, "ask_model", ask)
    with pytest.raises(HTTPException) as changed:
        asyncio.run(routes.check_training_attempt(practice, routes.TrainingFeedbackRequest(**body)))
    assert changed.value.status_code == 409
    assert "feedback" not in store.load_cross_training_state(practice)["cycles"][0]["practice_attempts"][0]


def test_validation_forwards_time_confirmation(client, monkeypatch, practice):
    async def validate(store, cross_id, target, **kwargs):
        return {"confirmed": kwargs.get("confirm_after_practice", False)}

    monkeypatch.setattr(insights, "validate_training_cycle", validate)
    url = f"/api/v1/cross-review/{practice}/training/validate"
    payload = {"cycle_id": "cycle", "target_session_id": "target"}
    assert client.post(url, json=payload).json()["result"]["confirmed"] is False
    payload["confirm_after_practice"] = True
    assert client.post(url, json=payload).json()["result"]["confirmed"] is True


@pytest.mark.parametrize("error, message", [
    (PermissionError(), "权限"),
    (insights.TrainingError("单场统计异常"), "单场统计异常"),
])
def test_generation_error_messages(store, monkeypatch, error, message):
    async def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(insights, "generate_cross", fail)
    with pytest.raises(HTTPException) as failure:
        asyncio.run(routes.run_cross_review(store, ["a", "b"]))
    assert message in failure.value.detail
