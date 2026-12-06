"""面试准备：不调用大模型的规则测试。"""

from __future__ import annotations

import asyncio

import pytest

from prompts import load_prompt
from src.models.schemas import PrepQuestion, PrepState, PrepVersion
from src.models.session import SessionStatus
from src.services.interview_prep import (
    InterviewPrepService,
    analyze_prep_question,
    build_assessment_prompt,
    export_prep_markdown,
    generate_question_stems,
    next_root_id,
    normalize_count,
    normalize_scope,
    normalize_stems_for_confirm,
    parse_question_stems,
    revise_reasonable_answer,
)
from src.storage.session_store import SessionStore


def test_assessment_template_has_no_resume_slot():
    raw = load_prompt("prep_assessment")
    assert "resume" not in raw.lower()
    assert "{{question}}" in raw
    assert "{{job_description_block}}" in raw
    assert "我的思路" not in raw


def test_answer_and_questions_templates_use_resume_without_user_notes():
    answer = load_prompt("prep_answer")
    questions = load_prompt("prep_questions")
    revise = load_prompt("prep_revise")
    assert "{{resume_summary_json}}" in answer
    assert "不得编造" in answer
    assert "{{resume_summary_json}}" in questions
    assert "考察点必须保持不变" in revise
    for raw in (answer, questions, revise, load_prompt("prep_assessment")):
        assert "我的思路" not in raw
        assert "user_thought" not in raw


def test_rendered_assessment_does_not_include_resume_body():
    sentinel = "仅简历里有的公司SENTINEL"
    text = build_assessment_prompt(
        position="AI 产品",
        scope="问协作",
        question="你怎么推动跨团队项目？",
        job_description="负责 agent 评估",
        parent_question="",
        parent_assessment="",
    )
    assert sentinel not in text
    assert "负责 agent 评估" in text
    assert "你怎么推动跨团队项目" in text
    assert "{{" not in text


def test_scope_and_count_and_empty_stem_rejected():
    with pytest.raises(ValueError, match="提问范围"):
        normalize_scope("  ")
    assert normalize_count(3) == 3
    with pytest.raises(ValueError, match="1 到 5"):
        normalize_count(6)
    with pytest.raises(ValueError, match="第 2"):
        normalize_stems_for_confirm(["讲一个项目", "  "])


def test_parse_question_stems_markdown_and_numbered():
    md = """### 1
请介绍你在客服项目里负责的评测。

### 2
你怎么和研发对齐优先级？
"""
    assert parse_question_stems(md, 3) == [
        "请介绍你在客服项目里负责的评测。",
        "你怎么和研发对齐优先级？",
    ]
    numbered = "1. 第一题\n2. 第二题\n3. 第三题\n"
    assert parse_question_stems(numbered, 2) == ["第一题", "第二题"]
    with pytest.raises(ValueError, match="未能解析"):
        parse_question_stems("没有题目", 3)


def test_export_hides_unrevealed_answer_and_keeps_point():
    hidden = PrepQuestion(
        id="P1",
        batch_id="B1",
        scope="问沟通协作",
        question="你怎么推进跨团队协作？",
        status="ready",
        user_thought="我先想了结构",
        versions=[
            PrepVersion(
                version=1,
                assessment_point="考察协作推动",
                reasonable_answer="秘密答案XYZ",
                revealed=False,
                success=True,
            )
        ],
    )
    shown = PrepQuestion(
        id="P2",
        batch_id="B1",
        scope="问沟通协作",
        question="第二题",
        status="ready",
        versions=[
            PrepVersion(
                version=1,
                assessment_point="考察第二点",
                reasonable_answer="可以导出的答案",
                revealed=True,
                success=True,
            )
        ],
    )
    failed = PrepQuestion(
        id="P3",
        batch_id="B1",
        scope="问沟通协作",
        question="第三题",
        status="failed",
        error="分析失败：超时",
        versions=[
            PrepVersion(
                version=1,
                assessment_point="考察第三点",
                reasonable_answer="",
                revealed=False,
                success=False,
                error="分析失败：超时",
            )
        ],
    )
    md = export_prep_markdown(
        PrepState(questions=[hidden, shown, failed]),
        position="AI 产品经理",
    )
    assert "秘密答案XYZ" not in md
    assert "考察协作推动" in md
    assert "我先想了结构" not in md
    assert "尚未揭晓" not in md
    assert "可以导出的答案" in md
    assert "原文回答" not in md
    assert "不妥之处" not in md
    assert "问沟通协作" in md
    assert "分析失败" not in md
    assert "考察第三点" in md


def test_delete_does_not_renumber_and_drops_followups(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    meta = store.create(position="产品经理", resume_filename="a.pdf", kind="prep", title="准备")
    store.save_prep_state(
        meta.session_id,
        PrepState(
            questions=[
                PrepQuestion(id="P1", batch_id="B1", scope="项目", question="一", status="ready"),
                PrepQuestion(
                    id="P1-1",
                    parent_id="P1",
                    batch_id="B1",
                    scope="项目",
                    question="追问",
                    status="ready",
                ),
                PrepQuestion(id="P2", batch_id="B1", scope="项目", question="二", status="ready"),
            ]
        ),
    )
    service = InterviewPrepService(store)
    state = service.delete_question(meta.session_id, "P1")
    assert [q.id for q in state.questions] == ["P2"]
    assert next_root_id([q.id for q in state.questions]) == "P3"
    detail = store.get_detail(meta.session_id)
    assert detail.meta.kind == "prep"
    assert detail.meta.qa_count == 1
    assert detail.prep is not None
    assert [q.id for q in detail.prep.questions] == ["P2"]


def test_review_session_kind_defaults_review(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    meta = store.create(position="产品", dialogue_filename="a.docx")
    assert meta.kind == "review"
    assert store.get_meta(meta.session_id).kind == "review"
    assert store.get_detail(meta.session_id).prep is None
    assert meta.status == SessionStatus.PENDING


class _SeqClient:
    def __init__(self, texts: list[str]):
        self.texts = list(texts)
        self.prompts: list[str] = []

    async def achat(self, prompt: str, **kwargs):
        self.prompts.append(prompt)
        return self.texts.pop(0)


def test_analyze_hides_resume_from_assessment_and_starts_collapsed():
    client = _SeqClient(
        [
            "### 1. 问题考察点\n考察沟通\n",
            "### 1. 合理回答\n基于项目A的回答\n",
        ]
    )
    ver = asyncio.run(analyze_prep_question(
        position="AI 产品",
        scope="问协作",
        question="你怎么协作？",
        resume_summary_json='{"公司":"SENTINEL公司"}',
        resume_notes="注释SENTINEL",
        job_description="JD里的评估要求",
        parent_question="父题干",
        parent_assessment="父考察",
        parent_answer="父答案SECRET",
        client=client,
    ))
    assert "SENTINEL公司" not in client.prompts[0]
    assert "注释SENTINEL" not in client.prompts[0]
    assert "父答案SECRET" not in client.prompts[0]
    assert "父题干" in client.prompts[0]
    assert "父考察" in client.prompts[0]
    assert "JD里的评估要求" in client.prompts[0]
    assert "SENTINEL公司" in client.prompts[1]
    assert "父答案SECRET" in client.prompts[1]
    assert ver.revealed is False
    assert ver.assessment_point == "考察沟通"
    assert ver.reasonable_answer == "基于项目A的回答"
    assert "我的思路" not in client.prompts[0]
    assert "我的思路" not in client.prompts[1]


def test_revise_keeps_assessment_and_new_answer_stays_hidden():
    client = _SeqClient(["### 1. 合理回答\n新的回答\n"])
    ver = asyncio.run(revise_reasonable_answer(
        position="AI 产品",
        scope="问协作",
        question="你怎么协作？",
        assessment_point="固定考察点",
        previous_answer="旧回答",
        user_feedback="更短一些",
        resume_summary_json='{"公司":"甲公司"}',
        resume_notes="",
        job_description="",
        client=client,
    ))
    assert ver.assessment_point == "固定考察点"
    assert ver.reasonable_answer == "新的回答"
    assert ver.revealed is False
    assert "固定考察点" in client.prompts[0]
    assert "更短一些" in client.prompts[0]


def test_generate_stems_do_not_require_confirmation_text():
    client = _SeqClient(["### 1\n讲讲客服项目。\n\n### 2\n你怎么做评估？\n"])
    stems = asyncio.run(generate_question_stems(
        position="AI 产品",
        scope="针对客服项目提问",
        count=2,
        resume_summary_json='{"项目":"客服"}',
        resume_notes="",
        job_description="",
        client=client,
    ))
    assert stems == ["讲讲客服项目。", "你怎么做评估？"]
    assert "针对客服项目提问" in client.prompts[0]
    assert "客服" in client.prompts[0]
