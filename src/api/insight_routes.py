"""Read and generate single- and cross-interview insights."""

import asyncio
import logging
from contextlib import suppress
from collections import Counter
from collections.abc import Callable

from fastapi import Depends, APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from src.api.activation import require_activation
from src.models.session import is_valid_session_id
from src.pipeline.events import event_to_sse
from src.services import practice_feedback, review_insights, topic_guidance
from src.services.cross_identity import interview_fingerprint
from src.storage.session_store import get_session_store

router = APIRouter(prefix="/api/v1")
logger = logging.getLogger(__name__)
_cross_lock = asyncio.Lock()


class CrossReviewRequest(BaseModel):
    session_ids: list[str] = Field(min_length=2, max_length=20)
    confirm_mixed_directions: bool = False

    @field_validator("session_ids")
    @classmethod
    def _valid_session_ids(cls, value: list[str]) -> list[str]:
        if any(not is_valid_session_id(session_id) for session_id in value):
            raise ValueError("session_ids 包含非法会话 ID")
        return value


class TrainingFocusRequest(BaseModel):
    candidate_id: str = Field(min_length=1, max_length=64)
    confirm_end_current: bool = False


class TrainingEvidenceRequest(BaseModel):
    cycle_id: str = Field(min_length=1, max_length=64)
    evidence_id: str = Field(min_length=1, max_length=64)


class TrainingDraftRequest(BaseModel):
    cycle_id: str = Field(min_length=1, max_length=64)
    answer_text: str = Field(max_length=50000)
    evidence_id: str | None = Field(..., max_length=64)
    attempt_id: str | None = Field(..., max_length=64)
    base_updated_at: str | None = Field(..., max_length=64)


class TrainingCompleteRequest(BaseModel):
    cycle_id: str = Field(min_length=1, max_length=64)


class TrainingFeedbackRequest(TrainingCompleteRequest):
    attempt_id: str = Field(min_length=1, max_length=64)


class TrainingValidationRequest(BaseModel):
    cycle_id: str = Field(min_length=1, max_length=64)
    target_session_id: str = Field(min_length=1, max_length=128)
    confirm_after_practice: bool = False

    @field_validator("target_session_id")
    @classmethod
    def _valid_target_session_id(cls, value: str) -> str:
        if not is_valid_session_id(value):
            raise ValueError("target_session_id 非法")
        return value


_training_locks: dict[str, asyncio.Lock] = {}
_feedback_in_progress: set[tuple[str, str, str]] = set()


def _training_lock(session_id: str) -> asyncio.Lock:
    if not is_valid_session_id(session_id):
        raise HTTPException(404, "跨场记录不存在")
    if session_id not in _training_locks:
        _training_locks[session_id] = asyncio.Lock()
    return _training_locks[session_id]


def _training_payload(state: dict) -> dict:
    active = review_insights._active_cycle(state)
    active_attempt = None
    if active and active.get("active_attempt_id"):
        active_attempt = next(
            (item for item in active.get("practice_attempts", [])
             if item.get("attempt_id") == active["active_attempt_id"]),
            None,
        )
    return {
        "training_state": state,
        "active_cycle": active,
        "active_attempt": active_attempt,
    }


def _source_payload(meta) -> dict:
    payload = meta.model_dump()
    payload["missing_metadata_fields"] = [
        field for field in ("company", "interview_round", "interview_date", "interview_result")
        if not payload.get(field)
    ]
    payload["metadata_display"] = {
        "company": payload.get("company") or "未补充",
        "interview_round": payload.get("interview_round") or "未补充",
        "interview_date": payload.get("interview_date") or "未补充",
        "interview_result": payload.get("interview_result") or "未补充",
    }
    return payload


def _source_fingerprint(store, session_id: str) -> str | None:
    try:
        return interview_fingerprint(store, session_id)
    except (OSError, UnicodeError):
        raise HTTPException(500, "无法读取面试原文，请检查本地文件和读取权限后重试") from None


def require_complete_review(store, session_id: str) -> None:
    if not is_valid_session_id(session_id):
        raise HTTPException(404, "复盘会话不存在")
    try:
        exists = store.exists(session_id)
    except ValueError:
        raise HTTPException(404, "复盘会话不存在") from None
    if not exists:
        raise HTTPException(404, "复盘会话不存在")
    if not review_insights.is_selectable_interview(store.get_meta(session_id)):
        raise HTTPException(400, "请选择已完成的真实面试复盘")


@router.get("/sessions/{session_id}/topic-summary")
async def get_topic_summary(session_id: str):
    store = get_session_store()
    require_complete_review(store, session_id)
    return review_insights.single_status(store, session_id)


@router.post("/sessions/{session_id}/topic-summary", dependencies=[Depends(require_activation)])
async def create_topic_summary(session_id: str):
    store = get_session_store()
    require_complete_review(store, session_id)
    review_insights.start_single(store, session_id)
    return review_insights.single_status(store, session_id)


@router.post("/sessions/{session_id}/topic-guidance", dependencies=[Depends(require_activation)])
async def get_topic_guidance(session_id: str, target: topic_guidance.GuidanceTarget):
    store = get_session_store()
    require_complete_review(store, session_id)
    try:
        return await topic_guidance.get_guidance(store, session_id, target)
    except review_insights.TrainingError as error:
        raise HTTPException(error.status_code, str(error)) from error
    except Exception as error:
        logger.exception("提问指导生成失败 session=%s", session_id)
        raise HTTPException(502, "指导暂未生成，请检查模型设置或稍后重试。") from error


@router.get("/cross-review")
async def get_cross_review():
    store = get_session_store()
    review_insights.migrate_cross_history(store)
    latest = max(
        (meta for meta in store.list_sessions(limit=None) if meta.kind == "cross"),
        key=lambda meta: (meta.created_at, meta.updated_at),
        default=None,
    )
    return {"result": review_insights.cross_review_detail(store, latest.session_id) if latest else None}


@router.get("/cross-review/sources")
async def list_cross_sources(direction_key: str | None = None):
    store = get_session_store()
    candidates = [
        meta for meta in store.list_sessions(limit=None)
        if review_insights.is_cross_source(store, meta)
    ]
    counts = Counter(meta.direction_key for meta in candidates if meta.direction_key)
    directions = [
        {
            "direction_key": key,
            "position": next(meta.position for meta in candidates if meta.direction_key == key),
            "session_count": count,
        }
        for key, count in counts.items()
    ]
    directions.sort(key=lambda item: (-item["session_count"], item["direction_key"]))
    fingerprints = {}
    for meta in candidates:
        try:
            fingerprints[meta.session_id] = interview_fingerprint(store, meta.session_id)
        except (OSError, UnicodeError):
            logger.warning("无法读取面试原文 session=%s", meta.session_id)
    occurrences = Counter(fingerprints.values())
    sources = []
    for meta in candidates:
        if direction_key and meta.direction_key != direction_key:
            continue
        fingerprint = fingerprints.get(meta.session_id)
        sources.append({
            **_source_payload(meta),
            "source_unreadable": meta.session_id not in fingerprints,
            "duplicate_group": fingerprint if fingerprint and occurrences[fingerprint] > 1 else None,
        })
    return {
        "sources": sources,
        "directions": directions,
        "default_direction_key": directions[0]["direction_key"] if directions else None,
    }


@router.get("/cross-review/{session_id}")
async def get_cross_review_record(session_id: str):
    if not is_valid_session_id(session_id):
        raise HTTPException(404, "跨场总结不存在")
    store = get_session_store()
    review_insights.migrate_cross_history(store)
    try:
        return {"result": review_insights.cross_review_detail(store, session_id)}
    except FileNotFoundError:
        raise HTTPException(404, "跨场总结不存在") from None


def validate_cross_sources(store, body: CrossReviewRequest) -> list[str]:
    session_ids = list(dict.fromkeys(body.session_ids))
    if len(session_ids) < 2:
        raise HTTPException(400, "请选择至少两场不同面试")
    metas = []
    seen = set()
    for session_id in session_ids:
        require_complete_review(store, session_id)
        meta = store.get_meta(session_id)
        if not review_insights.is_cross_source(store, meta):
            raise HTTPException(400, "所选复盘至少需要一道真实面试题")
        fingerprint = _source_fingerprint(store, session_id)
        if fingerprint:
            if fingerprint in seen:
                raise HTTPException(400, "所选复盘包含相同的面试原文，同一场面试请只保留一个版本")
            seen.add(fingerprint)
        metas.append(meta)
    directions = {meta.direction_key for meta in metas}
    if len(directions) > 1 and not body.confirm_mixed_directions:
        raise HTTPException(
            400,
            "所选场次包含不同求职方向，方向和场次覆盖将分别统计；请显式确认后重试",
        )
    return session_ids


async def run_cross_review(store, session_ids, *, on_progress=None):
    if _cross_lock.locked():
        raise HTTPException(409, "跨场总结正在生成，请稍后重试")
    async with _cross_lock:
        try:
            review_insights.migrate_cross_history(store)
            return await review_insights.generate_cross(store, session_ids, on_progress=on_progress)
        except review_insights.TrainingError as error:
            raise HTTPException(error.status_code, str(error)) from None
        except PermissionError:
            raise HTTPException(500, "无法读写复盘文件，请检查数据目录权限后重试") from None
        except FileNotFoundError:
            raise HTTPException(404, "所选复盘或统计文件已移除，请重新选择场次") from None
        except OSError:
            raise HTTPException(500, "读写复盘文件失败，请检查本地存储空间和文件状态后重试") from None
        except Exception:
            logger.exception("跨场提问倾向生成失败")
            raise HTTPException(502, "跨场统计生成失败，请检查分析模型设置和网络后重试") from None


@router.post("/cross-review", dependencies=[Depends(require_activation)])
async def create_cross_review(body: CrossReviewRequest):
    store = get_session_store()
    session_ids = validate_cross_sources(store, body)
    return {"result": await run_cross_review(store, session_ids)}


@router.post("/cross-review/stream", dependencies=[Depends(require_activation)])
async def stream_cross_review(body: CrossReviewRequest):
    store = get_session_store()
    session_ids = validate_cross_sources(store, body)

    async def events():
        queue: asyncio.Queue = asyncio.Queue()

        def send_progress(stage: str, ready: int, total: int) -> None:
            queue.put_nowait({"type": "progress", "stage": stage, "ready": ready, "total": total})

        async def generate():
            try:
                result = await run_cross_review(store, session_ids, on_progress=send_progress)
                queue.put_nowait({"type": "done", "result": result})
            except HTTPException as error:
                queue.put_nowait({"type": "error", "message": error.detail})

        task = asyncio.create_task(generate())
        try:
            while True:
                event = await queue.get()
                yield event_to_sse(event)
                if event["type"] in {"done", "error"}:
                    break
        finally:
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _run_training_operation(cross_id: str, operation: Callable[[], dict]) -> dict:
    lock = _training_lock(cross_id)
    if lock.locked():
        raise HTTPException(409, "该跨场记录正在处理另一项训练操作，请稍后重试")
    async with lock:
        try:
            return operation()
        except review_insights.TrainingError as error:
            raise HTTPException(error.status_code, str(error)) from None
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, "跨场记录或训练状态不存在") from None


@router.post("/cross-review/{session_id}/training/focus")
async def select_training_focus(session_id: str, body: TrainingFocusRequest):
    state = await _run_training_operation(
        session_id,
        lambda: review_insights.select_training_focus(
            get_session_store(), session_id, body.candidate_id,
            confirm_end_current=body.confirm_end_current,
        ),
    )
    return _training_payload(state)


@router.put("/cross-review/{session_id}/training/evidence")
async def select_training_evidence(session_id: str, body: TrainingEvidenceRequest):
    state = await _run_training_operation(
        session_id,
        lambda: review_insights.select_training_evidence(
            get_session_store(), session_id, body.evidence_id, cycle_id=body.cycle_id,
        ),
    )
    return _training_payload(state)


@router.put("/cross-review/{session_id}/training/draft")
async def save_training_draft(session_id: str, body: TrainingDraftRequest):
    state = await _run_training_operation(
        session_id,
        lambda: review_insights.save_training_draft(
            get_session_store(), session_id, body.answer_text, cycle_id=body.cycle_id,
            evidence_id=body.evidence_id,
            attempt_id=body.attempt_id,
            base_updated_at=body.base_updated_at,
        ),
    )
    return _training_payload(state)


@router.post("/cross-review/{session_id}/training/complete")
async def complete_training_attempt(session_id: str, body: TrainingCompleteRequest):
    state = await _run_training_operation(
        session_id,
        lambda: review_insights.complete_training_attempt(
            get_session_store(), session_id, cycle_id=body.cycle_id,
        ),
    )
    return _training_payload(state)


@router.post(
    "/cross-review/{session_id}/training/feedback",
    dependencies=[Depends(require_activation)],
)
async def check_training_attempt(session_id: str, body: TrainingFeedbackRequest):
    lock = _training_lock(session_id)
    key = (session_id, body.cycle_id, body.attempt_id)
    if key in _feedback_in_progress:
        raise HTTPException(409, "正在检查该版本的重答，请稍后再试")
    _feedback_in_progress.add(key)
    try:
        feedback = await practice_feedback.generate_feedback(
            get_session_store(), session_id, body.cycle_id, body.attempt_id, lock,
        )
        return {**body.model_dump(), "feedback": feedback}
    except review_insights.TrainingError as error:
        raise HTTPException(error.status_code, str(error)) from None
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "跨场记录或训练状态不存在") from None
    except OSError:
        raise HTTPException(500, "反馈读写失败，请检查本地存储空间和文件权限后重试") from None
    finally:
        _feedback_in_progress.discard(key)


@router.get("/cross-review/{session_id}/training/targets")
async def get_validation_targets(session_id: str, cycle_id: str | None = None):
    lock = _training_lock(session_id)
    if lock.locked():
        raise HTTPException(409, "该跨场记录正在处理另一项训练操作，请稍后重试")
    async with lock:
        try:
            store = get_session_store()
            targets = review_insights.list_validation_targets(store, session_id, cycle_id=cycle_id)
            state = review_insights.load_training_state(store, session_id)
            return {**_training_payload(state), "targets": targets}
        except review_insights.TrainingError as error:
            raise HTTPException(error.status_code, str(error)) from None
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, "跨场记录不存在") from None


@router.post("/cross-review/{session_id}/training/end")
async def end_training_cycle(session_id: str, body: TrainingCompleteRequest):
    state = await _run_training_operation(
        session_id,
        lambda: review_insights.end_training_cycle(
            get_session_store(), session_id, cycle_id=body.cycle_id,
        ),
    )
    return _training_payload(state)


async def _run_validation_operation(
    session_id: str,
    body: TrainingValidationRequest,
    on_progress=None,
) -> dict:
    lock = _training_lock(session_id)
    if lock.locked():
        raise HTTPException(409, "该跨场记录正在验证，请勿重复提交")
    async with lock:
        try:
            return await review_insights.validate_training_cycle(
                get_session_store(),
                session_id,
                body.target_session_id,
                cycle_id=body.cycle_id,
                on_progress=on_progress,
                **({"confirm_after_practice": True} if body.confirm_after_practice else {}),
            )
        except review_insights.TrainingError as error:
            raise HTTPException(error.status_code, str(error)) from None
        except HTTPException:
            raise
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, "跨场记录或目标复盘不存在") from None
        except Exception:
            logger.exception("下一场训练验证失败")
            raise HTTPException(502, "验证失败，请检查模型设置后重试") from None


@router.post(
    "/cross-review/{session_id}/training/validate",
    dependencies=[Depends(require_activation)],
)
async def validate_training(session_id: str, body: TrainingValidationRequest):
    return {"result": await _run_validation_operation(session_id, body)}


@router.post(
    "/cross-review/{session_id}/training/validate/stream",
    dependencies=[Depends(require_activation)],
)
async def stream_training_validation(session_id: str, body: TrainingValidationRequest):
    async def events():
        queue: asyncio.Queue = asyncio.Queue()

        def send_progress(stage: str, ready: int, total: int) -> None:
            queue.put_nowait({
                "type": "progress", "stage": stage, "ready": ready, "total": total,
            })

        async def run():
            try:
                result = await _run_validation_operation(session_id, body, on_progress=send_progress)
                queue.put_nowait({"type": "done", "result": result})
            except HTTPException as error:
                queue.put_nowait({"type": "error", "message": error.detail})

        task = asyncio.create_task(run())
        try:
            while True:
                event = await queue.get()
                yield event_to_sse(event)
                if event["type"] in {"done", "error"}:
                    break
        finally:
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
