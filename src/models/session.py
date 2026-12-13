"""会话（Session）数据结构 — 类似 DeepSeek 侧边栏历史会话。"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from datetime import datetime
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

from src.models.schemas import AnalysisResult, MemoryState, PrepState, QAItem, ResumeSummary


class SessionStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    # 需求3：文稿解析向导中间态
    AWAITING_TRANSCRIPT = "awaiting_transcript"
    AWAITING_QUESTIONS = "awaiting_questions"
    AWAITING_QA = "awaiting_qa"
    ANALYZING = "analyzing"
    PAUSED = "paused"


INTERVIEW_RESULTS = ("passed", "failed", "pending", "undisclosed")
SESSION_ID_MAX_LENGTH = 128
_SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
_WINDOWS_RESERVED_SESSION_IDS = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}
_INTERVIEW_RESULT_ALIASES = {
    "通过": "passed",
    "未通过": "failed",
    "待定": "pending",
    "不透露": "undisclosed",
}


def is_valid_session_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= SESSION_ID_MAX_LENGTH
        and value.upper() not in _WINDOWS_RESERVED_SESSION_IDS
        and _SESSION_ID_PATTERN.fullmatch(value) is not None
    )


def _collapse_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value or "").strip())


def normalize_position(position: str) -> str:
    """规范化求职方向展示名；不改写岗位语义。"""
    return _collapse_whitespace(position) or "待确认"


def normalize_direction_key(position: str) -> str:
    """生成稳定求职方向键，仅合并规范化后完全相同的岗位。"""
    normalized = _collapse_whitespace(position)
    return normalized.casefold() if normalized else ""


def normalize_interview_result(value: Optional[str]) -> Optional[str]:
    normalized = (value or "").strip()
    if not normalized:
        return None
    normalized = _INTERVIEW_RESULT_ALIASES.get(normalized, normalized.casefold())
    if normalized not in INTERVIEW_RESULTS:
        raise ValueError("面试结果仅支持：通过、未通过、待定、不透露")
    return normalized


def normalize_interview_date(value: Optional[str]) -> Optional[str]:
    normalized = (value or "").strip()
    if not normalized:
        return None
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", normalized):
            raise ValueError
        return date.fromisoformat(normalized).isoformat()
    except ValueError:
        raise ValueError("面试日期格式应为 YYYY-MM-DD") from None


def normalize_session_metadata(
    *,
    company: Optional[str] = None,
    interview_round: Optional[str] = None,
    interview_date: Optional[str] = None,
    interview_result: Optional[str] = None,
) -> dict[str, Optional[str]]:
    """清洗并校验可选场次信息；空白统一保存为空值。"""
    company_value = _collapse_whitespace(company or "") or None
    round_value = _collapse_whitespace(interview_round or "") or None
    if company_value and len(company_value) > 100:
        raise ValueError("公司名称不能超过 100 个字符")
    if round_value and len(round_value) > 30:
        raise ValueError("面试轮次不能超过 30 个字符")
    return {
        "company": company_value,
        "interview_round": round_value,
        "interview_date": normalize_interview_date(interview_date),
        "interview_result": normalize_interview_result(interview_result),
    }


class SessionMeta(BaseModel):
    """会话列表项 / 元数据（轻量，用于侧边栏）。旧字段保留，新字段有默认值以兼容旧数据。"""

    session_id: str
    title: str
    # review = 面试复盘；cross = 跨场复盘；prep = 面试准备；memory = 凭记忆复盘。旧会话缺省为复盘。
    kind: str = "review"
    status: SessionStatus = SessionStatus.PENDING
    # 向导步骤：uploaded | transcript | questions | qa | analyzing | done
    workflow_step: str = "uploaded"
    position: str = "待确认"
    direction_key: str = ""
    company: Optional[str] = None
    interview_round: Optional[str] = None
    interview_date: Optional[str] = None
    interview_result: Optional[Literal["passed", "failed", "pending", "undisclosed"]] = None
    # 跨场记录的派生训练状态；旧记录为空，读取时按未开始处理。
    training_status: Optional[str] = None
    qa_count: int = 0
    analysis_success_count: int = 0
    has_resume: bool = False
    has_job_description: bool = False
    has_resume_notes: bool = False
    resume_filename: Optional[str] = None
    dialogue_filename: Optional[str] = None
    audio_needs_mono_conversion: bool = False
    audio_speaker_notice: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    updated_at: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    error: Optional[str] = None
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _fill_direction_key(self) -> "SessionMeta":
        if not self.direction_key:
            self.direction_key = normalize_direction_key(self.position)
        return self

    def touch(self) -> None:
        self.updated_at = datetime.now().isoformat(timespec="seconds")


ReportSection = Literal["assessment", "original", "issues", "answer"]


class SessionDetail(BaseModel):
    """会话详情：含全部已生成内容，读取时不调用模型。"""

    meta: SessionMeta
    resume_summary: Optional[ResumeSummary] = None
    qa_items: list[QAItem] = Field(default_factory=list)
    analyses: list[AnalysisResult] = Field(default_factory=list)
    interview_qa_md: str = ""
    interview_review_md: str = ""
    report_sections: Optional[list[ReportSection]] = None
    revealed_review_answers: list[str] = Field(default_factory=list)
    dialogue_raw: str = ""
    resume_raw: str = ""
    job_description: str = ""
    resume_notes: str = ""
    # 需求3 中间产物
    cleaned_transcript: str = ""
    clarified_questions: str = ""
    free_ask_bank: list[dict] = Field(default_factory=list)
    artifact_names: list[str] = Field(default_factory=list)
    prep: Optional[PrepState] = None
    memory: Optional[MemoryState] = None


class SessionCreateResponse(BaseModel):
    """创建并跑完流水线后的响应。"""

    session_id: str
    title: str
    status: SessionStatus
    position: str
    qa_count: int
    analysis_success_count: int
    warnings: list[str] = Field(default_factory=list)
    links: dict[str, str] = Field(default_factory=dict)
    privacy_notice: str = "本服务不脱敏，请自行注意隐私。"


def default_session_title(
    *,
    position: str = "待确认",
    dialogue_filename: Optional[str] = None,
    created_at: Optional[str] = None,
) -> str:
    """自动生成侧边栏标题。"""
    ts = (created_at or datetime.now().isoformat(timespec="seconds"))[:16].replace("T", " ")
    pos = (position or "待确认").strip()
    if dialogue_filename:
        stem = dialogue_filename.rsplit(".", 1)[0]
        if stem:
            return f"{stem} · {pos}"
    return f"面试复盘 · {pos} · {ts}"


def default_prep_title(
    *,
    position: str = "待确认",
    created_at: Optional[str] = None,
) -> str:
    """面试准备会话的默认标题。"""
    ts = (created_at or datetime.now().isoformat(timespec="seconds"))[:16].replace("T", " ")
    pos = (position or "待确认").strip()
    return f"面试准备 · {pos} · {ts}"


def default_memory_title(
    *,
    position: str,
    created_at: Optional[str] = None,
) -> str:
    """凭记忆复盘的默认标题。岗位由调用方保证非空。"""
    ts = (created_at or datetime.now().isoformat(timespec="seconds"))[:16].replace("T", " ")
    pos = (position or "").strip()
    return f"凭记忆复盘 · {pos} · {ts}"
