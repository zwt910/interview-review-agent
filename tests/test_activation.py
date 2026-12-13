import io
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from src import activation_server
from src.api import activation, prep_routes
from src.api.app import app as desktop_app
from src.models.schemas import PrepState
from src.services.interview_prep import InterviewPrepService
from src.storage.session_store import SessionStore

TEST_CODE = "Review-A_J2nX9qaB"


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTIVATION_DB", str(tmp_path / "test.sqlite3"))
    monkeypatch.setenv("ACTIVATION_SECRET", "test-secret-" * 4)
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("ACTIVATION_PRIVATE_KEY", key.private_bytes_raw().hex())
    monkeypatch.setenv("INTERVIEW_ACTIVATION_PUBLIC_KEY", key.public_key().public_bytes_raw().hex())
    activation_server.issue_code(TEST_CODE)
    return TestClient(activation_server.app)


def test_private_issuer_cli_registers_code_once(hosted, monkeypatch):
    code = "Issued-test-code-123"
    monkeypatch.setattr(sys, "argv", ["activation_server", "issue", "--stdin"])
    for _ in range(2):
        monkeypatch.setattr(sys, "stdin", io.StringIO(code + "\n"))
        activation_server.main()
    with activation_server.database() as db:
        assert db.execute("SELECT count(*) FROM codes").fetchone()[0] == 2
    assert hosted.post("/activate", json={"device": "a" * 64, "code": code}).status_code == 200


def activate(client, device, code=TEST_CODE):
    return client.post("/activate", json={"code": code, "device": device})


def test_only_registered_codes_activate_and_reissuing_preserves_bindings(hosted):
    assert activate(hosted, "a" * 64, "Unissued-43b202").status_code == 403
    first = activate(hosted, "a" * 64, f" {TEST_CODE} ").json()
    assert first["used"] == 1
    with pytest.raises(activation_server.sqlite3.IntegrityError):
        activation_server.issue_code(TEST_CODE)
    second = activate(hosted, "b" * 64).json()
    assert second["used"] == 2
    assert activate(hosted, "c" * 64).status_code == 409
    assert hosted.post("/status", json={"device": "a" * 64, "token": first["token"]}).json()["used"] == 2
    assert hosted.post("/status", json={"device": "c" * 64, "token": first["token"]}).status_code == 403
    repeated = activate(hosted, "a" * 64).json()
    assert repeated["used"] == 2
    assert repeated["token"] == first["token"]


def test_only_one_device_wins_last_slot(hosted):
    assert activate(hosted, "a" * 64).status_code == 200
    with ThreadPoolExecutor(2) as pool:
        statuses = pool.map(lambda device: activate(hosted, device).status_code, ["b" * 64, "c" * 64])
        assert sorted(statuses) == [200, 409]


def test_offline_credential_preserves_old_binding(hosted, monkeypatch):
    device = "a" * 64
    legacy = activate(hosted, device).json()["token"]
    request = {"code": TEST_CODE, "device": device, "offline": True}
    result = hosted.post("/activate", json=request).json()
    assert result["used"] == 1
    assert result["license"] == hosted.post("/activate", json=request).json()["license"]
    assert hosted.post("/status", json={"token": legacy, "device": device}).json()["used"] == 1

    monkeypatch.delenv("ACTIVATION_PRIVATE_KEY")
    request["device"] = "b" * 64
    assert hosted.post("/activate", json=request).status_code == 503
    assert hosted.post("/status", json={"token": legacy, "device": device}).json()["used"] == 1


def test_local_paid_routes_require_activation_but_history_does_not(tmp_path, monkeypatch, hosted):
    monkeypatch.setenv("INTERVIEW_ACTIVATION_URL", "http://127.0.0.1:8012")
    monkeypatch.setattr(activation, "credential_path", lambda: tmp_path / "token")
    monkeypatch.setattr(activation, "device_id", lambda: "a" * 64)

    async def send(path, payload):
        response = hosted.post(path, json=payload)
        if not response.is_success:
            raise activation.HTTPException(response.status_code, response.json()["detail"])
        return response.json()

    monkeypatch.setattr(activation, "send", send)
    client = TestClient(desktop_app)
    paid = "/api/v1/sessions/missing/prep/confirm"
    assert not client.get("/api/activation").json()["active"]
    assert client.post(paid, json={}).headers["X-Activation-Required"] == "1"
    assert client.get("/api/v1/sessions").status_code == 200
    store = SessionStore(root=tmp_path / "sessions")
    saved = store.create(position="测试岗位", resume_filename="sample.pdf", kind="prep")
    store.save_prep_state(saved.session_id, PrepState())
    monkeypatch.setattr(prep_routes, "InterviewPrepService", lambda: InterviewPrepService(store))
    report = client.get(f"/api/v1/sessions/{saved.session_id}/prep/export")
    assert report.status_code == 200
    assert "测试岗位" in report.text

    def fail_to_save(_):
        raise OSError("temporary disk failure")

    payload = {"code": TEST_CODE}
    with monkeypatch.context() as failed:
        failed.setattr(activation, "save_token", fail_to_save)
        assert client.post("/api/activation", json=payload).status_code == 503
        assert not client.get("/api/activation").json()["active"]

    result = client.post("/api/activation", json=payload)
    assert result.status_code == 200 and result.json() == {"active": True, "used": 1}

    async def unavailable(*args):
        pytest.fail("Local authorization contacted the seller after activation")

    monkeypatch.setattr(activation, "send", unavailable)
    client = TestClient(desktop_app)
    assert client.get("/api/activation").json()["active"]
    assert "X-Activation-Required" not in client.post(paid, json={}).headers
    assert TEST_CODE not in (tmp_path / "token").read_text()
    assert activate(hosted, "b" * 64).json()["used"] == 2
    assert activate(hosted, "c" * 64).status_code == 409

    with monkeypatch.context() as other_device:
        other_device.setattr(activation, "device_id", lambda: "b" * 64)
        assert not client.get("/api/activation").json()["active"]
    token_path = tmp_path / "token"
    valid_token = token_path.read_text()
    replacement = "1" if valid_token[-1] == "0" else "0"
    token_path.write_text(valid_token[:-1] + replacement)
    assert not client.get("/api/activation").json()["active"]
    token_path.write_text(activate(hosted, "a" * 64).json()["token"])
    status = client.get("/api/activation").json()
    assert not status["active"] and "升级为永久授权" in status["message"]
