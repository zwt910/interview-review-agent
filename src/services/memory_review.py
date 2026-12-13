"""凭记忆复盘。

用户写下还记得的题和可选的回忆回答。考察点只看岗位、题干和可选 JD。
有回忆时，不妥之处只评价写下的文字，合理回答另一步、不接收回忆正文。
无回忆时只写建议回答。不写对话原稿，不进入三步澄清，也不调用共享简历历史的 add。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Optional

from config.llm_config import get_llm_config_analysis
from config.paths import get_project_root, get_resource_root
from prompts import render_prompt
from src.llm.client import LLMClient, get_llm_client_for
from src.models.schemas import MemoryCard, MemoryState, MemoryVersion, ResumeSummary
from src.models.session import SessionMeta, SessionStatus
from src.parsers.dispatcher import extract_text_from_file
from src.parsers.exceptions import ParseError
from src.pipeline.analysis_control import (
    acquire_controller,
    get_controller,
    release_controller,
)
from src.services.context_compress import (
    format_compressed_notes_block,
    load_or_build_analysis_context,
)
from src.services.qa_analyzer import (
    _clip_text,
    _extract_section_body,
    _parse_issues_list,
    _prompt_name,
)
from src.services.resume_summary import summarize_resume
from src.storage.resume_file_history import ResumeFileHistory
from src.storage.resume_notes_history import get_resume_notes_history_store
from src.storage.session_store import SessionStore, get_session_store
from src.utils.request_context import set_session_id, with_ctx
from src.utils.resume_notes import normalize_resume_notes

logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"^M(\d+)$")
_JD_FUSE = 1200
_inflight: dict[str, set[str]] = {}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _prompt_text(filename: str) -> str:
    for root in (get_resource_root(), get_project_root()):
        path = Path(root) / "prompts" / filename
        if path.is_file():
            return path.read_text(encoding="utf-8")
    raise FileNotFoundError(f"提示词文件不存在: {filename}")


def _render_memory(filename: str, **kwargs: str) -> str:
    text = _prompt_text(filename)
    for key, value in kwargs.items():
        text = text.replace("{{" + key + "}}", value if value is not None else "")
    return text


def _section(raw: str, *titles: str) -> str:
    text = (raw or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```\s*$", "", text).strip()
    for title in titles:
        matched = re.search(
            rf"###\s*\d*\s*[.、．]?\s*{re.escape(title)}\s*\n(?P<body>[\s\S]*?)(?=\n###\s|\Z)",
            text,
        )
        if matched and matched.group("body").strip():
            return matched.group("body").strip()
    return ""


def _jd_block(job_description: str) -> str:
    jd = _clip_text((job_description or "").strip(), _JD_FUSE)
    if not jd:
        return ""
    return f"\n【岗位 JD（语义压缩）】\n{jd}\n"


def _max_tokens(step: str) -> int:
    cfg = get_llm_config_analysis()
    raw = getattr(cfg, "step1_max_tokens" if step == "1" else "step2_max_tokens", None)
    return int(raw or cfg.max_tokens)


def has_recall(text: str) -> bool:
    return bool((text or "").strip())


def latest_success(card: MemoryCard) -> Optional[MemoryVersion]:
    found = None
    for version in card.versions:
        if (
            version.success
            and (version.assessment_point or "").strip()
            and (version.answer_text or "").strip()
        ):
            found = version
    return found


def next_card_id(existing: list[str]) -> str:
    max_n = 0
    for raw in existing:
        matched = _ID_RE.match((raw or "").strip())
        if matched:
            max_n = max(max_n, int(matched.group(1)))
    return f"M{max_n + 1}"


def count_cards(cards: list[MemoryCard]) -> tuple[int, int]:
    recalled = 0
    question_only = 0
    for card in cards:
        if not (card.question or "").strip():
            continue
        if has_recall(card.recall):
            recalled += 1
        else:
            question_only += 1
    return recalled, question_only


def _reject_mixed(recall: str, unanswered: bool) -> None:
    if has_recall(recall) and unanswered:
        raise ValueError("写下了回忆回答时，不能再标「这题没答上来」")


def _normalize_entry(question: str, recall: str, unanswered: bool) -> tuple[str, str, bool]:
    stem = (question or "").strip()
    memory = (recall or "").strip()
    _reject_mixed(memory, bool(unanswered))
    return stem, memory, bool(unanswered) and not memory


class MemoryReviewService:
    def __init__(self, store: Optional[SessionStore] = None):
        self.store = store or get_session_store()

    def _require(self, session_id: str) -> SessionMeta:
        if not self.store.exists(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")
        meta = self.store.get_meta(session_id)
        if (meta.kind or "review") != "memory":
            raise ValueError("该会话不是凭记忆复盘")
        return meta

    def _load(self, session_id: str) -> MemoryState:
        self._require(session_id)
        return self.store.load_memory_state(session_id)

    def _find(self, state: MemoryState, qid: str) -> MemoryCard:
        for card in state.cards:
            if card.id == qid:
                return card
        raise ValueError("题目不存在")

    def _touch(self, session_id: str, state: MemoryState, *, status: Optional[SessionStatus] = None) -> None:
        ready = sum(1 for card in state.cards if latest_success(card))
        filled = sum(1 for card in state.cards if (card.question or "").strip())
        fields: dict = {
            "qa_count": filled,
            "analysis_success_count": ready,
            "workflow_step": "memory",
            "kind": "memory",
        }
        if status is not None:
            fields["status"] = status
        self.store.update_meta_fields(session_id, **fields)

    def _busy(self, session_id: str) -> bool:
        ctrl = get_controller(session_id)
        return bool(_inflight.get(session_id)) or (ctrl is not None and not ctrl.is_closed)

    def read(self, session_id: str) -> MemoryState:
        """只读落盘状态，不调用模型。"""
        return self._load(session_id)

    def start(
        self,
        *,
        position: str,
        resume_bytes: Optional[bytes] = None,
        resume_filename: Optional[str] = None,
        resume_history_id: Optional[str] = None,
        job_description: str = "",
        resume_notes: str = "",
        title: Optional[str] = None,
        company: Optional[str] = None,
        interview_round: Optional[str] = None,
        interview_date: Optional[str] = None,
        interview_result: Optional[str] = None,
    ) -> dict:
        pos = (position or "").strip()
        if not pos:
            raise ValueError("面试岗位为必填项")
        notes = normalize_resume_notes(resume_notes)
        jd_text = (job_description or "").strip()
        warnings: list[str] = []
        resume_name = None
        resume_data = None
        if resume_bytes:
            resume_name = resume_filename or "resume.pdf"
            suffix = Path(resume_name).suffix.lower()
            if suffix not in {".pdf", ".docx"}:
                raise ValueError("简历仅支持 .pdf / .docx")
            resume_data = resume_bytes
        elif (resume_history_id or "").strip():
            try:
                resume_data, resume_name = ResumeFileHistory(self.store).read(resume_history_id.strip())
            except (OSError, FileNotFoundError, ValueError):
                warnings.append("上次简历已无法读取，本次按没有简历继续")
                resume_data = None
                resume_name = None

        meta = self.store.create(
            title=(title or "").strip() or None,
            resume_filename=resume_name,
            position=pos,
            has_job_description=bool(jd_text),
            has_resume_notes=bool(notes),
            kind="memory",
            company=company,
            interview_round=interview_round,
            interview_date=interview_date,
            interview_result=interview_result,
        )
        session_id = meta.session_id
        set_session_id(session_id)
        answer_without_resume = True
        if resume_data and resume_name:
            self.store.save_upload(session_id, filename=resume_name, data=resume_data, kind="resume")
            try:
                parsed = extract_text_from_file(resume_data, resume_name, kind="resume")
            except ParseError as exc:
                warnings.append(f"简历解析失败，回答将按无简历处理：{exc.message}")
            except Exception as exc:
                warnings.append(f"简历解析失败，回答将按无简历处理：{exc}")
            else:
                warnings.extend(parsed.warnings or [])
                text = (parsed.text or "").strip()
                if text:
                    self.store.save_text_artifact(session_id, "resume_raw.txt", parsed.text)
                    answer_without_resume = False
                else:
                    warnings.append("简历没有解析出文本，回答将按无简历处理")
        if jd_text:
            self.store.save_text_artifact(session_id, "job_description.txt", jd_text)
        if notes:
            self.store.save_text_artifact(session_id, "resume_notes.txt", notes)
            try:
                get_resume_notes_history_store().add(notes)
            except Exception:
                logger.exception(with_ctx("写入简历注释历史失败（不影响凭记忆复盘）", session_id=session_id))
        state = MemoryState(answer_without_resume=answer_without_resume)
        self.store.save_memory_state(session_id, state)
        self.store.update_meta_fields(
            session_id,
            status=SessionStatus.PENDING,
            workflow_step="memory",
            kind="memory",
            warnings=warnings,
            qa_count=0,
            analysis_success_count=0,
        )
        return {
            "session_id": session_id,
            "title": self.store.get_meta(session_id).title,
            "position": pos,
            "warnings": warnings,
            "memory": state.model_dump(),
            "meta": self.store.get_meta(session_id).model_dump(),
        }

    def save_cards(self, session_id: str, cards: list[dict]) -> MemoryState:
        self._require(session_id)
        if self._busy(session_id):
            raise ValueError("分析进行中，不能改这一轮的题卡")
        state = self._load(session_id)
        if any(card.versions for card in state.cards):
            raise ValueError("已经开始分析的题卡请用改正或补题")
        existing_ids = [card.id for card in state.cards]
        used: set[str] = set()
        cleaned: list[MemoryCard] = []
        created = _now()
        for item in cards or []:
            stem, recall, unanswered = _normalize_entry(
                str(item.get("question") or ""),
                str(item.get("recall") or ""),
                bool(item.get("unanswered")),
            )
            raw_id = str(item.get("id") or "").strip()
            if not _ID_RE.match(raw_id) or raw_id in used:
                raw_id = next_card_id(existing_ids + [card.id for card in cleaned])
            used.add(raw_id)
            previous = next((card for card in state.cards if card.id == raw_id), None)
            cleaned.append(
                MemoryCard(
                    id=raw_id,
                    question=stem,
                    recall=recall,
                    unanswered=unanswered,
                    status="draft",
                    needs_run=False,
                    versions=list(previous.versions) if previous else [],
                    created_at=(previous.created_at if previous else "") or created,
                )
            )
        state.cards = cleaned
        state.confirmed = False
        state.phase = "cards"
        state.recalled_count, state.question_only_count = count_cards(cleaned)
        self.store.save_memory_state(session_id, state)
        self._touch(session_id, state, status=SessionStatus.PENDING)
        return state

    def confirm(self, session_id: str) -> dict:
        """数出带回忆和只有题目的题数。此步不调用模型。"""
        self._require(session_id)
        if self._busy(session_id):
            raise ValueError("分析进行中")
        state = self._load(session_id)
        if any(not (card.question or "").strip() for card in state.cards) or not any(
            (card.question or "").strip() for card in state.cards
        ):
            raise ValueError("题干为空不能进入分析")
        recalled, question_only = count_cards(state.cards)
        for card in state.cards:
            if (card.question or "").strip() and latest_success(card) is None:
                card.needs_run = True
                card.status = "queued"
        state.confirmed = True
        state.phase = "confirm"
        state.recalled_count = recalled
        state.question_only_count = question_only
        self.store.save_memory_state(session_id, state)
        self._touch(session_id, state, status=SessionStatus.PENDING)
        return {
            "recalled_count": recalled,
            "question_only_count": question_only,
            "memory": state.model_dump(),
            "meta": self.store.get_meta(session_id).model_dump(),
        }

    def add_cards(self, session_id: str, cards: list[dict]) -> MemoryState:
        state = self._load(session_id)
        if not state.confirmed:
            raise ValueError("请先确认现有题卡")
        if not cards:
            raise ValueError("请先写下要补充的题")
        created = _now()
        ids = [card.id for card in state.cards]
        for item in cards:
            stem, recall, unanswered = _normalize_entry(
                str(item.get("question") or ""),
                str(item.get("recall") or ""),
                bool(item.get("unanswered")),
            )
            if not stem:
                raise ValueError("题干为空不能进入分析")
            qid = next_card_id(ids)
            ids.append(qid)
            state.cards.append(
                MemoryCard(
                    id=qid,
                    question=stem,
                    recall=recall,
                    unanswered=unanswered,
                    status="queued",
                    needs_run=True,
                    created_at=created,
                )
            )
        state.recalled_count, state.question_only_count = count_cards(state.cards)
        self.store.save_memory_state(session_id, state)
        self._touch(session_id, state)
        return state

    async def correct(
        self,
        session_id: str,
        qid: str,
        *,
        question: str,
        recall: str = "",
        unanswered: bool = False,
    ) -> MemoryState:
        if qid in _inflight.get(session_id, set()):
            raise ValueError("这一题正在分析，请等它完成后再改")
        stem, memory, flag = _normalize_entry(question, recall, unanswered)
        if not stem:
            raise ValueError("题干为空不能进入分析")
        state = self._load(session_id)
        if not state.confirmed:
            raise ValueError("请先确认题卡后再改正")
        card = self._find(state, qid)
        card.question = stem
        card.recall = memory
        card.unanswered = flag
        card.needs_run = True
        card.status = "queued"
        state.recalled_count, state.question_only_count = count_cards(state.cards)
        self.store.save_memory_state(session_id, state)
        if self._busy(session_id):
            return state
        return await self._analyze_card(session_id, qid)

    async def retry(self, session_id: str, qid: str) -> MemoryState:
        if qid in _inflight.get(session_id, set()):
            raise ValueError("这一题正在分析")
        state = self._load(session_id)
        card = self._find(state, qid)
        if not (card.question or "").strip():
            raise ValueError("题干为空不能进入分析")
        if latest_success(card) and not card.needs_run:
            raise ValueError("该题已有分析结果")
        card.needs_run = True
        card.status = "queued"
        self.store.save_memory_state(session_id, state)
        if self._busy(session_id):
            return state
        return await self._analyze_card(session_id, qid)

    def set_revealed(self, session_id: str, qid: str, *, version: int, revealed: bool) -> MemoryState:
        state = self._load(session_id)
        card = self._find(state, qid)
        found = next((item for item in card.versions if int(item.version or 1) == int(version)), None)
        if found is None:
            raise ValueError("版本不存在")
        found.revealed = bool(revealed)
        self.store.save_memory_state(session_id, state)
        return state

    async def revise(self, session_id: str, qid: str, *, feedback: str, base_version: int) -> MemoryState:
        if qid in _inflight.get(session_id, set()):
            raise ValueError("这一题正在分析，请等它完成后再修订")
        text = (feedback or "").strip()
        if not text:
            raise ValueError("请填写修改要求")
        state = self._load(session_id)
        card = self._find(state, qid)
        base = next((item for item in card.versions if int(item.version or 1) == int(base_version)), None)
        if base is None or not base.success or not (base.assessment_point or "").strip():
            raise ValueError("该版本还不能修订")
        if not (base.answer_text or "").strip():
            raise ValueError("该版本还不能修订")
        set_session_id(session_id)
        pack, position = self._ensure_context(session_id)
        client = get_llm_client_for("analysis")
        label = "合理回答" if base.answer_kind == "reasonable" else "建议回答"
        prompt = _render_memory(
            "memory_revise.txt",
            answer_label=label,
            position=position,
            question=base.question or card.question,
            assessment_point=base.assessment_point,
            resume_summary_json=pack.resume_json,
            resume_notes_block=format_compressed_notes_block(pack.resume_notes),
            job_description_block=_jd_block(pack.job_description),
            previous_answer=base.answer_text,
            user_feedback=text,
        )
        raw = await client.achat(
            prompt,
            system=f"你只输出新的「{label}」，不要改写考察点，也不要输出不妥之处。",
            max_tokens=_max_tokens("2"),
        )
        answer = _section(raw or "", label)
        if not answer:
            raise ValueError(f"修订未能解析出{label}")
        state = self._load(session_id)
        card = self._find(state, qid)
        base = next((item for item in card.versions if int(item.version or 1) == int(base_version)), None)
        if base is None:
            raise ValueError("该版本还不能修订")
        version = MemoryVersion(
            version=max(int(item.version or 1) for item in card.versions) + 1,
            question=base.question,
            recall=base.recall,
            unanswered=base.unanswered,
            assessment_point=base.assessment_point,
            issues=list(base.issues) if base.answer_kind == "reasonable" else [],
            answer_text=answer,
            answer_kind=base.answer_kind or "suggested",
            revealed=False,
            user_feedback=text,
            based_on_version=int(base.version or 1),
            created_at=_now(),
            success=True,
        )
        card.versions.append(version)
        card.status = "ready"
        card.error = None
        if get_controller(session_id) is None:
            state.phase = "done"
            self.store.save_memory_state(session_id, state)
            self._touch(session_id, state, status=SessionStatus.COMPLETED)
        else:
            self.store.save_memory_state(session_id, state)
            self._touch(session_id, state)
        return state

    def pause(self, session_id: str) -> dict:
        self._require(session_id)
        ctrl = get_controller(session_id)
        if ctrl is None:
            raise ValueError("当前没有进行中的分析任务")
        changed = ctrl.pause()
        state = self._load(session_id)
        state.phase = "paused"
        self.store.save_memory_state(session_id, state)
        self.store.update_meta_fields(
            session_id, status=SessionStatus.PAUSED, workflow_step="memory", kind="memory"
        )
        return {
            "session_id": session_id,
            "paused": True,
            "changed": changed,
            "message": "已暂停，将不再分析新题目" if changed else "已处于暂停状态",
        }

    def resume(self, session_id: str) -> dict:
        self._require(session_id)
        ctrl = get_controller(session_id)
        if ctrl is not None and ctrl.is_paused:
            ctrl.resume()
            state = self._load(session_id)
            state.phase = "analyzing"
            self.store.save_memory_state(session_id, state)
            self.store.update_meta_fields(
                session_id, status=SessionStatus.ANALYZING, workflow_step="memory", kind="memory"
            )
            return {"session_id": session_id, "restart": False, "paused": False, "message": "已继续分析"}
        if ctrl is not None:
            return {"session_id": session_id, "restart": False, "paused": False, "message": "当前未处于暂停状态"}
        return {"session_id": session_id, "restart": True, "paused": False, "message": "将继续分析尚未成功的题"}

    async def analyze_events(self, session_id: str, mode: str = "confirm") -> AsyncIterator[dict]:
        self._require(session_id)
        if get_controller(session_id) is not None:
            raise ValueError("分析进行中")
        state = self._load(session_id)
        if not state.confirmed:
            raise ValueError("请先确认题卡")
        if any(not (card.question or "").strip() for card in state.cards):
            raise ValueError("题干为空不能进入分析")
        if mode == "resume":
            for card in state.cards:
                if (card.question or "").strip() and latest_success(card) is None:
                    card.needs_run = True
                    card.status = "queued"
            self.store.save_memory_state(session_id, state)
        set_session_id(session_id)
        controller = await acquire_controller(session_id)
        try:
            state = self._load(session_id)
            state.phase = "analyzing"
            self.store.save_memory_state(session_id, state)
            self.store.update_meta_fields(
                session_id, status=SessionStatus.ANALYZING, workflow_step="memory", kind="memory"
            )
            yield {
                "type": "progress",
                "session_id": session_id,
                "label": "正在逐题分析",
                "can_pause": True,
            }
            pack, position = self._ensure_context(session_id)
            client = get_llm_client_for("analysis")
            primary = [
                card.id
                for card in self._load(session_id).cards
                if card.needs_run and (card.question or "").strip()
            ]
            async for event in self._run_ids(session_id, primary, controller, client, pack, position):
                yield event
            while not controller.is_closed:
                if controller.is_paused:
                    paused_state = self._load(session_id)
                    paused_state.phase = "paused"
                    self.store.save_memory_state(session_id, paused_state)
                    self.store.update_meta_fields(session_id, status=SessionStatus.PAUSED, kind="memory")
                    yield {
                        "type": "paused",
                        "session_id": session_id,
                        "memory": paused_state.model_dump(),
                        "message": "分析已暂停",
                    }
                    await controller.wait_while_paused()
                    if controller.is_closed:
                        return
                    resumed = self._load(session_id)
                    resumed.phase = "analyzing"
                    self.store.save_memory_state(session_id, resumed)
                    self.store.update_meta_fields(session_id, status=SessionStatus.ANALYZING, kind="memory")
                    yield {
                        "type": "resumed",
                        "session_id": session_id,
                        "memory": resumed.model_dump(),
                        "message": "分析已继续",
                    }
                extra = [
                    card.id
                    for card in self._load(session_id).cards
                    if card.needs_run and (card.question or "").strip() and card.id not in _inflight.get(session_id, set())
                ]
                if not extra:
                    break
                async for event in self._run_ids(session_id, extra, controller, client, pack, position):
                    yield event
            done = self._load(session_id)
            done.phase = "done"
            self.store.save_memory_state(session_id, done)
            self._touch(session_id, done, status=SessionStatus.COMPLETED)
            yield {
                "type": "done",
                "session_id": session_id,
                "memory": self._load(session_id).model_dump(),
                "meta": self.store.get_meta(session_id).model_dump(),
            }
        finally:
            await release_controller(session_id)

    async def _run_ids(self, session_id, ids, controller, client, pack, position):
        for index, qid in enumerate(ids):
            if controller.is_closed:
                return
            if controller.is_paused:
                paused_state = self._load(session_id)
                paused_state.phase = "paused"
                self.store.save_memory_state(session_id, paused_state)
                self.store.update_meta_fields(session_id, status=SessionStatus.PAUSED, kind="memory")
                yield {
                    "type": "paused",
                    "session_id": session_id,
                    "memory": paused_state.model_dump(),
                    "message": "分析已暂停",
                }
                await controller.wait_while_paused()
                if controller.is_closed:
                    return
                resumed = self._load(session_id)
                resumed.phase = "analyzing"
                self.store.save_memory_state(session_id, resumed)
                self.store.update_meta_fields(session_id, status=SessionStatus.ANALYZING, kind="memory")
                yield {
                    "type": "resumed",
                    "session_id": session_id,
                    "memory": resumed.model_dump(),
                    "message": "分析已继续",
                }
            current = self._load(session_id)
            card = next((item for item in current.cards if item.id == qid), None)
            if card is None or not card.needs_run or not (card.question or "").strip():
                continue
            try:
                state = await self._analyze_card(session_id, qid, client=client, pack=pack, position=position)
            except Exception as exc:
                logger.exception(with_ctx("凭记忆题目分析失败 id=%s", session_id=session_id), qid)
                state = self._load(session_id)
                failed = self._find(state, qid)
                failed.status = "failed"
                failed.needs_run = False
                failed.error = str(exc)
                failed.versions.append(
                    MemoryVersion(
                        version=(max((int(item.version or 1) for item in failed.versions), default=0) + 1),
                        question=failed.question,
                        recall=failed.recall,
                        unanswered=failed.unanswered,
                        success=False,
                        error=str(exc),
                        created_at=_now(),
                    )
                )
                self.store.save_memory_state(session_id, state)
                self._touch(session_id, state)
            yield {
                "type": "card_done",
                "session_id": session_id,
                "card_id": qid,
                "index": index,
                "memory": self._load(session_id).model_dump(),
                "meta": self.store.get_meta(session_id).model_dump(),
            }

    async def _analyze_card(
        self,
        session_id: str,
        qid: str,
        *,
        client: Optional[LLMClient] = None,
        pack=None,
        position: Optional[str] = None,
    ) -> MemoryState:
        if qid in _inflight.get(session_id, set()):
            raise ValueError("这一题正在分析，请等它完成后再改")
        _inflight.setdefault(session_id, set()).add(qid)
        try:
            set_session_id(session_id)
            if pack is None or position is None:
                pack, position = self._ensure_context(session_id)
            llm = client or get_llm_client_for("analysis")
            state = self._load(session_id)
            card = self._find(state, qid)
            card.status = "analyzing"
            self.store.save_memory_state(session_id, state)
            version = await self._build_version(card, position=position or "", pack=pack, client=llm)
            state = self._load(session_id)
            card = self._find(state, qid)
            version.version = max((int(item.version or 1) for item in card.versions), default=0) + 1
            card.versions.append(version)
            card.needs_run = False
            if version.success:
                card.status = "ready"
                card.error = None
            else:
                card.status = "failed"
                card.error = version.error or "分析失败"
            if get_controller(session_id) is None:
                state.phase = "done"
                self.store.save_memory_state(session_id, state)
                self._touch(session_id, state, status=SessionStatus.COMPLETED)
            else:
                self.store.save_memory_state(session_id, state)
                self._touch(session_id, state)
            return state
        finally:
            _inflight.get(session_id, set()).discard(qid)

    async def _build_version(self, card: MemoryCard, *, position: str, pack, client: LLMClient) -> MemoryVersion:
        question = (card.question or "").strip()
        recall = (card.recall or "").strip()
        unanswered = bool(card.unanswered) and not recall
        previous = latest_success(card)
        created = _now()
        try:
            if (
                previous is not None
                and (previous.question or "").strip() == question
                and (previous.assessment_point or "").strip()
            ):
                assessment = previous.assessment_point
            else:
                assessment = await self._assessment(
                    client, position=position, question=question, job_description=pack.job_description
                )
            if not assessment:
                raise ValueError("未能解析出问题考察点")
            if recall:
                issues = await self._issues(
                    client, position=position, question=question, assessment=assessment, recall=recall
                )
                answer = await self._reasonable(
                    client,
                    position=position,
                    question=question,
                    assessment=assessment,
                    pack=pack,
                )
                kind = "reasonable"
            else:
                issues = []
                answer = await self._suggested(
                    client,
                    position=position,
                    question=question,
                    assessment=assessment,
                    pack=pack,
                )
                kind = "suggested"
            if not answer:
                raise ValueError("未能解析出回答")
            return MemoryVersion(
                question=question,
                recall=recall,
                unanswered=unanswered,
                assessment_point=assessment,
                issues=issues,
                answer_text=answer,
                answer_kind=kind,
                revealed=False,
                created_at=created,
                success=True,
            )
        except Exception as exc:
            logger.warning("凭记忆题目未完成: %s", exc)
            return MemoryVersion(
                question=question,
                recall=recall,
                unanswered=unanswered,
                success=False,
                error=str(exc),
                created_at=created,
            )

    async def _assessment(self, client: LLMClient, *, position: str, question: str, job_description: str) -> str:
        jd = _clip_text((job_description or "").strip(), _JD_FUSE)
        prompt = render_prompt(
            _prompt_name("qa_assessment", has_jd=bool(jd)),
            position=position,
            question=question,
            job_description=jd,
        )
        raw = await client.achat(
            prompt,
            system="你是面试复盘分析助手，只输出「问题考察点」一段 markdown。",
            max_tokens=_max_tokens("1"),
        )
        return _extract_section_body(raw or "", "1").strip()

    async def _issues(self, client, *, position, question, assessment, recall) -> list[str]:
        prompt = _render_memory(
            "memory_issues.txt",
            position=position,
            question=question,
            assessment_point=assessment,
            recall=recall,
        )
        raw = await client.achat(
            prompt,
            system="你只评价「回忆中的回答」里写下的文字，并声明它不是录音原文。不要输出合理回答。",
            max_tokens=_max_tokens("2"),
        )
        body = _section(raw or "", "不妥之处")
        issues = _parse_issues_list(body)
        if not issues and body.strip():
            issues = [body.strip()]
        if not issues:
            raise ValueError("未能解析出不妥之处")
        return issues

    async def _reasonable(self, client, *, position, question, assessment, pack) -> str:
        prompt = _render_memory(
            "memory_reasonable.txt",
            position=position,
            question=question,
            assessment_point=assessment,
            resume_summary_json=pack.resume_json,
            resume_notes_block=format_compressed_notes_block(pack.resume_notes),
            job_description_block=_jd_block(pack.job_description),
        )
        raw = await client.achat(
            prompt,
            system="你只输出「合理回答」。不要阅读或评价回忆中的回答。",
            max_tokens=_max_tokens("2"),
        )
        return _section(raw or "", "合理回答")

    async def _suggested(self, client, *, position, question, assessment, pack) -> str:
        prompt = _render_memory(
            "memory_suggested.txt",
            position=position,
            question=question,
            assessment_point=assessment,
            resume_summary_json=pack.resume_json,
            resume_notes_block=format_compressed_notes_block(pack.resume_notes),
            job_description_block=_jd_block(pack.job_description),
        )
        raw = await client.achat(
            prompt,
            system="你只输出「建议回答」。不要输出不妥之处，也不要假设候选人说过什么。",
            max_tokens=_max_tokens("2"),
        )
        return _section(raw or "", "建议回答")

    def _ensure_context(self, session_id: str):
        detail = self.store.get_detail(session_id)
        summary = detail.resume_summary
        raw = (detail.resume_raw or "").strip()
        notes = detail.resume_notes or ""
        jd = detail.job_description or ""
        position = detail.meta.position
        warnings = list(detail.meta.warnings or [])
        if summary is None and raw:
            try:
                summary = summarize_resume(
                    raw,
                    resume_notes=notes,
                    client=get_llm_client_for("resume"),
                )
                self.store.save_json_artifact(session_id, "resume_summary.json", summary.model_dump())
                if summary.is_fallback_text:
                    warnings.append("简历结构化摘要失败，已降级为纯文本摘要")
            except Exception as exc:
                logger.warning(with_ctx("凭记忆简历摘要失败: %s", session_id=session_id), exc)
                warnings.append(f"简历摘要失败，回答将按无简历处理：{exc}")
                summary = None
        try:
            pack = load_or_build_analysis_context(
                self.store,
                session_id,
                resume_summary=summary if isinstance(summary, ResumeSummary) else None,
                job_description=jd,
                resume_notes=notes,
                position=position,
            )
        except Exception as exc:
            warnings.append(f"材料压缩失败，分析时将改用紧凑文本：{exc}")
            pack = load_or_build_analysis_context(
                self.store,
                session_id,
                resume_summary=None,
                job_description=jd,
                resume_notes=notes,
                position=position,
            )
            summary = None
        state = self._load(session_id)
        state.answer_without_resume = summary is None
        self.store.save_memory_state(session_id, state)
        self.store.update_meta_fields(session_id, warnings=warnings)
        return pack, position

    def export_markdown(self, session_id: str) -> tuple[str, str]:
        meta = self._require(session_id)
        state = self._load(session_id)
        lines = [
            f"# 凭记忆复盘 · {meta.position}",
            "",
            "本记录根据回忆整理，只覆盖写下的题。",
            "",
        ]
        for index, card in enumerate(state.cards, start=1):
            if not (card.question or "").strip() and not card.versions:
                continue
            lines.append(f"## {index}. {card.question or '（题干为空）'}")
            lines.append("")
            if has_recall(card.recall):
                lines.append("**回忆中的回答**")
                lines.append("")
                lines.append(card.recall.strip())
                lines.append("")
            elif card.unanswered:
                lines.append("**没答上来**")
                lines.append("")
            else:
                lines.append("**回忆中的回答**")
                lines.append("")
                lines.append("（这题没有写下回忆）")
                lines.append("")
            successes = [
                version for version in card.versions
                if version.success and (version.answer_text or "").strip() and (version.assessment_point or "").strip()
            ]
            if not successes:
                continue
            for version in successes:
                lines.append(f"### 版本 V{version.version}")
                lines.append("")
                if (version.question or "").strip() and version.question.strip() != (card.question or "").strip():
                    lines.append(f"当时的题干：{version.question.strip()}")
                    lines.append("")
                if (version.recall or "").strip() != (card.recall or "").strip():
                    lines.append("当时的回忆：")
                    lines.append("")
                    lines.append(version.recall.strip() or "（这题没有写下回忆）")
                    lines.append("")
                lines.append("**问题考察点**")
                lines.append("")
                lines.append(version.assessment_point.strip())
                lines.append("")
                if version.answer_kind == "reasonable":
                    lines.append("**不妥之处**")
                    lines.append("")
                    if version.issues:
                        lines.extend(f"- {item}" for item in version.issues)
                    else:
                        lines.append("- （无）")
                    lines.append("")
                    lines.append("**合理回答**")
                else:
                    lines.append("**建议回答**")
                lines.append("")
                lines.append(version.answer_text.strip())
                lines.append("")
        return "\n".join(lines).rstrip() + "\n", meta.position


