"""Local client for the hosted licensing API."""
from __future__ import annotations

import hashlib
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request

from config.paths import get_project_root, get_resource_root
from src.models.activation import CodeRequest
from src.models.offline_license import verify_license

router = APIRouter(prefix="/api/activation")


def activation_config(filename: str, env_var: str) -> str:
    if getattr(sys, "frozen", False):
        root = get_resource_root() if sys.platform == "darwin" else get_project_root()
        config = root / "config" / filename
        return config.read_text(encoding="utf-8").strip() if config.is_file() else ""
    return os.getenv(env_var, "").strip()


def service_url() -> str:
    return activation_config("activation-url.txt", "INTERVIEW_ACTIVATION_URL")


def public_key() -> str:
    return activation_config("activation-public-key.txt", "INTERVIEW_ACTIVATION_PUBLIC_KEY")


def is_required() -> bool:
    return bool(getattr(sys, "frozen", False) or service_url())


def device_id() -> str:
    if sys.platform == "win32":
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
            access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            machine_id = winreg.QueryValueEx(key, "MachineGuid")[0]
    elif sys.platform == "darwin":
        try:
            payload = subprocess.check_output(
                ["/usr/sbin/ioreg", "-ar", "-c", "IOPlatformExpertDevice"], timeout=5,
            )
            machine_id = str(plistlib.loads(payload)[0].get("IOPlatformUUID") or "")
        except (subprocess.SubprocessError, plistlib.InvalidFileException, IndexError, AttributeError, TypeError) as error:
            raise OSError("Unable to read macOS machine identity") from error
    else:
        machine_id = Path("/etc/machine-id").read_text(encoding="ascii")
    machine_id = machine_id.strip().lower()
    if not machine_id:
        raise OSError("Missing machine identity")
    return hashlib.sha256(f"InterviewReview:{machine_id}".encode()).hexdigest()


def credential_path() -> Path:
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        return get_project_root() / "activation-token"
    if sys.platform == "win32":
        root = Path(os.environ["LOCALAPPDATA"])
    else:
        root = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return root / "InterviewReview" / "activation-token"


def save_token(token: str) -> None:
    path = credential_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="ascii", dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(token)
            file.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def validate_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if request.headers.get("sec-fetch-site") == "cross-site" or (
        origin and origin != str(request.base_url).rstrip("/")
    ):
        raise HTTPException(403, "请从面试复盘助手界面管理授权。")


async def send(path: str, payload: dict) -> dict:
    url = service_url()
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise HTTPException(503, "授权服务地址无效，请联系销售方。") from None
    if not parsed.hostname or parsed.username or parsed.query or parsed.fragment or (
        parsed.scheme != "https"
        and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
                 and not getattr(sys, "frozen", False))
    ):
        raise HTTPException(503, "授权服务尚未配置，请联系销售方。")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(url.rstrip("/") + path, json=payload)
        data = response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "暂时无法连接授权服务，请检查网络后重试。") from None
    if isinstance(data, dict) and response.status_code in {403, 409, 429, 503} and isinstance(data.get("detail"), str):
        raise HTTPException(response.status_code, data["detail"])
    if not response.is_success or not isinstance(data, dict):
        raise HTTPException(503, "授权服务暂时不可用，请稍后重试。")
    return data


def current_device() -> str:
    try:
        return device_id()
    except OSError:
        raise HTTPException(503, "无法读取本机设备标识，请检查系统环境。") from None


async def active_status() -> dict:
    token_file = credential_path()
    if not token_file.is_file():
        raise HTTPException(403, "请输入激活码，激活当前设备后再使用 AI 功能。")
    try:
        token = token_file.read_text(encoding="ascii")
    except (OSError, UnicodeError):
        raise HTTPException(403, "本机授权无法读取，请重新输入激活码。") from None
    if re.fullmatch(r"[0-9a-f]{64}", token):
        raise HTTPException(403, "请用原激活码升级为永久授权。同一设备不会重复占用名额。")
    if not verify_license(public_key(), token, current_device()):
        raise HTTPException(403, "本机授权无法验证，请重新输入激活码。")
    return {"active": True}


async def require_activation() -> None:
    if not is_required():
        return
    try:
        await active_status()
    except HTTPException as exc:
        raise HTTPException(exc.status_code, exc.detail, {"X-Activation-Required": "1"}) from exc


@router.get("")
async def status(request: Request):
    validate_origin(request)
    if not is_required():
        return {"required": False}
    try:
        return {"required": True, **await active_status()}
    except HTTPException as exc:
        return {"required": True, "active": False, "message": exc.detail}


@router.post("")
async def activate(request: Request, body: CodeRequest):
    validate_origin(request)
    key = public_key()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", key):
        raise HTTPException(503, "应用尚未配置授权公钥，请联系销售方。")
    device = current_device()
    result = await send("/activate", {"code": body.code, "device": device, "offline": True})
    token = result.get("license")
    if (
        result.get("active") is not True
        or type(result.get("used")) is not int
        or result["used"] not in (1, 2)
        or not isinstance(token, str)
        or not verify_license(key, token, device)
    ):
        raise HTTPException(503, "授权服务未返回可用凭证，请重试。")
    try:
        save_token(token)
    except OSError:
        raise HTTPException(503, "无法保存本机授权，请在本机重试。重复激活不会增加设备名额。") from None
    return {"active": True, "used": result["used"]}
