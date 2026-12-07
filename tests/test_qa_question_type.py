"""逐题分析三步串行：考察点 → 题型分类 → 不妥之处+改进回答（按题型注入模板）。"""

from __future__ import annotations

import asyncio

from prompts import QUESTION_TYPES, get_answer_template, normalize_question_type, render_prompt
from src.models.schemas import AnalysisResult, QAItem
from src.services.qa_analyzer import _analyze_one, revise_one


class _FakeClient:
    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.prompts: list[str] = []

    async def achat(self, prompt: str, system: str = "", max_tokens: int | None = None) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0)


def test_normalize_question_type():
    assert normalize_question_type("2. 专业/技术题") == "专业/技术题"
    assert normalize_question_type("动机/匹配题\n") == "动机/匹配题"
    assert normalize_question_type("看不懂") == "行为/经历题"
    assert normalize_question_type("") == "行为/经历题"


def test_every_type_has_template():
    for name in QUESTION_TYPES:
        assert get_answer_template(name).strip(), name


def test_critique_prompt_injects_only_one_template():
    p = render_prompt(
        "qa_critique_improve",
        resume_summary_json="{}",
        resume_notes_block="",
        position="后端开发",
        job_description="",
        question="为什么离职？",
        answer="原答",
        assessment_point="1. 动机",
        question_type_template=get_answer_template("动机/匹配题"),
    )
    assert "{{" not in p
    assert "我能带来什么" in p
    assert "坦诚承认" not in p  # 其它题型模板不应注入


def test_analyze_one_three_steps():
    client = _FakeClient(
        [
            "### 1. 问题考察点\n1. 考动机",
            "动机/匹配题",
            "### 3. 原回答不妥之处\n- 【遗漏】引用「随便」：没讲原因\n\n### 4. 合理回答（改进示例）\n我想换个方向。",
        ]
    )
    qa = QAItem(id="Q1", question="为什么离职？", answer="随便")
    result = asyncio.run(
        _analyze_one(
            qa,
            resume_summary_json="{}",
            position="后端开发",
            job_description="",
            client=client,
            semaphore=asyncio.Semaphore(1),
        )
    )
    assert result.success, result.error
    assert len(client.prompts) == 3
    assert "为什么离职？" in client.prompts[1]
    assert "我能带来什么" in client.prompts[2]
    assert result.question_type == "动机/匹配题"
    assert result.improved_answer == "我想换个方向。"
    assert result.issues == ["【遗漏】引用「随便」：没讲原因"]


def test_revise_reuses_base_question_type():
    client = _FakeClient(["### 4. 合理回答（改进示例）\n新版回答。"])
    base = AnalysisResult(
        qa_id="Q1",
        assessment_point="1. 考短板认知",
        issues=["【其他】引用「x」：说明"],
        improved_answer="旧版回答",
        question_type="压力/短板题",
    )
    qa = QAItem(id="Q1", question="你最大的缺点是什么？", answer="x")
    result = asyncio.run(
        revise_one(
            qa,
            base_analysis=base,
            user_feedback="更简短",
            resume_summary=None,
            client=client,
        )
    )
    assert len(client.prompts) == 1  # 修订不重复分类
    assert "坦诚承认" in client.prompts[0]
    assert result.question_type == "压力/短板题"
    assert result.improved_answer == "新版回答。"
    assert result.issues == base.issues
