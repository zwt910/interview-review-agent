"""
需求3：交互式文稿解析向导（上传 → 转写 → 澄清问题 → 生成 QA → 逐题分析）。
旧会话数据不删除。
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
import time
import uuid
from collections.abc import Iterable
from typing import Optional

from config.asr_config import TEXT_OUTPUT_TOKENS
from prompts import render_prompt
from src.services.aliyun_asr import (
    RecognitionFailed,
    prepare_mono_audio,
    recognize,
    render_raw_transcript,
    speaker_label,
    speaker_notice,
    transcript_segments,
)
from src.llm.client import get_llm_client_for
from src.models.schemas import ResumeSummary
from src.models.session import SessionMeta, SessionStatus, default_session_title
from src.parsers.dispatcher import extract_text_from_file
from src.parsers.exceptions import ParseError
from src.services.dialogue_steps import (
    build_qa_from_questions,
    clarify_questions,
    transcribe_dialogue,
)
from src.services.resume_summary import summarize_resume
from src.storage.resume_notes_history import get_resume_notes_history_store
from src.storage.session_store import SessionStore, get_session_store
from src.utils.request_context import set_session_id, with_ctx
from src.utils.resume_notes import normalize_resume_notes

logger = logging.getLogger(__name__)

_MISSING_AUDIO_SEGMENTS = re.compile(
    r"^\s*(?:(?:好的|抱歉|对不起|sorry)[，,。.!！]\s*)?"
    r"(?:请(?:先)?(?:提供|给出|粘贴|发送)|未收到|未提供|缺少|please (?:provide|paste|send)|missing)"
    r"[^\n]*\bsegments_json\b",
    re.IGNORECASE | re.MULTILINE,
)
_SPEAKER_LINE = re.compile(r"^\s*(说话人 [0-9]+|说话人待确认)[：:]", re.MULTILINE)


def _speaker_turns(labels: Iterable[str]) -> list[str]:
    turns: list[str] = []
    for label in labels:
        if not turns or label == "说话人待确认" or turns[-1] != label:
            turns.append(label)
    return turns


class ParseWizard:
    def __init__(self, store: Optional[SessionStore] = None):
        self.store = store or get_session_store()

    def _load_resume_summary(self, session_id: str) -> Optional[ResumeSummary]:
        detail = self.store.get_detail(session_id)
        return detail.resume_summary

    def start(
        self,
        *,
        dialogue_bytes: bytes,
        dialogue_filename: str,
        position: str,
        resume_bytes: Optional[bytes] = None,
        resume_filename: Optional[str] = None,
        job_description: str = "",
        resume_notes: str = "",
        title: Optional[str] = None,
        session_id: Optional[str] = None,
        audio_mono: Optional[bool] = None,
        use_raw: bool = False,
        prepare_only: bool = False,
    ) -> dict:
        """上传并完成：解析 + 简历摘要 + 文稿转写。返回可编辑转写稿。"""
        position = (position or "").strip()
        if not position:
            raise ValueError("面试岗位为必填项")

        session_id = session_id or uuid.uuid4().hex[:12]
        set_session_id(session_id)
        warnings: list[str] = []
        jd_text = (job_description or "").strip()
        notes = normalize_resume_notes(resume_notes)
        t0 = time.perf_counter()

        logger.info(
            with_ctx(
                "向导启动 begin position=%r dialogue=%s dialogue_bytes=%s "
                "has_resume=%s resume=%s has_jd=%s jd_chars=%s has_notes=%s notes_chars=%s",
                session_id=session_id,
            ),
            position,
            dialogue_filename,
            len(dialogue_bytes or b""),
            bool(resume_bytes and resume_filename),
            resume_filename or "-",
            bool(jd_text),
            len(jd_text),
            bool(notes),
            len(notes),
        )

        is_audio = audio_mono is not None
        if not self.store.exists(session_id):
            meta = self.store.create(
                session_id=session_id,
                title=title,
                dialogue_filename=dialogue_filename,
                resume_filename=resume_filename,
                position=position,
                has_job_description=bool(jd_text),
                has_resume_notes=bool(notes),
            )
            self.store.save_upload(
                session_id, filename=dialogue_filename, data=dialogue_bytes, kind="dialogue"
            )
            if resume_bytes and resume_filename:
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
                    logger.exception(
                        with_ctx("写入简历注释历史失败（不影响主流程）", session_id=session_id)
                    )

        if prepare_only:
            stage = "audio_uploading" if audio_mono else "audio_preparing"
            self.store.update_meta_fields(
                session_id, status=SessionStatus.RUNNING, workflow_step=stage,
                audio_needs_mono_conversion=audio_mono is False,
            )
            return {"session_id": session_id, "workflow_step": stage}

        notice = None
        if is_audio:
            dialogue_text, notice = self._read_or_recognize_audio(session_id, dialogue_filename, audio_mono)
        else:
            try:
                dialogue_parse = extract_text_from_file(
                    dialogue_bytes, dialogue_filename, kind="dialogue"
                )
            except ParseError as e:
                self.store.mark_failed(session_id, e.message)
                logger.exception(
                    with_ctx("向导启动失败：对话解析 session=%s", session_id=session_id),
                    session_id,
                )
                raise ValueError(f"对话解析失败：{e.message}") from e

            warnings.extend(dialogue_parse.warnings)
            dialogue_text = dialogue_parse.text
            self.store.save_text_artifact(session_id, "dialogue_raw.txt", dialogue_text)
        logger.info(
            with_ctx("对话解析完成 chars=%s warnings=%s", session_id=session_id),
            len(dialogue_text),
            len(warnings),
        )

        resume_summary: Optional[ResumeSummary] = None
        has_cached_resume = is_audio and (
            self.store.artifacts_dir(session_id) / "resume_summary.json"
        ).exists()
        if resume_bytes and resume_filename and not has_cached_resume:
            t_resume = time.perf_counter()
            try:
                resume_parse = extract_text_from_file(
                    resume_bytes, resume_filename, kind="resume"
                )
                warnings.extend(resume_parse.warnings)
                self.store.save_text_artifact(session_id, "resume_raw.txt", resume_parse.text)
                logger.info(
                    with_ctx(
                        "简历摘要开始 raw_chars=%s notes_chars=%s",
                        session_id=session_id,
                    ),
                    len(resume_parse.text),
                    len(notes),
                )
                resume_summary = summarize_resume(
                    resume_parse.text,
                    resume_notes=notes,
                    client=get_llm_client_for("resume"),
                )
                if resume_summary.is_fallback_text:
                    warnings.append("简历结构化摘要失败，已降级为纯文本摘要")
                self.store.save_json_artifact(
                    session_id, "resume_summary.json", resume_summary.model_dump()
                )
                logger.info(
                    with_ctx(
                        "简历摘要完成 fallback=%s elapsed=%.2fs",
                        session_id=session_id,
                    ),
                    resume_summary.is_fallback_text,
                    time.perf_counter() - t_resume,
                )
            except ParseError as e:
                warnings.append(f"简历解析失败：{e.message}")
                logger.warning(
                    with_ctx("简历解析失败：%s", session_id=session_id),
                    e.message,
                )
        elif not resume_filename:
            warnings.append("未上传简历")
            if notes:
                logger.info(
                    with_ctx(
                        "未上传简历但提供了注释 notes_chars=%s（将在澄清/分析阶段附带）",
                        session_id=session_id,
                    ),
                    len(notes),
                )

        t_tx = time.perf_counter()
        logger.info(with_ctx("向导转写开始", session_id=session_id))
        try:
            if is_audio:
                self.store.update_meta_fields(session_id, workflow_step="audio_cleanup")
                transcript = dialogue_text if use_raw else self._clean_audio(session_id)
            else:
                transcript = transcribe_dialogue(
                    dialogue_text, client=get_llm_client_for("dialogue")
                )
        except Exception:
            logger.exception(with_ctx("向导转写失败", session_id=session_id))
            raise
        self.store.save_text_artifact(session_id, "cleaned_transcript.txt", transcript)
        logger.info(
            with_ctx("向导转写成功 chars=%s elapsed=%.2fs", session_id=session_id),
            len(transcript),
            time.perf_counter() - t_tx,
        )

        final_title = title or default_session_title(
            position=position, dialogue_filename=dialogue_filename
        )
        self.store.update_meta_fields(
            session_id,
            status=SessionStatus.AWAITING_TRANSCRIPT,
            workflow_step="transcript",
            title=final_title,
            error=None,
            warnings=warnings,
            audio_speaker_notice=notice,
        )

        logger.info(
            with_ctx(
                "向导启动完成 title=%r warnings=%s total_elapsed=%.2fs",
                session_id=session_id,
            ),
            final_title,
            len(warnings),
            time.perf_counter() - t0,
        )
        return {
            "session_id": session_id,
            "title": final_title,
            "position": position,
            "workflow_step": "transcript",
            "cleaned_transcript": transcript,
            "audio_speaker_notice": notice,
            "warnings": warnings,
            "message": "请核对转写文稿，可编辑后点击下一步",
        }

    def _read_or_recognize_audio(self, session_id: str, filename: str, mono: bool) -> tuple[str, str | None]:
        artifacts = self.store.artifacts_dir(session_id)
        raw_result = artifacts / "audio_asr_result.json"
        task_file = artifacts / "audio_asr_task.txt"
        if raw_result.exists():
            data = json.loads(raw_result.read_text(encoding="utf-8"))
        else:
            task_id = task_file.read_text(encoding="utf-8").strip() if task_file.exists() else ""

            def save_task(value: str) -> None:
                self.store.save_text_artifact(session_id, task_file.name, value)
                self.store.update_meta_fields(session_id, workflow_step="audio_recognizing")

            uploads = self.store.uploads_dir(session_id)
            path = uploads / f"dialogue{Path(filename).suffix.lower()}"
            if not task_id and not mono:
                self.store.update_meta_fields(
                    session_id, workflow_step="audio_preparing", audio_needs_mono_conversion=True,
                )
                path = prepare_mono_audio(path, uploads / "dialogue_asr_mono.m4a")
            self.store.update_meta_fields(
                session_id, workflow_step="audio_recognizing" if task_id else "audio_uploading",
            )
            try:
                data = recognize(path, task_id=task_id, on_task=save_task)
            except RecognitionFailed:
                task_file.unlink(missing_ok=True)
                raise
            if not transcript_segments(data):
                task_file.unlink(missing_ok=True)
                raise ValueError("录音中没有识别到可用的对话")
            self.store.save_json_artifact(session_id, raw_result.name, data)

        segments = transcript_segments(data)
        raw = render_raw_transcript(segments)
        self.store.save_text_artifact(session_id, "dialogue_raw.txt", raw)
        return raw, speaker_notice(segments)

    def _clean_audio(self, session_id: str) -> str:
        path = self.store.artifacts_dir(session_id) / "audio_asr_result.json"
        segments = transcript_segments(json.loads(path.read_text(encoding="utf-8")))
        if not segments:
            raise ValueError("录音中没有识别到可整理的对话")
        llm = get_llm_client_for("dialogue")
        chunks: list[list[dict]] = [[]]
        size = 0
        for segment in segments:
            segment_size = len(segment["text"]) + 100
            if size + segment_size > 6000 and chunks[-1]:
                chunks.append([])
                size = 0
            chunks[-1].append(segment)
            size += segment_size
        cleaned = []
        for chunk in chunks:
            prompt = render_prompt(
                "audio_transcript_cleanup", segments_json=json.dumps(chunk, ensure_ascii=False)
            )
            transcript = llm.chat(
                prompt, temperature=0.1, max_tokens=TEXT_OUTPUT_TOKENS, require_complete=True,
            ).strip()
            if not transcript or _MISSING_AUDIO_SEGMENTS.search(transcript):
                raise RuntimeError("模型未返回可校对的对话文稿")
            expected = _speaker_turns(speaker_label(segment["speaker_id"]) for segment in chunk)
            if _speaker_turns(_SPEAKER_LINE.findall(transcript)) != expected:
                logger.warning(with_ctx("整理结果改变了录音说话人标记，保留该段原始转写"))
                transcript = render_raw_transcript(chunk)
            cleaned.append(transcript)
        return "\n\n".join(cleaned)

    @staticmethod
    def _norm_text(s: str) -> str:
        return (s or "").replace("\r\n", "\n").strip()

    def confirm_transcript(self, session_id: str, transcript_text: str) -> dict:
        """用户确认转写稿 → 澄清问题。

        若正文相对已落盘转写稿未改，且已有问题列表，则跳过模型直接进入步骤2。
        """
        set_session_id(session_id)
        text = (transcript_text or "").strip()
        if not text:
            raise ValueError("转写文稿不能为空")
        if not self.store.exists(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")

        detail = self.store.get_detail(session_id)
        existing_qs = (detail.clarified_questions or "").strip()
        if self._norm_text(text) == self._norm_text(detail.cleaned_transcript) and existing_qs:
            self.store.update_meta_fields(
                session_id,
                status=SessionStatus.AWAITING_QUESTIONS,
                workflow_step="questions",
            )
            logger.info(
                with_ctx(
                    "向导澄清问题跳过模型（转写未改且已有问题列表） chars=%s",
                    session_id=session_id,
                ),
                len(existing_qs),
            )
            return {
                "session_id": session_id,
                "workflow_step": "questions",
                "clarified_questions": detail.clarified_questions,
                "skipped_llm": True,
                "message": "转写未修改，已恢复上次问题列表",
            }

        self.store.save_text_artifact(session_id, "cleaned_transcript.txt", text)
        resume_summary = self._load_resume_summary(session_id)
        notes = normalize_resume_notes(detail.resume_notes)

        t0 = time.perf_counter()
        logger.info(
            with_ctx(
                "向导澄清问题开始 transcript_chars=%s has_resume=%s notes_chars=%s",
                session_id=session_id,
            ),
            len(text),
            resume_summary is not None,
            len(notes),
        )
        try:
            questions = clarify_questions(
                text,
                resume_summary,
                resume_notes=notes,
                client=get_llm_client_for("dialogue"),
            )
        except Exception:
            logger.exception(with_ctx("向导澄清问题失败", session_id=session_id))
            raise
        self.store.save_text_artifact(session_id, "clarified_questions.md", questions)
        self.store.update_meta_fields(
            session_id,
            status=SessionStatus.AWAITING_QUESTIONS,
            workflow_step="questions",
        )
        logger.info(
            with_ctx(
                "向导澄清问题成功 chars=%s elapsed=%.2fs",
                session_id=session_id,
            ),
            len(questions),
            time.perf_counter() - t0,
        )
        return {
            "session_id": session_id,
            "workflow_step": "questions",
            "clarified_questions": questions,
            "skipped_llm": False,
            "message": "请核对澄清后的问题列表，可编辑后点击下一步",
        }

    def confirm_questions(self, session_id: str, questions_text: str) -> dict:
        """用户确认问题列表 → 生成 QA。

        若问题列表相对已落盘内容未改，且已有问答对，则跳过模型直接进入步骤3。
        """
        set_session_id(session_id)
        qs = (questions_text or "").strip()
        if not qs:
            raise ValueError("问题列表不能为空")
        if not self.store.exists(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")

        detail = self.store.get_detail(session_id)
        existing_qa = (detail.interview_qa_md or "").strip()
        if self._norm_text(qs) == self._norm_text(detail.clarified_questions) and existing_qa:
            self.store.update_meta_fields(
                session_id,
                status=SessionStatus.AWAITING_QA,
                workflow_step="qa",
            )
            logger.info(
                with_ctx(
                    "向导生成QA跳过模型（问题未改且已有问答对） chars=%s",
                    session_id=session_id,
                ),
                len(existing_qa),
            )
            return {
                "session_id": session_id,
                "workflow_step": "qa",
                "interview_qa_md": detail.interview_qa_md,
                "skipped_llm": True,
                "message": "问题未修改，已恢复上次问答对",
            }

        self.store.save_text_artifact(session_id, "clarified_questions.md", qs)
        transcript = detail.cleaned_transcript
        if not transcript.strip():
            raise ValueError("缺少转写文稿，请先完成上一步")

        t0 = time.perf_counter()
        logger.info(
            with_ctx(
                "向导生成QA开始 questions_chars=%s transcript_chars=%s",
                session_id=session_id,
            ),
            len(qs),
            len(transcript),
        )
        try:
            qa_md = build_qa_from_questions(
                qs, transcript, client=get_llm_client_for("dialogue")
            )
        except Exception:
            logger.exception(with_ctx("向导生成QA失败", session_id=session_id))
            raise
        self.store.save_text_artifact(session_id, "interview_qa.md", qa_md)
        self.store.update_meta_fields(
            session_id,
            status=SessionStatus.AWAITING_QA,
            workflow_step="qa",
        )
        logger.info(
            with_ctx(
                "向导生成QA成功 chars=%s elapsed=%.2fs",
                session_id=session_id,
            ),
            len(qa_md),
            time.perf_counter() - t0,
        )
        return {
            "session_id": session_id,
            "workflow_step": "qa",
            "interview_qa_md": qa_md,
            "skipped_llm": False,
            "message": "请核对问答对，可编辑后开始逐题分析",
        }

    def go_back(self, session_id: str, from_step: str, content: str = "") -> dict:
        """从当前澄清步返回上一步：先落盘当前草稿，再切回上一确认态。"""
        set_session_id(session_id)
        if not self.store.exists(session_id):
            raise FileNotFoundError(f"会话不存在: {session_id}")
        step = (from_step or "").strip()
        draft = content if content is not None else ""

        if step == "questions":
            self.store.save_text_artifact(session_id, "clarified_questions.md", draft)
            self.store.update_meta_fields(
                session_id,
                status=SessionStatus.AWAITING_TRANSCRIPT,
                workflow_step="transcript",
            )
            detail = self.store.get_detail(session_id)
            logger.info(with_ctx("向导返回上一步 questions→transcript", session_id=session_id))
            return {
                "session_id": session_id,
                "workflow_step": "transcript",
                "cleaned_transcript": detail.cleaned_transcript or "",
                "audio_speaker_notice": detail.meta.audio_speaker_notice,
                "message": "已返回转写确认；当前问题草稿已保存",
            }

        if step == "qa":
            self.store.save_text_artifact(session_id, "interview_qa.md", draft)
            self.store.update_meta_fields(
                session_id,
                status=SessionStatus.AWAITING_QUESTIONS,
                workflow_step="questions",
            )
            detail = self.store.get_detail(session_id)
            logger.info(with_ctx("向导返回上一步 qa→questions", session_id=session_id))
            return {
                "session_id": session_id,
                "workflow_step": "questions",
                "clarified_questions": detail.clarified_questions or "",
                "message": "已返回问题确认；当前问答草稿已保存",
            }

        raise ValueError("from_step 仅支持 questions 或 qa")

    def save_qa_draft(self, session_id: str, interview_qa_md: str) -> SessionMeta:
        md = (interview_qa_md or "").strip()
        if not md:
            raise ValueError("问答 markdown 不能为空")
        self.store.save_text_artifact(session_id, "interview_qa.md", md)
        return self.store.update_meta_fields(
            session_id,
            status=SessionStatus.AWAITING_QA,
            workflow_step="qa",
        )
