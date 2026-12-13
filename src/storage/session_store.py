"""
会话持久化（本地文件系统）。

旧会话目录不删除；新增字段以缺省兼容读取。
"""

from __future__ import annotations

import json
import logging
import shutil
import uuid
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from config.llm_config import PROJECT_ROOT, get_settings
from src.models.schemas import (
    AnalysisResult,
    MemoryState,
    PipelineResult,
    PrepState,
    QAItem,
    ResumeSummary,
)
from src.models.session import (
    SessionDetail,
    SessionMeta,
    SessionStatus,
    default_memory_title,
    default_session_title,
    is_valid_session_id,
    normalize_direction_key,
    normalize_position,
    normalize_session_metadata,
)

logger = logging.getLogger(__name__)

ARTIFACT_FILES = {
    "dialogue_raw.txt",
    "resume_raw.txt",
    "job_description.txt",
    "resume_notes.txt",
    "cleaned_transcript.txt",
    "clarified_questions.md",
    "resume_summary.json",
    "analysis_ctx_resume.json",
    "analysis_ctx_jd.json",
    "analysis_ctx_notes.json",
    "interview_qa.md",
    "qa_items.json",
    "analyses.json",
    "interview_review.md",
    "free_ask_bank.json",
    "prep_state.json",
    "memory_state.json",
}


def _derived_cross_training_status(state: dict) -> str:
    cycles = state.get("cycles") if isinstance(state.get("cycles"), list) else []
    active_id = state.get("active_cycle_id")
    if active_id:
        active = next(
            (item for item in cycles if isinstance(item, dict) and item.get("cycle_id") == active_id),
            None,
        )
        if active and active.get("status"):
            return str(active["status"])
    for cycle in reversed(cycles):
        if isinstance(cycle, dict) and cycle.get("status"):
            return str(cycle["status"])
    return "not_started"


class SessionStore:
    """会话仓储。"""

    def __init__(self, root: Optional[Path] = None):
        settings = get_settings()
        self.root = Path(root or getattr(settings, "sessions_dir", PROJECT_ROOT / "data" / "sessions"))
        self.root.mkdir(parents=True, exist_ok=True)

    def session_dir(self, session_id: str) -> Path:
        if not is_valid_session_id(session_id):
            raise ValueError("非法会话 ID")
        root = self.root.resolve()
        candidate = (root / session_id).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            raise ValueError("非法会话 ID") from None
        if candidate == root:
            raise ValueError("非法会话 ID")
        return candidate

    def meta_path(self, session_id: str) -> Path:
        return self.session_dir(session_id) / "meta.json"

    def artifacts_dir(self, session_id: str) -> Path:
        return self.session_dir(session_id) / "artifacts"

    def uploads_dir(self, session_id: str) -> Path:
        return self.session_dir(session_id) / "uploads"

    def create(
        self,
        *,
        title: Optional[str] = None,
        dialogue_filename: Optional[str] = None,
        resume_filename: Optional[str] = None,
        position: str = "待确认",
        has_job_description: bool = False,
        has_resume_notes: bool = False,
        session_id: Optional[str] = None,
        kind: str = "review",
        company: Optional[str] = None,
        interview_round: Optional[str] = None,
        interview_date: Optional[str] = None,
        interview_result: Optional[str] = None,
    ) -> SessionMeta:
        sid = session_id or uuid.uuid4().hex[:12]
        if self.exists(sid):
            raise ValueError(f"会话已存在: {sid}")

        session_kind = kind if kind in ("review", "prep", "memory") else "review"
        if session_kind == "memory" and not str(position or "").strip():
            raise ValueError("面试岗位为必填项")

        d = self.session_dir(sid)
        d.mkdir(parents=True, exist_ok=False)
        self.artifacts_dir(sid).mkdir(parents=True, exist_ok=True)
        self.uploads_dir(sid).mkdir(parents=True, exist_ok=True)

        metadata = normalize_session_metadata(
            company=company,
            interview_round=interview_round,
            interview_date=interview_date,
            interview_result=interview_result,
        )
        normalized_position = normalize_position(position)
        resolved_title = (title or "").strip()
        if not resolved_title:
            resolved_title = (
                default_memory_title(position=normalized_position)
                if session_kind == "memory"
                else default_session_title(position=position, dialogue_filename=dialogue_filename)
            )
        meta = SessionMeta(
            session_id=sid,
            title=resolved_title,
            kind=session_kind,
            status=SessionStatus.PENDING,
            position=normalized_position,
            direction_key=normalize_direction_key(normalized_position),
            **metadata,
            has_resume=bool(resume_filename),
            has_job_description=has_job_description,
            has_resume_notes=has_resume_notes,
            resume_filename=resume_filename,
            dialogue_filename=dialogue_filename,
        )
        self._write_meta(meta)
        return meta

    def save_upload(
        self,
        session_id: str,
        *,
        filename: str,
        data: bytes,
        kind: str,
    ) -> Path:
        uploads = self.uploads_dir(session_id)
        uploads.mkdir(parents=True, exist_ok=True)
        suffix = Path(filename).suffix.lower() or ".bin"
        safe_name = f"{kind}{suffix}"
        path = uploads / safe_name
        path.write_bytes(data)
        orig = uploads / f"original_{kind}_{Path(filename).name}"
        try:
            orig.write_bytes(data)
        except OSError:
            pass
        return path

    def mark_running(self, session_id: str) -> SessionMeta:
        meta = self.get_meta(session_id)
        meta.status = SessionStatus.RUNNING
        meta.touch()
        self._write_meta(meta)
        return meta

    def mark_failed(self, session_id: str, error: str) -> SessionMeta:
        meta = self.get_meta(session_id)
        meta.status = SessionStatus.FAILED
        meta.error = error
        meta.touch()
        self._write_meta(meta)
        return meta

    def update_meta_fields(self, session_id: str, **fields: Any) -> SessionMeta:
        meta = self.get_meta(session_id)
        if "position" in fields and "direction_key" not in fields:
            fields["direction_key"] = normalize_direction_key(str(fields["position"] or ""))
        for k, v in fields.items():
            if hasattr(meta, k):
                setattr(meta, k, v)
        meta.touch()
        self._write_meta(meta)
        return meta

    def save_text_artifact(self, session_id: str, name: str, content: str) -> Path:
        if name not in ARTIFACT_FILES and not name.endswith((".txt", ".md", ".json")):
            raise ValueError(f"不允许的产物名: {name}")
        art = self.artifacts_dir(session_id)
        art.mkdir(parents=True, exist_ok=True)
        path = art / name
        path.write_text(content or "", encoding="utf-8")
        return path

    def save_json_artifact(self, session_id: str, name: str, obj: Any) -> Path:
        return self.save_text_artifact(
            session_id,
            name,
            json.dumps(obj, ensure_ascii=False, indent=2),
        )

    def _load_analyses_raw(self, session_id: str) -> list[dict]:
        path = self.artifacts_dir(session_id) / "analyses.json"
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, list) else []
        except json.JSONDecodeError:
            return []

    def _normalize_analysis_dict(self, x: dict) -> dict:
        """旧数据补 version=1。"""
        out = dict(x)
        if "version" not in out or out.get("version") in (None, 0, ""):
            out["version"] = 1
        return out

    def _analyses_from_raw(self, items: list[dict]) -> list[AnalysisResult]:
        return [
            AnalysisResult.model_validate(self._normalize_analysis_dict(x))
            for x in items
            if isinstance(x, dict) and x.get("qa_id")
        ]

    def _unique_success_qa_count(self, items: list[dict]) -> int:
        ok: set[str] = set()
        for x in items:
            if x.get("success") and x.get("qa_id"):
                ok.add(str(x["qa_id"]))
        return len(ok)

    def load_qa_items(self, session_id: str) -> list[QAItem]:
        path = self.artifacts_dir(session_id) / "qa_items.json"
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return []
        if not isinstance(raw, list):
            return []
        return [QAItem.model_validate(x) for x in raw if isinstance(x, dict)]

    def save_qa_items(self, session_id: str, items: list[QAItem]) -> None:
        self.save_json_artifact(
            session_id, "qa_items.json", [q.model_dump() for q in items]
        )
        meta = self.get_meta(session_id)
        meta.qa_count = len(items)
        meta.touch()
        self._write_meta(meta)

    def load_free_ask_bank(self, session_id: str) -> list[dict]:
        path = self.artifacts_dir(session_id) / "free_ask_bank.json"
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return []
        return raw if isinstance(raw, list) else []

    def save_free_ask_bank(self, session_id: str, items: list[dict]) -> None:
        self.save_json_artifact(session_id, "free_ask_bank.json", items)
        meta = self.get_meta(session_id)
        meta.touch()
        self._write_meta(meta)

    def clear_analyses_for_qa(self, session_id: str, qa_id: str) -> None:
        items = [x for x in self._load_analyses_raw(session_id) if x.get("qa_id") != qa_id]
        self.save_json_artifact(session_id, "analyses.json", items)
        meta = self.get_meta(session_id)
        meta.analysis_success_count = self._unique_success_qa_count(items)
        meta.touch()
        self._write_meta(meta)

    def remove_qa_and_analyses(self, session_id: str, qa_id: str) -> None:
        items = [q for q in self.load_qa_items(session_id) if q.id != qa_id]
        self.save_qa_items(session_id, items)
        self.clear_analyses_for_qa(session_id, qa_id)

    def upsert_free_ask_qa(self, session_id: str, qa: QAItem) -> list[QAItem]:
        items = self.load_qa_items(session_id)
        found = False
        out: list[QAItem] = []
        for q in items:
            if q.id == qa.id:
                out.append(qa)
                found = True
            else:
                out.append(q)
        if not found:
            out.append(qa)
        self.save_qa_items(session_id, out)
        return out

    def insert_qa_at(self, session_id: str, qa: QAItem, index: int) -> list[QAItem]:
        items = self.load_qa_items(session_id)
        items = [q for q in items if q.id != qa.id]
        index = max(0, min(index, len(items)))
        items.insert(index, qa)
        self.save_qa_items(session_id, items)
        return items

    def list_analyses(self, session_id: str) -> list[AnalysisResult]:
        return self._analyses_from_raw(self._load_analyses_raw(session_id))

    def list_analyses_for_qa(self, session_id: str, qa_id: str) -> list[AnalysisResult]:
        items = [
            a
            for a in self.list_analyses(session_id)
            if a.qa_id == qa_id
        ]
        items.sort(key=lambda a: a.version)
        return items

    def append_analysis(self, session_id: str, analysis: AnalysisResult) -> list[AnalysisResult]:
        """首次/流水线写入：同 qa_id 只保留一版（V1），覆盖旧条目。"""
        items = self._load_analyses_raw(session_id)
        items = [x for x in items if x.get("qa_id") != analysis.qa_id]
        payload = analysis.model_dump()
        payload["version"] = int(payload.get("version") or 1)
        if not payload.get("created_at"):
            payload["created_at"] = datetime.now().isoformat(timespec="seconds")
        items.append(payload)
        self.save_json_artifact(session_id, "analyses.json", items)
        meta = self.get_meta(session_id)
        meta.analysis_success_count = self._unique_success_qa_count(items)
        meta.touch()
        self._write_meta(meta)
        return self._analyses_from_raw(items)

    def replace_analysis_version(
        self,
        session_id: str,
        analysis: AnalysisResult,
    ) -> AnalysisResult:
        """按 qa_id + version 覆盖写入（用于修复污染字段）。"""
        items = self._load_analyses_raw(session_id)
        qa_id = analysis.qa_id
        ver = int(analysis.version or 1)
        payload = analysis.model_dump()
        found = False
        for i, x in enumerate(items):
            if x.get("qa_id") == qa_id and int(x.get("version") or 1) == ver:
                items[i] = payload
                found = True
                break
        if not found:
            raise FileNotFoundError(f"版本不存在: {qa_id} V{ver}")
        self.save_json_artifact(session_id, "analyses.json", items)
        meta = self.get_meta(session_id)
        meta.analysis_success_count = self._unique_success_qa_count(items)
        meta.touch()
        self._write_meta(meta)
        return AnalysisResult.model_validate(payload)

    def append_analysis_version(
        self,
        session_id: str,
        analysis: AnalysisResult,
        *,
        based_on_version: Optional[int] = None,
        user_feedback: str = "",
    ) -> AnalysisResult:
        """需求5：为同一 qa_id 追加新版本（不删旧版）。"""
        items = self._load_analyses_raw(session_id)
        same = [x for x in items if x.get("qa_id") == analysis.qa_id]
        max_ver = 0
        for x in same:
            try:
                max_ver = max(max_ver, int(x.get("version") or 1))
            except (TypeError, ValueError):
                max_ver = max(max_ver, 1)
        new_ver = max_ver + 1
        payload = analysis.model_dump()
        payload["version"] = new_ver
        payload["user_feedback"] = (user_feedback or "").strip()
        payload["based_on_version"] = based_on_version
        payload["created_at"] = datetime.now().isoformat(timespec="seconds")
        items.append(payload)
        self.save_json_artifact(session_id, "analyses.json", items)
        meta = self.get_meta(session_id)
        meta.analysis_success_count = self._unique_success_qa_count(items)
        meta.touch()
        self._write_meta(meta)
        return AnalysisResult.model_validate(payload)

    def delete_analysis_version(
        self, session_id: str, qa_id: str, version: int
    ) -> list[AnalysisResult]:
        """删除指定版本；该题仅剩 1 版时拒绝。"""
        items = self._load_analyses_raw(session_id)
        same = [x for x in items if x.get("qa_id") == qa_id]
        if len(same) <= 1:
            raise ValueError("仅剩一个版本，不能删除")
        new_items: list[dict] = []
        removed = False
        for x in items:
            if x.get("qa_id") == qa_id and int(x.get("version") or 1) == int(version):
                removed = True
                continue
            new_items.append(x)
        if not removed:
            raise FileNotFoundError(f"版本不存在: {qa_id} V{version}")
        self.save_json_artifact(session_id, "analyses.json", new_items)
        meta = self.get_meta(session_id)
        meta.analysis_success_count = self._unique_success_qa_count(new_items)
        meta.touch()
        self._write_meta(meta)
        return self._analyses_from_raw(new_items)

    def save_review_markdown(self, session_id: str, review_md: str) -> Path:
        return self.save_text_artifact(session_id, "interview_review.md", review_md or "")

    def save_pipeline_result(
        self,
        session_id: str,
        result: PipelineResult,
        *,
        title: Optional[str] = None,
        job_description: str = "",
    ) -> SessionMeta:
        art = self.artifacts_dir(session_id)
        art.mkdir(parents=True, exist_ok=True)

        def _w_text(name: str, content: str) -> None:
            (art / name).write_text(content or "", encoding="utf-8")

        def _w_json(name: str, obj: Any) -> None:
            (art / name).write_text(
                json.dumps(obj, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        _w_text("interview_qa.md", result.interview_qa_md)
        _w_text("interview_review.md", result.interview_review_md)
        if job_description:
            _w_text("job_description.txt", job_description)

        for key in ("dialogue_raw.txt", "resume_raw.txt", "job_description.txt"):
            src = result.artifact_paths.get(key)
            if src and Path(src).exists():
                _w_text(key, Path(src).read_text(encoding="utf-8"))

        if result.resume_summary is not None:
            _w_json("resume_summary.json", result.resume_summary.model_dump())
        _w_json("qa_items.json", [q.model_dump() for q in result.qa_items])
        _w_json("analyses.json", [a.model_dump() for a in result.analyses])

        meta = self.get_meta(session_id)
        meta.status = SessionStatus.COMPLETED
        meta.position = result.position or meta.position or "待确认"
        meta.qa_count = len(result.qa_items)
        meta.analysis_success_count = sum(1 for a in result.analyses if a.success)
        meta.has_job_description = bool(job_description) or meta.has_job_description
        meta.warnings = list(result.warnings or [])
        meta.error = None
        if title:
            meta.title = title
        meta.touch()
        self._write_meta(meta)
        return meta

    def save_cross_review(
        self, result: dict, *, session_id: str | None = None, created_at: str | None = None,
    ) -> SessionMeta:
        """先保存跨场结果，再发布可列出的元数据。"""
        sid = session_id or uuid.uuid4().hex[:12]
        if self.exists(sid):
            return self.get_meta(sid)
        timestamp = created_at or datetime.now().isoformat(timespec="microseconds")
        sources = result.get("sources") or []
        scene_count = len(sources)
        scope = result.get("scope") or {}
        directions = scope.get("directions") or []
        if scope.get("mode") == "mixed" or len(directions) > 1:
            direction_label = "混合方向"
        elif directions:
            direction_label = directions[0].get("position") or "待确认"
        else:
            direction_label = "未补充"
        meta = SessionMeta(
            session_id=sid,
            kind="cross",
            title=f"跨场训练 · {direction_label} · {scene_count}场 · {timestamp[:10]}",
            position=direction_label,
            status=SessionStatus.COMPLETED,
            workflow_step="done",
            training_status="not_started",
            created_at=timestamp,
            updated_at=timestamp,
        )
        self.save_json_artifact(sid, "cross_review.json", result)
        self._write_meta(meta)
        return meta

    def load_cross_training_state(self, session_id: str) -> dict | None:
        if not self.exists(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")
        path = self.artifacts_dir(session_id) / "training_state.json"
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("训练状态损坏 %s: %s", session_id, e)
            return None
        return value if isinstance(value, dict) else None

    def save_cross_training_state(self, session_id: str, state: dict) -> None:
        if not self.exists(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")
        path = self.artifacts_dir(session_id) / "training_state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def rename(self, session_id: str, title: str) -> SessionMeta:
        meta = self.get_meta(session_id)
        meta.title = (title or "").strip() or meta.title
        meta.touch()
        self._write_meta(meta)
        return meta

    def exists(self, session_id: str) -> bool:
        if not is_valid_session_id(session_id):
            return False
        return self.meta_path(session_id).is_file()

    def get_meta(self, session_id: str) -> SessionMeta:
        if not is_valid_session_id(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")
        path = self.meta_path(session_id)
        if not path.exists():
            raise FileNotFoundError(f"会话不存在: {session_id}")
        data = json.loads(path.read_text(encoding="utf-8"))
        return SessionMeta.model_validate(data)

    def list_sessions(self, *, limit: int | None = 100, offset: int = 0) -> list[SessionMeta]:
        items: list[SessionMeta] = []
        if not self.root.exists():
            return []
        for d in self.root.iterdir():
            if not d.is_dir() or not is_valid_session_id(d.name):
                continue
            try:
                safe_dir = self.session_dir(d.name)
            except (OSError, ValueError):
                continue
            meta_file = safe_dir / "meta.json"
            if not meta_file.exists():
                continue
            try:
                meta = SessionMeta.model_validate(json.loads(meta_file.read_text(encoding="utf-8")))
                if meta.kind == "cross":
                    training_state = self.load_cross_training_state(meta.session_id)
                    if isinstance(training_state, dict):
                        meta = meta.model_copy(update={
                            "training_status": _derived_cross_training_status(training_state),
                        })
                items.append(meta)
            except Exception as e:
                logger.warning("跳过损坏会话 %s: %s", safe_dir.name, e)
        items.sort(key=lambda m: m.updated_at, reverse=True)
        return items[offset:] if limit is None else items[offset : offset + limit]

    def get_detail(self, session_id: str) -> SessionDetail:
        meta = self.get_meta(session_id)
        art = self.artifacts_dir(session_id)

        def _read_text(name: str) -> str:
            p = art / name
            return p.read_text(encoding="utf-8") if p.exists() else ""

        def _read_json(name: str) -> Any:
            p = art / name
            if not p.exists():
                return None
            return json.loads(p.read_text(encoding="utf-8"))

        resume_summary = None
        rs = _read_json("resume_summary.json")
        if isinstance(rs, dict):
            resume_summary = ResumeSummary.model_validate(rs)

        qa_raw = _read_json("qa_items.json") or []
        qa_items = [QAItem.model_validate(x) for x in qa_raw] if isinstance(qa_raw, list) else []
        # 森林先序：真实题根在前、自由设问根在后（含各自子树）
        from src.services.free_followup import ordered_forest

        qa_items = ordered_forest(qa_items)

        an_raw = _read_json("analyses.json") or []
        analyses = (
            self._analyses_from_raw(an_raw) if isinstance(an_raw, list) else []
        )

        artifact_names = sorted(p.name for p in art.glob("*") if p.is_file()) if art.exists() else []

        # 用磁盘上的简历原文件校正元数据，便于前端页内预览判断格式
        try:
            resume_path, resume_name = self.get_resume_upload(session_id)
            disk_ext = resume_path.suffix.lower()
            name = meta.resume_filename or resume_name or f"resume{disk_ext}"
            if not Path(name).suffix and disk_ext:
                name = f"{name}{disk_ext}"
            meta = meta.model_copy(update={"has_resume": True, "resume_filename": name})
        except FileNotFoundError:
            if meta.has_resume:
                meta = meta.model_copy(update={"has_resume": False})

        free_ask_bank_raw = _read_json("free_ask_bank.json")
        if not isinstance(free_ask_bank_raw, list):
            free_ask_bank_raw = []
        analyzed_ids = {a.qa_id for a in analyses if a.success}
        prep = None
        prep_raw = _read_json("prep_state.json")
        if isinstance(prep_raw, dict):
            try:
                prep = PrepState.model_validate(prep_raw)
            except Exception as e:
                logger.warning("准备状态无法读取 %s: %s", session_id, e)
                prep = PrepState()
        elif (meta.kind or "review") == "prep":
            prep = PrepState()
        memory = None
        memory_raw = _read_json("memory_state.json")
        if isinstance(memory_raw, dict):
            try:
                memory = MemoryState.model_validate(memory_raw)
            except Exception as e:
                logger.warning("凭记忆状态无法读取 %s: %s", session_id, e)
                memory = MemoryState()
        elif (meta.kind or "review") == "memory":
            memory = MemoryState()

        free_ask_bank = []
        for x in free_ask_bank_raw:
            if not isinstance(x, dict) or not x.get("id"):
                continue
            free_ask_bank.append(
                {
                    "id": x.get("id"),
                    "question": x.get("question") or "",
                    "created_at": x.get("created_at") or "",
                    "has_analysis": str(x.get("id")) in analyzed_ids,
                    "status": "ready" if str(x.get("id")) in analyzed_ids else "draft",
                }
            )

        return SessionDetail(
            meta=meta,
            resume_summary=resume_summary,
            qa_items=qa_items,
            analyses=analyses,
            interview_qa_md=_read_text("interview_qa.md"),
            interview_review_md=_read_text("interview_review.md"),
            report_sections=_read_json("report_sections.json"),
            revealed_review_answers=_read_json("revealed_review_answers.json") or [],
            dialogue_raw=_read_text("dialogue_raw.txt"),
            resume_raw=_read_text("resume_raw.txt"),
            job_description=_read_text("job_description.txt"),
            resume_notes=_read_text("resume_notes.txt"),
            cleaned_transcript=_read_text("cleaned_transcript.txt"),
            clarified_questions=_read_text("clarified_questions.md"),
            free_ask_bank=free_ask_bank,
            artifact_names=artifact_names,
            prep=prep,
            memory=memory,
        )

    def load_prep_state(self, session_id: str) -> PrepState:
        if not self.exists(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")
        path = self.artifacts_dir(session_id) / "prep_state.json"
        if not path.exists():
            return PrepState()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("准备状态损坏 %s: %s", session_id, e)
            return PrepState()
        if not isinstance(data, dict):
            return PrepState()
        return PrepState.model_validate(data)

    def save_prep_state(self, session_id: str, state: PrepState) -> None:
        self.save_json_artifact(session_id, "prep_state.json", state.model_dump())

    def load_memory_state(self, session_id: str) -> MemoryState:
        if not self.exists(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")
        path = self.artifacts_dir(session_id) / "memory_state.json"
        if not path.exists():
            return MemoryState()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("凭记忆状态损坏 %s: %s", session_id, e)
            return MemoryState()
        if not isinstance(data, dict):
            return MemoryState()
        return MemoryState.model_validate(data)

    def save_memory_state(self, session_id: str, state: MemoryState) -> None:
        self.save_json_artifact(session_id, "memory_state.json", state.model_dump())

    def get_artifact_path(self, session_id: str, name: str) -> Path:
        if name not in ARTIFACT_FILES:
            raise ValueError(f"不允许的产物名: {name}")
        if not self.exists(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")
        path = self.artifacts_dir(session_id) / name
        if not path.exists():
            raise FileNotFoundError(f"产物不存在: {name}")
        return path

    def get_resume_upload(self, session_id: str) -> tuple[Path, str]:
        """返回 (简历原文件路径, 下载文件名)。优先 uploads/resume.{pdf|docx}。"""
        if not self.exists(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")
        uploads = self.uploads_dir(session_id)
        meta = self.get_meta(session_id)
        for ext in (".pdf", ".docx"):
            path = uploads / f"resume{ext}"
            if path.is_file():
                return path, meta.resume_filename or path.name
        originals = sorted(
            p for p in uploads.glob("original_resume_*") if p.is_file()
        )
        if originals:
            path = originals[0]
            stripped = path.name[len("original_resume_") :]
            return path, meta.resume_filename or stripped or path.name
        raise FileNotFoundError("未找到简历原文件")

    def delete(self, session_id: str) -> None:
        d = self.session_dir(session_id)
        if not d.exists():
            raise FileNotFoundError(f"会话不存在: {session_id}")
        shutil.rmtree(d)

    def _write_meta(self, meta: SessionMeta) -> None:
        path = self.meta_path(meta.session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(meta.model_dump(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


@lru_cache
def get_session_store() -> SessionStore:
    return SessionStore()
