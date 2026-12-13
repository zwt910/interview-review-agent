import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import routes
from src.models.schemas import AnalysisResult, QAItem
from src.models.session import SessionStatus, normalize_direction_key
from src.storage.session_store import SessionStore


def test_direction_key_normalizes_unicode_whitespace_and_case_but_not_semantics():
    assert normalize_direction_key("  ＡI   产品经理  ") == "ai 产品经理"
    assert normalize_direction_key("AI 产品经理") == normalize_direction_key(" ai  产品经理 ")
    assert normalize_direction_key("产品经理") != normalize_direction_key("产品岗")


def test_old_meta_without_new_fields_reads_with_empty_metadata_and_direction_key(tmp_path):
    store = SessionStore(tmp_path)
    session_id = store.create(position="产品经理").session_id
    legacy = {
        "session_id": session_id,
        "title": "旧复盘",
        "kind": "review",
        "status": "completed",
        "position": " 产品经理 ",
        "created_at": "2025-01-01T10:00:00",
        "updated_at": "2025-01-01T10:00:00",
    }
    store.meta_path(session_id).write_text(
        json.dumps(legacy, ensure_ascii=False), encoding="utf-8"
    )

    meta = store.get_meta(session_id)
    assert meta.direction_key == "产品经理"
    assert meta.company is None
    assert meta.interview_round is None
    assert meta.interview_date is None
    assert meta.interview_result is None


def test_session_info_update_only_changes_metadata_and_validates_date(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    meta = store.create(position="产品经理")
    session_id = meta.session_id
    store.update_meta_fields(session_id, status=SessionStatus.COMPLETED)
    store.save_qa_items(session_id, [QAItem(id="q1", question="结果如何？", answer="提升了 20%")])
    store.append_analysis(session_id, AnalysisResult(qa_id="q1", assessment_point="项目结果"))
    before_analyses = [item.model_dump() for item in store.list_analyses(session_id)]

    monkeypatch.setattr(routes, "get_session_store", lambda: store)
    app = FastAPI()
    app.include_router(routes.router)

    with TestClient(app) as client:
        response = client.patch(
            f"/api/v1/sessions/{session_id}/session-info",
            json={
                "position": " AI  产品经理 ",
                "company": "  示例科技 ",
                "interview_round": " 二面 ",
                "interview_date": "2026-12-11",
                "interview_result": "未通过",
            },
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["position"] == "AI 产品经理"
        assert payload["direction_key"] == "ai 产品经理"
        assert payload["company"] == "示例科技"
        assert payload["interview_round"] == "二面"
        assert payload["interview_date"] == "2026-12-11"
        assert payload["interview_result"] == "failed"
        assert payload["status"] == "completed"
        assert [item.model_dump() for item in store.list_analyses(session_id)] == before_analyses

        invalid = client.patch(
            f"/api/v1/sessions/{session_id}/session-info",
            json={"interview_date": "2026-02-30"},
        )
        assert invalid.status_code == 422
        assert store.get_meta(session_id).interview_date == "2026-12-11"

        cleared = client.patch(
            f"/api/v1/sessions/{session_id}/session-info",
            json={"company": "   ", "interview_result": ""},
        )
        assert cleared.status_code == 200
        cleared_payload = cleared.json()
        assert cleared_payload["company"] is None
        assert cleared_payload["interview_result"] is None
        assert cleared_payload["interview_date"] == "2026-12-11"


def test_legacy_session_routes_return_404_for_invalid_ids(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    monkeypatch.setattr(routes, "get_session_store", lambda: store)
    app = FastAPI()
    app.include_router(routes.router)

    with TestClient(app) as client:
        response = client.get("/api/v1/sessions/a..b/free-ask")
        assert response.status_code == 404


def test_store_create_accepts_optional_session_metadata(tmp_path):
    store = SessionStore(tmp_path)
    meta = store.create(
        position="产品经理",
        company="示例公司",
        interview_round="HR 面",
        interview_date="2026-12-10",
        interview_result="pending",
    )
    assert meta.direction_key == "产品经理"
    assert meta.company == "示例公司"
    assert meta.interview_round == "HR 面"
    assert meta.interview_date == "2026-12-10"
    assert meta.interview_result == "pending"


def test_session_store_rejects_path_traversal_and_session_info_route_returns_404(
    tmp_path, monkeypatch,
):
    store = SessionStore(tmp_path / "sessions")
    outside = tmp_path / "escaped"
    for invalid in ("../escaped", "a/b", "a\\b", ".", "a..b", "CON", "x" * 129):
        with pytest.raises(ValueError):
            store.session_dir(invalid)
    with pytest.raises(ValueError):
        store.create(session_id="../escaped", position="产品经理")
    assert not outside.exists()

    monkeypatch.setattr(routes, "get_session_store", lambda: store)
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app) as client:
        response = client.patch(
            "/api/v1/sessions/a..b/session-info",
            json={"company": "示例公司"},
        )
        assert response.status_code == 404
