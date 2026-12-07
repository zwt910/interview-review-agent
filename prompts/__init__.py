"""
提示词模板包。

各 FR 对应的提示词以独立 .txt 文件存放，便于人工审查与迭代。
业务代码通过 load_prompt / render_prompt 读取并填充变量。
"""

from __future__ import annotations

from pathlib import Path

from config.paths import get_project_root, get_resource_root

_pkg_dir = Path(__file__).resolve().parent
_candidates = [
    get_resource_root() / "prompts",
    get_project_root() / "prompts",
    _pkg_dir,
]
PROMPTS_DIR = next((p for p in _candidates if p.is_dir()), _pkg_dir)

PROMPT_FILES = {
    "resume_summary": "resume_summary.txt",
    "dialogue_organize": "dialogue_organize.txt",  # 兼容旧一站式整理
    "dialogue_transcribe": "dialogue_transcribe.txt",
    "dialogue_clarify_questions": "dialogue_clarify_questions.txt",
    "dialogue_build_qa": "dialogue_build_qa.txt",
    # 会话级语义压缩（分析前一次，多题复用）
    "context_compress_resume": "context_compress_resume.txt",
    "context_compress_jd": "context_compress_jd.txt",
    "context_compress_notes": "context_compress_notes.txt",
    # 逐题分析三步串行（考察点 → 题型分类 → 不妥之处+改进回答）
    "qa_assessment": "qa_assessment.txt",
    "qa_assessment_with_jd": "qa_assessment_with_jd.txt",
    "qa_classify": "qa_classify.txt",
    "qa_critique_improve": "qa_critique_improve.txt",
    "qa_critique_improve_with_jd": "qa_critique_improve_with_jd.txt",
    "qa_revise": "qa_revise.txt",
    # 8 类回答模板池（程序按题型切分）
    "qa_answer_templates": "qa_answer_templates.txt",
    # 自由设问（自拟题：考察点 + 建议回答）
    "free_ask_prepare": "free_ask_prepare.txt",
    "free_ask_revise": "free_ask_revise.txt",
    "free_followup_prepare": "free_followup_prepare.txt",
    # 面试准备：出题 → 考察点（不看简历）→ 合理回答；修订只重写合理回答
    "prep_questions": "prep_questions.txt",
    "prep_assessment": "prep_assessment.txt",
    "prep_answer": "prep_answer.txt",
    "prep_revise": "prep_revise.txt",
}


def load_prompt(name: str) -> str:
    if name not in PROMPT_FILES:
        raise KeyError(f"未知提示词: {name}，可选: {list(PROMPT_FILES)}")
    path = PROMPTS_DIR / PROMPT_FILES[name]
    if not path.exists():
        raise FileNotFoundError(f"提示词文件不存在: {path}")
    return path.read_text(encoding="utf-8")


def render_prompt(name: str, **kwargs: str) -> str:
    text = load_prompt(name)
    for key, value in kwargs.items():
        text = text.replace("{{" + key + "}}", value if value is not None else "")
    return text


# —— 8 类题型标准名（分类提示词与模板池共用） ——

QUESTION_TYPES = [
    "行为/经历题",
    "专业/技术题",
    "动机/匹配题",
    "情景/假设题",
    "观点/开放题",
    "压力/短板题",
    "自我认知/复盘题",
    "反问/收尾题",
]

_DEFAULT_QUESTION_TYPE = "行为/经历题"

_ANSWER_TEMPLATES_CACHE: dict[str, str] | None = None


def _answer_templates() -> dict[str, str]:
    """解析模板池文件，返回 {题型名: 对应节正文}。支持「标题独占一行」或「标题+内容同行」。"""
    global _ANSWER_TEMPLATES_CACHE
    if _ANSWER_TEMPLATES_CACHE is not None:
        return _ANSWER_TEMPLATES_CACHE
    text = load_prompt("qa_answer_templates")
    result: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        matched = next((n for n in QUESTION_TYPES if stripped.startswith(f"【{n}】")), None)
        if matched is not None:
            if current is not None:
                result[current] = "\n".join(buf).strip()
            current = matched
            # 标题之后同行的剩余内容作为正文开头
            marker = f"【{matched}】"
            remainder = stripped[len(marker):].strip()
            buf = [remainder] if remainder else []
        elif current is not None:
            buf.append(line)
    if current is not None:
        result[current] = "\n".join(buf).strip()
    _ANSWER_TEMPLATES_CACHE = result
    return result


def normalize_question_type(raw: str) -> str:
    """归一化分类输出文本为 8 类标准名之一；未命中兜底「行为/经历题」。"""
    text = (raw or "").strip()
    return next((n for n in QUESTION_TYPES if n in text), _DEFAULT_QUESTION_TYPE)


def get_answer_template(question_type: str) -> str:
    """按题型返回对应回答模板正文；未命中兜底「行为/经历题」。"""
    name = normalize_question_type(question_type)
    return _answer_templates().get(name, _answer_templates().get(_DEFAULT_QUESTION_TYPE, ""))
