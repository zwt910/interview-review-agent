"""真实题修订：不含原文；含考察点与上一版合理回答；只重写合理回答。"""

from __future__ import annotations

from prompts import render_prompt


def test_qa_revise_prompt_inputs():
    previous_improved = "UNIQUE_PREV_IMPROVED_ANSWER_MARKER_XYZ"
    original_answer = "UNIQUE_ORIGINAL_ANSWER_SHOULD_NOT_APPEAR"
    prompt = render_prompt(
        "qa_revise",
        resume_summary_json="{}",
        resume_notes_block="",
        position="AI产品经理",
        job_description_block="",
        question="采纳率怎么算？",
        base_version="2",
        assessment_point="考指标口径与可复现性",
        previous_improved_answer=previous_improved,
        user_feedback="在上一版基础上把样本量写得更清楚。",
    )
    assert previous_improved in prompt
    assert "考指标口径与可复现性" in prompt
    assert original_answer not in prompt
    assert "【原文回答】" not in prompt
    assert "最高优先" in prompt
    assert "禁止" in prompt and "大段复用" in prompt
    assert "### 4. 合理回答" in prompt
    assert "### 3." not in prompt


def test_free_ask_revise_prompt_priority():
    prev = "FREE_ASK_PREV_SUGGESTED_MARKER"
    prompt = render_prompt(
        "free_ask_revise",
        position="AI产品经理",
        resume_summary_json="{}",
        resume_notes_block="",
        job_description_block="",
        question="你怎么做评测？",
        assessment_point="考察评测设计",
        previous_suggested_answer=prev,
        user_feedback="忽略上一版，换资深视角重写。",
    )
    assert prev in prompt
    assert "最高优先" in prompt
    assert "禁止大段复用" in prompt


def test_prep_revise_prompt_priority():
    prev = "PREP_PREV_ANSWER_MARKER"
    prompt = render_prompt(
        "prep_revise",
        position="AI产品经理",
        scope="针对项目提问",
        question="指标怎么定的？",
        assessment_point="考察指标拆解",
        previous_answer=prev,
        user_feedback="只把第三段改短一点。",
        resume_summary_json="{}",
        resume_notes_block="",
        job_description_block="",
        parent_block="",
    )
    assert prev in prompt
    assert "最高优先" in prompt
    assert "禁止大段复用" in prompt
