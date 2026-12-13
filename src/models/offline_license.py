"""Device-bound authorization for Interview Review."""
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


def _message(device: str) -> bytes:
    return f"InterviewReview:permanent-license:v1:{device}".encode("ascii")


def sign_license(key: Ed25519PrivateKey, device: str) -> str:
    return "v1." + key.sign(_message(device)).hex()


def verify_license(public_key: str, credential: str, device: str) -> bool:
    if not re.fullmatch(r"[0-9a-fA-F]{64}", public_key):
        return False
    if not re.fullmatch(r"v1\.[0-9a-f]{128}", credential):
        return False
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
    try:
        key.verify(bytes.fromhex(credential[3:]), _message(device))
    except InvalidSignature:
        return False
    return True
