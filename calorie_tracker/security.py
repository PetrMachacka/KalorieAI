"""Password hashing, API key encryption (Fernet), and signed session tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

SESSION_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days
_FALLBACK_SECRET_PATH = Path("data/.app_secret")


def _get_master_secret() -> bytes:
    """Return a stable master secret for signing sessions and encrypting user API keys."""
    for env_name in ("APP_SECRET", "APP_PASSWORD"):
        val = os.getenv(env_name, "").strip()
        if val:
            return val.encode("utf-8")

    # Local dev fallback: persist a random secret in data/.app_secret so restarts keep working
    _FALLBACK_SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    if _FALLBACK_SECRET_PATH.is_file():
        saved = _FALLBACK_SECRET_PATH.read_text(encoding="utf-8").strip()
        if saved:
            return saved.encode("utf-8")

    generated = secrets.token_urlsafe(32)
    _FALLBACK_SECRET_PATH.write_text(generated, encoding="utf-8")
    return generated.encode("utf-8")


def _get_fernet() -> Fernet:
    key_bytes = hashlib.sha256(_get_master_secret()).digest()
    return Fernet(base64.urlsafe_b64encode(key_bytes))


# --- Password hashing (stdlib scrypt) ---


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, salt_hex, hash_hex = stored_hash.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


# --- API key encryption ---


def encrypt_api_key(api_key: str) -> str:
    return _get_fernet().encrypt(api_key.strip().encode("utf-8")).decode("ascii")


def decrypt_api_key(encrypted: Optional[str]) -> Optional[str]:
    if not encrypted:
        return None
    try:
        return _get_fernet().decrypt(encrypted.encode("ascii")).decode("utf-8")
    except InvalidToken:
        return None


def mask_api_key(api_key: Optional[str]) -> Optional[str]:
    if not api_key:
        return None
    clean = api_key.strip()
    if len(clean) <= 6:
        return "••••"
    return f"••••{clean[-4:]}"


# --- Signed session tokens (cookie + Bearer) ---


def create_session_token(user_id: int) -> str:
    exp = int(time.time()) + SESSION_TTL_SECONDS
    payload = f"{user_id}:{exp}"
    sig = hmac.new(_get_master_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def verify_session_token(token: Optional[str]) -> Optional[int]:
    if not token:
        return None
    try:
        user_id_str, exp_str, sig = token.split(":", 2)
        user_id = int(user_id_str)
        exp = int(exp_str)
        if exp < int(time.time()):
            return None
        payload = f"{user_id}:{exp}"
        expected_sig = hmac.new(_get_master_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        return user_id
    except Exception:
        return None
