import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import insight_routes
from src.models.schemas import AnalysisResult, QAItem
from src.models.session import SessionStatus
from src.services import review_insights, topic_guidance
from src.storage.session_store import SessionStore


@pytest.fixture
def session(tmp_path):
    store = SessionStore(tmp_path)
    sid = store.create(position="AI 产品经理").session_id
    store.save_qa_items(sid, [
        QAItem(id="q1", question="项目结果如何？你负责什么？", answer="我负责验证，结果还没有上线数据。"),
    ])
    review_insights.write_result(store.artifacts_dir(sid) / review_insights.SINGLE_FILE, {
        "groups": [
            {"topic": "项目结果", "parts": [{"qa_id": "q1", "question": "项目结果如何？"}]},
            {"topic": "个人职责与贡献", "parts": [{"qa_id": "q1", "question": "你负责什么？"}]},
        ],
    })
    return store, sid


def test_guidance_uses_selection_and_refreshes_after_analysis_change(session, monkeypatch):
    store, sid = session
    calls = []

    async def fake_model(prompt, payload, schema):
        calls.append(payload)
        await asyncio.sleep(0)
        return schema(assessment=["核对证据"], framework=["说明结论", "补充依据"], pitfalls=["避免虚构数据"])

    monkeypatch.setattr(review_insights, "ask_model", fake_model)

    async def build():
        category = topic_guidance.GuidanceTarget(topic="项目结果")
        target = topic_guidance.GuidanceTarget(topic="项目结果", qa_id="q1", question="项目结果如何？")
        other = topic_guidance.GuidanceTarget(topic="个人职责与贡献", qa_id="q1", question="你负责什么？")
        first, concurrent = await asyncio.gather(
            topic_guidance.get_guidance(store, sid, category),
            topic_guidance.get_guidance(store, sid, category),
        )
        assert first == concurrent == await topic_guidance.get_guidance(store, sid, category)
        assert len(calls) == 1
        assert calls[0]["mode"] == "类别"
        assert "answer" not in calls[0]
        await topic_guidance.get_guidance(store, sid, target)
        await topic_guidance.get_guidance(store, sid, other)
        assert calls[1]["excerpt"] == "项目结果如何？"
        assert calls[2]["excerpt"] == "你负责什么？"
        assert calls[1]["assessment"] == ""
        store.append_analysis(sid, AnalysisResult(qa_id="q1", assessment_point="检查上线效果"))
        await topic_guidance.get_guidance(store, sid, target)
        assert len(calls) == 4
        assert calls[3]["assessment"] == "检查上线效果"

    asyncio.run(build())


def test_guidance_rejects_mismatched_excerpt_and_allows_retry(session, monkeypatch):
    store, sid = session
    calls = 0

    async def fake_model(prompt, payload, schema):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("model not ready")
        return schema(assessment=["考察结果验证"], framework=["介绍目标", "给出证据"], pitfalls=["勿虚构"])

    monkeypatch.setattr(review_insights, "ask_model", fake_model)

    async def build():
        wrong = topic_guidance.GuidanceTarget(topic="项目结果", qa_id="q1", question="你负责什么？")
        with pytest.raises(review_insights.TrainingError) as error:
            await topic_guidance.get_guidance(store, sid, wrong)
        assert error.value.status_code == 404
        assert calls == 0
        target = topic_guidance.GuidanceTarget(topic="项目结果")
        with pytest.raises(RuntimeError):
            await topic_guidance.get_guidance(store, sid, target)
        assert (await topic_guidance.get_guidance(store, sid, target)).assessment == ["考察结果验证"]
        assert calls == 2

    asyncio.run(build())


def test_guidance_endpoint_validates_session_and_returns_sections(session, monkeypatch):
    store, sid = session
    app = FastAPI()
    app.dependency_overrides[insight_routes.require_activation] = lambda: None
    app.include_router(insight_routes.router)
    monkeypatch.setattr(insight_routes, "get_session_store", lambda: store)

    async def fake_model(prompt, payload, schema):
        return schema(assessment=["考察结果验证"], framework=["介绍目标", "给出证据"], pitfalls=["勿虚构"])

    monkeypatch.setattr(review_insights, "ask_model", fake_model)
    with TestClient(app) as client:
        url = f"/api/v1/sessions/{sid}/topic-guidance"
        request = {"topic": "项目结果", "qa_id": "q1", "question": "项目结果如何？"}
        assert client.post(url, json=request).status_code == 400
        store.update_meta_fields(sid, status=SessionStatus.COMPLETED)
        response = client.post(url, json=request)
        assert response.status_code == 200
        assert response.json()["framework"] == ["介绍目标", "给出证据"]
        assert client.post(url, json={**request, "topic": "其他"}).status_code == 404
