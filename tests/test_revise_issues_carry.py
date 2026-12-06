"""修订时沿用不妥之处，避免把合理回答误写入 issues。"""

from __future__ import annotations

from src.models.schemas import AnalysisResult
from src.services.qa_analyzer import (
    _carry_forward_issues,
    _issues_look_corrupted,
    _parse_revise_improved_answer,
    heal_analysis_issues_from_history,
)


def test_parse_revise_improved_with_heading():
    raw = "### 4. 合理回答（改进示例）\n\n第一段。\n\n第二段。"
    assert _parse_revise_improved_answer(raw) == "第一段。\n\n第二段。"


def test_parse_revise_improved_plain():
    raw = "只有合理回答正文。"
    assert _parse_revise_improved_answer(raw) == "只有合理回答正文。"


def test_corrupted_issues_detection():
    bad = [
        "### 4. 合理回答（改进示例）",
        "这个80%的采纳率……",
        "当时定这个口径……",
    ]
    assert _issues_look_corrupted(bad)
    good = ["【口径不清】原文未定义采纳", "【样本缺失】未说明人数"]
    assert not _issues_look_corrupted(good)


def test_carry_forward_falls_back_to_earlier_version():
    v3 = AnalysisResult(
        qa_id="Q5",
        version=3,
        issues=["【口径不清】原文未定义", "【样本缺失】未说明人数"],
        improved_answer="旧答",
        success=True,
    )
    v4 = AnalysisResult(
        qa_id="Q5",
        version=4,
        based_on_version=3,
        issues=["### 4. 合理回答（改进示例）", "新答段落一", "新答段落二"],
        improved_answer="新答全文",
        assessment_point="考察点",
        original_answer="原答",
        success=True,
    )
    got = _carry_forward_issues(v4, history=[v3, v4])
    assert got == v3.issues
    healed = heal_analysis_issues_from_history(v4, [v3, v4])
    assert healed.issues == v3.issues
    assert "### 3. 原回答不妥之处" in healed.raw_markdown
    assert "【口径不清】" in healed.raw_markdown
    assert healed.raw_markdown.count("### 4. 合理回答") == 1
