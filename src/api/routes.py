"""API 路由：会话管理 + SSE 流式生成。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from threading import Lock
from datetime import datetime
from pathlib import Path
from typing import Optional

from anyio import CancelScope
from fastapi import Depends, APIRouter, BackgroundTasks, Body, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from src.api.activation import require_activation
from config.asr_config import AUDIO_EXTENSIONS, MAX_AUDIO_BYTES, aliyun_credentials
from config.llm_config import clear_config_caches, resolved_api_key
from config.user_settings import apply_settings_payload, settings_public_dict
from src.models.schemas import QAItem
from src.models.session import (
    ReportSection,
    SessionCreateResponse,
    SessionStatus,
    is_valid_session_id,
    normalize_position,
    normalize_session_metadata,
)
from src.parsers.docx_parser import parse_docx
from src.parsers.exceptions import ParseError
from src.pipeline.analysis_control import get_controller
from src.pipeline.events import event_to_sse
from src.pipeline.review_pipeline import InterviewReviewPipeline
from src.pipeline.wizard import ParseWizard
from src.services.aliyun_asr import inspect_audio
from src.services.context_compress import load_or_build_analysis_context
from src.services.free_ask import (
    free_ask_to_markdown,
    is_legacy_free_ask_id,
    next_free_ask_id,
    prepare_free_ask,
    revise_free_ask,
)
from src.services.free_followup import (
    free_followup_to_markdown,
    insert_index_after_subtree,
    next_followup_id,
    prepare_free_followup,
    revise_free_followup,
)
from src.services.qa_analyzer import revise_one
from src.services.report_generator import generate_review_markdown
from src.services.review_insights import migrate_cross_history
from src.storage.resume_notes_history import get_resume_notes_history_store
from src.storage.resume_file_history import ResumeFileHistory
from src.storage.session_store import ARTIFACT_FILES, get_session_store
from src.utils.request_context import get_request_id, set_request_id, set_session_id, with_ctx

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["sessions"])
_audio_jobs: set[str] = set()
_audio_jobs_lock = Lock()


def _require_api_key_configured() -> None:
    if not resolved_api_key():
        raise HTTPException(
            status_code=400,
            detail="请先在设置中配置 API Key（侧边栏底部「设置」）",
        )


async def _read_upload(f: Optional[UploadFile]) -> tuple[Optional[bytes], Optional[str]]:
    if f is None:
        return None, None
    data = await f.read()
    return data, f.filename or "upload.bin"


def _normalize_session_info_or_422(**fields) -> dict:
    try:
        return normalize_session_metadata(**fields)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None


def _assert_session_revisable(status: SessionStatus | str) -> None:
    st = status.value if isinstance(status, SessionStatus) else str(status)
    if st not in (SessionStatus.COMPLETED.value, SessionStatus.PAUSED.value):
        raise HTTPException(
            status_code=409,
            detail="仅在分析已完成或已暂停时可修改/删除版本",
        )


def _require_valid_session_id(session_id: str) -> None:
    if not is_valid_session_id(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")


def _regenerate_review_md(session_id: str) -> str:
    store = get_session_store()
    detail = store.get_detail(session_id)
    review_md = generate_review_markdown(
        qa_items=detail.qa_items,
        analyses=detail.analyses,
        resume_summary=detail.resume_summary,
        position=detail.meta.position or "待确认",
        extra_warnings=list(detail.meta.warnings or []),
    )
    store.save_review_markdown(session_id, review_md)
    return review_md


class RenameBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)


class SessionInfoUpdateBody(BaseModel):
    position: Optional[str] = None
    company: Optional[str] = None
    interview_round: Optional[str] = None
    interview_date: Optional[str] = None
    interview_result: Optional[str] = None


class TextConfirmBody(BaseModel):
    content: str = Field(..., min_length=1)


class WizardBackBody(BaseModel):
    from_step: str = Field(..., description="当前步骤：questions | qa")
    content: str = Field("", description="当前步草稿正文，允许为空")


class ReviseBody(BaseModel):
    feedback: str = Field(..., min_length=1, max_length=8000)
    base_version: int = Field(..., ge=1, description="当前查看的版本号")


class FreeAskCreateBody(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)


class FreeAskUpdateBody(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)


class FreeFollowupBody(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)
    base_version: Optional[int] = Field(
        None, ge=1, description="父题当前查看的分析版本；缺省用最新成功版"
    )


@router.get("/settings")
async def get_settings_api():
    """读取应用内模型设置（落盘于软件根目录 config/settings.json）。"""
    return settings_public_dict()


@router.put("/settings")
async def put_settings_api(body: dict = Body(...)):
    """保存设置并立即生效（清空 LLM 客户端缓存）。"""
    try:
        apply_settings_payload(body if isinstance(body, dict) else {})
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"保存设置失败：{e}") from e
    clear_config_caches()
    return {"ok": True, **settings_public_dict()}


@router.get("/resume-notes/history")
async def list_resume_notes_history(limit: int = 10):
    """简历注释历史列表（供首页一键回填；最多近 10 条不同注释）。"""
    store = get_resume_notes_history_store()
    items = store.list_items(limit=limit)
    return {"total": len(items), "items": items}


@router.delete("/resume-notes/history/{item_id}")
async def delete_resume_notes_history(item_id: str):
    store = get_resume_notes_history_store()
    ok = store.delete(item_id)
    if not ok:
        raise HTTPException(status_code=404, detail="历史记录不存在")
    return {"ok": True, "id": item_id}


@router.get("/sessions")
async def list_sessions(limit: int = 50, offset: int = 0, include_all: bool = False):
    store = get_session_store()
    migrate_cross_history(store)
    items = store.list_sessions(limit=None if include_all else limit, offset=offset)
    return {
        "total_returned": len(items),
        "sessions": [m.model_dump() for m in items],
    }


@router.get("/sessions/{session_id}")
async def get_session(session_id: str):
    _require_valid_session_id(session_id)
    store = get_session_store()
    try:
        detail = store.get_detail(session_id)
    except (FileNotFoundError, ValueError):
        raise HTTPException(status_code=404, detail="会话不存在") from None
    return detail.model_dump()


@router.put("/sessions/{session_id}/report-sections")
async def save_report_sections(session_id: str, sections: list[ReportSection] = Body(...)):
    _require_valid_session_id(session_id)
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    store.save_json_artifact(session_id, "report_sections.json", list(dict.fromkeys(sections)))
    return {"ok": True}


class ReviewAnswerRevealBody(BaseModel):
    key: str = Field(min_length=1, max_length=256)
    revealed: bool


@router.put("/sessions/{session_id}/review-answer-reveal")
async def save_review_answer_reveal(session_id: str, body: ReviewAnswerRevealBody):
    _require_valid_session_id(session_id)
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    path = store.artifacts_dir(session_id) / "revealed_review_answers.json"
    revealed = set(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else set()
    if body.revealed:
        revealed.add(body.key)
    else:
        revealed.discard(body.key)
    store.save_json_artifact(session_id, path.name, sorted(revealed))
    return {"ok": True}


@router.get("/sessions/{session_id}/meta")
async def get_session_meta(session_id: str):
    _require_valid_session_id(session_id)
    store = get_session_store()
    try:
        meta = store.get_meta(session_id)
    except (FileNotFoundError, ValueError):
        raise HTTPException(status_code=404, detail="会话不存在") from None
    return meta.model_dump()


@router.patch("/sessions/{session_id}")
async def rename_session(session_id: str, body: RenameBody):
    _require_valid_session_id(session_id)
    store = get_session_store()
    try:
        meta = store.rename(session_id, body.title)
    except (FileNotFoundError, ValueError):
        raise HTTPException(status_code=404, detail="会话不存在") from None
    return meta.model_dump()


@router.patch("/sessions/{session_id}/session-info")
async def update_session_info(session_id: str, body: SessionInfoUpdateBody):
    """编辑复盘场次信息；不触发解析、分析或状态变化。"""
    if not is_valid_session_id(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    store = get_session_store()
    try:
        meta = store.get_meta(session_id)
    except (FileNotFoundError, ValueError):
        raise HTTPException(status_code=404, detail="会话不存在") from None
    if meta.kind != "review":
        raise HTTPException(status_code=400, detail="仅面试复盘支持场次信息")

    provided = body.model_fields_set
    if not provided:
        return meta.model_dump()
    if "position" in provided:
        raw_position = (body.position or "").strip()
        if not raw_position:
            raise HTTPException(status_code=422, detail="面试岗位不能为空")
        normalized_position = normalize_position(raw_position)
    else:
        normalized_position = meta.position

    normalized = _normalize_session_info_or_422(
        company=body.company if "company" in provided else meta.company,
        interview_round=body.interview_round if "interview_round" in provided else meta.interview_round,
        interview_date=body.interview_date if "interview_date" in provided else meta.interview_date,
        interview_result=body.interview_result if "interview_result" in provided else meta.interview_result,
    )
    fields = {**normalized, "position": normalized_position}
    try:
        updated = store.update_meta_fields(session_id, **fields)
    except (FileNotFoundError, ValueError):
        raise HTTPException(status_code=404, detail="会话不存在") from None
    return updated.model_dump()


@router.post("/sessions/{session_id}/analyses/{qa_id}/revise", dependencies=[Depends(require_activation)])
async def revise_analysis(session_id: str, qa_id: str, body: ReviseBody):
    """按用户要求基于指定版本重生成单题分析，并追加新版本。"""
    _require_valid_session_id(session_id)
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    set_session_id(session_id)

    detail = store.get_detail(session_id)
    _assert_session_revisable(detail.meta.status)

    qa = next((q for q in detail.qa_items if q.id == qa_id), None)
    if qa is None:
        raise HTTPException(status_code=404, detail=f"题目不存在: {qa_id}")

    versions = store.list_analyses_for_qa(session_id, qa_id)
    base = next((a for a in versions if int(a.version or 1) == int(body.base_version)), None)
    if base is None:
        raise HTTPException(
            status_code=404,
            detail=f"基准版本不存在: {qa_id} V{body.base_version}",
        )

    feedback = body.feedback.strip()
    logger.info(
        with_ctx(
            "修订接口 qa_id=%s base_version=%s feedback_chars=%s",
            session_id=session_id,
        ),
        qa_id,
        body.base_version,
        len(feedback),
    )
    try:
        ctx = load_or_build_analysis_context(
            store,
            session_id,
            resume_summary=detail.resume_summary,
            job_description=detail.job_description or "",
            resume_notes=detail.resume_notes or "",
            position=detail.meta.position or "待确认",
        )
        if qa.is_free_followup:
            draft = await revise_free_followup(
                qa,
                base_analysis=base,
                user_feedback=feedback,
                resume_summary=detail.resume_summary,
                resume_summary_json=ctx.resume_json,
                position=detail.meta.position or "待确认",
                job_description=ctx.job_description,
                resume_notes=ctx.resume_notes,
            )
        elif qa.is_free_ask:
            draft = await revise_free_ask(
                qa,
                base_analysis=base,
                user_feedback=feedback,
                resume_summary=detail.resume_summary,
                resume_summary_json=ctx.resume_json,
                position=detail.meta.position or "待确认",
                job_description=ctx.job_description,
                resume_notes=ctx.resume_notes,
            )
        else:
            draft = await revise_one(
                qa,
                base_analysis=base,
                user_feedback=feedback,
                resume_summary=detail.resume_summary,
                resume_summary_json=ctx.resume_json,
                position=detail.meta.position or "待确认",
                job_description=ctx.job_description,
                resume_notes=ctx.resume_notes,
                version_history=versions,
            )
        saved = store.append_analysis_version(
            session_id,
            draft,
            based_on_version=int(body.base_version),
            user_feedback=feedback,
        )
        review_md = _regenerate_review_md(session_id)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception(with_ctx("修订失败", session_id=session_id))
        raise HTTPException(status_code=500, detail=f"修订失败：{e}") from e

    logger.info(
        with_ctx(
            "修订完成 qa_id=%s new_version=%s",
            session_id=session_id,
        ),
        qa_id,
        saved.version,
    )
    return {
        "session_id": session_id,
        "qa_id": qa_id,
        "analysis": saved.model_dump(),
        "versions": [a.model_dump() for a in store.list_analyses_for_qa(session_id, qa_id)],
        "interview_review_md": review_md,
    }


@router.delete("/sessions/{session_id}/analyses/{qa_id}/versions/{version}")
async def delete_analysis_version(session_id: str, qa_id: str, version: int):
    """删除单题某一分析版本（仅剩一版时不可删）。"""
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    set_session_id(session_id)
    detail = store.get_detail(session_id)
    _assert_session_revisable(detail.meta.status)

    try:
        remaining_all = store.delete_analysis_version(session_id, qa_id, version)
        review_md = _regenerate_review_md(session_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.exception(with_ctx("删除版本失败", session_id=session_id))
        raise HTTPException(status_code=500, detail=f"删除失败：{e}") from e

    versions = [a for a in remaining_all if a.qa_id == qa_id]
    versions.sort(key=lambda a: a.version)
    latest = versions[-1].version if versions else None
    logger.info(
        with_ctx(
            "已删除版本 qa_id=%s version=%s remaining=%s",
            session_id=session_id,
        ),
        qa_id,
        version,
        len(versions),
    )
    return {
        "session_id": session_id,
        "qa_id": qa_id,
        "deleted_version": version,
        "versions": [a.model_dump() for a in versions],
        "latest_version": latest,
        "interview_review_md": review_md,
    }


def _bank_item_view(item: dict, *, has_analysis: bool) -> dict:
    return {
        "id": item.get("id"),
        "question": item.get("question") or "",
        "created_at": item.get("created_at") or "",
        "status": "ready" if has_analysis else "draft",
        "has_analysis": has_analysis,
    }


def _list_free_ask_views(store, session_id: str) -> list[dict]:
    bank = store.load_free_ask_bank(session_id)
    analyzed = {a.qa_id for a in store.list_analyses(session_id) if a.success}
    return [
        _bank_item_view(x, has_analysis=str(x.get("id")) in analyzed)
        for x in bank
        if isinstance(x, dict) and x.get("id")
    ]


@router.get("/sessions/{session_id}/free-ask")
async def list_free_ask(session_id: str):
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"session_id": session_id, "items": _list_free_ask_views(store, session_id)}


@router.post("/sessions/{session_id}/free-ask")
async def create_free_ask(session_id: str, body: FreeAskCreateBody):
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    q = body.question.strip()
    if not q:
        raise HTTPException(status_code=400, detail="请填写自拟问题")
    bank = store.load_free_ask_bank(session_id)
    existing_ids = [str(x.get("id") or "") for x in bank if isinstance(x, dict)]
    existing_ids.extend(q.id for q in store.load_qa_items(session_id))
    item = {
        "id": next_free_ask_id(existing_ids),
        "question": q,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    bank.append(item)
    store.save_free_ask_bank(session_id, bank)
    return {
        "item": _bank_item_view(item, has_analysis=False),
        "items": _list_free_ask_views(store, session_id),
    }


@router.patch("/sessions/{session_id}/free-ask/{item_id}")
async def update_free_ask(session_id: str, item_id: str, body: FreeAskUpdateBody):
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    q = body.question.strip()
    if not q:
        raise HTTPException(status_code=400, detail="请填写自拟问题")
    bank = store.load_free_ask_bank(session_id)
    found = None
    for x in bank:
        if isinstance(x, dict) and x.get("id") == item_id:
            x["question"] = q
            found = x
            break
    if found is None:
        raise HTTPException(status_code=404, detail="题目不存在")
    store.save_free_ask_bank(session_id, bank)
    items = store.load_qa_items(session_id)
    for qa in items:
        if qa.id == item_id and qa.is_free_ask:
            qa.question = q
            store.save_qa_items(session_id, items)
            break
    analyzed = any(a.qa_id == item_id and a.success for a in store.list_analyses(session_id))
    return {
        "item": _bank_item_view(found, has_analysis=analyzed),
        "items": _list_free_ask_views(store, session_id),
        "needs_regen": analyzed,
    }


@router.delete("/sessions/{session_id}/free-ask/{item_id}")
async def delete_free_ask(session_id: str, item_id: str):
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    bank = [
        x
        for x in store.load_free_ask_bank(session_id)
        if not (isinstance(x, dict) and x.get("id") == item_id)
    ]
    store.save_free_ask_bank(session_id, bank)
    store.remove_qa_and_analyses(session_id, item_id)
    review_md = _regenerate_review_md(session_id)
    detail = store.get_detail(session_id)
    return {
        "ok": True,
        "items": _list_free_ask_views(store, session_id),
        "qa_items": [q.model_dump() for q in detail.qa_items],
        "analyses": [a.model_dump() for a in detail.analyses],
        "interview_review_md": review_md,
    }


@router.post("/sessions/{session_id}/free-ask/{item_id}/generate", dependencies=[Depends(require_activation)])
async def generate_free_ask(session_id: str, item_id: str):
    """生成或重新分析自由设问（丢弃该题旧版本，写入新 V1）。"""
    _require_api_key_configured()
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    set_session_id(session_id)

    bank = store.load_free_ask_bank(session_id)
    item = next((x for x in bank if isinstance(x, dict) and x.get("id") == item_id), None)
    if item is None:
        raise HTTPException(status_code=404, detail="题目不存在")
    question = (item.get("question") or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="请填写自拟问题")

    detail = store.get_detail(session_id)
    st = detail.meta.status.value if hasattr(detail.meta.status, "value") else str(detail.meta.status)
    if st not in (
        SessionStatus.COMPLETED.value,
        SessionStatus.PAUSED.value,
        SessionStatus.ANALYZING.value,
    ):
        if not (store.artifacts_dir(session_id) / "analysis_ctx_resume.json").exists() and not detail.analyses:
            raise HTTPException(
                status_code=409,
                detail="请先完成本场逐题分析（或至少开始分析以建立上下文）后再使用自由设问",
            )

    # 旧 fa_* 在重新分析时迁移为 F1/F2…，标题才能与真实题一致
    work_id = item_id
    if is_legacy_free_ask_id(item_id):
        existing_ids = [str(x.get("id") or "") for x in bank if isinstance(x, dict)]
        existing_ids.extend(q.id for q in store.load_qa_items(session_id))
        work_id = next_free_ask_id(existing_ids)
        for x in bank:
            if isinstance(x, dict) and x.get("id") == item_id:
                x["id"] = work_id
                item = x
                break
        store.save_free_ask_bank(session_id, bank)
        store.remove_qa_and_analyses(session_id, item_id)
        logger.info(
            with_ctx("自由设问编号迁移 old=%s new=%s", session_id=session_id),
            item_id,
            work_id,
        )

    qa = QAItem(
        id=work_id,
        topic="",
        question=question,
        answer="",
        origin="free_ask",
    )
    store.upsert_free_ask_qa(session_id, qa)
    store.clear_analyses_for_qa(session_id, work_id)

    try:
        ctx = load_or_build_analysis_context(
            store,
            session_id,
            resume_summary=detail.resume_summary,
            job_description=detail.job_description or "",
            resume_notes=detail.resume_notes or "",
            position=detail.meta.position or "待确认",
        )
        analysis, topic = await prepare_free_ask(
            qa,
            position=detail.meta.position or "待确认",
            resume_summary=detail.resume_summary,
            resume_summary_json=ctx.resume_json,
            job_description=ctx.job_description,
            resume_notes=ctx.resume_notes,
        )
        qa = qa.model_copy(update={"topic": topic or "未标注"})
        store.upsert_free_ask_qa(session_id, qa)
        analysis.raw_markdown = free_ask_to_markdown(analysis, qa)
        store.append_analysis(session_id, analysis)
        review_md = _regenerate_review_md(session_id)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception(with_ctx("自由设问生成失败", session_id=session_id))
        raise HTTPException(status_code=500, detail=f"生成失败：{e}") from e

    fresh = store.get_detail(session_id)
    warnings = list(fresh.meta.warnings or [])
    if fresh.resume_summary is None:
        tip = "无简历参照，建议回答可能受限"
        if tip not in warnings:
            warnings.append(tip)

    return {
        "session_id": session_id,
        "item": _bank_item_view(item, has_analysis=True),
        "items": _list_free_ask_views(store, session_id),
        "qa": qa.model_dump(),
        "analysis": analysis.model_dump(),
        "qa_items": [q.model_dump() for q in fresh.qa_items],
        "analyses": [a.model_dump() for a in fresh.analyses],
        "interview_review_md": review_md,
        "warnings": warnings,
        "migrated_from": item_id if work_id != item_id else None,
    }


@router.post("/sessions/{session_id}/qa/{qa_id}/free-followup", dependencies=[Depends(require_activation)])
async def create_free_followup(session_id: str, qa_id: str, body: FreeFollowupBody):
    """对已分析题目发起自由追问（子题，可多层）。"""
    _require_api_key_configured()
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    set_session_id(session_id)

    question = body.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="请填写追问题干")

    detail = store.get_detail(session_id)
    _assert_session_revisable(detail.meta.status)

    parent = next((q for q in detail.qa_items if q.id == qa_id), None)
    if parent is None:
        raise HTTPException(status_code=404, detail=f"父题不存在: {qa_id}")

    parent_versions = store.list_analyses_for_qa(session_id, qa_id)
    ok_versions = [a for a in parent_versions if a.success]
    if not ok_versions:
        raise HTTPException(status_code=409, detail="父题尚无成功分析，无法追问")
    if body.base_version is not None:
        parent_analysis = next(
            (a for a in ok_versions if int(a.version or 1) == int(body.base_version)),
            None,
        )
        if parent_analysis is None:
            raise HTTPException(
                status_code=404,
                detail=f"父题基准版本不存在或未成功: V{body.base_version}",
            )
    else:
        parent_analysis = ok_versions[-1]

    items = store.load_qa_items(session_id)
    new_id = next_followup_id(qa_id, [q.id for q in items])
    child = QAItem(
        id=new_id,
        parent_id=qa_id,
        topic="",
        question=question,
        answer="",
        origin="free_followup",
    )
    try:
        idx = insert_index_after_subtree(items, qa_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e

    store.insert_qa_at(session_id, child, idx)

    try:
        ctx = load_or_build_analysis_context(
            store,
            session_id,
            resume_summary=detail.resume_summary,
            job_description=detail.job_description or "",
            resume_notes=detail.resume_notes or "",
            position=detail.meta.position or "待确认",
        )
        analysis, topic = await prepare_free_followup(
            child,
            parent=parent,
            parent_analysis=parent_analysis,
            position=detail.meta.position or "待确认",
            resume_summary=detail.resume_summary,
            resume_summary_json=ctx.resume_json,
            job_description=ctx.job_description,
            resume_notes=ctx.resume_notes,
        )
        child = child.model_copy(update={"topic": topic or "未标注"})
        # 更新题干 topic（保持插入位置）
        cur = store.load_qa_items(session_id)
        cur = [child if q.id == child.id else q for q in cur]
        store.save_qa_items(session_id, cur)
        analysis.raw_markdown = free_followup_to_markdown(analysis, child)
        store.append_analysis(session_id, analysis)
        review_md = _regenerate_review_md(session_id)
    except ValueError as e:
        store.remove_qa_and_analyses(session_id, new_id)
        raise HTTPException(status_code=422, detail=str(e)) from e
    except RuntimeError as e:
        store.remove_qa_and_analyses(session_id, new_id)
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        store.remove_qa_and_analyses(session_id, new_id)
        logger.exception(with_ctx("自由追问生成失败", session_id=session_id))
        raise HTTPException(status_code=500, detail=f"生成失败：{e}") from e

    fresh = store.get_detail(session_id)
    warnings = list(fresh.meta.warnings or [])
    if fresh.resume_summary is None:
        tip = "无简历参照，建议回答可能受限"
        if tip not in warnings:
            warnings.append(tip)

    return {
        "session_id": session_id,
        "qa": child.model_dump(),
        "analysis": analysis.model_dump(),
        "qa_items": [q.model_dump() for q in fresh.qa_items],
        "analyses": [a.model_dump() for a in fresh.analyses],
        "interview_review_md": review_md,
        "warnings": warnings,
    }


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str):
    with _audio_jobs_lock:
        if session_id in _audio_jobs:
            raise HTTPException(status_code=409, detail="录音处理中，请完成后再删除")
    store = get_session_store()
    try:
        store.delete(session_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    return {"ok": True, "session_id": session_id}


@router.get("/sessions/{session_id}/artifacts/{name}")
async def get_session_artifact(session_id: str, name: str):
    store = get_session_store()
    try:
        path = store.get_artifact_path(session_id, name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e

    if name.endswith(".md"):
        return FileResponse(path, media_type="text/markdown; charset=utf-8", filename=name)
    if name.endswith(".json"):
        return FileResponse(path, media_type="application/json; charset=utf-8", filename=name)
    return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/plain; charset=utf-8")


@router.get("/sessions/{session_id}/uploads/resume")
async def get_session_resume_upload(session_id: str, download: bool = False):
    """回看用户上传的简历原文件（PDF/DOCX）；默认 inline 便于页内预览。"""
    store = get_session_store()
    try:
        path, filename = store.get_resume_upload(session_id)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from None

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        media = "application/pdf"
    elif suffix == ".docx":
        media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    else:
        media = "application/octet-stream"

    return FileResponse(
        path,
        media_type=media,
        filename=filename,
        content_disposition_type="attachment" if download else "inline",
    )


async def _resolve_job_description(
    jd_text: Optional[str],
    jd_file: Optional[UploadFile],
) -> str:
    text = (jd_text or "").strip()
    file_bytes, file_name = await _read_upload(jd_file)
    if file_bytes and file_name:
        suffix = Path(file_name).suffix.lower()
        if suffix != ".docx":
            raise HTTPException(status_code=400, detail="岗位 JD 文件仅支持 .docx")
        try:
            parsed = parse_docx(file_bytes, source_type="jd_docx", filename=file_name)
            file_text = parsed.text.strip()
        except ParseError as e:
            raise HTTPException(status_code=422, detail=f"岗位 JD 解析失败：{e.message}") from e
        # 文件优先；若同时填了文本则拼接（文件在前）
        if text:
            return f"{file_text}\n\n{text}".strip()
        return file_text
    return text


# =====================================================================
# 需求3：文稿解析向导（转写 → 问题 → QA → 分析）
# =====================================================================


@router.post("/sessions/wizard/start", dependencies=[Depends(require_activation)])
async def wizard_start(
    background_tasks: BackgroundTasks,
    dialogue: UploadFile = File(..., description="面试对话文稿或录音"),
    position: str = Form(..., description="面试岗位（必填）"),
    resume: Optional[UploadFile] = File(None),
    resume_history_id: Optional[str] = Form(None),
    resume_notes: Optional[str] = Form(None, description="简历注释（可选纯文本）"),
    job_description: Optional[str] = Form(None),
    jd_file: Optional[UploadFile] = File(None),
    title: Optional[str] = Form(None),
    company: Optional[str] = Form(None),
    interview_round: Optional[str] = Form(None),
    interview_date: Optional[str] = Form(None),
    interview_result: Optional[str] = Form(None),
):
    """上传文件 → 简历摘要 + 文稿转写，返回可编辑转写稿。"""
    _require_api_key_configured()
    pos = (position or "").strip()
    if not pos:
        raise HTTPException(status_code=400, detail="面试岗位为必填项")
    session_info = _normalize_session_info_or_422(
        company=company,
        interview_round=interview_round,
        interview_date=interview_date,
        interview_result=interview_result,
    )

    dialogue_name = dialogue.filename or "upload.bin"
    suffix = Path(dialogue_name).suffix.lower()
    is_audio = suffix in AUDIO_EXTENSIONS
    mono = None
    if is_audio:
        dialogue_bytes = await dialogue.read(MAX_AUDIO_BYTES + 1)
        if len(dialogue_bytes) > MAX_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail="录音文件不能超过 100 MB")
        try:
            aliyun_credentials()
            mono = inspect_audio(dialogue_bytes, suffix)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    else:
        if suffix != ".docx":
            raise HTTPException(status_code=400, detail="请选择 DOCX 文稿或 MP3、M4A、WAV 录音")
        dialogue_bytes, _ = await _read_upload(dialogue)
        if not dialogue_bytes:
            raise HTTPException(status_code=400, detail="对话文件为空")

    resume_bytes, resume_name = await _read_upload(resume)
    wizard = ParseWizard()
    history = ResumeFileHistory(wizard.store)
    if resume_history_id:
        if resume is not None:
            raise HTTPException(400, "请只选一份简历")
        try:
            resume_bytes, resume_name = history.read(resume_history_id)
        except (OSError, ValueError) as exc:
            raise HTTPException(409, "历史简历已失效，请重新上传或选择本次不使用简历") from exc
    if resume_name and Path(resume_name).suffix.lower() not in (".pdf", ".docx"):
        raise HTTPException(status_code=400, detail="简历仅支持 .pdf / .docx")

    if is_audio and resume_name and not resume_bytes:
        raise HTTPException(status_code=422, detail="简历文件为空，请重新选择或移除简历")
    jd_text = await _resolve_job_description(job_description, jd_file)
    inputs = dict(
        dialogue_bytes=dialogue_bytes,
        dialogue_filename=dialogue_name,
        position=pos,
        resume_bytes=resume_bytes,
        resume_filename=resume_name,
        job_description=jd_text,
        resume_notes=resume_notes or "",
        title=title,
    )
    try:
        if not is_audio:
            data = wizard.start(**inputs)
        else:
            data = wizard.start(**inputs, audio_mono=mono, prepare_only=True)
        wizard.store.update_meta_fields(data["session_id"], **session_info)
        if is_audio:
            _queue_audio(background_tasks, data["session_id"], mono=mono)
        resume_parse_failed = any(
            warning.startswith("简历解析失败：") for warning in data.get("warnings", [])
        )
        if resume is not None and resume_bytes and resume_name and not resume_parse_failed:
            try:
                history.add(resume_name, resume_bytes, data["session_id"])
            except (OSError, ValueError):
                logger.exception("无法保存简历历史")
                data["resume_history_warning"] = "本次简历已提交，保存到简历历史失败"
        return data
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("向导启动失败")
        raise HTTPException(status_code=500, detail=f"内部错误：{e}") from e


@router.get("/resume-files/history")
def list_resume_file_history():
    try:
        return ResumeFileHistory(get_session_store()).list_items()
    except (OSError, ValueError) as exc:
        raise HTTPException(500, "读取简历历史失败") from exc


@router.delete("/resume-files/history/{item_id}")
def delete_resume_file_history(item_id: str):
    try:
        removed = ResumeFileHistory(get_session_store()).delete(item_id)
    except (OSError, ValueError) as exc:
        raise HTTPException(500, "删除简历历史失败") from exc
    if not removed:
        raise HTTPException(404, "简历历史记录不存在")
    return {"ok": True}


def _queue_audio(
    background_tasks: BackgroundTasks, session_id: str, *, mono: bool, use_raw: bool = False,
) -> None:
    with _audio_jobs_lock:
        if session_id in _audio_jobs:
            raise HTTPException(status_code=409, detail="录音正在处理中")
        _audio_jobs.add(session_id)
    background_tasks.add_task(_run_audio, session_id, mono, use_raw)


def _run_audio(session_id: str, mono: bool, use_raw: bool) -> None:
    wizard = ParseWizard()
    store = wizard.store
    try:
        detail = store.get_detail(session_id)
        meta = detail.meta
        store.update_meta_fields(session_id, status=SessionStatus.RUNNING, error=None)
        resume = store.get_resume_upload(session_id)[0].read_bytes() if meta.has_resume else None
        wizard.start(
            session_id=session_id,
            dialogue_bytes=b"",
            dialogue_filename=meta.dialogue_filename,
            position=meta.position,
            resume_bytes=resume,
            resume_filename=meta.resume_filename,
            job_description=detail.job_description,
            resume_notes=detail.resume_notes,
            title=meta.title,
            audio_mono=mono,
            use_raw=use_raw,
        )
    except Exception as exc:
        stage = store.get_meta(session_id).workflow_step
        logger.warning("录音工作流失败 session=%s stage=%s error_type=%s",
                       session_id, stage, type(exc).__name__)
        message = {
            "audio_preparing": "录音未能转换为单声道，可重试，或另传一份单声道录音。原文件仍在。",
            "audio_cleanup": "文稿整理未完成，可重试整理或使用原始转写。",
        }.get(stage, "录音上传或识别未完成，请重试。")
        store.mark_failed(session_id, message)
    finally:
        with _audio_jobs_lock:
            _audio_jobs.discard(session_id)


@router.get("/sessions/{session_id}/wizard/audio/status")
async def audio_status(session_id: str):
    store = get_session_store()
    try:
        meta = store.get_meta(session_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    with _audio_jobs_lock:
        active = session_id in _audio_jobs
    return {
        "active": active,
        "step": meta.workflow_step,
        "needs_mono_conversion": meta.audio_needs_mono_conversion,
        "error": meta.error,
        "raw_available": (store.artifacts_dir(session_id) / "audio_asr_result.json").exists(),
    }


@router.post("/sessions/{session_id}/wizard/audio/retry", dependencies=[Depends(require_activation)])
async def retry_audio(
    session_id: str, background_tasks: BackgroundTasks, use_raw: bool = False,
):
    store = get_session_store()
    try:
        meta = store.get_meta(session_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    if not meta.workflow_step.startswith("audio_"):
        raise HTTPException(status_code=409, detail="此会话无需重试录音处理")
    raw_available = (store.artifacts_dir(session_id) / "audio_asr_result.json").exists()
    if use_raw and not raw_available:
        raise HTTPException(status_code=409, detail="原始转写尚未生成")
    mono = False
    if not raw_available:
        try:
            aliyun_credentials()
            suffix = Path(meta.dialogue_filename or "").suffix.lower()
            mono = inspect_audio(
                (store.uploads_dir(session_id) / f"dialogue{suffix}").read_bytes(), suffix,
            )
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=422, detail="请检查阿里配置或本地录音") from exc
    _queue_audio(background_tasks, session_id, mono=mono, use_raw=use_raw)
    return {"session_id": session_id}


@router.post("/sessions/{session_id}/wizard/confirm-transcript", dependencies=[Depends(require_activation)])
async def wizard_confirm_transcript(session_id: str, body: TextConfirmBody):
    """确认转写稿 → 澄清问题列表。"""
    _require_api_key_configured()
    wizard = ParseWizard()
    try:
        return wizard.confirm_transcript(session_id, body.content)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("澄清问题失败")
        raise HTTPException(status_code=500, detail=f"内部错误：{e}") from e


@router.post("/sessions/{session_id}/wizard/confirm-questions", dependencies=[Depends(require_activation)])
async def wizard_confirm_questions(session_id: str, body: TextConfirmBody):
    """确认问题列表 → 生成 QA markdown。"""
    _require_api_key_configured()
    wizard = ParseWizard()
    try:
        return wizard.confirm_questions(session_id, body.content)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("生成 QA 失败")
        raise HTTPException(status_code=500, detail=f"内部错误：{e}") from e


@router.post("/sessions/{session_id}/wizard/back")
async def wizard_go_back(session_id: str, body: WizardBackBody):
    """澄清向导返回上一步：保存当前草稿并切回上一确认态。"""
    wizard = ParseWizard()
    try:
        return wizard.go_back(session_id, body.from_step, body.content)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except Exception as e:
        logger.exception("向导返回上一步失败")
        raise HTTPException(status_code=500, detail=f"内部错误：{e}") from e


@router.post("/sessions/{session_id}/wizard/analyze/stream", dependencies=[Depends(require_activation)])
async def wizard_analyze_stream(
    session_id: str, body: TextConfirmBody, request: Request
):
    """确认 QA 后 SSE 逐题分析（提交可编辑后的 interview_qa.md）。"""
    _require_api_key_configured()
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")

    pipeline = InterviewReviewPipeline()
    # SSE 生命周期可能长于中间件；捕获 req_id 后在生成器内重新绑定
    req_id = getattr(request.state, "request_id", None) or get_request_id()
    qa_chars = len((body.content or "").strip())
    logger.info(
        with_ctx(
            "SSE 分析请求接入 qa_chars=%s",
            session_id=session_id,
        ),
        qa_chars,
    )

    async def event_gen():
        set_request_id(req_id)
        set_session_id(session_id)
        t0 = time.perf_counter()
        outcome = "completed"
        agen = pipeline.analyze_session_stream(
            session_id, interview_qa_md=body.content
        )
        try:
            async for ev in agen:
                if await request.is_disconnected():
                    outcome = "client_disconnected"
                    logger.warning(
                        with_ctx(
                            "检测到客户端已断开，停止推送 SSE",
                            session_id=session_id,
                        )
                    )
                    break
                yield event_to_sse(ev)
        except asyncio.CancelledError:
            outcome = "cancelled"
            logger.warning(
                with_ctx(
                    "SSE 生成器 CancelledError（客户端断开或服务取消）",
                    session_id=session_id,
                )
            )
            raise
        except Exception:
            outcome = "error"
            logger.exception(
                with_ctx("SSE 生成器异常", session_id=session_id)
            )
            raise
        finally:
            try:
                with CancelScope(shield=True):
                    await agen.aclose()
            except Exception:
                logger.debug(
                    with_ctx("关闭分析异步生成器时忽略异常", session_id=session_id),
                    exc_info=True,
                )
            logger.info(
                with_ctx(
                    "SSE 分析请求结束 outcome=%s elapsed=%.2fs",
                    session_id=session_id,
                ),
                outcome,
                time.perf_counter() - t0,
            )

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/sessions/{session_id}/wizard/analyze/pause")
async def wizard_analyze_pause(session_id: str):
    """暂停逐题分析：不再启动新题；进行中的题仍会跑完并落盘。"""
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    set_session_id(session_id)
    meta = store.get_meta(session_id)
    ctrl = get_controller(session_id)
    if ctrl is None:
        logger.warning(
            with_ctx(
                "暂停失败：无进行中的分析任务 status=%s step=%s",
                session_id=session_id,
            ),
            meta.status,
            meta.workflow_step,
        )
        raise HTTPException(status_code=409, detail="当前没有进行中的分析任务")
    changed = ctrl.pause()
    logger.info(
        with_ctx(
            "暂停接口调用 changed=%s status=%s qa_count=%s analysis_success=%s",
            session_id=session_id,
        ),
        changed,
        meta.status,
        meta.qa_count,
        meta.analysis_success_count,
    )
    return {
        "session_id": session_id,
        "paused": True,
        "changed": changed,
        "message": "已暂停，将不再分析新题目" if changed else "已处于暂停状态",
    }


@router.post("/sessions/{session_id}/wizard/analyze/resume", dependencies=[Depends(require_activation)])
async def wizard_analyze_resume(session_id: str):
    """继续逐题分析：从尚未完成的题目接着跑。"""
    store = get_session_store()
    if not store.exists(session_id):
        raise HTTPException(status_code=404, detail="会话不存在")
    set_session_id(session_id)
    meta = store.get_meta(session_id)
    ctrl = get_controller(session_id)
    if ctrl is None:
        logger.warning(
            with_ctx(
                "继续失败：无控制器 status=%s step=%s",
                session_id=session_id,
            ),
            meta.status,
            meta.workflow_step,
        )
        raise HTTPException(
            status_code=409,
            detail="当前没有可继续的分析任务，请重新点击「开始逐题分析」",
        )
    changed = ctrl.resume()
    logger.info(
        with_ctx(
            "继续接口调用 changed=%s status=%s qa_count=%s analysis_success=%s",
            session_id=session_id,
        ),
        changed,
        meta.status,
        meta.qa_count,
        meta.analysis_success_count,
    )
    return {
        "session_id": session_id,
        "paused": False,
        "changed": changed,
        "message": "已继续分析" if changed else "当前未处于暂停状态",
    }


@router.post("/sessions/stream", dependencies=[Depends(require_activation)])
async def create_session_stream(
    dialogue: UploadFile = File(..., description="面试对话 .docx"),
    position: str = Form(..., description="面试岗位（必填）"),
    resume: Optional[UploadFile] = File(None, description="简历 .pdf / .docx（可选）"),
    resume_notes: Optional[str] = Form(None, description="简历注释（可选纯文本）"),
    job_description: Optional[str] = Form(None, description="岗位 JD 纯文本（可选）"),
    jd_file: Optional[UploadFile] = File(None, description="岗位 JD .docx（可选）"),
    title: Optional[str] = Form(None, description="会话标题（可选）"),
    persist: bool = Form(True),
    company: Optional[str] = Form(None, description="公司（可选）"),
    interview_round: Optional[str] = Form(None, description="面试轮次（可选）"),
    interview_date: Optional[str] = Form(None, description="面试日期 YYYY-MM-DD（可选）"),
    interview_result: Optional[str] = Form(None, description="面试结果（可选）"),
):
    """SSE 流式生成：progress / session / qa_done / done / error。"""
    pos = (position or "").strip()
    if not pos:
        raise HTTPException(status_code=400, detail="面试岗位为必填项")
    session_info = _normalize_session_info_or_422(
        company=company,
        interview_round=interview_round,
        interview_date=interview_date,
        interview_result=interview_result,
    )

    dialogue_bytes, dialogue_name = await _read_upload(dialogue)
    if not dialogue_bytes:
        raise HTTPException(status_code=400, detail="对话文件为空")
    if Path(dialogue_name or "").suffix.lower() != ".docx":
        raise HTTPException(status_code=400, detail="对话文档仅支持 .docx")

    resume_bytes, resume_name = await _read_upload(resume)
    if resume_name:
        rs = Path(resume_name).suffix.lower()
        if rs not in (".pdf", ".docx"):
            raise HTTPException(status_code=400, detail="简历仅支持 .pdf / .docx")

    jd_text = await _resolve_job_description(job_description, jd_file)

    logger.info(
        "SSE 生成请求 dialogue=%s resume=%s position=%s jd_chars=%s notes=%s",
        dialogue_name,
        resume_name or "-",
        pos,
        len(jd_text),
        len((resume_notes or "").strip()),
    )

    pipeline = InterviewReviewPipeline()

    async def event_gen():
        async for ev in pipeline.run_stream(
            dialogue_bytes=dialogue_bytes,
            dialogue_filename=dialogue_name or "dialogue.docx",
            resume_bytes=resume_bytes,
            resume_filename=resume_name,
            position=pos,
            job_description=jd_text,
            resume_notes=resume_notes or "",
            title=title,
            persist=persist,
            save_session=True,
        ):
            if ev.type == "session":
                pipeline.store.update_meta_fields(ev.session_id, **session_info)
            yield event_to_sse(ev)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/sessions", response_model=SessionCreateResponse, dependencies=[Depends(require_activation)])
@router.post("/review", response_model=SessionCreateResponse, dependencies=[Depends(require_activation)])
async def create_session_review(
    dialogue: UploadFile = File(..., description="面试对话 .docx"),
    position: str = Form(..., description="面试岗位（必填）"),
    resume: Optional[UploadFile] = File(None),
    resume_notes: Optional[str] = Form(None, description="简历注释（可选纯文本）"),
    job_description: Optional[str] = Form(None),
    jd_file: Optional[UploadFile] = File(None),
    title: Optional[str] = Form(None),
    persist: bool = Form(True),
    company: Optional[str] = Form(None),
    interview_round: Optional[str] = Form(None),
    interview_date: Optional[str] = Form(None),
    interview_result: Optional[str] = Form(None),
):
    """兼容旧接口：阻塞至全部完成。"""
    pos = (position or "").strip()
    if not pos:
        raise HTTPException(status_code=400, detail="面试岗位为必填项")
    session_info = _normalize_session_info_or_422(
        company=company,
        interview_round=interview_round,
        interview_date=interview_date,
        interview_result=interview_result,
    )

    dialogue_bytes, dialogue_name = await _read_upload(dialogue)
    if not dialogue_bytes:
        raise HTTPException(status_code=400, detail="对话文件为空")
    if Path(dialogue_name or "").suffix.lower() != ".docx":
        raise HTTPException(status_code=400, detail="对话文档仅支持 .docx")

    resume_bytes, resume_name = await _read_upload(resume)
    if resume_name and Path(resume_name).suffix.lower() not in (".pdf", ".docx"):
        raise HTTPException(status_code=400, detail="简历仅支持 .pdf / .docx")

    jd_text = await _resolve_job_description(job_description, jd_file)
    pipeline = InterviewReviewPipeline()
    try:
        result, meta = await pipeline.run_async(
            dialogue_bytes=dialogue_bytes,
            dialogue_filename=dialogue_name or "dialogue.docx",
            resume_bytes=resume_bytes,
            resume_filename=resume_name,
            position=pos,
            job_description=jd_text,
            resume_notes=resume_notes or "",
            title=title,
            persist=persist,
            save_session=True,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except Exception as e:
        logger.exception("流水线执行失败")
        raise HTTPException(status_code=500, detail=f"内部错误：{e}") from e

    assert meta is not None
    sid = meta.session_id
    meta = pipeline.store.update_meta_fields(sid, **session_info)
    return SessionCreateResponse(
        session_id=sid,
        title=meta.title,
        status=SessionStatus.COMPLETED,
        position=result.position,
        qa_count=len(result.qa_items),
        analysis_success_count=sum(1 for a in result.analyses if a.success),
        warnings=result.warnings,
        links={
            "session": f"/api/v1/sessions/{sid}",
            "review_md": f"/api/v1/sessions/{sid}/artifacts/interview_review.md",
            "qa_md": f"/api/v1/sessions/{sid}/artifacts/interview_qa.md",
        },
    )


@router.get("/jobs/{job_id}/review")
async def download_review_compat(job_id: str):
    return await get_session_artifact(job_id, "interview_review.md")


@router.get("/jobs/{job_id}/qa")
async def download_qa_compat(job_id: str):
    return await get_session_artifact(job_id, "interview_qa.md")


@router.get("/jobs/{job_id}/artifacts/{name}")
async def get_artifact_compat(job_id: str, name: str):
    if name not in ARTIFACT_FILES:
        raise HTTPException(status_code=400, detail="不允许的文件名")
    return await get_session_artifact(job_id, name)
