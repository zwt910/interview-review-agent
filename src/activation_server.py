"""Hosted activation service. Run via uvicorn src.activation_server:app."""
from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from getpass import getpass
from pathlib import Path
from typing import Annotated
import re

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, StringConstraints, ValidationError

from src.models.activation import CodeRequest
from src.models.offline_license import sign_license

app = FastAPI(title="面试复盘助手授权服务", openapi_url=None)

DeviceId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Token = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class ActivateRequest(CodeRequest):
    device: DeviceId
    offline: bool = False


class StatusRequest(BaseModel):
    device: DeviceId
    token: Token


def keyed_digest(purpose: str, value: str) -> str:
    secret = os.environ.get("ACTIVATION_SECRET", "")
    if len(secret) < 32:
        raise HTTPException(503, "授权服务尚未配置签发密钥。")
    return hmac.digest(secret.encode(), f"{purpose}:{value}".encode(), "sha256").hex()


@contextmanager
def database():
    path = Path(os.environ.get("ACTIVATION_DB", "activation-codes.sqlite3"))
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS codes (
                digest TEXT PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS bindings (
                code TEXT NOT NULL, device TEXT NOT NULL, token_digest TEXT NOT NULL,
                PRIMARY KEY (code, device)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS bindings_token ON bindings(token_digest);
        """)
        yield db


def issue_code(value: str) -> None:
    code = CodeRequest(code=value).code
    with database() as db:
        db.execute("INSERT INTO codes(digest) VALUES (?)", (keyed_digest("code", code),))


def count_devices(db: sqlite3.Connection, code: str) -> int:
    return db.execute("SELECT count(*) FROM bindings WHERE code = ?", (code,)).fetchone()[0]


@app.post("/activate")
def activate(body: ActivateRequest):
    code = keyed_digest("code", body.code)
    license_value = None
    if body.offline:
        private_key = os.getenv("ACTIVATION_PRIVATE_KEY", "")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", private_key):
            raise HTTPException(503, "授权服务尚未配置永久授权，请联系销售方。")
        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_key))
        license_value = sign_license(key, body.device)
    token = keyed_digest("token", f"{code}:{body.device}")
    token_digest = hashlib.sha256(token.encode()).hexdigest()
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM codes WHERE digest = ?", (code,)).fetchone() is None:
            raise HTTPException(403, "激活码无效，请检查后重试。")
        existing = db.execute(
            "SELECT 1 FROM bindings WHERE code = ? AND device = ?", (code, body.device)
        ).fetchone()
        count = count_devices(db, code)
        if not existing:
            if count >= 2:
                raise HTTPException(409, "此激活码已累计绑定 2 台设备，无法激活本机。")
            db.execute("INSERT INTO bindings VALUES (?, ?, ?)", (code, body.device, token_digest))
            count += 1
        response = {"active": True, "used": count}
        if license_value is not None:
            return {**response, "license": license_value}
        return {**response, "token": token}


@app.post("/status")
def status(body: StatusRequest):
    with database() as db:
        record = db.execute(
            "SELECT code FROM bindings WHERE device = ? AND token_digest = ?",
            (body.device, hashlib.sha256(body.token.encode()).hexdigest()),
        ).fetchone()
        if record is None:
            raise HTTPException(403, "本机授权无法验证，请重新输入激活码。")
        return {"active": True, "used": count_devices(db, record[0])}


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["issue"])
    parser.add_argument("--stdin", action="store_true", help="从标准输入读取激活码，供发码工具调用")
    args = parser.parse_args()
    try:
        if args.stdin:
            value = sys.stdin.read(103)
            if len(value.rstrip("\r\n")) > 100:
                parser.exit(1, "激活码长度不能超过 100 位。\n")
        else:
            value = getpass("请输入要登记的激活码：")
        issue_code(value)
    except ValidationError:
        parser.exit(1, "激活码需为 8–100 位英文字母、数字、连字符或下划线。\n")
    except sqlite3.IntegrityError:
        if args.stdin:
            print("该码已登记，可继续使用。")
            return
        parser.exit(1, "该激活码已登记，原授权保持有效。\n")
    except HTTPException as exc:
        parser.exit(1, f"{exc.detail}\n")
    print("激活码登记成功。")


if __name__ == "__main__":
    main()
