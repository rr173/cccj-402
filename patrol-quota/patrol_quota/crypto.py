"""规范编码、哈希与 HMAC 签名（标准库实现，演示用身份/完整性机制）。"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any


def canonical(obj: Any) -> str:
    """确定性 JSON 编码：键排序、无空白、中文不转义。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def generate_key() -> bytes:
    return secrets.token_bytes(32)


def key_to_hex(key: bytes) -> str:
    return key.hex()


def key_from_hex(text: str) -> bytes:
    return bytes.fromhex(text.strip())


def sign(key: bytes, data: str) -> str:
    return hmac.new(key, data.encode("utf-8"), hashlib.sha256).hexdigest()


def verify(key: bytes, data: str, signature: str) -> bool:
    if not signature:
        return False
    return hmac.compare_digest(sign(key, data), signature)


def sign_payload(key: bytes, payload: dict[str, Any]) -> str:
    """对消息/操作载荷签名（载荷中的 sig 字段不参与）。"""
    body = {k: v for k, v in payload.items() if k != "sig"}
    return sign(key, canonical(body))


def verify_payload(key: bytes, payload: dict[str, Any]) -> bool:
    sig = payload.get("sig")
    if not isinstance(sig, str):
        return False
    body = {k: v for k, v in payload.items() if k != "sig"}
    return verify(key, canonical(body), sig)


def short(value: str, n: int = 12) -> str:
    return value[:n]
