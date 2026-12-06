"""
自由设问：自拟面试题 → 考察点 + 建议回答（无原答、无不妥之处）。
模型配置复用 analysis 环节。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Optional

from config.llm_config import get_llm_config_analysis
from prompts import render_prompt
from src.llm.client import LLMClient, get_llm_client_for
from src.models.schemas import AnalysisResult, QAItem, ResumeSummary
from src.services.context_compress import format_compressed_notes_block
from src.services.qa_analyzer import _clip_text, _extract_section_body
from src.services.resume_summary import resume_summary_to_compact_json_str
from src.utils.request_context import with_ctx

logger = logging.getLogger(__name__)

_SECTION_RE = re.compile(
    r"###\s*([0-2])[\.、．]?\s*(?P<title>[^\n]*)\n(?P<body>[\s\S]*?)(?=\n###\s*[0-2][\.、．]?|\Z)"
)
_F_ID_RE = re.compile(r"^F(\d+)$", re.IGNORECASE)

_JD_FUSE = 2200
_NOTES_FUSE = 1400


def free_ask_heading(qa: Optional[QAItem] = None, *, qa_id: str = "") -> str:
    """结果页/报告标题：## F1｜自由设问｜话题：xxx"""
    qid = (qa.id if qa else "") or qa_id or ""
    topic = ((qa.topic if qa else "") or "").strip() or "未标注"
    return f"## {qid}｜自由设问｜话题：{topic}"


def next_free_ask_id(existing_ids: list[str]) -> str:
    """本场按加入顺序 F1、F2…；删除不重排；忽略旧 fa_*。"""
    max_n = 0
    for raw in existing_ids:
        m = _F_ID_RE.match((raw or "").strip())
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"F{max_n + 1}"


def is_legacy_free_ask_id(item_id: str) -> bool:
    """非 F数字 编号（如旧 fa_*）视为需迁移。"""
    return not bool(_F_ID_RE.match((item_id or "").strip()))


def free_ask_to_markdown(a: AnalysisResult, qa: Optional[QAItem] = None) -> str:
    """两段展示：考察点 + 建议回答。"""
    question = (qa.question if qa else "") or ""
    return "\n".join(
        [
            free_ask_heading(qa, qa_id=a.qa_id or ""),
            "",
            f"**问：** {question}",
            "",
            "### 1. 问题考察点",
            "",
            a.assessment_point or "_（空）_",
            "",
            "### 2. 建议回答",
            "",
            a.improved_answer or "_（空）_",
        ]
    )


def _parse_prepare_sections(raw: str) -> tuple[str, str, str]:
    """返回 (topic, assessment, suggested)。"""
    sections: dict[str, str] = {}
    for m in _SECTION_RE.finditer(raw or ""):
        sections[m.group(1)] = m.group("body").strip()
    topic = sections.get("0") or ""
    # 兼容模型写成「### 话题」无编号
    if not topic:
        m = re.search(
            r"###\s*话题\s*\n(?P<body>[\s\S]*?)(?=\n###|\Z)",
            raw or "",
        )
        if m:
            topic = m.group("body").strip()
    topic = re.sub(r"\s+", "", topic or "")[:20] or "未标注"
    assessment = sections.get("1") or _extract_section_body(raw, "1")
    suggested = sections.get("2") or _extract_section_body(raw, "2")
    if not suggested and assessment and raw:
        suggested = (raw or "").replace(assessment, "").strip()
    return topic, (assessment or "").strip(), (suggested or "").strip()


def _parse_two_sections(raw: str) -> tuple[str, str]:
    _, assessment, suggested = _parse_prepare_sections(raw)
    return assessment, suggested


async def prepare_free_ask(
    qa: QAItem,
    *,
    position: str = "待确认",
    resume_summary_json: str = "",
    job_description: str = "",
    resume_notes: str = "",
    resume_summary: Optional[ResumeSummary] = None,
    client: Optional[LLMClient] = None,
) -> tuple[AnalysisResult, str]:
    """生成自由设问两段分析。返回 (分析结果, 话题大类)。"""
    question = (qa.question or "").strip()
    if not question:
        raise ValueError("自拟问题不能为空")

    llm = client or get_llm_client_for("analysis")
    analysis_cfg = get_llm_config_analysis()
    max_tokens = int(getattr(analysis_cfg, "max_tokens", None) or 4096)

    resume_json = (resume_summary_json or "").strip()
    if not resume_json and resume_summary is not None:
        resume_json = resume_summary_to_compact_json_str(resume_summary, max_chars=4000)
    if not resume_json:
        resume_json = '{"提示":"无简历参照，建议回答可能受限"}'

    jd = _clip_text((job_description or "").strip(), _JD_FUSE)
    jd_block = f"\n【岗位 JD（语义压缩）】\n{jd}\n" if jd else ""
    notes_block = format_compressed_notes_block(
        _clip_text((resume_notes or "").strip(), _NOTES_FUSE)
    )
    pos = position or "待确认"

    prompt = render_prompt(
        "free_ask_prepare",
        position=pos,
        resume_summary_json=resume_json,
        resume_notes_block=notes_block,
        job_description_block=jd_block,
        question=question,
    )

    logger.info(
        with_ctx("自由设问生成开始 qa_id=%s question_chars=%s"),
        qa.id,
        len(question),
    )
    raw = await llm.achat(
        prompt,
        system="你是面试准备助手，只输出「话题」「问题考察点」与「建议回答」三段 markdown。",
        max_tokens=max_tokens,
    )
    topic, assessment, suggested = _parse_prepare_sections(raw or "")
    if not assessment:
        raise ValueError("未能解析出问题考察点")
    if not suggested:
        raise ValueError("未能解析出建议回答")

    qa_for_md = qa.model_copy(update={"topic": topic})
    md = free_ask_to_markdown(
        AnalysisResult(
            qa_id=qa.id,
            assessment_point=assessment,
            improved_answer=suggested,
            original_answer="",
            issues=[],
            position=pos,
            success=True,
        ),
        qa_for_md,
    )
    result = AnalysisResult(
        qa_id=qa.id,
        assessment_point=assessment,
        original_answer="",
        issues=[],
        improved_answer=suggested,
        resume_refs=[],
        position=pos,
        raw_markdown=md,
        success=True,
        error=None,
        version=1,
        created_at=datetime.now().isoformat(timespec="seconds"),
    )
    return result, topic


async def revise_free_ask(
    qa: QAItem,
    *,
    base_analysis: AnalysisResult,
    user_feedback: str,
    position: str = "待确认",
    resume_summary_json: str = "",
    job_description: str = "",
    resume_notes: str = "",
    resume_summary: Optional[ResumeSummary] = None,
    client: Optional[LLMClient] = None,
) -> AnalysisResult:
    """修订自由设问：考察点不变，只重写建议回答。"""
    feedback = (user_feedback or "").strip()
    if not feedback:
        raise ValueError("用户修改要求不能为空")
    assessment = (base_analysis.assessment_point or "").strip()
    if not assessment:
        raise ValueError("基版缺少问题考察点，无法修订")

    llm = client or get_llm_client_for("analysis")
    analysis_cfg = get_llm_config_analysis()
    max_tokens = int(
        getattr(analysis_cfg, "step2_max_tokens", None) or analysis_cfg.max_tokens or 4096
    )

    resume_json = (resume_summary_json or "").strip()
    if not resume_json and resume_summary is not None:
        resume_json = resume_summary_to_compact_json_str(resume_summary, max_chars=4000)
    if not resume_json:
        resume_json = '{"提示":"无简历参照，建议回答可能受限"}'

    jd = _clip_text((job_description or "").strip(), _JD_FUSE)
    jd_block = f"\n【岗位 JD（语义压缩）】\n{jd}\n" if jd else ""
    notes_block = format_compressed_notes_block(
        _clip_text((resume_notes or "").strip(), _NOTES_FUSE)
    )
    pos = position or "待确认"

    prompt = render_prompt(
        "free_ask_revise",
        position=pos,
        resume_summary_json=resume_json,
        resume_notes_block=notes_block,
        job_description_block=jd_block,
        question=qa.question,
        assessment_point=assessment,
        previous_suggested_answer=base_analysis.improved_answer or "_（空）_",
        user_feedback=feedback,
    )

    logger.info(
        with_ctx("自由设问修订开始 qa_id=%s base_version=%s feedback_chars=%s"),
        qa.id,
        base_analysis.version or 1,
        len(feedback),
    )
    raw = await llm.achat(
        prompt,
        system="你是面试准备助手，只输出「建议回答」一段；不要改写考察点。",
        max_tokens=max_tokens,
    )
    _, suggested = _parse_two_sections(raw or "")
    if not suggested:
        suggested = (raw or "").strip()
    if not suggested:
        raise ValueError("修订未能解析出建议回答")

    draft = AnalysisResult(
        qa_id=qa.id,
        assessment_point=assessment,
        original_answer="",
        issues=[],
        improved_answer=suggested,
        resume_refs=[],
        position=pos,
        success=True,
        error=None,
        user_feedback=feedback,
        based_on_version=int(base_analysis.version or 1),
        version=1,
        created_at=datetime.now().isoformat(timespec="seconds"),
    )
    draft.raw_markdown = free_ask_to_markdown(draft, qa)
    return draft
