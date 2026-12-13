"""Local resume uploads, independent of individual review sessions."""

import json
import re
from datetime import datetime
from pathlib import Path
from threading import RLock
from uuid import uuid4

from src.models.session import SessionStatus
from src.storage.session_store import SessionStore

RESUME_SUFFIXES = {".pdf", ".docx"}
_lock = RLock()


class ResumeFileHistory:
    def __init__(self, sessions: SessionStore):
        self.sessions = sessions
        self.root = sessions.root.parent / "resume_files"
        self.index = self.root / "index.json"

    def _write_index(self, items: list[dict]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.root / f".{uuid4().hex}.tmp"
        try:
            temporary.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self.index)
        finally:
            temporary.unlink(missing_ok=True)

    def _items(self, *, exclude_id: str = "") -> list[dict]:
        if self.index.exists():
            return json.loads(self.index.read_text(encoding="utf-8"))
        for meta in sorted(
            self.sessions.list_sessions(limit=None), key=lambda item: item.created_at, reverse=True,
        ):
            filename = meta.resume_filename
            if (
                meta.session_id == exclude_id
                or meta.kind != "review"
                or meta.status != SessionStatus.COMPLETED
                or not meta.has_resume
                or not filename
            ):
                continue
            suffix = Path(filename).suffix.lower()
            if suffix not in RESUME_SUFFIXES:
                continue
            try:
                data = (self.sessions.uploads_dir(meta.session_id) / f"resume{suffix}").read_bytes()
            except OSError:
                continue
            if data:
                return self._add([], filename, data, meta.created_at)
        self._write_index([])
        return []

    def _add(self, items: list[dict], filename: str, data: bytes, saved_at: str) -> list[dict]:
        item = {"id": uuid4().hex, "filename": filename, "saved_at": saved_at}
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / item["id"]
        try:
            path.write_bytes(data)
            items = [item, *items]
            self._write_index(items)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return items

    def add(self, filename: str, data: bytes, session_id: str) -> None:
        with _lock:
            # A new upload can be the first request after upgrade. Its session has
            # already been written, so exclude that snapshot from initialization.
            items = self._items(exclude_id=session_id)
            self._add(items, filename, data, datetime.now().isoformat(timespec="seconds"))

    def list_items(self) -> dict:
        with _lock:
            items = self._items()
            return {
                "default_id": items[0]["id"] if items else None,
                "items": [{**item, "available": self._available(item["id"])} for item in items],
            }

    def _available(self, item_id: str) -> bool:
        path = self.root / item_id
        try:
            with path.open("rb") as stream:
                return bool(stream.read(1))
        except OSError:
            return False

    def read(self, item_id: str) -> tuple[bytes, str]:
        if not re.fullmatch(r"[0-9a-f]{32}", item_id):
            raise FileNotFoundError(item_id)
        with _lock:
            item = next((row for row in self._items() if row["id"] == item_id), None)
            if item is None:
                raise FileNotFoundError(item_id)
            data = (self.root / item_id).read_bytes()
            if not data:
                raise FileNotFoundError(item_id)
            return data, item["filename"]

    def delete(self, item_id: str) -> bool:
        if not re.fullmatch(r"[0-9a-f]{32}", item_id):
            return False
        with _lock:
            items = self._items()
            remaining = [item for item in items if item["id"] != item_id]
            if len(remaining) == len(items):
                return False
            path = self.root / item_id
            staged = self.root / f".{uuid4().hex}.deleted"
            try:
                path.replace(staged)
            except FileNotFoundError:
                pass
            try:
                self._write_index(remaining)
            except OSError:
                if staged.exists():
                    staged.replace(path)
                raise
            staged.unlink(missing_ok=True)
            return True
