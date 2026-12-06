"""
面试准备：自然语言划定范围 → 只出题干 → 用户确认后再写考察点与合理回答。

考察点不接收简历和简历注释。合理回答以简历为骨架，不得编造材料中没有的公司、项目和指标。
用户写下的「我的思路」只存在会话里，本模块的任何提示词都不会读取它。
模型复用 analysis 环节；简历 / JD / 注释压缩继续走现有压缩。
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime
from typing import Optional

from config.llm_config import get_llm_config_analysis
from prompts import render_prompt
from src.llm.client import LLMClient, get_llm_client_for
from src.models.schemas import PrepDraft, PrepQuestion, PrepState, PrepVersion
from src.models.session import SessionMeta, SessionStatus, default_prep_title
from src.parsers.dispatcher import extract_text_from_file
from src.parsers.exceptions import ParseError
from src.services.context_compress import (
    format_compressed_notes_block,
    load_or_build_analysis_context,
)
from src.services.free_followup import next_followup_id
from src.services.qa_analyzer import _clip_text
from src.services.resume_summary import summarize_resume
from src.storage.resume_notes_history import get_resume_notes_history_store
from src.storage.session_store import SessionStore, get_session_store
from src.utils.json_utils import extract_json_object
from src.utils.request_context import set_session_id, with_ctx
from src.utils.resume_notes import normalize_resume_notes

logger = logging.getLogger(__name__)

MAX_BATCH = 8
_JD_FUSE = 2200
_ROOT_ID_RE = re.compile(r"^P(\d+)$")
_BATCH_ID_RE = re.compile(r"^B(\d+)$")


def normalize_scope(scope: str) -> str:
    text = (scope or "").strip()
    if not text:
        raise ValueError("请先填写提问范围")
    if len(text) > 2000:
        raise ValueError("提问范围过长")
    return text


def normalize_count(count: int) -> int:
    try:
        n = int(count)
    except (TypeError, ValueError) as e:
        raise ValueError("出题数量需在 1 到 5 之间") from e
    if n < 1 or n > 5:
        raise ValueError("出题数量需在 1 到 5 之间")
    return n


def normalize_stems_for_confirm(stems: list[str]) -> list[str]:
    cleaned = [(s or "").strip() for s in (stems or [])]
    if not cleaned:
        raise ValueError("没有待确认的题目")
    if len(cleaned) > MAX_BATCH:
        raise ValueError(f"单批最多 {MAX_BATCH} 道题")
    empty = [str(i + 1) for i, s in enumerate(cleaned) if not s]
    if empty:
        raise ValueError(
            "第 " + "、".join(empty) + " 题内容为空，请补齐或删除后再确认"
        )
    return cleaned


def next_root_id(existing_ids: list[str]) -> str:
    """已确认根题 P1、P2…；删除不重用编号，也不把追问编号算进根题。"""
    max_n = 0
    for raw in existing_ids:
        m = _ROOT_ID_RE.match((raw or "").strip())
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"P{max_n + 1}"


def next_batch_id(questions: list[PrepQuestion]) -> str:
    max_n = 0
    for q in questions:
        m = _BATCH_ID_RE.match((q.batch_id or "").strip())
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"B{max_n + 1}"


def descendant_ids(questions: list[PrepQuestion], root_id: str) -> set[str]:
    by_parent: dict[str, list[str]] = {}
    for q in questions:
        pid = (q.parent_id or "").strip()
        if pid:
            by_parent.setdefault(pid, []).append(q.id)
    out: set[str] = set()
    stack = list(by_parent.get(root_id, []))
    while stack:
        cur = stack.pop()
        if cur in out:
            continue
        out.add(cur)
        stack.extend(by_parent.get(cur, []))
    return out


def insert_index_after_subtree(questions: list[PrepQuestion], parent_id: str) -> int:
    by_id = {q.id: q for q in questions}
    try:
        i = next(idx for idx, q in enumerate(questions) if q.id == parent_id)
    except StopIteration as e:
        raise ValueError(f"父题不存在: {parent_id}") from e

    def _is_desc(item: PrepQuestion) -> bool:
        cur = (item.parent_id or "").strip()
        seen: set[str] = set()
        while cur:
            if cur == parent_id:
                return True
            if cur in seen:
                return False
            seen.add(cur)
            parent = by_id.get(cur)
            if parent is None:
                return False
            cur = (parent.parent_id or "").strip()
        return False

    j = i + 1
    while j < len(questions) and _is_desc(questions[j]):
        j += 1
    return j


def parse_question_stems(raw: str, count: int) -> list[str]:
    """从模型输出里取出题干。支持 ### N 分段、1. 行首编号，或 JSON questions。"""
    text = (raw or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```\s*$", "", text).strip()
    stems: list[str] = []

    obj = extract_json_object(text)
    if isinstance(obj, dict):
        arr = obj.get("questions") or obj.get("题目")
        if isinstance(arr, list):
            stems = [str(x).strip() for x in arr if str(x).strip()]

    if not stems and re.search(r"(?:^|\n)\s*###\s*\d+", text):
        parts = re.split(r"(?:^|\n)\s*###\s*\d+\s*[.、．]?\s*", "\n" + text)
        stems = [p.strip() for p in parts[1:] if p.strip()]

    if not stems:
        line_stems: list[str] = []
        buf: list[str] = []
        current = False
        for line in text.splitlines():
            m = re.match(r"^\s*\d+\s*[.、．]\s*(.*)$", line)
            if m:
                if current and buf:
                    line_stems.append("\n".join(buf).strip())
                buf = [m.group(1)] if m.group(1).strip() else []
                current = True
            elif current:
                buf.append(line)
        if current and buf:
            line_stems.append("\n".join(buf).strip())
        stems = [s for s in line_stems if s]

    stems = [re.sub(r"\n{3,}", "\n\n", s).strip() for s in stems if s.strip()]
    if not stems:
        raise ValueError("未能解析出面试题")
    return stems[: max(1, count)]


def parse_named_section(raw: str, *titles: str) -> str:
    text = (raw or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```\s*$", "", text).strip()
    for title in titles:
        m = re.search(
            rf"###\s*\d*\s*[.、．]?\s*{re.escape(title)}\s*\n(?P<body>[\s\S]*?)(?=\n###\s|\Z)",
            text,
        )
        if m and m.group("body").strip():
            return m.group("body").strip()
    if text and "###" not in text:
        return text.strip()
    return ""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _jd_block(job_description: str) -> str:
    jd = _clip_text((job_description or "").strip(), _JD_FUSE)
    if not jd:
        return ""
    return f"\n【岗位 JD（语义压缩）】\n{jd}\n"


def _parent_assessment_block(parent_question: str, parent_assessment: str) -> str:
    q = (parent_question or "").strip()
    if not q:
        return ""
    point = (parent_assessment or "").strip() or "（空）"
    return (
        "\n【这是一道追问】\n"
        f"父题题干：\n{q}\n\n"
        f"父题考察点：\n{point}\n"
        "请只分析这一道追问在考什么。\n"
    )


def _parent_answer_block(parent_question: str, parent_answer: str) -> str:
    q = (parent_question or "").strip()
    if not q:
        return ""
    answer = (parent_answer or "").strip() or "（空）"
    return (
        "\n【这是一道追问】\n"
        f"父题题干：\n{q}\n\n"
        f"父题合理回答（供衔接，不要照抄）：\n{answer}\n"
    )


def build_questions_prompt(
    *,
    position: str,
    scope: str,
    count: int,
    resume_summary_json: str,
    resume_notes: str,
    job_description: str,
) -> str:
    return render_prompt(
        "prep_questions",
        position=position or "待确认",
        scope=scope,
        count=str(count),
        resume_summary_json=(resume_summary_json or "").strip()
        or '{"提示":"无简历参照"}',
        resume_notes_block=format_compressed_notes_block(resume_notes or ""),
        job_description_block=_jd_block(job_description),
    )


def build_assessment_prompt(
    *,
    position: str,
    scope: str,
    question: str,
    job_description: str,
    parent_question: str = "",
    parent_assessment: str = "",
) -> str:
    """考察点提示词不接收简历、注释，也不接收父题的合理回答。"""
    return render_prompt(
        "prep_assessment",
        position=position or "待确认",
        scope=scope or "（未填写）",
        question=question,
        job_description_block=_jd_block(job_description),
        parent_block=_parent_assessment_block(parent_question, parent_assessment),
    )


def build_answer_prompt(
    *,
    position: str,
    scope: str,
    question: str,
    assessment_point: str,
    resume_summary_json: str,
    resume_notes: str,
    job_description: str,
    parent_question: str = "",
    parent_answer: str = "",
) -> str:
    return render_prompt(
        "prep_answer",
        position=position or "待确认",
        scope=scope or "（未填写）",
        question=question,
        assessment_point=assessment_point,
        resume_summary_json=(resume_summary_json or "").strip()
        or '{"提示":"无简历参照"}',
        resume_notes_block=format_compressed_notes_block(resume_notes or ""),
        job_description_block=_jd_block(job_description),
        parent_block=_parent_answer_block(parent_question, parent_answer),
    )


def build_revise_prompt(
    *,
    position: str,
    scope: str,
    question: str,
    assessment_point: str,
    previous_answer: str,
    user_feedback: str,
    resume_summary_json: str,
    resume_notes: str,
    job_description: str,
    parent_question: str = "",
    parent_answer: str = "",
) -> str:
    return render_prompt(
        "prep_revise",
        position=position or "待确认",
        scope=scope or "（未填写）",
        question=question,
        assessment_point=assessment_point,
        previous_answer=previous_answer or "（空）",
        user_feedback=user_feedback,
        resume_summary_json=(resume_summary_json or "").strip()
        or '{"提示":"无简历参照"}',
        resume_notes_block=format_compressed_notes_block(resume_notes or ""),
        job_description_block=_jd_block(job_description),
        parent_block=_parent_answer_block(parent_question, parent_answer),
    )


def _analysis_max_tokens(*, step: str) -> int:
    cfg = get_llm_config_analysis()
    if step == "1":
        raw = getattr(cfg, "step1_max_tokens", None) or cfg.max_tokens or 4096
    else:
        raw = getattr(cfg, "step2_max_tokens", None) or cfg.max_tokens or 4096
    return int(raw)


def latest_version(q: PrepQuestion) -> Optional[PrepVersion]:
    if not q.versions:
        return None
    return max(q.versions, key=lambda v: int(v.version or 1))


def latest_success(q: PrepQuestion) -> Optional[PrepVersion]:
    goods = [
        v
        for v in q.versions
        if v.success and (v.assessment_point or "").strip() and (v.reasonable_answer or "").strip()
    ]
    if not goods:
        return None
    return max(goods, key=lambda v: int(v.version or 1))


def export_prep_markdown(state: PrepState, *, position: str) -> str:
    """未揭晓的题只导出题干和考察点。已揭晓的题再附上该版合理回答。"""
    lines = [f"# 面试准备 · {(position or '待确认').strip()}", ""]
    questions = list(state.questions or [])
    by_parent: dict[str, list[PrepQuestion]] = {}
    roots: list[PrepQuestion] = []
    known = {q.id for q in questions}
    for q in questions:
        pid = (q.parent_id or "").strip()
        if pid and pid in known:
            by_parent.setdefault(pid, []).append(q)
        else:
            roots.append(q)

    batches: list[tuple[str, str, list[PrepQuestion]]] = []
    index: dict[str, int] = {}
    for q in roots:
        bid = q.batch_id or "B0"
        if bid not in index:
            index[bid] = len(batches)
            batches.append((bid, q.scope or "", [q]))
        else:
            batches[index[bid]][2].append(q)

    def _emit(q: PrepQuestion, depth: int) -> None:
        indent = "  " * depth
        title = f"{indent}### {q.id}"
        if (q.parent_id or "").strip():
            title += f"（追问自 {q.parent_id}）"
        lines.append(title)
        lines.append("")
        lines.append(f"{indent}**问：** {q.question or ''}")
        lines.append("")
        ver = latest_version(q)
        point = (ver.assessment_point or "").strip() if ver else ""
        if point:
            lines.append(f"{indent}**考察点**")
            lines.append("")
            lines.append(point)
            lines.append("")
        answer = (ver.reasonable_answer or "").strip() if ver else ""
        if ver and ver.revealed and answer:
            lines.append(f"{indent}**合理回答**")
            lines.append("")
            lines.append(answer)
            lines.append("")
        for child in by_parent.get(q.id, []):
            _emit(child, depth + 1)

    if not batches:
        lines.append("还没有已确认的题目。")
        lines.append("")
    for _bid, scope, items in batches:
        lines.append(f"## 范围：{scope or '（未填写）'}")
        lines.append("")
        for item in items:
            _emit(item, 0)

    return "\n".join(lines).strip() + "\n"


async def generate_question_stems(
    *,
    position: str,
    scope: str,
    count: int,
    resume_summary_json: str,
    resume_notes: str,
    job_description: str,
    client: LLMClient,
) -> list[str]:
    prompt = build_questions_prompt(
        position=position,
        scope=scope,
        count=count,
        resume_summary_json=resume_summary_json,
        resume_notes=resume_notes,
        job_description=job_description,
    )
    raw = await client.achat(
        prompt,
        system="你是面试官，只输出指定数量的面试题题干，不要写考察点和答案。",
        max_tokens=_analysis_max_tokens(step="2"),
    )
    return parse_question_stems(raw or "", count)


async def analyze_prep_question(
    *,
    position: str,
    scope: str,
    question: str,
    resume_summary_json: str,
    resume_notes: str,
    job_description: str,
    parent_question: str = "",
    parent_assessment: str = "",
    parent_answer: str = "",
    client: LLMClient,
) -> PrepVersion:
    """先写考察点（不看简历），再写合理回答。失败时保留已得到的考察点。"""
    created = _now()
    assess_prompt = build_assessment_prompt(
        position=position,
        scope=scope,
        question=question,
        job_description=job_description,
        parent_question=parent_question,
        parent_assessment=parent_assessment,
    )
    try:
        raw_assess = await client.achat(
            assess_prompt,
            system="你只输出「问题考察点」，不要写合理回答，不要引用简历细节。",
            max_tokens=_analysis_max_tokens(step="1"),
        )
    except Exception as e:
        logger.warning("准备题考察点失败: %s", e)
        return PrepVersion(
            version=1,
            success=False,
            error=f"考察点生成失败：{e}",
            revealed=False,
            created_at=created,
        )

    assessment = parse_named_section(raw_assess or "", "问题考察点", "考察点")
    if not assessment:
        return PrepVersion(
            version=1,
            success=False,
            error="未能解析出问题考察点",
            revealed=False,
            created_at=created,
        )

    answer_prompt = build_answer_prompt(
        position=position,
        scope=scope,
        question=question,
        assessment_point=assessment,
        resume_summary_json=resume_summary_json,
        resume_notes=resume_notes,
        job_description=job_description,
        parent_question=parent_question,
        parent_answer=parent_answer,
    )
    try:
        raw_answer = await client.achat(
            answer_prompt,
            system="你只输出「合理回答」。以简历为骨架，不要编造材料中没有的公司、项目和指标。",
            max_tokens=_analysis_max_tokens(step="2"),
        )
    except Exception as e:
        logger.warning("准备题合理回答失败: %s", e)
        return PrepVersion(
            version=1,
            assessment_point=assessment,
            success=False,
            error=f"合理回答生成失败：{e}",
            revealed=False,
            created_at=created,
        )

    answer = parse_named_section(raw_answer or "", "合理回答")
    if not answer:
        return PrepVersion(
            version=1,
            assessment_point=assessment,
            success=False,
            error="未能解析出合理回答",
            revealed=False,
            created_at=created,
        )
    return PrepVersion(
        version=1,
        assessment_point=assessment,
        reasonable_answer=answer,
        success=True,
        revealed=False,
        created_at=created,
    )


async def revise_reasonable_answer(
    *,
    position: str,
    scope: str,
    question: str,
    assessment_point: str,
    previous_answer: str,
    user_feedback: str,
    resume_summary_json: str,
    resume_notes: str,
    job_description: str,
    parent_question: str = "",
    parent_answer: str = "",
    client: LLMClient,
) -> PrepVersion:
    """考察点原样保留，只重写合理回答。新版本默认未揭晓。"""
    feedback = (user_feedback or "").strip()
    if not feedback:
        raise ValueError("请填写修改要求")
    point = (assessment_point or "").strip()
    if not point:
        raise ValueError("基版缺少问题考察点，无法修订")
    prompt = build_revise_prompt(
        position=position,
        scope=scope,
        question=question,
        assessment_point=point,
        previous_answer=previous_answer,
        user_feedback=feedback,
        resume_summary_json=resume_summary_json,
        resume_notes=resume_notes,
        job_description=job_description,
        parent_question=parent_question,
        parent_answer=parent_answer,
    )
    raw = await client.achat(
        prompt,
        system="你只输出新的「合理回答」，不要改写考察点。",
        max_tokens=_analysis_max_tokens(step="2"),
    )
    answer = parse_named_section(raw or "", "合理回答")
    if not answer:
        raise ValueError("修订未能解析出合理回答")
    return PrepVersion(
        version=1,
        assessment_point=point,
        reasonable_answer=answer,
        success=True,
        revealed=False,
        user_feedback=feedback,
        created_at=_now(),
    )


class InterviewPrepService:
    def __init__(self, store: Optional[SessionStore] = None):
        self.store = store or get_session_store()

    def _require(self, session_id: str) -> SessionMeta:
        if not self.store.exists(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")
        meta = self.store.get_meta(session_id)
        if (meta.kind or "review") != "prep":
            raise ValueError("该会话不是面试准备")
        if meta.status == SessionStatus.FAILED:
            raise ValueError("这次准备没有成功建立材料，请新建一次")
        return meta

    def _touch_counts(self, session_id: str, state: PrepState, *, status: Optional[SessionStatus] = None) -> None:
        ready = 0
        for q in state.questions:
            if latest_success(q):
                ready += 1
        fields: dict = {
            "qa_count": len(state.questions),
            "analysis_success_count": ready,
            "workflow_step": "prep",
            "kind": "prep",
        }
        if status is not None:
            fields["status"] = status
        self.store.update_meta_fields(session_id, **fields)

    def _context(self, session_id: str):
        detail = self.store.get_detail(session_id)
        pack = load_or_build_analysis_context(
            self.store,
            session_id,
            resume_summary=detail.resume_summary,
            job_description=detail.job_description or "",
            resume_notes=detail.resume_notes or "",
            position=detail.meta.position or "待确认",
        )
        return detail, pack

    def _find(self, state: PrepState, qid: str) -> PrepQuestion:
        for q in state.questions:
            if q.id == qid:
                return q
        raise ValueError("题目不存在")

    def _parent_context(self, state: PrepState, q: PrepQuestion) -> tuple[str, str, str]:
        pid = (q.parent_id or "").strip()
        if not pid:
            return "", "", ""
        try:
            parent = self._find(state, pid)
        except ValueError:
            return "", "", ""
        ver = latest_success(parent)
        if ver is None:
            return parent.question or "", "", ""
        return parent.question or "", ver.assessment_point or "", ver.reasonable_answer or ""

    def start(
        self,
        *,
        position: str,
        resume_bytes: bytes,
        resume_filename: str,
        job_description: str = "",
        resume_notes: str = "",
        title: Optional[str] = None,
    ) -> dict:
        pos = (position or "").strip()
        if not pos:
            raise ValueError("面试岗位为必填项")
        if not resume_bytes or not resume_filename:
            raise ValueError("面试准备需要上传简历（.pdf / .docx）")
        suffix = resume_filename.rsplit(".", 1)[-1].lower() if "." in resume_filename else ""
        if f".{suffix}" not in (".pdf", ".docx"):
            raise ValueError("简历仅支持 .pdf / .docx")

        session_id = uuid.uuid4().hex[:12]
        set_session_id(session_id)
        notes = normalize_resume_notes(resume_notes)
        jd_text = (job_description or "").strip()
        warnings: list[str] = []
        final_title = (title or "").strip() or default_prep_title(position=pos)

        meta = self.store.create(
            session_id=session_id,
            title=final_title,
            resume_filename=resume_filename,
            position=pos,
            has_job_description=bool(jd_text),
            has_resume_notes=bool(notes),
            kind="prep",
        )
        self.store.save_upload(
            session_id, filename=resume_filename, data=resume_bytes, kind="resume"
        )
        if jd_text:
            self.store.save_text_artifact(session_id, "job_description.txt", jd_text)
        if notes:
            self.store.save_text_artifact(session_id, "resume_notes.txt", notes)
            try:
                get_resume_notes_history_store().add(notes)
            except Exception:
                logger.exception(with_ctx("写入简历注释历史失败（不影响准备）", session_id=session_id))

        try:
            resume_parse = extract_text_from_file(resume_bytes, resume_filename, kind="resume")
        except ParseError as e:
            self.store.mark_failed(session_id, e.message)
            raise ValueError(f"简历解析失败：{e.message}") from e

        warnings.extend(resume_parse.warnings)
        self.store.save_text_artifact(session_id, "resume_raw.txt", resume_parse.text)
        try:
            summary = summarize_resume(
                resume_parse.text,
                resume_notes=notes,
                client=get_llm_client_for("resume"),
            )
        except Exception as e:
            self.store.mark_failed(session_id, str(e))
            logger.exception(with_ctx("准备会话简历摘要失败", session_id=session_id))
            raise RuntimeError(f"简历摘要失败：{e}") from e
        if summary.is_fallback_text:
            warnings.append("简历结构化摘要失败，已降级为纯文本摘要")
        self.store.save_json_artifact(session_id, "resume_summary.json", summary.model_dump())

        try:
            load_or_build_analysis_context(
                self.store,
                session_id,
                resume_summary=summary,
                job_description=jd_text,
                resume_notes=notes,
                position=pos,
            )
        except Exception as e:
            warnings.append(f"材料压缩失败，分析时将改用紧凑文本：{e}")
            logger.warning(with_ctx("准备会话压缩失败: %s", session_id=session_id), e)

        self.store.save_prep_state(session_id, PrepState())
        self.store.update_meta_fields(
            session_id,
            status=SessionStatus.COMPLETED,
            workflow_step="prep",
            kind="prep",
            title=final_title,
            warnings=warnings,
            qa_count=0,
            analysis_success_count=0,
        )
        logger.info(
            with_ctx("面试准备会话已建立 title=%r warnings=%s", session_id=session_id),
            final_title,
            len(warnings),
        )
        return {
            "session_id": meta.session_id,
            "title": final_title,
            "position": pos,
            "warnings": warnings,
        }

    async def generate_draft(self, session_id: str, *, scope: str, count: int) -> PrepState:
        self._require(session_id)
        set_session_id(session_id)
        scope_text = normalize_scope(scope)
        n = normalize_count(count)
        detail, pack = self._context(session_id)
        self.store.update_meta_fields(session_id, status=SessionStatus.ANALYZING, workflow_step="prep")
        try:
            client = get_llm_client_for("analysis")
            stems = await generate_question_stems(
                position=detail.meta.position or "待确认",
                scope=scope_text,
                count=n,
                resume_summary_json=pack.resume_json,
                resume_notes=pack.resume_notes,
                job_description=pack.job_description,
                client=client,
            )
        except ValueError:
            self.store.update_meta_fields(session_id, status=SessionStatus.COMPLETED)
            raise
        except Exception:
            self.store.update_meta_fields(session_id, status=SessionStatus.COMPLETED)
            raise
        state = self.store.load_prep_state(session_id)
        state.draft = PrepDraft(scope=scope_text, count=n, stems=stems)
        self.store.save_prep_state(session_id, state)
        self._touch_counts(session_id, state, status=SessionStatus.COMPLETED)
        return state

    def update_draft(
        self,
        session_id: str,
        *,
        stems: list[str],
        scope: Optional[str] = None,
    ) -> PrepState:
        self._require(session_id)
        state = self.store.load_prep_state(session_id)
        if state.draft is None:
            raise ValueError("当前没有待确认的题目")
        cleaned = [(s or "").strip() for s in (stems or [])]
        if len(cleaned) > MAX_BATCH:
            raise ValueError(f"单批最多 {MAX_BATCH} 道题")
        state.draft.stems = cleaned
        if scope is not None:
            state.draft.scope = normalize_scope(scope)
        self.store.save_prep_state(session_id, state)
        return state

    def clear_draft(self, session_id: str) -> PrepState:
        self._require(session_id)
        state = self.store.load_prep_state(session_id)
        state.draft = None
        self.store.save_prep_state(session_id, state)
        return state

    async def confirm(self, session_id: str, *, stems: list[str], scope: str) -> PrepState:
        self._require(session_id)
        set_session_id(session_id)
        scope_text = normalize_scope(scope)
        cleaned = normalize_stems_for_confirm(stems)
        state = self.store.load_prep_state(session_id)
        batch_id = next_batch_id(state.questions)
        existing = [q.id for q in state.questions]
        created = _now()
        new_questions: list[PrepQuestion] = []
        for stem in cleaned:
            qid = next_root_id(existing)
            existing.append(qid)
            new_questions.append(
                PrepQuestion(
                    id=qid,
                    batch_id=batch_id,
                    scope=scope_text,
                    question=stem,
                    status="analyzing",
                    created_at=created,
                )
            )
        state.questions.extend(new_questions)
        state.draft = None
        self.store.save_prep_state(session_id, state)
        self.store.update_meta_fields(session_id, status=SessionStatus.ANALYZING, workflow_step="prep")
        try:
            detail, pack = self._context(session_id)
            client = get_llm_client_for("analysis")
            for q in new_questions:
                logger.info(
                    with_ctx("准备题分析开始 id=%s", session_id=session_id),
                    q.id,
                )
                ver = await analyze_prep_question(
                    position=detail.meta.position or "待确认",
                    scope=q.scope,
                    question=q.question,
                    resume_summary_json=pack.resume_json,
                    resume_notes=pack.resume_notes,
                    job_description=pack.job_description,
                    client=client,
                )
                q.versions = [ver]
                if ver.success and ver.reasonable_answer:
                    q.status = "ready"
                    q.error = None
                else:
                    q.status = "failed"
                    q.error = ver.error or "分析失败"
                self.store.save_prep_state(session_id, state)
                self._touch_counts(session_id, state)
        finally:
            self.store.save_prep_state(session_id, state)
            self._touch_counts(session_id, state, status=SessionStatus.COMPLETED)
        return state

    async def retry(self, session_id: str, qid: str) -> PrepState:
        self._require(session_id)
        set_session_id(session_id)
        state = self.store.load_prep_state(session_id)
        q = self._find(state, qid)
        latest = latest_version(q)
        if q.status == "ready" and latest and latest.success and (latest.reasonable_answer or "").strip():
            raise ValueError("该题已有分析结果")
        detail, pack = self._context(session_id)
        parent_q, parent_point, parent_answer = self._parent_context(state, q)
        self.store.update_meta_fields(session_id, status=SessionStatus.ANALYZING)
        try:
            ver = await analyze_prep_question(
                position=detail.meta.position or "待确认",
                scope=q.scope,
                question=q.question,
                resume_summary_json=pack.resume_json,
                resume_notes=pack.resume_notes,
                job_description=pack.job_description,
                parent_question=parent_q,
                parent_assessment=parent_point,
                parent_answer=parent_answer,
                client=get_llm_client_for("analysis"),
            )
        finally:
            self.store.update_meta_fields(session_id, status=SessionStatus.COMPLETED)
        ver.version = int(latest.version or 1) if latest and not latest.success else 1
        if latest and not latest.success:
            ver.version = int(latest.version or 1)
            q.versions[-1] = ver
        else:
            ver.version = 1
            q.versions = [ver]
        if ver.success and ver.reasonable_answer:
            q.status = "ready"
            q.error = None
        else:
            q.status = "failed"
            q.error = ver.error or "分析失败"
        self.store.save_prep_state(session_id, state)
        self._touch_counts(session_id, state, status=SessionStatus.COMPLETED)
        return state

    def set_revealed(self, session_id: str, qid: str, *, version: int, revealed: bool) -> PrepState:
        self._require(session_id)
        state = self.store.load_prep_state(session_id)
        q = self._find(state, qid)
        found = next((v for v in q.versions if int(v.version or 1) == int(version)), None)
        if found is None:
            raise ValueError("版本不存在")
        found.revealed = bool(revealed)
        self.store.save_prep_state(session_id, state)
        return state

    def set_thought(self, session_id: str, qid: str, *, text: str) -> PrepState:
        """只落盘。调用方不得把这段文字传给生成或修订。"""
        self._require(session_id)
        state = self.store.load_prep_state(session_id)
        q = self._find(state, qid)
        q.user_thought = (text or "")[:8000]
        self.store.save_prep_state(session_id, state)
        return state

    async def revise(self, session_id: str, qid: str, *, feedback: str, base_version: int) -> PrepState:
        self._require(session_id)
        set_session_id(session_id)
        state = self.store.load_prep_state(session_id)
        q = self._find(state, qid)
        base = next((v for v in q.versions if int(v.version or 1) == int(base_version)), None)
        if base is None or not base.success or not (base.assessment_point or "").strip():
            raise ValueError("该版本还不能修订")
        detail, pack = self._context(session_id)
        parent_q, _parent_point, parent_answer = self._parent_context(state, q)
        self.store.update_meta_fields(session_id, status=SessionStatus.ANALYZING)
        try:
            drafted = await revise_reasonable_answer(
                position=detail.meta.position or "待确认",
                scope=q.scope,
                question=q.question,
                assessment_point=base.assessment_point,
                previous_answer=base.reasonable_answer,
                user_feedback=feedback,
                resume_summary_json=pack.resume_json,
                resume_notes=pack.resume_notes,
                job_description=pack.job_description,
                parent_question=parent_q,
                parent_answer=parent_answer,
                client=get_llm_client_for("analysis"),
            )
        finally:
            self.store.update_meta_fields(session_id, status=SessionStatus.COMPLETED)
        drafted.version = max(int(v.version or 1) for v in q.versions) + 1
        drafted.based_on_version = int(base.version or 1)
        drafted.assessment_point = base.assessment_point
        drafted.revealed = False
        q.versions.append(drafted)
        q.status = "ready"
        q.error = None
        self.store.save_prep_state(session_id, state)
        self._touch_counts(session_id, state, status=SessionStatus.COMPLETED)
        return state

    async def followup(self, session_id: str, parent_id: str, *, question: str) -> PrepState:
        self._require(session_id)
        set_session_id(session_id)
        text = (question or "").strip()
        if not text:
            raise ValueError("请写下追问题干")
        if len(text) > 4000:
            raise ValueError("追问过长")
        state = self.store.load_prep_state(session_id)
        parent = self._find(state, parent_id)
        parent_ver = latest_success(parent)
        if parent_ver is None:
            raise ValueError("父题还没有可用的分析结果")
        new_id = next_followup_id(parent.id, [q.id for q in state.questions])
        child = PrepQuestion(
            id=new_id,
            parent_id=parent.id,
            batch_id=parent.batch_id,
            scope=parent.scope,
            question=text,
            status="analyzing",
            created_at=_now(),
        )
        state.questions.insert(insert_index_after_subtree(state.questions, parent.id), child)
        self.store.save_prep_state(session_id, state)
        detail, pack = self._context(session_id)
        self.store.update_meta_fields(session_id, status=SessionStatus.ANALYZING)
        try:
            ver = await analyze_prep_question(
                position=detail.meta.position or "待确认",
                scope=child.scope,
                question=child.question,
                resume_summary_json=pack.resume_json,
                resume_notes=pack.resume_notes,
                job_description=pack.job_description,
                parent_question=parent.question,
                parent_assessment=parent_ver.assessment_point,
                parent_answer=parent_ver.reasonable_answer,
                client=get_llm_client_for("analysis"),
            )
        finally:
            self.store.update_meta_fields(session_id, status=SessionStatus.COMPLETED)
        child.versions = [ver]
        if ver.success and ver.reasonable_answer:
            child.status = "ready"
            child.error = None
        else:
            child.status = "failed"
            child.error = ver.error or "分析失败"
        self.store.save_prep_state(session_id, state)
        self._touch_counts(session_id, state, status=SessionStatus.COMPLETED)
        return state

    def delete_question(self, session_id: str, qid: str) -> PrepState:
        self._require(session_id)
        state = self.store.load_prep_state(session_id)
        self._find(state, qid)
        drop = {qid} | descendant_ids(state.questions, qid)
        state.questions = [q for q in state.questions if q.id not in drop]
        self.store.save_prep_state(session_id, state)
        self._touch_counts(session_id, state, status=SessionStatus.COMPLETED)
        return state

    def export_markdown(self, session_id: str) -> tuple[str, str]:
        meta = self._require(session_id)
        state = self.store.load_prep_state(session_id)
        return export_prep_markdown(state, position=meta.position or "待确认"), meta.position or "准备"
