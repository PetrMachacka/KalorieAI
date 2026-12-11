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
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # Excludes ambiguous 0/O/1/I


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


# --- One-time Recovery Key (60-bit entropy, stored as scrypt hash) ---


def generate_recovery_key() -> str:
    """Generate a human-friendly recovery key like KAI-XXXX-XXXX-XXXX."""
    groups = ["".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(4)) for _ in range(3)]
    return f"KAI-{'-'.join(groups)}"


def normalize_recovery_key(raw: str) -> str:
    """Normalize whitespace, dashes, and case so pasted or manually typed keys match reliably."""
    cleaned = "".join(ch for ch in (raw or "").upper() if ch.isalnum())
    if cleaned.startswith("KAI") and len(cleaned) == 15:
        return f"KAI-{cleaned[3:7]}-{cleaned[7:11]}-{cleaned[11:15]}"
    if len(cleaned) == 12:
        return f"KAI-{cleaned[0:4]}-{cleaned[4:8]}-{cleaned[8:12]}"
    return cleaned


def hash_recovery_key(recovery_key: str) -> str:
    return hash_password(normalize_recovery_key(recovery_key))


def verify_recovery_key(raw_input: str, stored_hash: Optional[str]) -> bool:
    if not raw_input or not stored_hash:
        return False
    normalized = normalize_recovery_key(raw_input)
    if len(normalized) < 12:
        return False
    return verify_password(normalized, stored_hash)


# --- Short-lived Admin Temp Reset Code (40-bit entropy, 15 min TTL, single-use) ---


def generate_temp_reset_code() -> str:
    """Generate a short-lived admin reset code like TMP-XXXX-XXXX."""
    groups = ["".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(4)) for _ in range(2)]
    return f"TMP-{'-'.join(groups)}"


def normalize_temp_reset_code(raw: str) -> str:
    """Normalize whitespace, dashes, and case for TMP-XXXX-XXXX codes."""
    cleaned = "".join(ch for ch in (raw or "").upper() if ch.isalnum())
    if cleaned.startswith("TMP") and len(cleaned) == 11:
        return f"TMP-{cleaned[3:7]}-{cleaned[7:11]}"
    if len(cleaned) == 8:
        return f"TMP-{cleaned[0:4]}-{cleaned[4:8]}"
    return cleaned


def hash_temp_reset_code(code: str) -> str:
    return hash_password(normalize_temp_reset_code(code))


def verify_temp_reset_code(raw_input: str, stored_hash: Optional[str]) -> bool:
    if not raw_input or not stored_hash:
        return False
    normalized = normalize_temp_reset_code(raw_input)
    if len(normalized) < 11:
        return False
    return verify_password(normalized, stored_hash)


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
