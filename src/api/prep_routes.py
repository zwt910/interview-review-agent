"""面试准备 API。不进入复盘向导，也不写入自由设问或长篇报告。"""

from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import quote

from fastapi import Depends, APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from src.api.activation import require_activation
from src.api.routes import (
    _read_upload,
    _require_api_key_configured,
    _resolve_job_description,
)
from src.services.interview_prep import InterviewPrepService
from src.storage.session_store import get_session_store
from src.utils.request_context import set_session_id, with_ctx

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["prep"])


class PrepGenerateBody(BaseModel):
    scope: str = Field(..., min_length=1, max_length=2000)
    count: int = Field(3, ge=1, le=5)


class PrepDraftBody(BaseModel):
    stems: list[str] = Field(default_factory=list)
    scope: Optional[str] = Field(None, max_length=2000)


class PrepConfirmBody(BaseModel):
    stems: list[str] = Field(..., min_length=1)
    scope: str = Field(..., min_length=1, max_length=2000)


class PrepRevealBody(BaseModel):
    version: int = Field(..., ge=1)
    revealed: bool


class PrepThoughtBody(BaseModel):
    text: str = Field("", max_length=8000)


class PrepReviseBody(BaseModel):
    feedback: str = Field(..., min_length=1, max_length=8000)
    base_version: int = Field(..., ge=1)


class PrepFollowupBody(BaseModel):
    question: str = Field(..., min_length=1, max_length=4000)


def _payload(session_id: str, state) -> dict:
    store = get_session_store()
    meta = store.get_meta(session_id)
    return {
        "session_id": session_id,
        "prep": state.model_dump(),
        "meta": meta.model_dump(),
    }


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail="会话不存在")
    if isinstance(exc, ValueError):
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=500, detail=f"内部错误：{exc}")


@router.post("/sessions/prep/start", dependencies=[Depends(require_activation)])
async def prep_start(
    position: str = Form(...),
    resume: UploadFile = File(...),
    resume_notes: Optional[str] = Form(None),
    job_description: Optional[str] = Form(None),
    jd_file: Optional[UploadFile] = File(None),
    title: Optional[str] = Form(None),
):
    """建立准备会话：简历必填，岗位必填，JD 与注释选填。此步不出题。"""
    _require_api_key_configured()
    resume_bytes, resume_name = await _read_upload(resume)
    if not resume_bytes:
        raise HTTPException(status_code=400, detail="面试准备需要上传简历（.pdf / .docx）")
    jd_text = await _resolve_job_description(job_description, jd_file)
    service = InterviewPrepService()
    try:
        return service.start(
            position=position,
            resume_bytes=resume_bytes,
            resume_filename=resume_name or "resume.pdf",
            job_description=jd_text,
            resume_notes=resume_notes or "",
            title=title,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("面试准备启动失败")
        raise HTTPException(status_code=500, detail=f"内部错误：{e}") from e


@router.post("/sessions/{session_id}/prep/draft", dependencies=[Depends(require_activation)])
async def prep_generate_draft(session_id: str, body: PrepGenerateBody):
    """按范围只生成题干，替换当前未确认草稿，不覆盖已确认的题。"""
    _require_api_key_configured()
    set_session_id(session_id)
    service = InterviewPrepService()
    try:
        state = await service.generate_draft(session_id, scope=body.scope, count=body.count)
    except Exception as e:
        logger.exception(with_ctx("准备出题失败", session_id=session_id))
        raise _http(e) from e
    return _payload(session_id, state)


@router.patch("/sessions/{session_id}/prep/draft")
async def prep_update_draft(session_id: str, body: PrepDraftBody):
    service = InterviewPrepService()
    try:
        state = service.update_draft(session_id, stems=body.stems, scope=body.scope)
    except Exception as e:
        raise _http(e) from e
    return _payload(session_id, state)


@router.delete("/sessions/{session_id}/prep/draft")
async def prep_clear_draft(session_id: str):
    service = InterviewPrepService()
    try:
        state = service.clear_draft(session_id)
    except Exception as e:
        raise _http(e) from e
    return _payload(session_id, state)


@router.post("/sessions/{session_id}/prep/confirm", dependencies=[Depends(require_activation)])
async def prep_confirm(session_id: str, body: PrepConfirmBody):
    """确认题干后才分析。单题失败保留题干，其它题继续。"""
    _require_api_key_configured()
    set_session_id(session_id)
    service = InterviewPrepService()
    try:
        state = await service.confirm(session_id, stems=body.stems, scope=body.scope)
    except Exception as e:
        logger.exception(with_ctx("准备确认分析失败", session_id=session_id))
        raise _http(e) from e
    return _payload(session_id, state)


@router.post("/sessions/{session_id}/prep/questions/{qid}/retry", dependencies=[Depends(require_activation)])
async def prep_retry(session_id: str, qid: str):
    _require_api_key_configured()
    set_session_id(session_id)
    service = InterviewPrepService()
    try:
        state = await service.retry(session_id, qid)
    except Exception as e:
        logger.exception(with_ctx("准备题重试失败 qid=%s", session_id=session_id), qid)
        raise _http(e) from e
    return _payload(session_id, state)


@router.post("/sessions/{session_id}/prep/questions/{qid}/reveal")
async def prep_reveal(session_id: str, qid: str, body: PrepRevealBody):
    service = InterviewPrepService()
    try:
        state = service.set_revealed(
            session_id, qid, version=body.version, revealed=body.revealed
        )
    except Exception as e:
        raise _http(e) from e
    return _payload(session_id, state)


@router.patch("/sessions/{session_id}/prep/questions/{qid}/thought")
async def prep_thought(session_id: str, qid: str, body: PrepThoughtBody):
    service = InterviewPrepService()
    try:
        state = service.set_thought(session_id, qid, text=body.text)
    except Exception as e:
        raise _http(e) from e
    return _payload(session_id, state)


@router.post("/sessions/{session_id}/prep/questions/{qid}/revise", dependencies=[Depends(require_activation)])
async def prep_revise(session_id: str, qid: str, body: PrepReviseBody):
    _require_api_key_configured()
    set_session_id(session_id)
    service = InterviewPrepService()
    try:
        state = await service.revise(
            session_id, qid, feedback=body.feedback, base_version=body.base_version
        )
    except Exception as e:
        logger.exception(with_ctx("准备题修订失败 qid=%s", session_id=session_id), qid)
        raise _http(e) from e
    return _payload(session_id, state)


@router.post("/sessions/{session_id}/prep/questions/{qid}/followup", dependencies=[Depends(require_activation)])
async def prep_followup(session_id: str, qid: str, body: PrepFollowupBody):
    _require_api_key_configured()
    set_session_id(session_id)
    service = InterviewPrepService()
    try:
        state = await service.followup(session_id, qid, question=body.question)
    except Exception as e:
        logger.exception(with_ctx("准备追问失败 qid=%s", session_id=session_id), qid)
        raise _http(e) from e
    return _payload(session_id, state)


@router.delete("/sessions/{session_id}/prep/questions/{qid}")
async def prep_delete_question(session_id: str, qid: str):
    service = InterviewPrepService()
    try:
        state = service.delete_question(session_id, qid)
    except Exception as e:
        raise _http(e) from e
    return _payload(session_id, state)


@router.get("/sessions/{session_id}/prep/export")
async def prep_export(session_id: str):
    service = InterviewPrepService()
    try:
        text, position = service.export_markdown(session_id)
    except Exception as e:
        raise _http(e) from e
    filename = f"面试准备-{(position or '未命名').strip()}.md"
    disposition = f"attachment; filename*=UTF-8''{quote(filename)}"
    return PlainTextResponse(
        text,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": disposition},
    )
