"""
领域数据结构（与需求文档第 5 节对齐）。

字段命名采用英文便于代码审查；序列化到提示词/报告时再转中文 JSON。
"""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


class ResumeSummary(BaseModel):
    """FR2 简历结构化摘要。"""

    basic: dict[str, Any] = Field(default_factory=dict, description="基本信息")
    education: list[dict[str, Any]] = Field(default_factory=list, description="教育")
    experiences: list[dict[str, Any]] = Field(default_factory=list, description="工作经历")
    projects: list[dict[str, Any]] = Field(default_factory=list, description="项目")
    skills: list[str] = Field(default_factory=list, description="技能")
    quantified_results: list[str] = Field(default_factory=list, description="量化成果")
    highlights: list[str] = Field(default_factory=list, description="亮点")
    # True 表示 JSON 解析失败后降级为纯文本摘要
    is_fallback_text: bool = False
    raw_text_fallback: Optional[str] = None

    def to_prompt_json(self) -> dict[str, Any]:
        """转为提示词中的中文 key JSON。"""
        if self.is_fallback_text and self.raw_text_fallback:
            return {"摘要文本": self.raw_text_fallback}
        return {
            "基本信息": self.basic,
            "教育": self.education,
            "工作经历": self.experiences,
            "项目": self.projects,
            "技能": self.skills,
            "量化成果": self.quantified_results,
            "亮点": self.highlights,
        }

    @classmethod
    def from_llm_json(cls, data: dict[str, Any]) -> ResumeSummary:
        return cls(
            basic=data.get("基本信息") or data.get("basic") or {},
            education=data.get("教育") or data.get("education") or [],
            experiences=data.get("工作经历") or data.get("experiences") or [],
            projects=data.get("项目") or data.get("projects") or [],
            skills=data.get("技能") or data.get("skills") or [],
            quantified_results=data.get("量化成果") or data.get("quantified_results") or [],
            highlights=data.get("亮点") or data.get("highlights") or [],
        )

    @classmethod
    def from_fallback_text(cls, text: str) -> ResumeSummary:
        return cls(is_fallback_text=True, raw_text_fallback=text[:4000])


class QAFlags(BaseModel):
    """FR4 切分校验标记。"""

    empty_answer: bool = False
    long_answer: bool = False
    warnings: list[str] = Field(default_factory=list)


class QAItem(BaseModel):
    """FR4 切分后的问答对；也可承载「自由设问」自拟题（无原答）。"""

    id: str
    parent_id: Optional[str] = None
    topic: str = ""
    question: str
    answer: str
    flags: QAFlags = Field(default_factory=QAFlags)
    # interview = 本场真实题；free_ask = 自由设问；free_followup = 自由追问（均无现场原答）
    origin: str = "interview"

    @property
    def is_free_ask(self) -> bool:
        return (self.origin or "interview") == "free_ask"

    @property
    def is_free_followup(self) -> bool:
        return (self.origin or "interview") == "free_followup"

    @property
    def is_two_segment(self) -> bool:
        """自由设问 / 自由追问：仅考察点 + 建议回答。"""
        return self.is_free_ask or self.is_free_followup


class AnalysisResult(BaseModel):
    """FR5 单题分析结果（同一 qa_id 可有多版本）。"""

    qa_id: str
    assessment_point: str = ""
    original_answer: str = ""
    issues: list[str] = Field(default_factory=list)
    improved_answer: str = ""
    resume_refs: list[str] = Field(default_factory=list)
    position: str = "待确认"
    # 解析失败时保留模型原文，便于降级展示
    raw_markdown: str = ""
    success: bool = True
    error: Optional[str] = None
    # 需求5：版本（旧数据缺省为 1）
    version: int = 1
    user_feedback: str = ""
    created_at: str = ""
    based_on_version: Optional[int] = None

    @property
    def version_label(self) -> str:
        return f"V{self.version}"


class ParseResult(BaseModel):
    """FR1 文本提取结果。"""

    text: str
    source_type: str  # resume_pdf / resume_docx / dialogue_docx
    page_count: Optional[int] = None
    warnings: list[str] = Field(default_factory=list)
    ok: bool = True
    error: Optional[str] = None


class PrepVersion(BaseModel):
    """面试准备：某一题的一个分析版本。合理回答是否揭晓按版本单独记住。"""

    version: int = 1
    assessment_point: str = ""
    reasonable_answer: str = ""
    revealed: bool = False
    user_feedback: str = ""
    based_on_version: Optional[int] = None
    created_at: str = ""
    success: bool = True
    error: Optional[str] = None


class PrepQuestion(BaseModel):
    """面试准备中已确认的题目。user_thought 只存本机，不得送入模型。"""

    id: str
    parent_id: Optional[str] = None
    batch_id: str = ""
    scope: str = ""
    question: str = ""
    # ready | failed | analyzing
    status: str = "ready"
    user_thought: str = ""
    versions: list[PrepVersion] = Field(default_factory=list)
    error: Optional[str] = None
    created_at: str = ""


class PrepDraft(BaseModel):
    """尚未确认的一批题干。确认前可以改字、删除、手加。"""

    scope: str = ""
    count: int = 3
    stems: list[str] = Field(default_factory=list)


class PrepState(BaseModel):
    """一场面试准备的出题与分析结果。打开历史时只读这份落盘数据。"""

    draft: Optional[PrepDraft] = None
    questions: list[PrepQuestion] = Field(default_factory=list)


class MemoryVersion(BaseModel):
    """凭记忆复盘：某一题卡在某一版分析时的快照。"""

    version: int = 1
    question: str = ""
    recall: str = ""
    unanswered: bool = False
    assessment_point: str = ""
    issues: list[str] = Field(default_factory=list)
    answer_text: str = ""
    # reasonable = 合理回答；suggested = 建议回答
    answer_kind: str = "suggested"
    revealed: bool = False
    user_feedback: str = ""
    based_on_version: Optional[int] = None
    created_at: str = ""
    success: bool = True
    error: Optional[str] = None


class MemoryCard(BaseModel):
    """用户写下的一道题。当前题干、当前回忆和「没答上来」与历史版本分开。"""

    id: str
    question: str = ""
    recall: str = ""
    unanswered: bool = False
    # draft | queued | analyzing | ready | failed
    status: str = "draft"
    needs_run: bool = False
    versions: list[MemoryVersion] = Field(default_factory=list)
    error: Optional[str] = None
    created_at: str = ""


class MemoryState(BaseModel):
    """一场凭记忆复盘。打开历史时只读这份落盘数据，不调用模型。"""

    # cards | confirm | analyzing | paused | done
    phase: str = "cards"
    confirmed: bool = False
    recalled_count: int = 0
    question_only_count: int = 0
    answer_without_resume: bool = True
    cards: list[MemoryCard] = Field(default_factory=list)


class PipelineResult(BaseModel):
    """端到端流水线输出。"""

    job_id: str
    position: str = "待确认"
    resume_summary: Optional[ResumeSummary] = None
    qa_items: list[QAItem] = Field(default_factory=list)
    analyses: list[AnalysisResult] = Field(default_factory=list)
    interview_qa_md: str = ""
    interview_review_md: str = ""
    warnings: list[str] = Field(default_factory=list)
    # 中间产物路径（若开启持久化）
    artifact_paths: dict[str, str] = Field(default_factory=dict)
