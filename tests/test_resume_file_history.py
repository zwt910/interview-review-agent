from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import routes
from src.models.session import SessionStatus
from src.storage.resume_file_history import ResumeFileHistory
from src.storage.session_store import SessionStore


def test_legacy_resume_history_initializes_once_and_preserves_snapshot(tmp_path):
    sessions = SessionStore(tmp_path / "sessions")
    legacy = sessions.create(resume_filename="旧简历.pdf")
    sessions.update_meta_fields(legacy.session_id, status=SessionStatus.COMPLETED, created_at="2026-01-01T09:15:00")
    path = sessions.save_upload(legacy.session_id, filename="旧简历.pdf", data=b"old", kind="resume")
    sessions.create(resume_filename="已缺失.pdf")
    history = ResumeFileHistory(sessions)
    listing = history.list_items()
    selected = listing["default_id"]
    assert listing["items"] == [{
        "id": selected, "filename": "旧简历.pdf", "saved_at": "2026-01-01T09:15:00", "available": True,
    }]
    assert history.read(selected) == (b"old", "旧简历.pdf")
    assert history.delete(selected)
    assert ResumeFileHistory(sessions).list_items() == {"default_id": None, "items": []}
    assert path.read_bytes() == b"old"


def test_wizard_resume_history_changes_only_on_new_successful_upload(tmp_path, monkeypatch):
    sessions = SessionStore(tmp_path / "sessions")
    received = []

    class Wizard:
        store = sessions

        def start(self, **inputs):
            if inputs["dialogue_bytes"] == b"bad":
                raise ValueError("文稿不可读")
            received.append((inputs["resume_bytes"], inputs["resume_filename"]))
            meta = sessions.create(resume_filename=inputs["resume_filename"])
            return {"session_id": meta.session_id}

    monkeypatch.setattr(routes, "get_session_store", lambda: sessions)
    monkeypatch.setattr(routes, "ParseWizard", Wizard)
    monkeypatch.setattr(routes, "_require_api_key_configured", lambda: None)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_activation] = lambda: None
    with TestClient(app) as client:
        url = "/api/v1/resume-files/history"

        def submit(data=None, resume=None, dialogue=b"ok"):
            files = {"dialogue": ("面试.docx", dialogue)}
            if resume:
                files["resume"] = resume
            return client.post("/api/v1/sessions/wizard/start", data={"position": "产品经理", **(data or {})}, files=files)

        assert submit(resume=("v1.pdf", b"first")).status_code == 200
        first = client.get(url).json()["default_id"]
        assert submit(resume=("v2.docx", b"second")).status_code == 200
        second = client.get(url).json()["default_id"]
        assert first != second
        assert submit({"resume_history_id": first}).status_code == 200
        assert received[-1] == (b"first", "v1.pdf")
        assert submit().status_code == 200
        assert not received[-1][0]
        assert submit(resume=("bad.pdf", b"broken"), dialogue=b"bad").status_code == 422
        assert submit({"resume_history_id": first}, resume=("v3.pdf", b"third")).status_code == 400
        assert client.get(url).json()["default_id"] == second
        history = ResumeFileHistory(sessions)
        (history.root / second).unlink()
        listing = client.get(url).json()
        assert listing["default_id"] == second
        assert listing["items"][0]["available"] is False
        assert submit({"resume_history_id": second}).status_code == 409
        assert submit({"resume_history_id": "../index.json"}).status_code == 409
        assert client.delete(f"{url}/{second}").status_code == 200
        assert client.get(url).json()["default_id"] == first
