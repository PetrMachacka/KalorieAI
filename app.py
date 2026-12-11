"""FastAPI backend for the multi-user BYOK Gemini Calorie Tracker web app (PWA)."""

from __future__ import annotations

import asyncio
import csv
import hmac
import io
import json
import logging
import os
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from calorie_tracker import CalorieDB, FoodItem, MealAnalyzer, MealLog, UserGoals
from calorie_tracker.analyzer import (
    ALLOWED_ACCURATE_MODELS,
    DEFAULT_MODEL,
    clear_model_cooldowns,
    format_user_error,
)
from calorie_tracker.barcode import fetch_off_product, normalize_barcode
from calorie_tracker.schemas import MealType
from calorie_tracker.security import (
    SESSION_TTL_SECONDS,
    create_session_token,
    decrypt_api_key,
    encrypt_api_key,
    generate_recovery_key,
    generate_temp_reset_code,
    hash_password,
    hash_recovery_key,
    hash_temp_reset_code,
    mask_api_key,
    verify_password,
    verify_recovery_key,
    verify_session_token,
    verify_temp_reset_code,
)

load_dotenv(override=True)
logger = logging.getLogger("uvicorn.error")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="Kalorie AI", version="0.3.0")
db = CalorieDB(os.getenv("CALORIE_DB_PATH", str(BASE_DIR / "data" / "calories.db")))

# CORS (ready for future Capacitor / iOS / Android native clients)
_cors_raw = os.getenv("CORS_ORIGINS", "").strip()
if _cors_raw:
    _cors_origins = [o.strip() for o in _cors_raw.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

SESSION_COOKIE_NAME = "kalorie_session"
_RESET_ATTEMPTS: dict[str, list[float]] = {}
_RESET_WINDOW_SECONDS = 600.0
_RESET_MAX_ATTEMPTS = 5


def _check_reset_rate_limit(request: Request, username: str) -> None:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    client_ip = forwarded or (request.client.host if request.client else "unknown")
    bucket_key = f"{client_ip}:{username.strip().lower()}"
    now = time.monotonic()
    recent = [ts for ts in _RESET_ATTEMPTS.get(bucket_key, []) if now - ts < _RESET_WINDOW_SECONDS]
    if len(recent) >= _RESET_MAX_ATTEMPTS:
        _RESET_ATTEMPTS[bucket_key] = recent
        raise HTTPException(
            status_code=429,
            detail="Příliš mnoho neúspěšných pokusů o obnovení hesla. Zkus to prosím za 10 minut.",
        )
    _RESET_ATTEMPTS[bucket_key] = recent


def _record_reset_failure(request: Request, username: str) -> None:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    client_ip = forwarded or (request.client.host if request.client else "unknown")
    bucket_key = f"{client_ip}:{username.strip().lower()}"
    now = time.monotonic()
    recent = [ts for ts in _RESET_ATTEMPTS.get(bucket_key, []) if now - ts < _RESET_WINDOW_SECONDS]
    recent.append(now)
    if len(_RESET_ATTEMPTS) > 1000:
        _RESET_ATTEMPTS.clear()
    _RESET_ATTEMPTS[bucket_key] = recent


def _get_invite_code() -> str:
    return os.getenv("INVITE_CODE", "").strip()


def _get_env_gemini_key() -> Optional[str]:
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key or key == "your_api_key_here":
        return None
    return key


def _resolve_user_api_key(user: dict[str, Any]) -> tuple[Optional[str], str]:
    """Return (api_key, source) where source is 'user', 'server_fallback', or 'none'."""
    own_key = decrypt_api_key(user.get("gemini_api_key_enc"))
    if own_key:
        return own_key, "user"
    # Convenience fallback only for the very first/admin user if GEMINI_API_KEY is configured on server
    if user["id"] == 1:
        env_key = _get_env_gemini_key()
        if env_key:
            return env_key, "server_fallback"
    return None, "none"


def _get_user_accurate_model(user: dict[str, Any]) -> str:
    raw_model = user.get("accurate_model") or DEFAULT_MODEL
    return raw_model if raw_model in ALLOWED_ACCURATE_MODELS else DEFAULT_MODEL


def _public_user(user: dict[str, Any]) -> dict[str, Any]:
    api_key, source = _resolve_user_api_key(user)
    safe_model = _get_user_accurate_model(user)
    return {
        "id": user["id"],
        "username": user["username"],
        "has_api_key": bool(api_key),
        "has_recovery_key": bool(user.get("recovery_key_hash")),
        "api_key_source": source,
        "api_key_hint": mask_api_key(api_key) if source == "user" else ("server .env" if source == "server_fallback" else None),
        "accurate_model": safe_model,
        "water_goal_ml": int(user.get("water_goal_ml") or 2500),
        "supplements": user.get("supplements") or [],
        "tdee_profile": user.get("tdee_profile"),
    }


def _get_analyzer_for_user(user: dict[str, Any]) -> MealAnalyzer:
    api_key, _ = _resolve_user_api_key(user)
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="Nemáš nastavený vlastní Gemini API klíč. Přidej si ho v záložce Profil.",
        )
    # MealAnalyzer is stateless and lightweight; instantiate per request to guarantee zero shared client state.
    return MealAnalyzer(api_key=api_key)


def _extract_token(request: Request) -> Optional[str]:
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    return cookie_token or None


def _get_optional_user(request: Request) -> Optional[dict[str, Any]]:
    token = _extract_token(request)
    user_id = verify_session_token(token)
    if not user_id:
        return None
    return db.get_user_by_id(user_id)


def require_user(request: Request) -> dict[str, Any]:
    user = _get_optional_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Vyžadováno přihlášení.")
    return user


def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=SESSION_TTL_SECONDS,
    )


# --- Request models ---


class RegisterRequest(BaseModel):
    username: str = Field(min_length=2, max_length=40)
    password: str = Field(min_length=6, max_length=128)
    invite_code: Optional[str] = None
    gemini_api_key: Optional[str] = None


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=128)


class ResetPasswordRequest(BaseModel):
    username: str = Field(min_length=1, max_length=40)
    recovery_key: str = Field(min_length=6, max_length=64)
    new_password: str = Field(min_length=6, max_length=128)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=6, max_length=128)


class RegenerateRecoveryKeyRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)


class AdminTempResetRequest(BaseModel):
    username: str = Field(min_length=1, max_length=40)
    ttl_minutes: int = Field(default=15, ge=5, le=60)


class ApiKeyUpdateRequest(BaseModel):
    gemini_api_key: str = Field(default="")


class PreferencesUpdateRequest(BaseModel):
    accurate_model: Optional[str] = None
    water_goal_ml: Optional[int] = Field(default=None, ge=500, le=10000)
    supplements: Optional[list[str]] = None
    tdee_profile: Optional[dict[str, Any]] = None


class HabitsUpdateRequest(BaseModel):
    water_ml: Optional[int] = Field(default=None, ge=0, le=15000)
    water_delta_ml: Optional[int] = Field(default=None, ge=-5000, le=5000)
    toggle_supplement: Optional[str] = None
    checked: Optional[list[str]] = None
    day_mode: Optional[str] = None


class WeightLogRequest(BaseModel):
    weight_kg: float = Field(gt=20, lt=350)


class RefineRequest(BaseModel):
    interaction_id: str = Field(min_length=1)
    correction_text: str = Field(min_length=1)
    mode: str = Field(default="accurate")


class CreateMealRequest(BaseModel):
    logged_date: date
    meal_type: MealType
    meal_name: str = Field(min_length=1)
    items: list[FoodItem] = Field(min_length=1)
    assumptions: list[str] = Field(default_factory=list)
    notes: Optional[str] = None
    is_favorite: bool = False
    interaction_id: Optional[str] = None


class UpdateMealRequest(BaseModel):
    logged_date: Optional[date] = None
    meal_type: MealType
    meal_name: str = Field(min_length=1)
    items: list[FoodItem] = Field(min_length=1)
    assumptions: Optional[list[str]] = None
    notes: Optional[str] = None


class RelogMealRequest(BaseModel):
    target_date: date
    meal_type: Optional[MealType] = None


class UpdateBarcodeRequest(BaseModel):
    meal_name: str = Field(min_length=1)
    item: FoodItem


# --- Health & Auth endpoints ---


@app.get("/api/health")
def health_check():
    return {"status": "ok", "multi_user": True, "users": db.count_users()}


@app.get("/api/auth/status")
def auth_status(request: Request):
    user = _get_optional_user(request)
    return {
        "authenticated": bool(user),
        "user": _public_user(user) if user else None,
        "invite_required": bool(_get_invite_code()),
        "has_users": db.count_users() > 0,
    }


@app.post("/api/auth/register", status_code=201)
def register(payload: RegisterRequest, request: Request, response: Response):
    username = payload.username.strip()
    if len(username) < 2:
        raise HTTPException(status_code=400, detail="Uživatelské jméno musí mít alespoň 2 znaky.")

    invite_required = _get_invite_code()
    if invite_required:
        provided = (payload.invite_code or "").strip()
        if not provided or not hmac.compare_digest(
            provided.encode("utf-8"), invite_required.encode("utf-8")
        ):
            raise HTTPException(status_code=403, detail="Neplatný kód pozvánky.")

    enc_key = None
    if payload.gemini_api_key and payload.gemini_api_key.strip():
        enc_key = encrypt_api_key(payload.gemini_api_key.strip())

    recovery_key = generate_recovery_key()
    try:
        user = db.create_user(
            username=username,
            password_hash=hash_password(payload.password),
            gemini_api_key_enc=enc_key,
            recovery_key_hash=hash_recovery_key(recovery_key),
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Toto uživatelské jméno už existuje.") from exc

    token = create_session_token(user["id"])
    _set_session_cookie(response, request, token)
    return {
        "authenticated": True,
        "token": token,
        "user": _public_user(user),
        "recovery_key": recovery_key,
    }


@app.post("/api/auth/login")
def login(payload: LoginRequest, request: Request, response: Response):
    user = db.get_user_by_username(payload.username)
    if not user or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Nesprávné uživatelské jméno nebo heslo.")

    token = create_session_token(user["id"])
    _set_session_cookie(response, request, token)
    return {
        "authenticated": True,
        "token": token,
        "user": _public_user(user),
    }


@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE_NAME)
    return {"authenticated": False}


@app.post("/api/auth/reset-password")
def reset_password(payload: ResetPasswordRequest, request: Request, response: Response):
    _check_reset_rate_limit(request, payload.username)
    user = db.get_user_by_username(payload.username)

    valid_permanent = bool(user and verify_recovery_key(payload.recovery_key, user.get("recovery_key_hash")))
    valid_temp = False
    temp_expired = False

    if user and not valid_permanent and user.get("temp_reset_hash"):
        if verify_temp_reset_code(payload.recovery_key, user.get("temp_reset_hash")):
            exp_raw = user.get("temp_reset_expires_at")
            try:
                exp_dt = datetime.fromisoformat(exp_raw) if exp_raw else None
            except Exception:
                exp_dt = None
            if exp_dt is not None and exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt is not None and datetime.now(timezone.utc) <= exp_dt:
                valid_temp = True
            else:
                temp_expired = True

    if not user or (not valid_permanent and not valid_temp):
        _record_reset_failure(request, payload.username)
        if temp_expired:
            raise HTTPException(
                status_code=401,
                detail="Platnost jednorázového resetovacího kódu vypršela. Požádej správce o nový.",
            )
        raise HTTPException(
            status_code=401,
            detail="Neplatné uživatelské jméno nebo obnovovací kód.",
        )

    new_recovery_key = generate_recovery_key()
    updated = db.reset_password_with_recovery_key(
        user["id"],
        new_password_hash=hash_password(payload.new_password),
        new_recovery_key_hash=hash_recovery_key(new_recovery_key),
    )
    token = create_session_token(updated["id"])
    _set_session_cookie(response, request, token)
    return {
        "authenticated": True,
        "token": token,
        "user": _public_user(updated),
        "recovery_key": new_recovery_key,
        "used_temp_code": valid_temp,
    }


@app.post("/api/admin/temp-reset-code")
def admin_issue_temp_reset_code(payload: AdminTempResetRequest, request: Request):
    """Issue a short-lived (default 15 min) single-use reset code for a user, guarded by ADMIN_RESET_TOKEN."""
    admin_secret = os.getenv("ADMIN_RESET_TOKEN", "").strip()
    if not admin_secret:
        raise HTTPException(
            status_code=503,
            detail="Admin reset není na serveru povolen (nastav proměnnou prostředí ADMIN_RESET_TOKEN).",
        )
    provided = request.headers.get("x-admin-token", "").strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), admin_secret.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Neplatný admin token.")

    user = db.get_user_by_username(payload.username)
    if not user:
        raise HTTPException(status_code=404, detail="Uživatel nebyl nalezen.")

    temp_code = generate_temp_reset_code()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=payload.ttl_minutes)
    db.set_user_temp_reset_code(
        user["id"],
        temp_reset_hash=hash_temp_reset_code(temp_code),
        expires_at_iso=expires_at.isoformat(),
    )
    logger.info("Admin issued temp reset code for user=%s (ttl=%d min)", user["username"], payload.ttl_minutes)
    return {
        "username": user["username"],
        "temp_reset_code": temp_code,
        "expires_at": expires_at.isoformat(),
        "ttl_minutes": payload.ttl_minutes,
    }


@app.put("/api/account/password")
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    user: dict[str, Any] = Depends(require_user),
):
    if not verify_password(payload.current_password, user["password_hash"]):
        raise HTTPException(status_code=400, detail="Současné heslo není správné.")
    if payload.current_password == payload.new_password:
        raise HTTPException(status_code=400, detail="Nové heslo musí být jiné než současné.")

    db.set_user_password(user["id"], hash_password(payload.new_password))
    token = create_session_token(user["id"])
    _set_session_cookie(response, request, token)
    return {"ok": True}


@app.post("/api/account/recovery-key/regenerate")
def regenerate_recovery_key(
    payload: RegenerateRecoveryKeyRequest,
    user: dict[str, Any] = Depends(require_user),
):
    if not verify_password(payload.current_password, user["password_hash"]):
        raise HTTPException(status_code=400, detail="Současné heslo není správné.")

    new_recovery_key = generate_recovery_key()
    updated = db.set_user_recovery_key_hash(user["id"], hash_recovery_key(new_recovery_key))
    return {
        "recovery_key": new_recovery_key,
        "user": _public_user(updated),
    }


@app.put("/api/account/api-key")
def update_api_key(payload: ApiKeyUpdateRequest, user: dict[str, Any] = Depends(require_user)):
    clean_key = payload.gemini_api_key.strip()
    enc_key = encrypt_api_key(clean_key) if clean_key else None
    updated = db.set_user_api_key(user["id"], enc_key)
    if clean_key:
        clear_model_cooldowns(clean_key)
    return {"user": _public_user(updated)}


@app.put("/api/account/preferences")
def update_preferences(payload: PreferencesUpdateRequest, user: dict[str, Any] = Depends(require_user)):
    updated = user
    if payload.accurate_model is not None:
        if payload.accurate_model not in ALLOWED_ACCURATE_MODELS:
            raise HTTPException(status_code=400, detail="Nepodporovaný model.")
        updated = db.set_user_accurate_model(user["id"], payload.accurate_model)
        api_key, _ = _resolve_user_api_key(updated)
        if api_key:
            clear_model_cooldowns(api_key)
    if payload.water_goal_ml is not None or payload.supplements is not None:
        updated = db.set_user_habit_config(
            user["id"],
            water_goal_ml=payload.water_goal_ml,
            supplements=payload.supplements,
        )
    if payload.tdee_profile is not None:
        updated = db.set_user_tdee_profile(user["id"], payload.tdee_profile)
    return {"user": _public_user(updated)}


# --- AI Analysis endpoints ---


@app.post("/api/analyze")
async def analyze_meal(
    text: Optional[str] = Form(default=None),
    image: Optional[UploadFile] = File(default=None),
    mode: str = Form(default="accurate"),
    user: dict[str, Any] = Depends(require_user),
):
    clean_text = text.strip() if text else None
    image_bytes: Optional[bytes] = None
    mime_type = "image/jpeg"
    selected_mode = "fast" if mode == "fast" else "accurate"

    if image is not None and image.filename:
        image_bytes = await image.read()
        if len(image_bytes) > 15 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Obrázek je příliš velký (max 15 MB).")
        if image.content_type and image.content_type.startswith("image/"):
            mime_type = image.content_type

    if not clean_text and not image_bytes:
        raise HTTPException(
            status_code=400,
            detail="Zadejte popis jídla, nahrajte fotku, nebo obojí.",
        )

    analyzer = _get_analyzer_for_user(user)
    user_accurate_model = _get_user_accurate_model(user)
    model_name, thinking_level = analyzer.resolve_model_config(selected_mode, user_accurate_model)
    t0 = time.monotonic()
    logger.info(
        "Analyzing meal (user=%s, mode=%s, text=%s, image_bytes=%s, model=%s, thinking=%s)",
        user["username"],
        selected_mode,
        bool(clean_text),
        len(image_bytes) if image_bytes else 0,
        model_name,
        thinking_level,
    )
    try:
        result = await analyzer.analyze_async(
            text=clean_text,
            image_bytes=image_bytes,
            image_mime_type=mime_type,
            mode=selected_mode,
            accurate_model_override=user_accurate_model,
            use_priority=False,
        )
    except Exception as exc:
        logger.warning("Gemini analyze failed after %.1fs: %s: %s", time.monotonic() - t0, type(exc).__name__, exc)
        raise HTTPException(status_code=502, detail=format_user_error(exc)) from exc
    logger.info("Meal analyzed in %.1fs (%s, tier=%s)", time.monotonic() - t0, result.model, result.service_tier)

    return {
        "analysis": result.analysis.model_dump(),
        "totals": {
            "kcal": result.analysis.total_kcal,
            "protein_g": result.analysis.total_protein_g,
            "carbs_g": result.analysis.total_carbs_g,
            "sugar_g": result.analysis.total_sugar_g,
            "fat_g": result.analysis.total_fat_g,
            "saturated_fat_g": result.analysis.total_saturated_fat_g,
            "fiber_g": result.analysis.total_fiber_g,
            "salt_g": result.analysis.total_salt_g,
        },
        "interaction_id": result.interaction_id,
        "model": result.model,
        "service_tier": result.service_tier,
        "priority_fallback": result.priority_fallback,
        "model_fallback": result.model_fallback,
    }


@app.post("/api/refine")
async def refine_meal(payload: RefineRequest, user: dict[str, Any] = Depends(require_user)):
    analyzer = _get_analyzer_for_user(user)
    selected_mode = "fast" if payload.mode == "fast" else "accurate"
    t0 = time.monotonic()
    user_accurate_model = _get_user_accurate_model(user)
    try:
        result = await analyzer.refine_async(
            payload.interaction_id,
            payload.correction_text,
            mode=selected_mode,
            accurate_model_override=user_accurate_model,
            use_priority=False,
        )
    except Exception as exc:
        logger.warning("Gemini refine failed after %.1fs: %s: %s", time.monotonic() - t0, type(exc).__name__, exc)
        raise HTTPException(status_code=502, detail=format_user_error(exc)) from exc
    logger.info("Meal refined in %.1fs (%s, tier=%s)", time.monotonic() - t0, result.model, result.service_tier)

    return {
        "analysis": result.analysis.model_dump(),
        "totals": {
            "kcal": result.analysis.total_kcal,
            "protein_g": result.analysis.total_protein_g,
            "carbs_g": result.analysis.total_carbs_g,
            "sugar_g": result.analysis.total_sugar_g,
            "fat_g": result.analysis.total_fat_g,
            "saturated_fat_g": result.analysis.total_saturated_fat_g,
            "fiber_g": result.analysis.total_fiber_g,
            "salt_g": result.analysis.total_salt_g,
        },
        "interaction_id": result.interaction_id,
        "model": result.model,
        "service_tier": result.service_tier,
        "priority_fallback": result.priority_fallback,
        "model_fallback": result.model_fallback,
    }


@app.post("/api/coach/chat")
async def coach_chat(
    message: Optional[str] = Form(default=None),
    target_date: Optional[date] = Form(default=None),
    history_json: Optional[str] = Form(default=None),
    image: Optional[UploadFile] = File(default=None),
    user: dict[str, Any] = Depends(require_user),
):
    clean_msg = (message or "").strip()
    image_bytes: Optional[bytes] = None
    mime_type = "image/jpeg"

    if image is not None and image.filename:
        image_bytes = await image.read()
        if len(image_bytes) > 15 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Obrázek je příliš velký (max 15 MB).")
        if image.content_type and image.content_type.startswith("image/"):
            mime_type = image.content_type

    if not clean_msg and not image_bytes:
        raise HTTPException(status_code=400, detail="Napiš dotaz nebo přilož fotku.")

    history = None
    if history_json:
        try:
            parsed = json.loads(history_json)
            if isinstance(parsed, list):
                history = parsed
        except Exception:
            history = None

    day = target_date or date.today()
    context_data = db.get_coach_context(user["id"], day)
    analyzer = _get_analyzer_for_user(user)
    user_accurate_model = _get_user_accurate_model(user)

    t0 = time.monotonic()
    try:
        reply, new_interaction_id, actual_model = await analyzer.coach_chat_async(
            message=clean_msg,
            context_data=context_data,
            history=history,
            image_bytes=image_bytes,
            image_mime_type=mime_type,
            accurate_model_override=user_accurate_model,
        )
    except Exception as exc:
        logger.warning("Coach chat failed after %.1fs: %s: %s", time.monotonic() - t0, type(exc).__name__, exc)
        raise HTTPException(status_code=502, detail=format_user_error(exc)) from exc

    logger.info("Coach reply in %.1fs (user=%s, model=%s)", time.monotonic() - t0, user["username"], actual_model)
    return {
        "reply": reply,
        "interaction_id": new_interaction_id,
        "model": actual_model,
    }


@app.post("/api/coach/stream")
async def coach_chat_stream_endpoint(
    request: Request,
    message: Optional[str] = Form(default=None),
    target_date: Optional[date] = Form(default=None),
    history_json: Optional[str] = Form(default=None),
    image: Optional[UploadFile] = File(default=None),
    user: dict[str, Any] = Depends(require_user),
):
    clean_msg = (message or "").strip()
    image_bytes: Optional[bytes] = None
    mime_type = "image/jpeg"

    if image is not None and image.filename:
        image_bytes = await image.read()
        if len(image_bytes) > 15 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Obrázek je příliš velký (max 15 MB).")
        if image.content_type and image.content_type.startswith("image/"):
            mime_type = image.content_type

    if not clean_msg and not image_bytes:
        raise HTTPException(status_code=400, detail="Napiš dotaz nebo přilož fotku.")

    history = None
    if history_json:
        try:
            parsed = json.loads(history_json)
            if isinstance(parsed, list):
                history = parsed
        except Exception:
            history = None

    day = target_date or date.today()
    context_data = db.get_coach_context(user["id"], day)
    analyzer = _get_analyzer_for_user(user)
    user_accurate_model = _get_user_accurate_model(user)

    async def event_generator():
        try:
            # Flush an immediate SSE comment so reverse proxies (Railway/Envoy) start streaming at once.
            yield ": connected\n\n"
            async for item in analyzer.coach_chat_stream_async(
                message=clean_msg,
                context_data=context_data,
                history=history,
                image_bytes=image_bytes,
                image_mime_type=mime_type,
                accurate_model_override=user_accurate_model,
            ):
                if await request.is_disconnected():
                    logger.info("Coach stream client disconnected (user=%s)", user["username"])
                    break
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            logger.info("Coach stream cancelled (user=%s)", user["username"])
            raise
        except Exception as exc:
            logger.warning("Coach stream unexpected error (user=%s): %s: %s", user["username"], type(exc).__name__, exc)
            yield f"data: {json.dumps({'type': 'error', 'detail': format_user_error(exc)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.get("/api/barcode/{code}")
async def lookup_barcode(code: str, user: dict[str, Any] = Depends(require_user)):
    try:
        clean = normalize_barcode(code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cached = db.get_cached_barcode(clean)
    if cached:
        return {"found": True, "source": "cache", **cached}

    try:
        product = await run_in_threadpool(fetch_off_product, clean)
    except Exception as exc:
        logger.warning("Open Food Facts lookup failed for %s: %s", clean, exc)
        raise HTTPException(
            status_code=502,
            detail="Nepodařilo se spojit s Open Food Facts. Zkus to znovu nebo vyfoť nutriční tabulku.",
        ) from exc

    if not product:
        raise HTTPException(
            status_code=404,
            detail=f"Produkt s kódem {clean} nebyl v Open Food Facts nalezen. Vyfoť prosím nutriční tabulku na obalu.",
        )

    db.save_cached_barcode(clean, product)
    return {"found": True, "source": "openfoodfacts", **product}


@app.post("/api/barcode/{code}/from-label")
async def save_barcode_from_label(
    code: str,
    image: UploadFile = File(...),
    product_name: Optional[str] = Form(default=None),
    user: dict[str, Any] = Depends(require_user),
):
    """Read a nutrition label photo via Gemini, store it under the EAN in barcode_cache, and return it."""
    try:
        clean = normalize_barcode(code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    image_bytes = await image.read()
    if not image_bytes:
        raise HTTPException(status_code=400, detail="Nahraj prosím fotku nutriční tabulky.")
    if len(image_bytes) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Obrázek je příliš velký (max 15 MB).")
    mime_type = image.content_type if (image.content_type and image.content_type.startswith("image/")) else "image/jpeg"

    analyzer = _get_analyzer_for_user(user)
    user_accurate_model = _get_user_accurate_model(user)

    name_hint = f" Název produktu: {product_name.strip()}." if (product_name and product_name.strip()) else ""
    prompt = (
        f"Přečti nutriční tabulku z této fotky pro produkt s čárovým kódem EAN {clean}.{name_hint} "
        "Vrať přesně 1 položku v `items` s `estimated_grams` = 100 a všemi nutričními hodnotami "
        "(kcal, protein_g, carbs_g, sugar_g, fat_g, saturated_fat_g, fiber_g, salt_g) přesně přepočítanými na 100 g "
        "(nebo 100 ml u nápojů). Jako `name` a `meal_name` uveď název produktu (pokud je na obalu vidět nebo zadaný)."
    )

    try:
        result = await analyzer.analyze_async(
            text=prompt,
            image_bytes=image_bytes,
            image_mime_type=mime_type,
            mode="accurate",
            accurate_model_override=user_accurate_model,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=format_user_error(exc)) from exc

    first_item = result.analysis.items[0].model_dump()
    # Normalize to 100g if Gemini returned a different weight
    grams = float(first_item.get("estimated_grams") or 100)
    if grams > 0 and abs(grams - 100.0) > 1.0:
        factor = 100.0 / grams
        first_item["estimated_grams"] = 100.0
        for field in ("kcal", "protein_g", "carbs_g", "sugar_g", "fat_g", "saturated_fat_g", "fiber_g"):
            first_item[field] = round(float(first_item.get(field) or 0) * factor, 1)
        first_item["salt_g"] = round(float(first_item.get("salt_g") or 0) * factor, 2)

    final_name = (product_name.strip() if (product_name and product_name.strip()) else result.analysis.meal_name) or first_item["name"]
    first_item["name"] = final_name
    first_item["confidence"] = "high"

    cached_product = {
        "barcode": clean,
        "meal_name": final_name,
        "assumptions": [
            f"Uloženo pod EAN {clean} z fotky etikety — hodnoty jsou na 100 g, uprav gramáž podle své porce."
        ],
        "item": first_item,
    }
    db.save_cached_barcode(clean, cached_product)
    return {"found": True, "source": "label_scan", **cached_product}


@app.put("/api/barcode/{code}")
def update_cached_barcode(
    code: str,
    payload: UpdateBarcodeRequest,
    user: dict[str, Any] = Depends(require_user),
):
    """Overwrite a cached EAN product with user-corrected nutrition values normalized to 100 g."""
    try:
        clean = normalize_barcode(code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    item_dict = payload.item.model_dump()
    grams = float(item_dict.get("estimated_grams") or 100.0)
    if grams > 0 and abs(grams - 100.0) > 0.5:
        factor = 100.0 / grams
        item_dict["estimated_grams"] = 100.0
        for field in ("kcal", "protein_g", "carbs_g", "sugar_g", "fat_g", "saturated_fat_g", "fiber_g"):
            item_dict[field] = round(float(item_dict.get(field) or 0) * factor, 1)
        item_dict["salt_g"] = round(float(item_dict.get("salt_g") or 0) * factor, 2)
    else:
        item_dict["estimated_grams"] = 100.0

    final_name = payload.meal_name.strip() or item_dict["name"]
    item_dict["name"] = final_name
    item_dict["confidence"] = "high"

    cached_product = {
        "barcode": clean,
        "meal_name": final_name,
        "assumptions": [
            f"Upraveno ručně pod EAN {clean} — hodnoty jsou na 100 g, uprav gramáž podle své porce."
        ],
        "item": item_dict,
    }
    db.save_cached_barcode(clean, cached_product)
    return {"updated": True, **cached_product}


# --- Diary & Meals endpoints ---


@app.get("/api/day/{target_date}")
def get_day(target_date: date, user: dict[str, Any] = Depends(require_user)):
    return db.get_daily_summary(target_date, user_id=user["id"])


@app.post("/api/day/{target_date}/copy-from/{source_date}", status_code=201)
def copy_day_from(
    target_date: date,
    source_date: date,
    user: dict[str, Any] = Depends(require_user),
):
    if source_date == target_date:
        raise HTTPException(status_code=400, detail="Zdrojový a cílový den musí být odlišné.")
    created = db.copy_day_meals(source_date, target_date, user_id=user["id"])
    if not created:
        raise HTTPException(status_code=404, detail="Ve zdrojovém dni nejsou žádná jídla ke zkopírování.")
    return {"copied": len(created), "meals": created}


@app.put("/api/habits/{target_date}")
def update_habits(
    target_date: date,
    payload: HabitsUpdateRequest,
    user: dict[str, Any] = Depends(require_user),
):
    return db.update_daily_habits(
        target_date,
        user_id=user["id"],
        water_ml=payload.water_ml,
        water_delta_ml=payload.water_delta_ml,
        toggle_supplement=payload.toggle_supplement,
        checked=payload.checked,
        day_mode=payload.day_mode,
    )


@app.get("/api/weight")
def get_weight_history(
    end_date: Optional[date] = None,
    days: int = Query(default=30, ge=7, le=180),
    user: dict[str, Any] = Depends(require_user),
):
    target = end_date or date.today()
    data = db.get_weight_history(target, days=days, user_id=user["id"])
    data["adaptive_tdee"] = db.get_adaptive_tdee(target, user_id=user["id"])
    return data


@app.put("/api/weight/{target_date}")
def save_weight(
    target_date: date,
    payload: WeightLogRequest,
    user: dict[str, Any] = Depends(require_user),
):
    return db.log_weight(target_date, payload.weight_kg, user_id=user["id"])


@app.delete("/api/weight/{target_date}")
def remove_weight(target_date: date, user: dict[str, Any] = Depends(require_user)):
    if not db.delete_weight(target_date, user_id=user["id"]):
        raise HTTPException(status_code=404, detail="Záznam váhy nenalezen.")
    return {"deleted": True, "logged_date": target_date.isoformat()}


@app.post("/api/meals", status_code=201)
def create_meal(payload: CreateMealRequest, user: dict[str, Any] = Depends(require_user)):
    meal = MealLog(
        logged_date=payload.logged_date,
        logged_at=datetime.now(),
        meal_type=payload.meal_type,
        meal_name=payload.meal_name,
        items=payload.items,
        assumptions=payload.assumptions,
        notes=payload.notes,
        is_favorite=payload.is_favorite,
        interaction_id=payload.interaction_id,
    )
    return db.create_meal(meal, user_id=user["id"])


@app.put("/api/meals/{meal_id}")
def update_meal(meal_id: int, payload: UpdateMealRequest, user: dict[str, Any] = Depends(require_user)):
    updated = db.update_meal(
        meal_id,
        user_id=user["id"],
        meal_name=payload.meal_name,
        meal_type=payload.meal_type,
        items=payload.items,
        assumptions=payload.assumptions,
        notes=payload.notes,
        logged_date=payload.logged_date,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Jídlo nebylo nalezeno.")
    return updated


@app.delete("/api/meals/{meal_id}")
def delete_meal(meal_id: int, user: dict[str, Any] = Depends(require_user)):
    if not db.delete_meal(meal_id, user_id=user["id"]):
        raise HTTPException(status_code=404, detail="Jídlo nebylo nalezeno.")
    return {"deleted": True, "id": meal_id}


@app.post("/api/meals/{meal_id}/favorite")
def toggle_favorite(meal_id: int, user: dict[str, Any] = Depends(require_user)):
    updated = db.toggle_favorite(meal_id, user_id=user["id"])
    if not updated:
        raise HTTPException(status_code=404, detail="Jídlo nebylo nalezeno.")
    return updated


@app.post("/api/meals/{meal_id}/relog", status_code=201)
def relog_meal(meal_id: int, payload: RelogMealRequest, user: dict[str, Any] = Depends(require_user)):
    created = db.relog_meal(meal_id, payload.target_date, payload.meal_type, user_id=user["id"])
    if not created:
        raise HTTPException(status_code=404, detail="Původní jídlo nebylo nalezeno.")
    return created


@app.get("/api/favorites")
def list_favorites(user: dict[str, Any] = Depends(require_user)):
    return {"items": db.get_favorites(user_id=user["id"])}


@app.get("/api/recent")
def list_recent(limit: int = Query(default=15, ge=1, le=50), user: dict[str, Any] = Depends(require_user)):
    return {"items": db.get_recent_meals(limit=limit, user_id=user["id"])}


# --- Goals & Weekly Stats endpoints ---


@app.get("/api/goals")
def get_goals(
    preset: Optional[str] = Query(default=None),
    user: dict[str, Any] = Depends(require_user),
):
    if preset in ("rest", "training"):
        return db.get_goals(user_id=user["id"], preset=preset).model_dump()
    presets = db.get_all_goal_presets(user_id=user["id"])
    return {**presets["rest"], "presets": presets}


@app.put("/api/goals")
def update_goals(
    goals: UserGoals,
    preset: str = Query(default="rest"),
    user: dict[str, Any] = Depends(require_user),
):
    key = "training" if preset == "training" else "rest"
    updated = db.update_goals(goals, user_id=user["id"], preset=key).model_dump()
    return {**updated, "preset": key, "presets": db.get_all_goal_presets(user_id=user["id"])}


@app.get("/api/export")
def export_data(
    format: str = Query(default="json"),
    user: dict[str, Any] = Depends(require_user),
):
    data = db.export_user_data(user["id"])
    today_str = date.today().isoformat()
    if format.lower() == "csv":
        buf = io.StringIO()
        buf.write("\ufeff")  # UTF-8 BOM for Czech characters in Excel
        writer = csv.writer(buf, delimiter=";")
        writer.writerow(
            [
                "datum",
                "cas",
                "chod",
                "jidlo",
                "kcal",
                "bilkoviny_g",
                "sacharidy_g",
                "cukry_g",
                "tuky_g",
                "nas_tuky_g",
                "vlaknina_g",
                "sul_g",
            ]
        )
        for m in data["meals"]:
            writer.writerow(
                [
                    m["logged_date"],
                    m["logged_at"],
                    m["meal_type"],
                    m["meal_name"],
                    m["total_kcal"],
                    m["total_protein_g"],
                    m["total_carbs_g"],
                    m["total_sugar_g"],
                    m["total_fat_g"],
                    m["total_saturated_fat_g"],
                    m["total_fiber_g"],
                    m["total_salt_g"],
                ]
            )
        return PlainTextResponse(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="kalorie-ai-jidla-{today_str}.csv"'
            },
        )

    return PlainTextResponse(
        content=json.dumps(data, ensure_ascii=False, indent=2),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="kalorie-ai-zaloha-{today_str}.json"'
        },
    )


@app.post("/api/import")
async def import_data(
    file: UploadFile = File(...),
    replace: bool = Form(default=False),
    user: dict[str, Any] = Depends(require_user),
):
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Nahraný soubor je prázdný.")
    if len(raw_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Soubor zálohy je příliš velký (max 10 MB).")

    try:
        payload = json.loads(raw_bytes.decode("utf-8-sig"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Soubor není platný JSON.") from exc

    if not isinstance(payload, dict) or not any(
        k in payload for k in ("meals", "goal_presets", "daily_habits", "weight_logs")
    ):
        raise HTTPException(
            status_code=400,
            detail="Neplatný formát zálohy Kalorie AI (chybí meals/goal_presets/daily_habits/weight_logs).",
        )

    stats = db.import_user_data(user["id"], payload, replace_existing=replace)
    return {"imported": True, "replace": replace, **stats}


@app.get("/api/stats/week")
def get_week_stats(end_date: Optional[date] = None, user: dict[str, Any] = Depends(require_user)):
    target = end_date or date.today()
    return db.get_weekly_stats(target, days=7, user_id=user["id"])


# --- Static PWA frontend ---

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/sw.js")
def serve_service_worker():
    sw_file = STATIC_DIR / "sw.js"
    if not sw_file.is_file():
        raise HTTPException(status_code=404, detail="Service worker nenalezen.")
    return FileResponse(
        sw_file,
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


@app.get("/")
def serve_index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.is_file():
        raise HTTPException(status_code=404, detail="Frontend ještě není připraven.")
    return FileResponse(index_file, headers={"Cache-Control": "no-cache"})
