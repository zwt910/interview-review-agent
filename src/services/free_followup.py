"""
自由追问：挂在父题下的自拟追问 → 考察点 + 建议回答。
可多层；编号 {父id}-{n}；复用 analysis 配置。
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
from src.services.free_ask import (
    _clip_text,
    _parse_prepare_sections,
    revise_free_ask,
)
from src.services.resume_summary import resume_summary_to_compact_json_str
from src.utils.request_context import with_ctx

logger = logging.getLogger(__name__)

_JD_FUSE = 2200
_NOTES_FUSE = 1400


def free_followup_heading(qa: Optional[QAItem] = None, *, qa_id: str = "") -> str:
    qid = (qa.id if qa else "") or qa_id or ""
    topic = ((qa.topic if qa else "") or "").strip() or "未标注"
    parent = ((qa.parent_id if qa else "") or "").strip()
    parent_bit = f"（追问自 {parent}）" if parent else ""
    return f"## {qid}｜自由追问｜话题：{topic}{parent_bit}"


def next_followup_id(parent_id: str, existing_ids: list[str]) -> str:
    """直接子题：{parent}-1、{parent}-2…；不匹配更深后缀。"""
    pat = re.compile(rf"^{re.escape(parent_id)}-(\d+)$")
    max_n = 0
    for raw in existing_ids:
        m = pat.match((raw or "").strip())
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"{parent_id}-{max_n + 1}"


def is_strict_descendant(
    item: QAItem, ancestor_id: str, by_id: dict[str, QAItem]
) -> bool:
    cur = (item.parent_id or "").strip()
    seen: set[str] = set()
    while cur:
        if cur == ancestor_id:
            return True
        if cur in seen:
            break
        seen.add(cur)
        parent = by_id.get(cur)
        if parent is None:
            break
        cur = (parent.parent_id or "").strip()
    return False


def insert_index_after_subtree(items: list[QAItem], parent_id: str) -> int:
    """插在父题整棵子树末尾。"""
    by_id = {q.id: q for q in items}
    try:
        i = next(idx for idx, q in enumerate(items) if q.id == parent_id)
    except StopIteration as e:
        raise ValueError(f"父题不存在: {parent_id}") from e
    j = i + 1
    while j < len(items) and is_strict_descendant(items[j], parent_id, by_id):
        j += 1
    return j


def ordered_forest(qa_items: list[QAItem]) -> list[QAItem]:
    """真实题根森林在前，自由设问根森林在后；各根带子树先序。"""
    by_id = {q.id: q for q in qa_items}
    children: dict[str, list[QAItem]] = {}
    roots: list[QAItem] = []
    for q in qa_items:
        pid = (q.parent_id or "").strip()
        if pid and pid in by_id:
            children.setdefault(pid, []).append(q)
        else:
            roots.append(q)
    interview_roots = [q for q in roots if not q.is_free_ask]
    free_roots = [q for q in roots if q.is_free_ask]
    out: list[QAItem] = []

    def walk(node: QAItem) -> None:
        out.append(node)
        for c in children.get(node.id, []):
            walk(c)

    for r in interview_roots:
        walk(r)
    for r in free_roots:
        walk(r)
    return out


def free_followup_to_markdown(a: AnalysisResult, qa: Optional[QAItem] = None) -> str:
    question = (qa.question if qa else "") or ""
    return "\n".join(
        [
            free_followup_heading(qa, qa_id=a.qa_id or ""),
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


async def prepare_free_followup(
    qa: QAItem,
    *,
    parent: QAItem,
    parent_analysis: AnalysisResult,
    position: str = "待确认",
    resume_summary_json: str = "",
    job_description: str = "",
    resume_notes: str = "",
    resume_summary: Optional[ResumeSummary] = None,
    client: Optional[LLMClient] = None,
) -> tuple[AnalysisResult, str]:
    question = (qa.question or "").strip()
    if not question:
        raise ValueError("追问题干不能为空")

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

    parent_original_block = ""
    if not parent.is_two_segment:
        orig = (parent_analysis.original_answer or parent.answer or "").strip()
        parent_original_block = f"原文回答：\n{orig or '_（空）_'}\n\n"

    prompt = render_prompt(
        "free_followup_prepare",
        position=pos,
        resume_summary_json=resume_json,
        resume_notes_block=notes_block,
        job_description_block=jd_block,
        parent_id=parent.id,
        parent_question=parent.question or "",
        parent_assessment=parent_analysis.assessment_point or "_（空）_",
        parent_original_block=parent_original_block,
        parent_improved=parent_analysis.improved_answer or "_（空）_",
        question=question,
    )

    logger.info(
        with_ctx("自由追问生成开始 parent=%s new_id=%s question_chars=%s"),
        parent.id,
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
    result = AnalysisResult(
        qa_id=qa.id,
        assessment_point=assessment,
        original_answer="",
        issues=[],
        improved_answer=suggested,
        resume_refs=[],
        position=pos,
        success=True,
        error=None,
        version=1,
        created_at=datetime.now().isoformat(timespec="seconds"),
    )
    result.raw_markdown = free_followup_to_markdown(result, qa_for_md)
    return result, topic


async def revise_free_followup(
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
    """修订自由追问：考察点不变，只改建议回答（复用自由设问修订提示词结构）。"""
    draft = await revise_free_ask(
        qa,
        base_analysis=base_analysis,
        user_feedback=user_feedback,
        position=position,
        resume_summary_json=resume_summary_json,
        job_description=job_description,
        resume_notes=resume_notes,
        resume_summary=resume_summary,
        client=client,
    )
    draft.raw_markdown = free_followup_to_markdown(draft, qa)
    return draft
