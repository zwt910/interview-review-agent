"""凭记忆复盘 API。不进入复盘向导，也不挂在 /wizard/ 下。"""

from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from src.api.activation import require_activation
from src.api.routes import (
    _read_upload,
    _require_api_key_configured,
    _resolve_job_description,
)
from src.pipeline.events import event_to_sse
from src.services.memory_review import MemoryReviewService
from src.storage.session_store import get_session_store
from src.utils.request_context import set_session_id, with_ctx

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["memory"])


class MemoryCardIn(BaseModel):
    id: Optional[str] = None
    question: str = ""
    recall: str = ""
    unanswered: bool = False


class MemoryCardsBody(BaseModel):
    cards: list[MemoryCardIn] = Field(default_factory=list)


class MemoryCorrectBody(BaseModel):
    question: str = ""
    recall: str = ""
    unanswered: bool = False


class MemoryReviseBody(BaseModel):
    feedback: str = Field(..., min_length=1, max_length=8000)
    base_version: int = Field(..., ge=1)


class MemoryRevealBody(BaseModel):
    version: int = Field(..., ge=1)
    revealed: bool


class MemoryAnalyzeBody(BaseModel):
    mode: str = "confirm"


def _payload(session_id: str, state) -> dict:
    meta = get_session_store().get_meta(session_id)
    return {
        "session_id": session_id,
        "memory": state.model_dump(),
        "meta": meta.model_dump(),
    }


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail="会话不存在")
    if isinstance(exc, ValueError):
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=500, detail=f"内部错误：{exc}")


@router.post("/sessions/memory/start", dependencies=[Depends(require_activation)])
async def memory_start(
    position: str = Form(...),
    resume: Optional[UploadFile] = File(None),
    resume_history_id: Optional[str] = Form(None),
    resume_notes: Optional[str] = Form(None),
    job_description: Optional[str] = Form(None),
    jd_file: Optional[UploadFile] = File(None),
    title: Optional[str] = Form(None),
    company: Optional[str] = Form(None),
    interview_round: Optional[str] = Form(None),
    interview_date: Optional[str] = Form(None),
    interview_result: Optional[str] = Form(None),
):
    """建立凭记忆场次并保存可选材料。此步不调用模型，也不写入共享简历历史。"""
    resume_bytes, resume_name = await _read_upload(resume)
    jd_text = await _resolve_job_description(job_description, jd_file)
    service = MemoryReviewService()
    try:
        return service.start(
            position=position,
            resume_bytes=resume_bytes,
            resume_filename=resume_name,
            resume_history_id=resume_history_id,
            job_description=jd_text,
            resume_notes=resume_notes or "",
            title=title,
            company=company,
            interview_round=interview_round,
            interview_date=interview_date,
            interview_result=interview_result,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("凭记忆复盘启动失败")
        raise HTTPException(status_code=500, detail=f"内部错误：{exc}") from exc


@router.get("/sessions/{session_id}/memory")
async def memory_read(session_id: str):
    set_session_id(session_id)
    service = MemoryReviewService()
    try:
        state = service.read(session_id)
    except Exception as exc:
        raise _http(exc) from exc
    return _payload(session_id, state)


@router.put("/sessions/{session_id}/memory/cards")
async def memory_save_cards(session_id: str, body: MemoryCardsBody):
    set_session_id(session_id)
    service = MemoryReviewService()
    try:
        state = service.save_cards(session_id, [item.model_dump() for item in body.cards])
    except Exception as exc:
        raise _http(exc) from exc
    return _payload(session_id, state)


@router.post("/sessions/{session_id}/memory/confirm")
async def memory_confirm(session_id: str):
    """确认题数。确认之后才允许逐题分析。"""
    set_session_id(session_id)
    service = MemoryReviewService()
    try:
        return service.confirm(session_id)
    except Exception as exc:
        raise _http(exc) from exc


@router.post("/sessions/{session_id}/memory/analyze/stream", dependencies=[Depends(require_activation)])
async def memory_analyze_stream(session_id: str, body: MemoryAnalyzeBody, request: Request):
    _require_api_key_configured()
    set_session_id(session_id)
    service = MemoryReviewService()
    mode = body.mode if body.mode in {"confirm", "resume", "pending"} else "confirm"

    async def event_gen():
        set_session_id(session_id)
        agen = service.analyze_events(session_id, mode)
        try:
            async for event in agen:
                if await request.is_disconnected():
                    break
                yield event_to_sse(event)
        except Exception as exc:
            logger.exception(with_ctx("凭记忆分析流失败", session_id=session_id))
            message = str(exc) if isinstance(exc, ValueError) else f"分析失败：{exc}"
            yield event_to_sse({"type": "error", "session_id": session_id, "message": message})
        finally:
            await agen.aclose()

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.post("/sessions/{session_id}/memory/pause")
async def memory_pause(session_id: str):
    set_session_id(session_id)
    service = MemoryReviewService()
    try:
        return service.pause(session_id)
    except Exception as exc:
        raise _http(exc) from exc


@router.post("/sessions/{session_id}/memory/resume", dependencies=[Depends(require_activation)])
async def memory_resume(session_id: str):
    set_session_id(session_id)
    service = MemoryReviewService()
    try:
        return service.resume(session_id)
    except Exception as exc:
        raise _http(exc) from exc


@router.post("/sessions/{session_id}/memory/cards/{qid}/retry", dependencies=[Depends(require_activation)])
async def memory_retry(session_id: str, qid: str):
    _require_api_key_configured()
    set_session_id(session_id)
    service = MemoryReviewService()
    try:
        state = await service.retry(session_id, qid)
    except Exception as exc:
        logger.exception(with_ctx("凭记忆重试失败 qid=%s", session_id=session_id), qid)
        raise _http(exc) from exc
    return _payload(session_id, state)


@router.post("/sessions/{session_id}/memory/cards", dependencies=[Depends(require_activation)])
async def memory_add_cards(session_id: str, body: MemoryCardsBody):
    set_session_id(session_id)
    service = MemoryReviewService()
    try:
        state = service.add_cards(session_id, [item.model_dump() for item in body.cards])
    except Exception as exc:
        raise _http(exc) from exc
    return _payload(session_id, state)


@router.post("/sessions/{session_id}/memory/cards/{qid}/correct", dependencies=[Depends(require_activation)])
async def memory_correct(session_id: str, qid: str, body: MemoryCorrectBody):
    _require_api_key_configured()
    set_session_id(session_id)
    service = MemoryReviewService()
    try:
        state = await service.correct(
            session_id,
            qid,
            question=body.question,
            recall=body.recall,
            unanswered=body.unanswered,
        )
    except Exception as exc:
        logger.exception(with_ctx("凭记忆改正失败 qid=%s", session_id=session_id), qid)
        raise _http(exc) from exc
    return _payload(session_id, state)


@router.post("/sessions/{session_id}/memory/cards/{qid}/revise", dependencies=[Depends(require_activation)])
async def memory_revise(session_id: str, qid: str, body: MemoryReviseBody):
    _require_api_key_configured()
    set_session_id(session_id)
    service = MemoryReviewService()
    try:
        state = await service.revise(
            session_id, qid, feedback=body.feedback, base_version=body.base_version
        )
    except Exception as exc:
        logger.exception(with_ctx("凭记忆修订失败 qid=%s", session_id=session_id), qid)
        raise _http(exc) from exc
    return _payload(session_id, state)


@router.post("/sessions/{session_id}/memory/cards/{qid}/reveal")
async def memory_reveal(session_id: str, qid: str, body: MemoryRevealBody):
    set_session_id(session_id)
    service = MemoryReviewService()
    try:
        state = service.set_revealed(session_id, qid, version=body.version, revealed=body.revealed)
    except Exception as exc:
        raise _http(exc) from exc
    return _payload(session_id, state)


@router.get("/sessions/{session_id}/memory/export")
async def memory_export(session_id: str):
    set_session_id(session_id)
    service = MemoryReviewService()
    try:
        text, position = service.export_markdown(session_id)
    except Exception as exc:
        raise _http(exc) from exc
    filename = f"凭记忆复盘-{(position or '未命名').strip()}.md"
    disposition = f"attachment; filename*=UTF-8''{quote(filename)}"
    return PlainTextResponse(
        text,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": disposition},
    )
