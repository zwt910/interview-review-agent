import asyncio
import copy
import json

import pytest

from src.models.schemas import AnalysisResult, MemoryCard, MemoryState, MemoryVersion, QAItem
from src.models.session import SessionStatus
from src.services import review_insights as insights
from src.storage.session_store import SessionStore


def test_single_summary_groups_followups_splits_compound_questions_and_skips_generated(
    tmp_path, monkeypatch,
):
    store = SessionStore(tmp_path)
    session_id = store.create(position="产品经理").session_id
    store.update_meta_fields(session_id, status=SessionStatus.COMPLETED)
    store.save_qa_items(session_id, [
        QAItem(id="q1", question="效果怎么样？", answer="很好"),
        QAItem(id="q2", question="怎么衡量？", answer="看满意度"),
        QAItem(id="q3", question="你负责什么？怎么协调？", answer="我负责跟进"),
        QAItem(id="f1", question="如何总结项目？", answer="", origin="free_ask"),
    ])
    store.append_analysis(session_id, AnalysisResult(qa_id="q1", improved_answer="参考回答"))
    groups = [
        {"topic": "项目结果", "parts": [
            {"qa_id": "q1", "question": "效果怎么样？"},
            {"qa_id": "q2", "question": "怎么衡量？"},
        ]},
        {"topic": "个人职责与贡献", "parts": [{"qa_id": "q3", "question": "你负责什么？"}]},
        {"topic": "沟通协作", "parts": [{"qa_id": "q3", "question": "怎么协调？"}]},
    ]

    class Client:
        async def achat(self, prompt, **kwargs):
            assert set(json.loads(prompt)["questions"]) == {"q1", "q2", "q3"}
            return json.dumps({"groups": groups}, ensure_ascii=False)

    monkeypatch.setattr(insights, "get_llm_client_for", lambda _: Client())

    async def generate():
        insights.start_single(store, session_id)
        assert insights.single_status(store, session_id)["status"] == "running"
        await insights._single_tasks[store.artifacts_dir(session_id) / insights.SINGLE_FILE]

    asyncio.run(generate())
    assert insights.single_status(store, session_id) == {"status": "ready", "groups": groups}


def test_cross_counts_and_training_rank_distinct_sessions_with_verbatim_evidence():
    result = {"topic": "项目结果", "parts": [{"qa_id": "q1", "question": "结果如何？"}]}
    collaboration = {"topic": "沟通协作", "parts": [{"qa_id": "q2", "question": "如何沟通？"}]}
    summaries = {"a": {"groups": [result, collaboration, collaboration, collaboration]},
                 "b": {"groups": [result]}}
    topics = insights.aggregate_topics(summaries)
    assert [(item["topic"], item["coverage"], item["count"]) for item in topics] == [
        ("项目结果", 2, 2), ("沟通协作", 1, 3),
    ]

    answer = {"question": "结果如何？", "answer": "反馈还不错", "version": 1}
    data = {"a": {"q1": answer, "q2": {"question": "如何沟通？", "answer": "开了会", "version": None}},
            "b": {"q1": answer}}
    output = insights.TrainingOutput.model_validate({"gaps": [
        {"category": "沟通协作", "gap_summary": "描述协作时只说了开会，没有说明分工和推进方式。",
         "answer_framework": ["说明目标", "说明参与方和分工", "说明推进机制与结果"],
         "ability": "说明协作方式", "practice": "说清分工", "evidence": [
            {"session_id": "a", "qa_id": "q2", "quote": "开了会"},
            {"session_id": "b", "qa_id": "q1", "quote": "不存在的原话"},
        ]},
        {"category": "项目结果", "gap_summary": "说明结果时表达主观，没有指标、基准和统计周期。",
         "answer_framework": ["先给结果结论", "说明衡量指标", "补充比较基准和周期"],
         "ability": "交代结果口径", "practice": "说明用什么指标和基准", "evidence": [
            {"session_id": "a", "qa_id": "q1", "quote": "反馈还不错"},
            {"session_id": "a", "qa_id": "q1", "quote": "还不错"},
            {"session_id": "b", "qa_id": "q1", "quote": "反馈还不错"},
        ]},
    ]})
    training = insights.validated_training(output, data, summaries)
    assert [(item["ability"], item["coverage"], len(item["evidence"])) for item in training] == [
        ("交代结果口径", 2, 2), ("说明协作方式", 1, 1),
    ]
    assert training[0]["category"] == "项目结果"
    assert training[0]["gap_summary"] == "说明结果时表达主观，没有指标、基准和统计周期。"
    assert training[0]["answer_framework"] == ["先给结果结论", "说明衡量指标", "补充比较基准和周期"]


def test_session_questions_uses_latest_success_analysis_and_excludes_free_ask_bank(tmp_path):
    store = SessionStore(tmp_path)
    session_id = store.create(position="产品经理").session_id
    store.save_qa_items(session_id, [
        QAItem(id="q1", question="结果怎么样？", answer="结果还可以"),
        QAItem(id="legacy-free", question="这是旧自由设问", answer="旧回答", origin="interview"),
    ])
    store.append_analysis(session_id, AnalysisResult(
        qa_id="q1", assessment_point="V1 考察点", improved_answer="V1 参考", version=1,
    ))
    store.append_analysis_version(
        session_id,
        AnalysisResult(qa_id="q1", assessment_point="V2 考察点", improved_answer="V2 参考"),
        based_on_version=1,
    )
    store.save_free_ask_bank(session_id, [{"id": "legacy-free", "question": "这是旧自由设问"}])

    _, questions = insights.session_questions(store, session_id)
    assert set(questions) == {"q1"}
    assert questions["q1"]["assessment"] == "V2 考察点"
    assert questions["q1"]["version"] == 2

    output = insights.TrainingOutput.model_validate({"gaps": [
        {"category": "项目结果", "gap_summary": "结果表达缺少可核对的指标和口径。",
         "answer_framework": ["结论先行", "说明指标口径", "补充结果影响"],
         "ability": "说明结果口径", "practice": "补充指标", "evidence": [
            {"session_id": session_id, "qa_id": "q1", "quote": "结果还可以"},
        ]},
    ]})
    training = insights.validated_training(
        output,
        {session_id: questions},
        {session_id: {"groups": [{"topic": "项目结果", "parts": [{"qa_id": "q1", "question": "结果怎么样？"}]}]}},
        direction_by_session={session_id: "产品经理"},
    )
    assert training[0]["evidence"][0]["analysis_version"] == 2

    legacy_id = store.create(position="产品经理").session_id
    store.update_meta_fields(legacy_id, status=SessionStatus.COMPLETED)
    store.save_qa_items(legacy_id, [
        QAItem(id="legacy-only", question="旧自由设问题", answer="旧回答", origin="interview"),
    ])
    store.save_free_ask_bank(legacy_id, [{"id": "legacy-only", "question": "旧自由设问题"}])
    assert not insights.is_cross_source(store, store.get_meta(legacy_id))


def test_legacy_cross_history_is_not_migrated_or_enriched(tmp_path):
    store = SessionStore(tmp_path)
    original = store.create(position="产品经理")
    source = {"session_id": original.session_id, "title": "真实面试"}
    snapshot = {
        "sources": [source],
        "topics": [{"topic": "项目结果", "count": 1}],
        "training": [{
            "ability": "旧候选",
            "practice": "旧练法",
            "evidence": [{"session_id": original.session_id, "qa_id": "q1", "quote": "原回答完整摘录"}],
        }],
    }
    legacy = store.root / insights.CROSS_FILE
    insights.write_result(legacy, snapshot)
    insights.migrate_cross_history(store)
    insights.migrate_cross_history(store)
    assert not [meta for meta in store.list_sessions() if meta.kind == "cross"]
    assert legacy.exists()

    saved = store.save_cross_review(snapshot)
    store.delete(original.session_id)
    detail = insights.cross_review_detail(store, saved.session_id)
    assert detail["missing_sources"] == [original.session_id]
    assert detail["topics"] == snapshot["topics"]
    assert detail["training"] == snapshot["training"]
    assert "candidate_id" not in detail["training"][0]
    assert "original_answer_snapshot" not in detail["training"][0]["evidence"][0]
    assert "training_by_direction" not in detail


def test_training_output_rejects_unknown_category_and_invalid_framework_length():
    base = {
        "category": "项目结果",
        "gap_summary": "结果表达缺少可核对口径。",
        "answer_framework": ["结论先行", "说明指标", "补充基准"],
        "ability": "说明结果口径",
        "practice": "补充指标和基准",
        "evidence": [{"session_id": "a", "qa_id": "q1", "quote": "效果不错"}],
    }
    with pytest.raises(ValueError):
        insights.TrainingOutput.model_validate({"gaps": [{**base, "category": "未知主题"}]})
    with pytest.raises(ValueError):
        insights.TrainingOutput.model_validate({"gaps": [{**base, "answer_framework": ["只有一步"]}]})
    with pytest.raises(ValueError):
        insights.TrainingOutput.model_validate({"gaps": [{**base, "answer_framework": ["1", "2", "3", "4", "5", "6"]}]})


def test_training_prompt_requires_general_company_free_framework():
    assert "answer_framework" in insights.TRAINING_PROMPT
    assert "3–5 个字符串步骤" in insights.TRAINING_PROMPT
    assert "不得出现任何公司名、项目名" in insights.TRAINING_PROMPT
    assert all(topic in insights.TRAINING_PROMPT for topic in insights.TOPICS)


def test_cross_stream_reports_real_stage_order_and_saved_result(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.api import insight_routes

    store = SessionStore(tmp_path)
    source_ids = []
    for title in ("第一场", "第二场"):
        meta = store.create(title=title, position="产品经理")
        store.update_meta_fields(meta.session_id, status=SessionStatus.COMPLETED)
        store.save_qa_items(meta.session_id, [
            QAItem(id="q1", question="效果怎么样？", answer="反馈不错。"),
        ])
        insights.write_result(store.artifacts_dir(meta.session_id) / insights.SINGLE_FILE, {
            "groups": [{"topic": "项目结果", "parts": [{"qa_id": "q1", "question": "效果怎么样？"}]}],
        })
        source_ids.append(meta.session_id)

    async def fake_model(instructions, data, output_type):
        if output_type is insights.TopicOutput:
            return output_type(groups=[{
                "topic": "项目结果", "parts": [{"qa_id": "q1", "question": "效果怎么样？"}],
            }])
        assert output_type is insights.TrainingOutput
        return output_type(gaps=[])

    monkeypatch.setattr(insights, "ask_model", fake_model)
    monkeypatch.setattr(insight_routes, "get_session_store", lambda: store)
    app = FastAPI()
    app.include_router(insight_routes.router)
    with TestClient(app) as client:
        response = client.post("/api/v1/cross-review/stream", json={"session_ids": source_ids})
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert [(event["stage"], event["ready"], event["total"]) for event in events[:-1]] == [
            ("sources", 2, 2),
            ("aggregate", 2, 2), ("training", 2, 2), ("save", 2, 2),
        ]
        assert events[-1]["type"] == "done"
        result_id = events[-1]["result"]["meta"]["session_id"]
        assert store.exists(result_id)

        (store.artifacts_dir(source_ids[0]) / insights.SINGLE_FILE).unlink()

        def denied(path, result):
            raise PermissionError("模拟写入失败")

        with monkeypatch.context() as failure:
            failure.setattr(insights, "write_result", denied)
            failed = client.post("/api/v1/cross-review/stream", json={"session_ids": source_ids})
        events = [json.loads(line[6:]) for line in failed.text.splitlines() if line.startswith("data: ")]
        assert [event["type"] for event in events] == ["progress", "error"]
        assert events[0]["ready"] == 1
        assert "第一场" in events[1]["message"] and "权限" in events[1]["message"]
        assert [item.session_id for item in store.list_sessions() if item.kind == "cross"] == [result_id]

        retry = client.post("/api/v1/cross-review/stream", json={"session_ids": source_ids})
        events = [json.loads(line[6:]) for line in retry.text.splitlines() if line.startswith("data: ")]
        assert [e["ready"] for e in events if e.get("stage") == "sources"] == [1, 2]
        assert events[-1]["type"] == "done"
        assert insights.single_status(store, source_ids[0])["status"] == "ready"


def test_analysis_stream_can_pause_only_with_controller_and_disconnect_preserves_results(
    tmp_path, monkeypatch,
):
    from src.pipeline import review_pipeline
    from src.pipeline.analysis_control import get_controller
    from src.pipeline.events import ProgressEvent, QADoneEvent
    from src.services.context_compress import AnalysisContextPack

    store = SessionStore(tmp_path)
    session_id = store.create(position="产品经理").session_id
    monkeypatch.setattr(review_pipeline, "get_llm_client_for", lambda _: object())
    async def fake_context(*args, **kwargs):
        return AnalysisContextPack("", "", "")

    monkeypatch.setattr(
        review_pipeline, "load_or_build_analysis_context_async", fake_context,
    )

    async def analyze(qa, **kwargs):
        return AnalysisResult(qa_id=qa.id, assessment_point="项目效果")

    monkeypatch.setattr(review_pipeline, "_analyze_one", analyze)
    pipeline = review_pipeline.InterviewReviewPipeline(store=store, output_dir=tmp_path)

    async def disconnect_after_first_result():
        stream = pipeline.analyze_session_stream(
            session_id,
            interview_qa_md="## Q1｜话题：项目结果\n**问：** 效果怎样？\n**答：** 有改善。",
        )
        try:
            async for event in stream:
                if isinstance(event, ProgressEvent):
                    assert event.can_pause == (get_controller(session_id) is not None)
                if isinstance(event, QADoneEvent):
                    assert event.completed_count == 1
                    break
        finally:
            await stream.aclose()
        assert get_controller(session_id) is None

    asyncio.run(disconnect_after_first_result())
    assert store.get_meta(session_id).status == SessionStatus.PAUSED
    assert store.list_analyses(session_id)[0].qa_id == "Q1"


def test_pause_while_waiting_for_reduced_concurrency_does_not_start_next_question(
    tmp_path, monkeypatch,
):
    from src.pipeline import review_pipeline
    from src.pipeline.analysis_control import get_controller
    from src.services.context_compress import AnalysisContextPack

    store = SessionStore(tmp_path)
    session_id = store.create(position="产品经理").session_id
    monkeypatch.setattr(review_pipeline, "get_llm_client_for", lambda _: object())

    async def fake_context(*args, **kwargs):
        return AnalysisContextPack("", "", "")

    monkeypatch.setattr(
        review_pipeline, "load_or_build_analysis_context_async", fake_context,
    )
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_called = asyncio.Event()

    async def analyze(qa, **kwargs):
        if qa.id == "Q1":
            await kwargs["on_rate_limit"]()
            first_started.set()
            await release_first.wait()
            return AnalysisResult(qa_id=qa.id, assessment_point="一") 
        second_called.set()
        return AnalysisResult(qa_id=qa.id, assessment_point="二")

    monkeypatch.setattr(review_pipeline, "_analyze_one", analyze)
    pipeline = review_pipeline.InterviewReviewPipeline(store=store, output_dir=tmp_path)
    pipeline.settings = pipeline.settings.model_copy(update={"qa_analysis_concurrency": 2})

    qa_md = """## Q1｜话题：项目结果
**问：** 第一题？
**答：** 回答一。

## Q2｜话题：项目结果
**问：** 第二题？
**答：** 回答二。"""

    async def scenario():
        stream = pipeline.analyze_session_stream(session_id, interview_qa_md=qa_md)
        events = []

        async def consume():
            async for event in stream:
                events.append(event)

        consumer = asyncio.create_task(consume())
        await asyncio.wait_for(first_started.wait(), timeout=1)
        controller = get_controller(session_id)
        assert controller is not None
        assert controller.pause()
        release_first.set()
        await asyncio.sleep(0.05)
        assert not second_called.is_set()
        assert controller.resume()
        await asyncio.wait_for(second_called.wait(), timeout=1)
        await asyncio.wait_for(consumer, timeout=2)
        assert any(event.type == "done" for event in events)

    asyncio.run(scenario())


def test_training_rejects_unrelated_cross_category_evidence_and_specific_frameworks():
    data = {
        "a": {
            "q1": {"question": "星河项目结果如何？", "answer": "星河项目效果不错但没有指标", "version": 1},
            "q2": {"question": "如何协作？", "answer": "开了会但没有分工", "version": 1},
        }
    }
    summaries = {"a": {"groups": [
        {"topic": "项目结果", "parts": [{"qa_id": "q1", "question": "结果如何？"}]},
        {"topic": "沟通协作", "parts": [{"qa_id": "q2", "question": "如何协作？"}]},
    ]}}
    output = insights.TrainingOutput.model_validate({"gaps": [
        {
            "category": "项目结果",
            "gap_summary": "结果表达过于主观，没有指标和数据支撑。",
            "answer_framework": ["先给结论", "说明指标口径", "补充结果影响"],
            "ability": "说明结果口径",
            "practice": "补指标",
            "evidence": [{"session_id": "a", "qa_id": "q2", "quote": "开了会"}],
        },
    ]})
    assert insights.validated_training(
        output, data, summaries, direction_by_session={"a": "产品经理"},
    ) == []

    for framework_step in (
        "提升 20 个百分点", "缩短到 3 秒", "覆盖两个客户",
        "先讲星河项目结论", "按3步回答", "3个步骤说明结果",
        "结果提升三成", "覆盖三分之一用户",
    ):
        specific_output = insights.TrainingOutput.model_validate({"gaps": [
            {
                "category": "项目结果",
                "gap_summary": "结果表达过于主观，没有指标和数据支撑。",
                "answer_framework": ["先给结论", framework_step, "补充结果影响"],
                "ability": "说明结果口径",
                "practice": "补指标",
                "evidence": [{"session_id": "a", "qa_id": "q1", "quote": "效果不错"}],
            },
        ]})
        assert insights.validated_training(
            specific_output, data, summaries, direction_by_session={"a": "产品经理"},
        ) == []

    company_output = insights.TrainingOutput.model_validate({"gaps": [
        {
            "category": "项目结果",
            "gap_summary": "结果表达过于主观，没有指标和数据支撑。",
            "answer_framework": ["先给ACME的结果", "说明指标口径", "补充结果影响"],
            "ability": "说明结果口径",
            "practice": "补指标",
            "evidence": [{"session_id": "a", "qa_id": "q1", "quote": "效果不错"}],
        },
    ]})
    assert insights.validated_training(
        company_output,
        data,
        summaries,
        direction_by_session={"a": "产品经理"},
        sources={"a": {"company": "acme"}},
    ) == []

    metric_output = insights.TrainingOutput.model_validate({"gaps": [
        {
            "category": "项目结果",
            "gap_summary": "结果表达过于主观，没有指标和数据支撑。",
            "answer_framework": ["先给结论", "说明 20% 的指标口径", "补充结果影响"],
            "ability": "说明结果口径",
            "practice": "补指标",
            "evidence": [{"session_id": "a", "qa_id": "q1", "quote": "效果不错"}],
        },
    ]})
    assert insights.validated_training(
        metric_output, data, summaries, direction_by_session={"a": "产品经理"},
    ) == []


def test_same_ability_with_different_category_does_not_merge_candidates():
    data = {
        "a": {
            "q1": {"question": "结果如何？", "answer": "效果不错但没有指标", "version": 1},
            "q2": {"question": "如何协作？", "answer": "开了会但没有分工", "version": 1},
        }
    }
    summaries = {"a": {"groups": [
        {"topic": "项目结果", "parts": [{"qa_id": "q1", "question": "结果如何？"}]},
        {"topic": "沟通协作", "parts": [{"qa_id": "q2", "question": "如何协作？"}]},
    ]}}
    output = insights.TrainingOutput.model_validate({"gaps": [
        {
            "category": "项目结果",
            "gap_summary": "结果表达过于主观，没有指标和数据支撑。",
            "answer_framework": ["先给结论", "说明指标口径", "补充结果影响"],
            "ability": "表达不够具体",
            "practice": "补指标",
            "evidence": [{"session_id": "a", "qa_id": "q1", "quote": "效果不错"}],
        },
        {
            "category": "沟通协作",
            "gap_summary": "描述协作时只说了开会，没有分工和推进方式。",
            "answer_framework": ["说明目标", "说明参与方分工", "说明推进机制"],
            "ability": "表达不够具体",
            "practice": "补分工",
            "evidence": [{"session_id": "a", "qa_id": "q2", "quote": "开了会"}],
        },
    ]})
    training = insights.validated_training(
        output, data, summaries, direction_by_session={"a": "产品经理"},
    )
    assert len(training) == 2
    assert {item["category"] for item in training} == {"项目结果", "沟通协作"}


def test_training_prompt_instructs_object_empty_gaps():
    assert '无充分证据输出 {"gaps":[]}。' in insights.TRAINING_PROMPT

def test_cross_detail_returns_source_exists_flag(tmp_path):
    store = SessionStore(tmp_path)
    source = store.create(position="产品经理")
    store.update_meta_fields(source.session_id, status=SessionStatus.COMPLETED)
    store.save_qa_items(source.session_id, [QAItem(id="q1", question="结果如何？", answer="效果不错")])
    cross = store.save_cross_review({
        "schema_version": 2,
        "sources": [{"session_id": source.session_id, "title": source.title, "position": source.position}],
        "topics": [],
        "training": [],
        "training_status": "ready",
    })
    detail = insights.cross_review_detail(store, cross.session_id)
    assert detail["sources"][0]["source_exists"] is True
    store.delete(source.session_id)
    deleted_detail = insights.cross_review_detail(store, cross.session_id)
    assert deleted_detail["sources"][0]["source_exists"] is False
    assert deleted_detail["missing_sources"] == [source.session_id]


def _memory_card(card_id, question, recall="", *, unanswered=False, success=True):
    version = None
    if success and recall.strip():
        version = MemoryVersion(
            version=1,
            question=question,
            recall=recall,
            assessment_point="看结果口径",
            issues=["没有指标"],
            answer_text="结合简历说明口径",
            answer_kind="reasonable",
            success=True,
        )
    elif success and not recall.strip():
        version = MemoryVersion(
            version=1,
            question=question,
            recall="",
            unanswered=unanswered,
            assessment_point="看有没有准备",
            issues=[],
            answer_text="可以先说结论",
            answer_kind="suggested",
            success=True,
        )
    return MemoryCard(
        id=card_id,
        question=question,
        recall=recall,
        unanswered=unanswered and not recall.strip(),
        status="ready" if version else "failed",
        versions=[version] if version else [],
    )


def _save_memory(store, session_id, cards, *, status=SessionStatus.COMPLETED, date="2026-12-03"):
    store.create(
        session_id=session_id,
        title=f"凭记忆复盘 · 产品经理 · {session_id}",
        position="产品经理",
        kind="memory",
        interview_date=date,
    )
    store.update_meta_fields(session_id, status=status)
    store.save_memory_state(session_id, MemoryState(
        phase="done", confirmed=True, cards=cards, answer_without_resume=True,
    ))


def test_memory_recall_evidence_keeps_source_mark_and_rank_key(tmp_path):
    store = SessionStore(tmp_path)
    _save_memory(store, "mem-a", [
        _memory_card("M1", "结果如何？", "反馈还不错但没说基准"),
        _memory_card("M2", "只问了协作？", "", unanswered=True, success=True),
    ])
    _save_memory(store, "mem-b", [
        _memory_card("M1", "结果如何？", "效果不错但没说指标"),
    ], date="2026-12-04")
    _, first = insights.session_questions(store, "mem-a")
    _, second = insights.session_questions(store, "mem-b")
    assert first["M1"]["answer_source"] == "memory"
    assert first["M1"]["source_note"] == "来自回忆，不是录音原文"
    assert "没说基准" in first["M1"]["answer"]
    assert first["M2"]["answer"] == ""
    assert first["M2"]["unanswered"] is True
    assert "M2" in first

    summaries = {
        "mem-a": {"groups": [
            {"topic": "项目结果", "parts": [{"qa_id": "M1", "question": "结果如何？"}]},
            {"topic": "沟通协作", "parts": [{"qa_id": "M2", "question": "只问了协作？", "unanswered": True}]},
        ]},
        "mem-b": {"groups": [
            {"topic": "项目结果", "parts": [{"qa_id": "M1", "question": "结果如何？"}]},
        ]},
    }
    output = insights.TrainingOutput.model_validate({"gaps": [
        {
            "category": "项目结果",
            "gap_summary": "说明结果时没有给出指标、基准和统计周期。",
            "answer_framework": ["先给结果结论", "说明衡量指标", "补充比较基准"],
            "ability": "说明结果口径",
            "practice": "补上指标和基准",
            "evidence": [
                {"session_id": "mem-a", "qa_id": "M1", "quote": "没说基准"},
                {"session_id": "mem-b", "qa_id": "M1", "quote": "没说指标"},
            ],
        },
        {
            "category": "沟通协作",
            "gap_summary": "没有写下回答，不能把空回忆编成原话缺口。",
            "answer_framework": ["说明协作对象", "说明分工", "说明推进结果"],
            "ability": "不要编造空回答",
            "practice": "只在有回忆时引用",
            "evidence": [
                {"session_id": "mem-a", "qa_id": "M2", "quote": "我当时完全没说"},
            ],
        },
    ]})
    data = {"mem-a": first, "mem-b": second}
    sources = {
        "mem-a": {"interview_date": "2026-12-03", "created_at": "2026-12-03T10:00:00", "kind": "memory"},
        "mem-b": {"interview_date": "2026-12-04", "created_at": "2026-12-04T10:00:00", "kind": "memory"},
    }
    training = insights.validated_training(
        output, data, summaries, direction_by_session={"mem-a": "产品经理", "mem-b": "产品经理"}, sources=sources,
    )
    focus = next(item for item in training if item["ability"] == "说明结果口径")
    assert focus["selectable"] is True
    assert focus["coverage"] == 2
    assert focus["kind"] == "repeat"
    assert {item["answer_source"] for item in focus["evidence"]} == {"memory"}
    assert {item["source_note"] for item in focus["evidence"]} == {"来自回忆，不是录音原文"}
    assert all(item["quote"] in item["original_answer_snapshot"] for item in focus["evidence"])
    assert all(item["qa_id"] != "M2" for candidate in training for item in candidate["evidence"])
    assert all(item["quote"] != "我当时完全没说" for candidate in training for item in candidate["evidence"])

    stripped = copy.deepcopy(training)
    for candidate in stripped:
        for evidence in candidate["evidence"]:
            evidence.pop("answer_source", None)
            evidence.pop("source_note", None)
    reranked = insights.rank_training_candidates(stripped)
    assert [item["candidate_id"] for item in reranked] == [item["candidate_id"] for item in training]
    assert [item["rank"] for item in reranked] == [item["rank"] for item in training]
