"""
会话级分析上下文语义压缩。

在逐题分析前调用一次（简历 / JD / 注释），结果落盘后多题与修订复用。
失败时降级为程序化紧凑 JSON / 原文；硬截断仅作保险丝。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from typing import Any, Optional

from prompts import render_prompt
from src.llm.client import LLMClient, get_llm_client_for
from src.models.schemas import ResumeSummary
from src.services.resume_summary import resume_summary_to_json_str
from src.storage.session_store import SessionStore
from src.utils.json_utils import extract_json_object
from src.utils.request_context import with_ctx
from src.utils.resume_notes import normalize_resume_notes

logger = logging.getLogger(__name__)

ARTIFACT_RESUME = "analysis_ctx_resume.json"
ARTIFACT_JD = "analysis_ctx_jd.json"
ARTIFACT_NOTES = "analysis_ctx_notes.json"

# 低于阈值则不做 LLM 压缩（本身已短）
JD_LLM_MIN_CHARS = 600
NOTES_LLM_MIN_CHARS = 400

# 语义压缩后的保险丝上限（字符）
RESUME_FUSE_MAX = 3200
JD_FUSE_MAX = 2200
NOTES_FUSE_MAX = 1400

# 压缩结果里不进入逐题分析的个人信息字段。求职意向、公司、项目和时间不在此列。
# 「name」只在基本信息里视为姓名，避免删掉项目名称字段。
_PERSONAL_KEYS = frozenset({
    "联系方式", "电话", "手机", "手机号", "手机号码", "座机", "tel", "phone", "mobile",
    "邮箱", "email", "e-mail", "mail",
    "微信", "微信号", "wechat", "weixin", "qq",
    "地址", "住址", "通讯地址", "家庭住址", "户籍", "籍贯", "address",
    "年龄", "性别", "age", "gender",
    "生日", "出生日期", "出生年月", "birthday",
    "身份证", "身份证号", "证件号",
    "民族", "政治面貌", "婚姻状况", "婚姻",
    "照片", "头像", "邮编", "国籍",
})
_NAME_KEYS = frozenset({"姓名", "名字", "name", "fullname", "full_name"})
_BASIC_INFO_KEYS = frozenset({"基本信息", "basic"})
_FACT_KEYS = frozenset({
    "公司", "职位", "时间", "名称", "项目", "name", "title", "role", "period",
    "company", "学校", "专业", "学历", "求职意向", "意向岗位", "方向",
})
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d{9}(?!\d)"
    r"|(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d[-\s]\d{4}[-\s]\d{4}(?!\d)"
    r"|(?<!\d)0\d{2,3}[-\s]?\d{7,8}(?!\d)"
)
_ID_RE = re.compile(
    r"(?:身份证号码|身份证号|身份证|证件号)\s*[:：是为]?\s*"
    r"(?<!\d)[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
    r"|(?<!\d)[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_ORPHAN_LABEL_RE = re.compile(
    r"(?:身份证号码|身份证号|身份证|证件号|微信号|微信|QQ号|QQ|住址|年龄|性别|生日|出生日期|出生年月|出生)"
    r"\s*[:：是为]?\s*(?=[，,。；;、]|$)"
)
_WECHAT_RE = re.compile(
    r"(?:微信号|微信|wechat|weixin|wxid)\s*[:：]?\s*[A-Za-z][-_A-Za-z0-9]{4,}"
    r"|\bwxid_[A-Za-z0-9]+\b"
    r"|\b[A-Za-z][-_A-Za-z0-9]{2,}_wx\b",
    re.IGNORECASE,
)
_QQ_RE = re.compile(r"(?:QQ号|(?<![A-Za-z])QQ(?![A-Za-z]))\s*[:：]?\s*\d{5,12}")
_ADDRESS_RE = re.compile(
    r"(?:住址|通讯地址|家庭住址|现居|住在|户籍|籍贯|(?<!接口)(?<!网址)(?<!链接)(?<!邮箱)地址)"
    r"\s*[:：]?\s*[\u4e00-\u9fff\d\-号栋幢室层单元]{2,40}"
)
_AGE_RE = re.compile(r"年龄\s*[:：]?\s*\d{1,3}\s*岁?")
_GENDER_RE = re.compile(r"性别\s*[:：]?\s*[男女]")
_BIRTH_LABELED_RE = re.compile(
    r"(?:生日|出生日期|出生年月|出生)\s*[:：]?\s*"
    r"\d{4}\s*[-/.年]\s*\d{1,2}(?:\s*[-/.月]\s*\d{1,2}\s*日?)?"
)
_BIRTH_BARE_RE = re.compile(
    r"(?<!\d)(?:19[5-9]\d|200[0-5])-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?!\d)"
)
_METRIC_RE = re.compile(
    r"(?:QPS|qps|DAU|dau)?\s*\d+(?:\.\d+)?\s*(?:%|％|ms|s|QPS|qps|万|亿|千|百|人|次|元|倍)?"
)


@dataclass
class AnalysisContextPack:
    """注入逐题分析 / 修订的压缩上下文。"""

    resume_json: str
    job_description: str
    resume_notes: str
    resume_source: str = "none"  # semantic | programmatic | cached | none
    jd_source: str = "none"
    notes_source: str = "none"


def _fuse(text: str, max_chars: int) -> str:
    s = (text or "").strip()
    if max_chars <= 0 or len(s) <= max_chars:
        return s
    return s[: max_chars - 1].rstrip() + "…"


def _dumps_compact(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _normalize_key(key: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(key).strip().lower())


def _is_personal_key(key: str, parent: str = "") -> bool:
    normalized = _normalize_key(key)
    if normalized in _PERSONAL_KEYS or str(key).strip() in _PERSONAL_KEYS:
        return True
    if normalized not in _NAME_KEYS and str(key).strip() not in _NAME_KEYS:
        return False
    if str(key).strip() in {"姓名", "名字"}:
        return True
    return _normalize_key(parent) in _BASIC_INFO_KEYS or parent in _BASIC_INFO_KEYS


def _known_names(summary: Optional[ResumeSummary]) -> list[str]:
    """只取基本信息里的姓名，避免把公司名、项目名当成个人信息删掉。"""
    if summary is None or not isinstance(summary.basic, dict):
        return []
    names: list[str] = []
    for key in ("姓名", "名字", "name", "Name"):
        value = summary.basic.get(key)
        if isinstance(value, str):
            text = value.strip()
            if len(text) >= 2 and text not in names:
                names.append(text)
    return names


def _is_fact_key(key: str) -> bool:
    return str(key).strip() in _FACT_KEYS or _normalize_key(key) in _FACT_KEYS


def _scrub_text(text: str, names: list[str], *, keep_dates: bool = False) -> str:
    cleaned = _EMAIL_RE.sub("", text)
    cleaned = _PHONE_RE.sub("", cleaned)
    cleaned = _ID_RE.sub("", cleaned)
    cleaned = _WECHAT_RE.sub("", cleaned)
    cleaned = _QQ_RE.sub("", cleaned)
    cleaned = _ADDRESS_RE.sub("", cleaned)
    cleaned = _AGE_RE.sub("", cleaned)
    cleaned = _GENDER_RE.sub("", cleaned)
    cleaned = _BIRTH_LABELED_RE.sub("", cleaned)
    if not keep_dates:
        cleaned = _BIRTH_BARE_RE.sub("", cleaned)
    cleaned = _ORPHAN_LABEL_RE.sub("", cleaned)
    for name in names:
        cleaned = cleaned.replace(name, "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([，。；、,.;])", r"\1", cleaned)
    return cleaned.strip(" ，,；;、")


def _scrub_value(value: Any, names: list[str], parent: str = "") -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if _is_personal_key(str(key), parent):
                continue
            scrubbed = _scrub_value(item, names, str(key))
            if scrubbed in ("", None, [], {}):
                continue
            cleaned[str(key)] = scrubbed
        return cleaned
    if isinstance(value, list):
        items = []
        for item in value:
            scrubbed = _scrub_value(item, names, parent)
            if scrubbed in ("", None, [], {}):
                continue
            items.append(scrubbed)
        return items
    if isinstance(value, str):
        return _scrub_text(value, names, keep_dates=_is_fact_key(parent))
    return value


def _scrub_resume_output(text: str, summary: Optional[ResumeSummary]) -> str:
    """压缩结果对外只保留面试回答要用的事实，去掉姓名和联系方式。"""
    raw = (text or "").strip()
    if not raw:
        return raw
    names = _known_names(summary)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return _scrub_text(raw, names)
    cleaned = _scrub_value(parsed, names)
    if not isinstance(cleaned, dict):
        if not cleaned:
            return "{}"
        return _dumps_compact({"摘要要点": cleaned})
    if not cleaned:
        return "{}"
    return _dumps_compact(cleaned)


def _metrics_only(text: str) -> str:
    parts = [match.group(0).strip() for match in _METRIC_RE.finditer(text)]
    return " ".join(part for part in parts if part)


def _shrink_narratives(value: Any) -> Any:
    """超长时只缩短叙述，保留每一段经历的公司、职位、项目名、数字和时间。"""
    if isinstance(value, dict):
        shrunk: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(item, str) and not _is_fact_key(str(key)) and len(item) > 40:
                item = _metrics_only(item)
            else:
                item = _shrink_narratives(item)
            if item in ("", None, [], {}):
                continue
            shrunk[str(key)] = item
        return shrunk
    if isinstance(value, list):
        items = []
        for item in value:
            shrunk_item = _shrink_narratives(item)
            if shrunk_item in ("", None, [], {}):
                continue
            items.append(shrunk_item)
        return items
    return value


def _fit_resume_output(text: str, summary: Optional[ResumeSummary]) -> str:
    """去掉个人信息；仍超长时压缩叙述，不用截断丢掉后面的经历。"""
    cleaned = _scrub_resume_output(text, summary)
    if len(cleaned) <= RESUME_FUSE_MAX:
        return cleaned
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return cleaned
    shrunk = _shrink_narratives(parsed)
    if not isinstance(shrunk, dict) or not shrunk:
        return cleaned
    return _dumps_compact(shrunk)


def _read_artifact(store: SessionStore, session_id: str, name: str) -> str:
    path = store.artifacts_dir(session_id) / name
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _llm_compress_to_json(
    *,
    prompt_name: str,
    client: LLMClient,
    max_tokens: int = 2048,
    **vars: str,
) -> Optional[str]:
    prompt = render_prompt(prompt_name, **vars)
    raw = client.chat(
        prompt,
        system="你只输出合法 JSON 对象，不要 markdown，不要解释。",
        temperature=0.1,
        max_tokens=max_tokens,
    )
    obj = extract_json_object(raw)
    if obj is None:
        return None
    return _dumps_compact(obj)


def _compress_resume(
    summary: Optional[ResumeSummary],
    *,
    position: str,
    client: LLMClient,
) -> tuple[str, str]:
    if summary is None:
        return '{"提示":"无简历参照，改进回答受限"}', "none"

    full = resume_summary_to_json_str(summary)
    clean_full = _scrub_resume_output(full, summary)

    # 已很短则直接使用去掉个人信息后的全文，避免再按条数截掉经历
    if len(full) <= 1200:
        return _fit_resume_output(clean_full, summary), "programmatic"

    try:
        semantic = _llm_compress_to_json(
            prompt_name="context_compress_resume",
            client=client,
            max_tokens=2048,
            position=position or "待确认",
            resume_summary_json=clean_full,
        )
        if semantic:
            return _fit_resume_output(semantic, summary), "semantic"
        logger.warning(with_ctx("简历语义压缩解析失败，降级为程序压缩"))
    except Exception as e:
        logger.warning(with_ctx("简历语义压缩失败，降级为程序压缩: %s"), e)
    return _fit_resume_output(clean_full, summary), "programmatic"


def _compress_jd(
    jd: str,
    *,
    position: str,
    client: LLMClient,
) -> tuple[str, str]:
    text = (jd or "").strip()
    if not text:
        return "", "none"
    if len(text) < JD_LLM_MIN_CHARS:
        # 短 JD：包一层 JSON，保持形式统一
        return _fuse(_dumps_compact({"岗位JD要点": text}), JD_FUSE_MAX), "passthrough"

    try:
        semantic = _llm_compress_to_json(
            prompt_name="context_compress_jd",
            client=client,
            max_tokens=1536,
            position=position or "待确认",
            job_description=text,
        )
        if semantic:
            return _fuse(semantic, JD_FUSE_MAX), "semantic"
        logger.warning(with_ctx("JD 语义压缩解析失败，降级为截断原文 JSON"))
    except Exception as e:
        logger.warning(with_ctx("JD 语义压缩失败，降级: %s"), e)
    return _fuse(_dumps_compact({"岗位JD要点": _fuse(text, JD_FUSE_MAX - 40)}), JD_FUSE_MAX), "programmatic"


def _compress_notes(
    notes: str,
    *,
    position: str,
    client: LLMClient,
) -> tuple[str, str]:
    text = normalize_resume_notes(notes)
    if not text:
        return "", "none"
    if len(text) < NOTES_LLM_MIN_CHARS:
        return _fuse(_dumps_compact({"补充说明": text}), NOTES_FUSE_MAX), "passthrough"

    try:
        semantic = _llm_compress_to_json(
            prompt_name="context_compress_notes",
            client=client,
            max_tokens=1024,
            position=position or "待确认",
            resume_notes=text,
        )
        if semantic:
            return _fuse(semantic, NOTES_FUSE_MAX), "semantic"
        logger.warning(with_ctx("注释语义压缩解析失败，降级"))
    except Exception as e:
        logger.warning(with_ctx("注释语义压缩失败，降级: %s"), e)
    return _fuse(_dumps_compact({"补充说明": _fuse(text, NOTES_FUSE_MAX - 40)}), NOTES_FUSE_MAX), "programmatic"


def load_or_build_analysis_context(
    store: SessionStore,
    session_id: str,
    *,
    resume_summary: Optional[ResumeSummary],
    job_description: str = "",
    resume_notes: str = "",
    position: str = "待确认",
    force: bool = False,
    client: Optional[LLMClient] = None,
    parallel: bool = False,
) -> AnalysisContextPack:
    """读取已缓存的压缩上下文；缺失则语义压缩并落盘。

    压缩模型默认用 dialogue 阶段（通常更便宜的 flash）。parallel 只改变
    独立材料的执行顺序，不改变压缩输入、输出或缓存格式。
    """
    pos = position or "待确认"
    cached_resume = "" if force else _read_artifact(store, session_id, ARTIFACT_RESUME)
    cached_jd = "" if force else _read_artifact(store, session_id, ARTIFACT_JD)
    cached_notes = "" if force else _read_artifact(store, session_id, ARTIFACT_NOTES)

    need_resume = resume_summary is not None and not cached_resume
    need_jd = bool((job_description or "").strip()) and not cached_jd
    need_notes = bool(normalize_resume_notes(resume_notes)) and not cached_notes

    llm = client
    if need_resume or need_jd or need_notes:
        llm = llm or get_llm_client_for("dialogue")
        logger.info(
            with_ctx(
                "分析上下文压缩开始 need_resume=%s need_jd=%s need_notes=%s mode=%s",
                session_id=session_id,
            ),
            need_resume,
            need_jd,
            need_notes,
            "parallel" if parallel else "serial",
        )

    worker_count = sum((need_resume, need_jd, need_notes))
    executor = ThreadPoolExecutor(max_workers=max(1, worker_count)) if parallel else None
    futures = {}
    try:
        if executor is not None:
            if need_resume:
                assert llm is not None and resume_summary is not None
                futures["resume"] = executor.submit(
                    copy_context().run,
                    _compress_resume,
                    resume_summary,
                    position=pos,
                    client=llm,
                )
            if need_jd:
                assert llm is not None
                futures["jd"] = executor.submit(
                    copy_context().run,
                    _compress_jd,
                    job_description,
                    position=pos,
                    client=llm,
                )
            if need_notes:
                assert llm is not None
                futures["notes"] = executor.submit(
                    copy_context().run,
                    _compress_notes,
                    resume_notes,
                    position=pos,
                    client=llm,
                )

        if cached_resume:
            resume_json = _scrub_resume_output(cached_resume, resume_summary)
            if resume_json != cached_resume:
                store.save_text_artifact(session_id, ARTIFACT_RESUME, resume_json)
            resume_src = "cached"
        elif resume_summary is None:
            resume_json, resume_src = '{"提示":"无简历参照，改进回答受限"}', "none"
            store.save_text_artifact(session_id, ARTIFACT_RESUME, resume_json)
        else:
            assert llm is not None
            resume_json, resume_src = (
                futures["resume"].result()
                if "resume" in futures
                else _compress_resume(resume_summary, position=pos, client=llm)
            )
            store.save_text_artifact(session_id, ARTIFACT_RESUME, resume_json)

        if cached_jd:
            jd_json, jd_src = cached_jd, "cached"
        elif not (job_description or "").strip():
            jd_json, jd_src = "", "none"
        else:
            assert llm is not None
            jd_json, jd_src = (
                futures["jd"].result()
                if "jd" in futures
                else _compress_jd(job_description, position=pos, client=llm)
            )
            store.save_text_artifact(session_id, ARTIFACT_JD, jd_json)

        if cached_notes:
            notes_json, notes_src = cached_notes, "cached"
        elif not normalize_resume_notes(resume_notes):
            notes_json, notes_src = "", "none"
        else:
            assert llm is not None
            notes_json, notes_src = (
                futures["notes"].result()
                if "notes" in futures
                else _compress_notes(resume_notes, position=pos, client=llm)
            )
            store.save_text_artifact(session_id, ARTIFACT_NOTES, notes_json)
    finally:
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=False)

    logger.info(
        with_ctx(
            "分析上下文就绪 resume=%s/%s jd=%s/%s notes=%s/%s",
            session_id=session_id,
        ),
        resume_src,
        len(resume_json),
        jd_src,
        len(jd_json),
        notes_src,
        len(notes_json),
    )
    return AnalysisContextPack(
        resume_json=resume_json,
        job_description=jd_json,
        resume_notes=notes_json,
        resume_source=resume_src,
        jd_source=jd_src,
        notes_source=notes_src,
    )


async def load_or_build_analysis_context_async(
    store: SessionStore,
    session_id: str,
    *,
    resume_summary: Optional[ResumeSummary],
    job_description: str = "",
    resume_notes: str = "",
    position: str = "待确认",
    force: bool = False,
    client: Optional[LLMClient] = None,
) -> AnalysisContextPack:
    """在线程中并行构建上下文，保持分析事件循环可响应。"""
    return await asyncio.to_thread(
        load_or_build_analysis_context,
        store,
        session_id,
        resume_summary=resume_summary,
        job_description=job_description,
        resume_notes=resume_notes,
        position=position,
        force=force,
        client=client,
        parallel=True,
    )


def format_compressed_notes_block(notes_json: str) -> str:
    """将压缩后的注释 JSON 嵌入提示词。"""
    text = (notes_json or "").strip()
    if not text:
        return ""
    return (
        "\n【简历注释（语义压缩）】\n"
        "以下为用户注释的压缩要点，须优先参考并与简历交叉印证。\n"
        f"{text}\n"
    )
