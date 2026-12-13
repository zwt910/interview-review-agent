"""识别同一面试原稿产生的不同复盘版本。"""

import hashlib
import unicodedata

from src.storage.session_store import SessionStore


def interview_fingerprint(store: SessionStore, session_id: str) -> str | None:
    """只用原始对话识别同场。缺少原稿时无法判断，不使用题目或简历代替。"""
    try:
        raw = (store.artifacts_dir(session_id) / "dialogue_raw.txt").read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    normalized = " ".join(unicodedata.normalize("NFKC", raw).split())
    if not normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
