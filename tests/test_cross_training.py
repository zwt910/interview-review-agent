import asyncio
import json
from datetime import date, timedelta

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import insight_routes
from src.models.schemas import MemoryCard, MemoryState, MemoryVersion, QAItem
from src.models.session import SessionStatus
from src.services import review_insights as insights
from src.storage.session_store import SessionStore


def _source(store, session_id, *, position="产品经理", date="2026-12-01", answer="原回答"):
    meta = store.create(
        session_id=session_id,
        title=session_id,
        position=position,
        company=f"{session_id} 公司",
        interview_round="一面",
        interview_date=date,
        interview_result="passed",
    )
    store.update_meta_fields(session_id, status=SessionStatus.COMPLETED)
    store.save_qa_items(session_id, [QAItem(id="q1", question="结果如何？", answer=answer)])
    insights.write_result(store.artifacts_dir(session_id) / insights.SINGLE_FILE, {
        "groups": [{"topic": "项目结果", "parts": [{"qa_id": "q1", "question": "结果如何？"}]}],
    })
    return meta


def _candidate(
    candidate_id,
    direction_key,
    ability,
    evidence,
    *,
    category="项目结果",
    gap_summary=None,
    answer_framework=None,
):
    return {
        "candidate_id": candidate_id,
        "direction_key": direction_key,
        "category": category,
        "gap_summary": gap_summary or "回答只给了结论，没有说明衡量口径和依据。",
        "answer_framework": answer_framework or ["先给结论", "说明衡量口径", "补充依据和影响"],
        "ability": ability,
        "practice": f"重答一次：{ability}",
        "coverage": 2,
        "evidence_count": len(evidence),
        "kind": "repeat",
        "selectable": True,
        "rank": 1,
        "highlighted": True,
        "topics": ["项目结果"],
        "latest_date": "2026-12-01",
        "evidence": evidence,
    }


def _evidence(evidence_id, session_id, quote, answer):
    return {
        "evidence_id": evidence_id,
        "session_id": session_id,
        "qa_id": "q1",
        "question": "结果如何？",
        "quote": quote,
        "topics": ["项目结果"],
        "analysis_version": 1,
        "original_answer_snapshot": answer,
        "assessment_snapshot": "项目结果",
        "issues_snapshot": ["缺少衡量口径"],
    }


def _save_cross(store, source_ids, candidates, *, direction_key="产品经理", mode="single"):
    sources = []
    for session_id in source_ids:
        source, _ = insights.session_questions(store, session_id)
        sources.append(source)
    result = {
        "schema_version": 1,
        "created_at": "2026-12-11T10:00:00",
        "scope": {
            "mode": mode,
            "directions": [{
                "direction_key": direction_key,
                "position": "产品经理",
                "session_count": len(source_ids),
            }],
        },
        "sources": sources,
        "topics": [],
        "topics_by_direction": [],
        "training": candidates,
        "training_by_direction": [],
        "training_status": "ready",
    }
    meta = store.save_cross_review(result)
    store.save_cross_training_state(meta.session_id, insights.default_training_state())
    return meta.session_id


def test_training_candidates_rank_ties_dedupe_and_keep_verbatim_snapshots():
    data = {
        "a": {
            "q1": {"question": "结果如何？", "answer": "结果提升了20%但没说基准", "version": 1},
            "q2": {"question": "如何沟通？", "answer": "我负责协调三方", "version": 1},
        },
        "b": {
            "q1": {"question": "结果如何？", "answer": "效果不错", "version": 1},
            "q2": {"question": "如何沟通？", "answer": "开了几次会", "version": 1},
        },
    }
    summaries = {
        "a": {"groups": [
            {"topic": "项目结果", "parts": [{"qa_id": "q1", "question": "结果如何？"}]},
            {"topic": "沟通协作", "parts": [{"qa_id": "q2", "question": "如何沟通？"}]},
        ]},
        "b": {"groups": [
            {"topic": "项目结果", "parts": [{"qa_id": "q1", "question": "结果如何？"}]},
            {"topic": "沟通协作", "parts": [{"qa_id": "q2", "question": "如何沟通？"}]},
        ]},
    }
    sources = {
        "a": {"created_at": "2026-12-01T10:00:00", "interview_date": "2026-12-01"},
        "b": {"created_at": "2026-12-01T11:00:00", "interview_date": "2026-12-01"},
    }
    output = insights.TrainingOutput.model_validate({"gaps": [
        {"category": "项目结果", "gap_summary": "结果表达过于主观，没有指标和比较基准。",
         "answer_framework": ["先给结果结论", "说明指标和口径", "补充基准与影响"],
         "ability": "说明结果口径", "practice": "补指标和基准", "evidence": [
            {"session_id": "a", "qa_id": "q1", "quote": "结果提升了20%"},
            {"session_id": "b", "qa_id": "q1", "quote": "效果不错"},
            {"session_id": "a", "qa_id": "q1", "quote": "结果提升了20%"},
        ]},
        {"category": "沟通协作", "gap_summary": "描述协作时只说了开会，没有说明分工。",
         "answer_framework": ["说明目标", "说明参与方分工", "说明推进机制"],
         "ability": "说明协作方式", "practice": "说清分工", "evidence": [
            {"session_id": "a", "qa_id": "q2", "quote": "协调三方"},
            {"session_id": "b", "qa_id": "q2", "quote": "开了几次会"},
        ]},
        {"category": "沟通协作", "gap_summary": "描述协作后没有补充推进结果。",
         "answer_framework": ["说明目标", "说明协作动作", "补充协作结果"],
         "ability": "补充协作结果", "practice": "补充结果", "evidence": [
            {"session_id": "a", "qa_id": "q2", "quote": "协调三方"},
        ]},
    ]})
    directions = {"a": "产品经理", "b": "产品经理"}
    ranked = insights.validated_training(
        output, data, summaries, direction_by_session=directions, sources=sources,
    )
    assert [item["rank"] for item in ranked] == [1, 1, 3]
    assert [item["kind"] for item in ranked] == ["repeat", "repeat", "observation"]
    selectable_ids = [item["candidate_id"] for item in ranked[:2]]
    assert selectable_ids == sorted(selectable_ids)
    first = next(item for item in ranked if item["ability"] == "说明结果口径")
    assert first["category"] == "项目结果"
    assert first["gap_summary"] == "结果表达过于主观，没有指标和比较基准。"
    assert first["answer_framework"] == ["先给结果结论", "说明指标和口径", "补充基准与影响"]
    assert first["coverage"] == 2
    assert first["evidence_count"] == 2
    assert len(first["evidence"]) == 2
    assert first["evidence"][0]["original_answer_snapshot"] == data["a"]["q1"]["answer"]
    assert first["evidence"][0]["quote"] in first["evidence"][0]["original_answer_snapshot"]

    reversed_output = insights.TrainingOutput.model_validate({"gaps": list(reversed(output.gaps))})
    reversed_ranked = insights.validated_training(
        reversed_output, data, summaries, direction_by_session=directions, sources=sources,
    )
    assert [item["candidate_id"] for item in reversed_ranked] == [
        item["candidate_id"] for item in ranked
    ]
    assert [item["rank"] for item in reversed_ranked] == [1, 1, 3]


def test_cross_analysis_retains_distinct_questions_and_checks_project_and_strength_sources(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    _source(store, "a")
    _source(store, "b", answer="好很多")
    items = [
        QAItem(id="q1", question="星河客服效果怎么样？", answer="很好"),
        QAItem(id="q2", question="为什么沿用此方案？", answer="因为反馈好"),
        QAItem(id="q3", question="如何统计满意度？", answer="满意评价数除以总评价数"),
    ]
    store.save_qa_items("a", items)
    store.save_json_artifact("a", insights.SINGLE_FILE, {"groups": [
        {"topic": topic, "parts": [{"qa_id": item.id, "question": item.question}]}
        for item, topic in zip(items, ["项目结果", "方案决策", "方案决策"])
    ]})
    common = {
        "category": "项目结果", "gap_summary": "只描述主观感受。",
        "answer_framework": ["列出目标", "说明衡量方法", "核对结果"],
        "ability": "说明依据", "practice": "说清口径",
        "evidence": [
            {"session_id": "a", "qa_id": "q1", "quote": "很好"},
            {"session_id": "b", "qa_id": "q1", "quote": "好很多"},
        ],
    }
    extended = {
        **common, "ability": "评价产品效果需要有依据",
        "evidence": common["evidence"] + [
            {"session_id": "a", "qa_id": "q1", "quote": "好"},
            {"session_id": "a", "qa_id": "q2", "quote": "因为反馈好", "reason": "沿用决策缺少效果依据"},
            {"session_id": "a", "qa_id": "q3", "quote": "总评价数"},
            {"session_id": "a", "qa_id": "q3"},
        ],
    }
    project = {"session_id": "a", "project": "星河客服", "intent": "评估效果",
               "qa_ids": ["q1", "q2"], "takeaway": "准备衡量依据"}
    strength = {"session_id": "a", "qa_id": "q3", "quote": "满意评价数除以总评价数", "takeaway": "说清分母"}

    async def fake_model(instructions, data, output_type):
        return output_type.model_validate({
            "gaps": [common, extended, {"category": "坏数据"}],
            "projects": [project, project, {**project, "qa_ids": ["q1", "q3"]},
                         {**project, "qa_ids": ["q2", "q1"]}, {**project, "qa_ids": ["q1", "qX"]},
                         {**project, "qa_ids": ["q3"], "project": "虚构项目"}],
            "strengths": [strength, strength, {**strength, "quote": "改写"},
                          {**strength, "qa_id": "q1", "quote": "很好"}],
        })

    monkeypatch.setattr(insights, "ask_model", fake_model)
    result = asyncio.run(insights.generate_cross(store, ["a", "b"]))
    assert [(row["rank"], row["coverage"], row["evidence_count"]) for row in result["training"]] == [
        (1, 2, 3), (2, 2, 2),
    ]
    assert result["training"][0]["evidence"][-1]["reason"] == "沿用决策缺少效果依据"
    assert [(row["project"], row["qa_ids"]) for row in result["projects"]] == [
        ("星河客服", ["q1", "q2"]), ("", ["q3"]),
    ]
    assert result["strengths"] == [{**strength, "question": items[2].question, "direction_key": "产品经理"}]


def test_mixed_directions_require_explicit_confirmation_and_keep_statistics_separate(
    tmp_path, monkeypatch,
):
    store = SessionStore(tmp_path)
    product = _source(store, "product-1", position="产品经理", answer="产品原回答")
    operations = _source(store, "ops-1", position="运营经理", answer="运营原回答")
    calls = []

    async def fake_model(instructions, data, output_type):
        assert output_type is insights.TrainingOutput
        source, = data["sources"]
        source_id = source["session_id"]
        calls.append(source_id)
        assert set(data["questions"]) == {source_id}
        assert set(data["questions"][source_id]["q1"]) == {"question", "answer", "assessment", "topics"}
        assert not (
            {"company", "interview_round", "interview_date", "interview_result"}
            & set(source)
        )
        assert "passed" not in json.dumps(data, ensure_ascii=False)
        return output_type.model_validate({"gaps": [
            {"category": "项目结果", "gap_summary": "结果表达缺少可核对的指标口径。",
             "answer_framework": ["给出结论", "说明指标口径", "补充结果影响"],
             "ability": "说明结果口径", "practice": "补指标", "evidence": [
                {"session_id": product.session_id, "qa_id": "q1", "quote": "产品原回答"},
                {"session_id": operations.session_id, "qa_id": "q1", "quote": "运营原回答"},
            ]},
        ]})

    monkeypatch.setattr(insights, "ask_model", fake_model)
    monkeypatch.setattr(insight_routes, "get_session_store", lambda: store)
    app = FastAPI()
    app.include_router(insight_routes.router)
    payload = {"session_ids": [product.session_id, operations.session_id]}

    with TestClient(app) as client:
        rejected = client.post("/api/v1/cross-review", json=payload)
        assert rejected.status_code == 400
        assert "不同求职方向" in rejected.json()["detail"]

        response = client.post(
            "/api/v1/cross-review",
            json={**payload, "confirm_mixed_directions": True},
        )
        assert response.status_code == 200
        result = response.json()["result"]
        assert sorted(calls) == sorted([product.session_id, operations.session_id])
        assert result["scope"]["mode"] == "mixed"
        assert result["meta"]["title"].startswith("跨场训练 · 混合方向")
        by_direction = {
            item["direction_key"]: item for item in result["topics_by_direction"]
        }
        assert by_direction["产品经理"]["topics"][0]["coverage"] == 1
        assert by_direction["运营经理"]["topics"][0]["coverage"] == 1
        training = {
            item["direction_key"]: item["training"]
            for item in result["training_by_direction"]
        }
        assert training["产品经理"][0]["kind"] == "observation"
        assert training["运营经理"][0]["kind"] == "observation"


def _training_fixture(tmp_path):
    store = SessionStore(tmp_path)
    first = _source(store, "source-a", answer="结果提升了20%但没说基准")
    second = _source(store, "source-b", answer="效果不错但没说指标")
    target = _source(
        store,
        "target-next",
        date=(date.today() + timedelta(days=1)).isoformat(),
        answer="我先说明目标，再补充了指标和基准，所以结果可核对。",
    )
    candidates = [
        _candidate("cand_a", "产品经理", "说明结果口径", [
            _evidence("ev_a1", first.session_id, "结果提升了20%", "结果提升了20%但没说基准"),
            _evidence("ev_a2", second.session_id, "效果不错", "效果不错但没说指标"),
        ]),
        _candidate("cand_b", "产品经理", "说明协作方式", [
            _evidence("ev_b1", first.session_id, "结果提升了20%", "结果提升了20%但没说基准"),
            _evidence("ev_b2", second.session_id, "效果不错", "效果不错但没说指标"),
        ], category="沟通协作", gap_summary="描述协作时没有说清分工和推进方式。"),
    ]
    cross_id = _save_cross(store, [first.session_id, second.session_id], candidates)
    return store, cross_id, target.session_id


def _save_draft(store, cross_id, cycle_id, evidence_id, answer):
    state = insights.load_training_state(store, cross_id)
    cycle = next(item for item in state["cycles"] if item["cycle_id"] == cycle_id)
    attempt = next(
        (item for item in cycle.get("practice_attempts", [])
         if item.get("attempt_id") == cycle.get("active_attempt_id")),
        None,
    )
    return insights.save_training_draft(
        store, cross_id, answer, cycle_id=cycle_id, evidence_id=evidence_id,
        attempt_id=attempt.get("attempt_id") if attempt else None,
        base_updated_at=attempt.get("updated_at") if attempt else None,
    )


def _complete_cycle(store, cross_id, candidate_id="cand_a", evidence_id="ev_a1", answer="重答版本"):
    state = insights.select_training_focus(store, cross_id, candidate_id)
    cycle_id = state["active_cycle_id"]
    insights.select_training_evidence(store, cross_id, evidence_id, cycle_id=cycle_id)
    _save_draft(store, cross_id, cycle_id, evidence_id, answer)
    insights.complete_training_attempt(store, cross_id, cycle_id=cycle_id)
    return cycle_id


def test_training_cycle_persists_versions_switches_once_and_filters_next_targets(tmp_path):
    store, cross_id, target_id = _training_fixture(tmp_path)
    state = insights.select_training_focus(store, cross_id, "cand_a")
    cycle_id = state["active_cycle_id"]
    state = insights.select_training_evidence(store, cross_id, "ev_a1", cycle_id=cycle_id)
    assert state["cycles"][0]["status"] == "practicing"
    _save_draft(store, cross_id, cycle_id, "ev_a1", "旧题草稿")
    state = insights.select_training_evidence(store, cross_id, "ev_a2", cycle_id=cycle_id)
    assert state["cycles"][0]["practice_attempts"] == []
    insights.select_training_evidence(store, cross_id, "ev_a1", cycle_id=cycle_id)

    _save_draft(store, cross_id, cycle_id, "ev_a1", "   ")
    try:
        insights.complete_training_attempt(store, cross_id, cycle_id=cycle_id)
        raise AssertionError("空重答不应完成")
    except insights.TrainingError as error:
        assert error.status_code == 422

    _save_draft(store, cross_id, cycle_id, "ev_a1", "第一版重答")
    state = insights.complete_training_attempt(store, cross_id, cycle_id=cycle_id)
    assert state["cycles"][0]["status"] == "awaiting_validation"
    _save_draft(store, cross_id, cycle_id, "ev_a1", "第二版重答")
    state = insights.complete_training_attempt(store, cross_id, cycle_id=cycle_id)
    attempts = state["cycles"][0]["practice_attempts"]
    assert [(item["version"], item["answer_text"]) for item in attempts] == [
        (1, "第一版重答"), (2, "第二版重答"),
    ]
    assert all(item["completed_at"] for item in attempts)

    persisted = insights.load_training_state(store, cross_id)
    assert persisted["active_cycle_id"] == cycle_id
    assert persisted["cycles"][0]["status"] == "awaiting_validation"
    targets = insights.list_validation_targets(store, cross_id, cycle_id=cycle_id)
    assert [item["session_id"] for item in targets] == [target_id]
    detail = insights.cross_review_detail(store, cross_id)
    assert [item["session_id"] for item in detail["available_validation_targets"]] == [target_id]

    try:
        insights.select_training_focus(store, cross_id, "cand_b")
        raise AssertionError("已完成重答后切换重点必须确认")
    except insights.TrainingError as error:
        assert error.status_code == 409
    switched = insights.select_training_focus(
        store, cross_id, "cand_b", confirm_end_current=True,
    )
    assert len(switched["cycles"]) == 2
    assert switched["cycles"][0]["status"] == "ended"
    assert switched["active_cycle_id"] == switched["cycles"][1]["cycle_id"]
    assert sum(item["cycle_id"] == switched["active_cycle_id"] for item in switched["cycles"]) == 1


def test_unreadable_transcript_isolated_in_selector_and_validation(tmp_path, monkeypatch):
    store, cross_id, target_id = _training_fixture(tmp_path)
    _complete_cycle(store, cross_id)
    _source(store, "broken", date="2027-01-11")
    for sid in ("broken", "source-a"):
        (store.artifacts_dir(sid) / "dialogue_raw.txt").write_bytes(b"\xff")
    monkeypatch.setattr(insight_routes, "get_session_store", lambda: store)
    sources = asyncio.run(insight_routes.list_cross_sources())["sources"]
    assert {s["session_id"] for s in sources if s["source_unreadable"]} == {"broken", "source-a"}
    body = insight_routes.CrossReviewRequest(session_ids=["broken", target_id])
    with pytest.raises(insight_routes.HTTPException, match="无法读取"):
        insight_routes.validate_cross_sources(store, body)
    detail = insights.cross_review_detail(store, cross_id)
    assert [s["session_id"] for s in detail["available_validation_targets"]] == [target_id]


def test_validation_confirm_time_and_exclude_original_or_previously_verified_transcript(tmp_path, monkeypatch):
    store, cross_id, target_id = _training_fixture(tmp_path)
    monkeypatch.setattr(insights, "_now", lambda: "2026-12-12T12:00:00")
    store.update_meta_fields(target_id, interview_date="2026-12-12")
    store.save_text_artifact("source-a", "dialogue_raw.txt", "旧面试")
    store.save_text_artifact(target_id, "dialogue_raw.txt", "新的面试")
    for sid, text in [("previous", "旧面试"), ("copy", "新的面试"), ("undated", "后录面试")]:
        _source(store, sid, date="2026-12-13")
        store.save_text_artifact(sid, "dialogue_raw.txt", text)
    store.update_meta_fields("undated", interview_date=None, created_at="2026-12-13T00:00:00")
    cycle_id = _complete_cycle(store, cross_id)
    targets = insights.list_validation_targets(store, cross_id)
    assert {item["session_id"]: item["needs_time_confirmation"] for item in targets} == {
        target_id: True, "copy": False, "undated": True,
    }

    async def fake_model(instructions, data, output_type):
        return output_type(outcome="insufficient_evidence", opportunity=False)

    monkeypatch.setattr(insights, "ask_model", fake_model)
    with pytest.raises(insights.TrainingError, match="确认"):
        asyncio.run(insights.validate_training_cycle(store, cross_id, target_id, cycle_id=cycle_id))
    result = asyncio.run(insights.validate_training_cycle(
        store, cross_id, target_id, cycle_id=cycle_id, confirm_after_practice=True,
    ))
    assert [item["session_id"] for item in result["available_targets"]] == ["undated"]
    store.delete(target_id)
    assert [item["session_id"] for item in insights.list_validation_targets(store, cross_id)] == ["undated"]


def test_validation_drops_rewritten_quotes_and_model_failure_keeps_retry_state(tmp_path, monkeypatch):
    store, cross_id, target_id = _training_fixture(tmp_path)
    cycle_id = _complete_cycle(store, cross_id)

    async def valid_model(instructions, data, output_type):
        assert output_type is insights.ValidationOutput
        return output_type.model_validate({
            "outcome": "improved",
            "summary": "已经补充指标",
            "reason": "目标信息出现",
            "evidence": [
                {"session_id": target_id, "qa_id": "q1", "quote": "补充了指标和基准", "kind": "improved"},
                {"session_id": target_id, "qa_id": "q1", "quote": "我解释了指标", "kind": "repeat"},
                {"session_id": "other", "qa_id": "q1", "quote": "补充了指标和基准", "kind": "repeat"},
            ],
        })

    monkeypatch.setattr(insights, "ask_model", valid_model)
    result = asyncio.run(insights.validate_training_cycle(
        store, cross_id, target_id, cycle_id=cycle_id,
    ))
    validation = result["validation"]
    assert validation["outcome"] == "improved"
    assert [(item["quote"], item["kind"]) for item in validation["evidence"]] == [
        ("补充了指标和基准", "improved"),
    ]
    assert result["training_state"]["active_cycle_id"] is None

    second_cycle = _complete_cycle(
        store, cross_id, candidate_id="cand_b", evidence_id="ev_b1", answer="第二轮回答案",
    )

    async def failing_model(instructions, data, output_type):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(insights, "ask_model", failing_model)
    try:
        asyncio.run(insights.validate_training_cycle(
            store, cross_id, target_id, cycle_id=second_cycle,
        ))
        raise AssertionError("模型失败不应返回验证结果")
    except RuntimeError:
        pass
    state = insights.load_training_state(store, cross_id)
    active = next(item for item in state["cycles"] if item["cycle_id"] == second_cycle)
    assert active["status"] == "awaiting_validation"
    assert active["validations"] == []


def test_validation_recomputes_summary_and_reason_when_improvement_quote_is_invalid():
    output = insights.ValidationOutput.model_validate({
        "outcome": "improved", "summary": "已经改善", "reason": "给出了准确数据",
        "evidence": [
            {"session_id": "target", "qa_id": "q1", "quote": "提升了百分之十", "kind": "improved"},
            {"session_id": "target", "qa_id": "q1", "quote": "记不清了", "kind": "repeat"},
        ],
    })
    result = insights.validated_validation(
        output, {"session_id": "target"}, {"q1": {"question": "结果如何？", "answer": "记不清了"}},
    )
    assert result["outcome"] == "needs_practice"
    assert "重复" in result["summary"] and "已经改善" not in result["summary"]
    assert "重复" in result["reason"] and "准确数据" not in result["reason"]


def test_no_opportunity_overrides_even_an_exact_improvement_quote():
    output = insights.ValidationOutput.model_validate({
        "opportunity": False, "outcome": "improved", "summary": "已补充信息", "reason": "说清指标",
        "evidence": [{"session_id": "target", "qa_id": "q1", "quote": "指标", "kind": "improved"}],
    })
    result = insights.validated_validation(
        output, {"session_id": "target"}, {"q1": {"question": "想做什么？", "answer": "我喜欢看指标"}},
    )
    assert result["outcome"] == "insufficient_evidence"
    assert result["evidence"] == []
    assert "没有遇到" in result["summary"] and "说清指标" not in result["reason"]


def test_conflicting_validation_citation_forces_insufficient_evidence():
    output = insights.ValidationOutput.model_validate({
        "outcome": "partially_improved",
        "summary": "混合结论",
        "reason": "测试",
        "evidence": [
            {"session_id": "target", "qa_id": "q1", "quote": "补充了指标", "kind": "improved"},
            {"session_id": "target", "qa_id": "q1", "quote": "补充了指标", "kind": "repeat"},
        ],
    })
    result = insights.validated_validation(
        output,
        {"session_id": "target"},
        {"q1": {"question": "结果如何？", "answer": "我补充了指标"}},
    )
    assert result["outcome"] == "insufficient_evidence"
    assert result["evidence"] == []


def test_validation_sse_reports_real_stage_order_and_saves_result(tmp_path, monkeypatch):
    store, cross_id, target_id = _training_fixture(tmp_path)
    cycle_id = _complete_cycle(store, cross_id)

    async def fake_model(instructions, data, output_type):
        assert "interview_result" not in json.dumps(data, ensure_ascii=False)
        assert set(data["target_questions"]["q1"]) == {"question", "answer"}
        assert not (
            {"company", "interview_round", "interview_date", "interview_result"}
            & set(data["target_source"])
        )
        assert "interview_result" not in json.dumps(data["focus"], ensure_ascii=False)
        return output_type.model_validate({
            "outcome": "improved",
            "summary": "补充了指标",
            "reason": "目标信息出现",
            "evidence": [
                {"session_id": target_id, "qa_id": "q1", "quote": "补充了指标和基准", "kind": "improved"},
            ],
        })

    monkeypatch.setattr(insights, "ask_model", fake_model)
    monkeypatch.setattr(insight_routes, "get_session_store", lambda: store)
    app = FastAPI()
    app.include_router(insight_routes.router)
    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/cross-review/{cross_id}/training/validate/stream",
            json={"cycle_id": cycle_id, "target_session_id": target_id},
        )
        assert response.status_code == 200
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert [event["stage"] for event in events[:-1]] == [
            "prepare", "evidence", "validate", "save",
        ]
        assert events[-1]["type"] == "done"
        assert events[-1]["result"]["validation"]["outcome"] == "improved"
        state = insights.load_training_state(store, cross_id)
        assert state["cycles"][0]["validations"][0]["outcome"] == "improved"
        store.delete(target_id)
        detail = insights.cross_review_detail(store, cross_id)
        assert detail["missing_validation_targets"] == [target_id]


def test_generated_candidate_persists_new_fields_and_focus_snapshot(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    first = _source(store, "source-a", answer="星河项目结果提升了20%但没有基准")
    second = _source(store, "source-b", answer="远航项目效果不错但没有指标")

    async def fake_model(instructions, data, output_type):
        assert output_type is insights.TrainingOutput
        assert "3–5 个字符串步骤" in instructions
        return output_type.model_validate({"gaps": [{
            "category": "项目结果",
            "gap_summary": "被追问项目结果时，表达过于主观，没有指标和数据支撑。",
            "answer_framework": ["先给结果结论", "说明衡量指标和口径", "补充比较基准与影响"],
            "ability": "说明结果口径",
            "practice": "补充指标和基准",
            "evidence": [
                {"session_id": first.session_id, "qa_id": "q1", "quote": "结果提升了20%"},
                {"session_id": second.session_id, "qa_id": "q1", "quote": "效果不错"},
            ],
        }]})

    monkeypatch.setattr(insights, "ask_model", fake_model)
    result = asyncio.run(insights.generate_cross(store, [first.session_id, second.session_id]))
    cross_id = result["meta"]["session_id"]
    candidate = result["training"][0]
    assert candidate["category"] == "项目结果"
    assert 3 <= len(candidate["answer_framework"]) <= 5
    framework_text = "\n".join(candidate["answer_framework"])
    assert "星河项目" not in framework_text
    assert "远航项目" not in framework_text
    assert first.company not in framework_text
    assert second.company not in framework_text

    persisted_result = insights.read_result(store.artifacts_dir(cross_id) / insights.CROSS_FILE)
    persisted_candidate = persisted_result["training"][0]
    assert persisted_candidate["category"] == candidate["category"]
    assert persisted_candidate["gap_summary"] == candidate["gap_summary"]
    assert persisted_candidate["answer_framework"] == candidate["answer_framework"]

    state = insights.select_training_focus(store, cross_id, candidate["candidate_id"])
    focus = state["cycles"][0]["focus_snapshot"]
    assert focus["category"] == candidate["category"]
    assert focus["gap_summary"] == candidate["gap_summary"]
    assert focus["answer_framework"] == candidate["answer_framework"]
    reopened = insights.load_training_state(store, cross_id)
    assert reopened["cycles"][0]["focus_snapshot"] == focus


def test_old_cross_training_snapshot_is_not_enriched_on_read(tmp_path):
    store = SessionStore(tmp_path)
    first = _source(store, "legacy-a", answer="结果提升了20%但没有基准")
    sources = [insights.session_questions(store, first.session_id)[0]]
    legacy = {
        "sources": sources,
        "topics": [],
        "training": [{
            "ability": "说明结果口径",
            "practice": "补充指标和基准",
            "coverage": 1,
            "topics": ["项目结果"],
            "evidence": [
                {"session_id": first.session_id, "qa_id": "q1", "quote": "结果提升了20%", "topics": ["项目结果"]},
            ],
        }],
        "training_status": "ready",
    }
    cross_id = store.save_cross_review(legacy).session_id
    detail = insights.cross_review_detail(store, cross_id)
    candidate = detail["training"][0]
    assert "candidate_id" not in candidate
    assert "selectable" not in candidate
    assert "original_answer_snapshot" not in candidate["evidence"][0]
    assert "training_by_direction" not in detail

    with pytest.raises(insights.TrainingError) as error:
        insights.select_training_focus(store, cross_id, "cand_missing")
    assert error.value.status_code == 404


def test_cross_request_limits_and_insight_invalid_session_path_return_404(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    monkeypatch.setattr(insight_routes, "get_session_store", lambda: store)
    app = FastAPI()
    app.include_router(insight_routes.router)
    with TestClient(app) as client:
        too_many = client.post(
            "/api/v1/cross-review",
            json={"session_ids": [f"session-{index}" for index in range(21)]},
        )
        assert too_many.status_code == 422

        too_long = client.post(
            "/api/v1/cross-review",
            json={"session_ids": ["x" * 129, "valid-id"]},
        )
        assert too_long.status_code == 422

        unsafe_path = client.post(
            "/api/v1/cross-review/a..b/training/focus",
            json={"candidate_id": "cand_a"},
        )
        assert unsafe_path.status_code == 404

        long_candidate = client.post(
            "/api/v1/cross-review/cross1/training/focus",
            json={"candidate_id": "x" * 65},
        )
        assert long_candidate.status_code == 422


def test_training_draft_race_contract_returns_latest_attempt(tmp_path, monkeypatch):
    store, cross_id, _ = _training_fixture(tmp_path)
    state = insights.select_training_focus(store, cross_id, "cand_a")
    cycle_id = state["active_cycle_id"]
    insights.select_training_evidence(store, cross_id, "ev_a1", cycle_id=cycle_id)
    monkeypatch.setattr(insight_routes, "get_session_store", lambda: store)
    app = FastAPI()
    app.include_router(insight_routes.router)

    with TestClient(app) as client:
        first = client.put(
            f"/api/v1/cross-review/{cross_id}/training/draft",
            json={
                "cycle_id": cycle_id, "answer_text": "第一版草稿",
                "evidence_id": "ev_a1", "attempt_id": None, "base_updated_at": None,
            },
        )
        assert first.status_code == 200
        active_attempt = first.json()["active_attempt"]
        attempt_id = active_attempt["attempt_id"]
        updated_at = active_attempt["updated_at"]

        duplicate_initial = client.put(
            f"/api/v1/cross-review/{cross_id}/training/draft",
            json={
                "cycle_id": cycle_id, "answer_text": "另一个标签页的草稿",
                "evidence_id": "ev_a1", "attempt_id": None, "base_updated_at": None,
            },
        )
        assert duplicate_initial.status_code == 409

        wrong_evidence = client.put(
            f"/api/v1/cross-review/{cross_id}/training/draft",
            json={
                "cycle_id": cycle_id, "answer_text": "冲突", "evidence_id": "ev_a2",
                "attempt_id": attempt_id, "base_updated_at": updated_at,
            },
        )
        assert wrong_evidence.status_code == 409

        wrong_attempt = client.put(
            f"/api/v1/cross-review/{cross_id}/training/draft",
            json={
                "cycle_id": cycle_id, "answer_text": "冲突", "evidence_id": "ev_a1",
                "attempt_id": "attempt-stale", "base_updated_at": updated_at,
            },
        )
        assert wrong_attempt.status_code == 409

        stale_base = client.put(
            f"/api/v1/cross-review/{cross_id}/training/draft",
            json={
                "cycle_id": cycle_id, "answer_text": "冲突", "evidence_id": "ev_a1",
                "attempt_id": attempt_id, "base_updated_at": "2000-01-01T00:00:00",
            },
        )
        assert stale_base.status_code == 409

        saved = client.put(
            f"/api/v1/cross-review/{cross_id}/training/draft",
            json={
                "cycle_id": cycle_id, "answer_text": "第二版草稿", "evidence_id": "ev_a1",
                "attempt_id": attempt_id, "base_updated_at": updated_at,
            },
        )
        assert saved.status_code == 200
        latest = saved.json()["active_attempt"]
        assert latest["attempt_id"] == attempt_id
        assert latest["updated_at"] != updated_at
        assert latest["answer_text"] == "第二版草稿"


def test_stale_validating_state_recovers_to_awaiting_validation(tmp_path):
    store, cross_id, _ = _training_fixture(tmp_path)
    state = insights.select_training_focus(store, cross_id, "cand_a")
    state["cycles"][0]["status"] = "validating"
    state["cycles"][0]["updated_at"] = "2000-01-01T00:00:00"
    store.save_cross_training_state(cross_id, state)
    store.update_meta_fields(cross_id, training_status="validating")

    loaded = insights.load_training_state(store, cross_id)
    assert loaded["cycles"][0]["status"] == "awaiting_validation"
    assert loaded["cycles"][0]["updated_at"] != "2000-01-01T00:00:00"
    persisted = store.load_cross_training_state(cross_id)
    assert persisted["cycles"][0]["status"] == "awaiting_validation"
    detail = insights.cross_review_detail(store, cross_id)
    assert detail["meta"]["training_status"] == "awaiting_validation"


def test_validation_rejects_target_deleted_during_model_call(tmp_path, monkeypatch):
    store, cross_id, target_id = _training_fixture(tmp_path)
    cycle_id = _complete_cycle(store, cross_id)

    async def deleting_model(instructions, data, output_type):
        store.delete(target_id)
        return output_type.model_validate({
            "outcome": "improved",
            "summary": "不应保存",
            "reason": "目标已删除",
            "evidence": [
                {"session_id": target_id, "qa_id": "q1", "quote": "补充了指标和基准", "kind": "improved"},
            ],
        })

    monkeypatch.setattr(insights, "ask_model", deleting_model)
    try:
        asyncio.run(insights.validate_training_cycle(store, cross_id, target_id, cycle_id=cycle_id))
        raise AssertionError("目标删除后不应保存验证结果")
    except insights.TrainingError as error:
        assert error.status_code == 409
    state = insights.load_training_state(store, cross_id)
    assert state["cycles"][0]["status"] == "awaiting_validation"
    assert state["cycles"][0]["validations"] == []


def test_validation_rejects_target_status_change_during_model_call(tmp_path, monkeypatch):
    store, cross_id, target_id = _training_fixture(tmp_path)
    cycle_id = _complete_cycle(store, cross_id)

    async def changing_status_model(instructions, data, output_type):
        store.update_meta_fields(target_id, status=SessionStatus.ANALYZING)
        return output_type.model_validate({
            "outcome": "improved",
            "summary": "不应保存",
            "reason": "目标状态已变化",
            "evidence": [
                {"session_id": target_id, "qa_id": "q1", "quote": "补充了指标和基准", "kind": "improved"},
            ],
        })

    monkeypatch.setattr(insights, "ask_model", changing_status_model)
    try:
        asyncio.run(insights.validate_training_cycle(store, cross_id, target_id, cycle_id=cycle_id))
        raise AssertionError("目标状态变化后不应保存验证结果")
    except insights.TrainingError as error:
        assert error.status_code == 409
    state = insights.load_training_state(store, cross_id)
    assert state["cycles"][0]["status"] == "awaiting_validation"
    assert state["cycles"][0]["validations"] == []


def test_validation_rejects_target_questions_changed_during_model_call(tmp_path, monkeypatch):
    store, cross_id, target_id = _training_fixture(tmp_path)
    cycle_id = _complete_cycle(store, cross_id)

    async def changing_model(instructions, data, output_type):
        store.save_qa_items(target_id, [
            QAItem(id="q1", question="结果如何？", answer="回答在验证期间被修改了。"),
        ])
        return output_type.model_validate({
            "outcome": "improved",
            "summary": "不应保存",
            "reason": "目标已变化",
            "evidence": [
                {"session_id": target_id, "qa_id": "q1", "quote": "补充了指标和基准", "kind": "improved"},
            ],
        })

    monkeypatch.setattr(insights, "ask_model", changing_model)
    try:
        asyncio.run(insights.validate_training_cycle(store, cross_id, target_id, cycle_id=cycle_id))
        raise AssertionError("目标内容变化后不应保存验证结果")
    except insights.TrainingError as error:
        assert error.status_code == 409
    state = insights.load_training_state(store, cross_id)
    assert state["cycles"][0]["status"] == "awaiting_validation"
    assert state["cycles"][0]["validations"] == []


def _memory_session(store, session_id, cards, *, status=SessionStatus.COMPLETED, date="2026-12-20"):
    store.create(
        session_id=session_id,
        title=f"凭记忆复盘 · 产品经理 · {session_id}",
        position="产品经理",
        kind="memory",
        interview_date=date,
    )
    store.update_meta_fields(session_id, status=status)
    store.save_memory_state(session_id, MemoryState(phase="done", confirmed=True, cards=cards))


def _recall_card(card_id, question, recall, *, unanswered=False):
    answered = bool(recall.strip())
    return MemoryCard(
        id=card_id,
        question=question,
        recall=recall,
        unanswered=unanswered and not answered,
        status="ready",
        versions=[MemoryVersion(
            version=1,
            question=question,
            recall=recall,
            unanswered=unanswered and not answered,
            assessment_point="看结果口径",
            issues=["没有指标"] if answered else [],
            answer_text="结合简历说明口径" if answered else "可以先说结论",
            answer_kind="reasonable" if answered else "suggested",
            success=True,
        )],
    )


def test_completed_memory_can_be_selected_without_merging_transcripts(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    _memory_session(store, "mem-a", [_recall_card("M1", "结果如何？", "我补充了指标")])
    _memory_session(store, "mem-b", [_recall_card("M1", "结果如何？", "我也补充了指标")])
    _memory_session(store, "mem-draft", [_recall_card("M1", "结果如何？", "还没确认")], status=SessionStatus.PENDING)
    store.create(session_id="prep-done", position="产品经理", kind="prep", resume_filename="a.pdf", title="准备")
    store.update_meta_fields("prep-done", status=SessionStatus.COMPLETED)
    monkeypatch.setattr(insight_routes, "get_session_store", lambda: store)

    payload = asyncio.run(insight_routes.list_cross_sources())
    selected = {item["session_id"]: item for item in payload["sources"]}
    assert selected["mem-a"]["kind"] == "memory"
    assert selected["mem-b"]["kind"] == "memory"
    assert selected["mem-a"]["duplicate_group"] is None
    assert selected["mem-b"]["duplicate_group"] is None
    assert "mem-draft" not in selected
    assert "prep-done" not in selected
    assert insights.interview_fingerprint(store, "mem-a") is None
    insight_routes.validate_cross_sources(
        store, insight_routes.CrossReviewRequest(session_ids=["mem-a", "mem-b"]),
    )


def test_memory_validation_uses_recall_but_not_blank_answers(tmp_path):
    store, cross_id, _target_id = _training_fixture(tmp_path)
    _complete_cycle(store, cross_id)
    remembered = (date.today() + timedelta(days=2)).isoformat()
    _memory_session(store, "mem-next", [
        _recall_card("M1", "结果如何？", "我补充了指标和基准"),
        _recall_card("M2", "这题没答上来吗？", "", unanswered=True),
    ], date=remembered)
    _memory_session(store, "mem-empty", [
        _recall_card("M1", "只被问到", "", unanswered=True),
    ], date=remembered)
    store.create(session_id="prep-next", position="产品经理", kind="prep", resume_filename="a.pdf", title="准备")
    store.update_meta_fields("prep-next", status=SessionStatus.COMPLETED, interview_date=remembered)

    targets = {item["session_id"] for item in insights.list_validation_targets(store, cross_id)}
    assert "mem-next" in targets
    assert "mem-empty" not in targets
    assert "prep-next" not in targets

    source, questions = insights.session_questions(store, "mem-next")
    output = insights.ValidationOutput.model_validate({
        "outcome": "improved",
        "summary": "回忆里出现了指标",
        "reason": "有一段写下的文字",
        "evidence": [
            {"session_id": "mem-next", "qa_id": "M1", "quote": "补充了指标", "kind": "improved"},
            {"session_id": "mem-next", "qa_id": "M2", "quote": "我完全没答上来", "kind": "repeat"},
        ],
    })
    validated = insights.validated_validation(output, source, questions)
    assert [item["qa_id"] for item in validated["evidence"]] == ["M1"]
    assert validated["evidence"][0]["answer_source"] == "memory"
    assert validated["evidence"][0]["source_note"] == "来自回忆，不是录音原文"
    assert validated["evidence"][0]["quote"] in questions["M1"]["answer"]
    assert questions["M2"]["answer"] == ""

    fingerprint = insights._target_fingerprint(source, questions)
    changed = store.load_memory_state("mem-next")
    changed.cards[0].recall = "验证期间改过的回忆"
    changed.cards[0].versions[0].recall = "验证期间改过的回忆"
    store.save_memory_state("mem-next", changed)
    with pytest.raises(insights.TrainingError, match="重新选择"):
        insights._assert_target_unchanged(store, "mem-next", source["direction_key"], fingerprint)
