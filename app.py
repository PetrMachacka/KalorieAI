"""FastAPI backend for the Gemini Calorie Tracker web app (PWA)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from calorie_tracker import CalorieDB, FoodItem, MealAnalyzer, MealLog, UserGoals
from calorie_tracker.schemas import MealType

load_dotenv(override=True)
logger = logging.getLogger("uvicorn.error")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="Kalorie AI", version="0.2.0")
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


def _get_app_password() -> str:
    return os.getenv("APP_PASSWORD", "").strip()


def _make_auth_token(password: str) -> str:
    secret = os.getenv("APP_SECRET", password).encode("utf-8")
    return hmac.new(secret, f"kalorie-ai:{password}".encode("utf-8"), hashlib.sha256).hexdigest()


def _is_authenticated(request: Request) -> bool:
    password = _get_app_password()
    if not password:
        return True
    expected = _make_auth_token(password)
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if cookie_token and hmac.compare_digest(cookie_token, expected):
        return True
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        bearer = auth_header[7:].strip()
        if bearer and hmac.compare_digest(bearer, expected):
            return True
    return False


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and not path.startswith("/api/auth/") and path != "/api/health":
        if not _is_authenticated(request):
            return JSONResponse(status_code=401, content={"detail": "Vyžadováno přihlášení."})
    return await call_next(request)

_analyzer: Optional[MealAnalyzer] = None


def get_analyzer() -> MealAnalyzer:
    global _analyzer
    if _analyzer is None:
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key or api_key == "your_api_key_here":
            raise HTTPException(
                status_code=503,
                detail="GEMINI_API_KEY není nastavený v souboru .env.",
            )
        _analyzer = MealAnalyzer()
    return _analyzer


# --- Request models ---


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


class LoginRequest(BaseModel):
    password: str = Field(min_length=1)


# --- Health & Auth endpoints ---


@app.get("/api/health")
def health_check():
    return {"status": "ok", "auth_required": bool(_get_app_password())}


@app.get("/api/auth/status")
def auth_status(request: Request):
    return {
        "auth_required": bool(_get_app_password()),
        "authenticated": _is_authenticated(request),
    }


@app.post("/api/auth/login")
def login(payload: LoginRequest, request: Request, response: Response):
    password = _get_app_password()
    if not password:
        return {"authenticated": True, "token": None}
    if not hmac.compare_digest(payload.password.strip(), password):
        raise HTTPException(status_code=401, detail="Nesprávné heslo.")

    token = _make_auth_token(password)
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=60 * 60 * 24 * 30,  # 30 days
    )
    return {"authenticated": True, "token": token}


@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE_NAME)
    return {"authenticated": False}


# --- AI Analysis endpoints ---


@app.post("/api/analyze")
async def analyze_meal(
    text: Optional[str] = Form(default=None),
    image: Optional[UploadFile] = File(default=None),
    mode: str = Form(default="accurate"),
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

    analyzer = get_analyzer()
    model_name, thinking_level = analyzer.resolve_model_config(selected_mode)
    t0 = time.monotonic()
    logger.info(
        "Analyzing meal (mode=%s, text=%s, image_bytes=%s, model=%s, thinking=%s)",
        selected_mode,
        bool(clean_text),
        len(image_bytes) if image_bytes else 0,
        model_name,
        thinking_level,
    )
    try:
        result = await run_in_threadpool(
            analyzer.analyze,
            text=clean_text,
            image_bytes=image_bytes,
            image_mime_type=mime_type,
            mode=selected_mode,
        )
    except Exception as exc:
        logger.exception("Gemini analyze failed after %.1fs", time.monotonic() - t0)
        raise HTTPException(status_code=502, detail=f"Chyba Gemini API: {exc}") from exc
    logger.info("Meal analyzed in %.1fs (%s)", time.monotonic() - t0, result.model)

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
    }


@app.post("/api/refine")
async def refine_meal(payload: RefineRequest):
    analyzer = get_analyzer()
    selected_mode = "fast" if payload.mode == "fast" else "accurate"
    t0 = time.monotonic()
    try:
        result = await run_in_threadpool(
            analyzer.refine,
            payload.interaction_id,
            payload.correction_text,
            mode=selected_mode,
        )
    except Exception as exc:
        logger.exception("Gemini refine failed after %.1fs", time.monotonic() - t0)
        raise HTTPException(status_code=502, detail=f"Chyba při úpravě přes Gemini API: {exc}") from exc
    logger.info("Meal refined in %.1fs (%s)", time.monotonic() - t0, result.model)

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
    }


# --- Diary & Meals endpoints ---


@app.get("/api/day/{target_date}")
def get_day(target_date: date):
    return db.get_daily_summary(target_date)


@app.post("/api/meals", status_code=201)
def create_meal(payload: CreateMealRequest):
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
    return db.create_meal(meal)


@app.put("/api/meals/{meal_id}")
def update_meal(meal_id: int, payload: UpdateMealRequest):
    updated = db.update_meal(
        meal_id,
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
def delete_meal(meal_id: int):
    if not db.delete_meal(meal_id):
        raise HTTPException(status_code=404, detail="Jídlo nebylo nalezeno.")
    return {"deleted": True, "id": meal_id}


@app.post("/api/meals/{meal_id}/favorite")
def toggle_favorite(meal_id: int):
    updated = db.toggle_favorite(meal_id)
    if not updated:
        raise HTTPException(status_code=404, detail="Jídlo nebylo nalezeno.")
    return updated


@app.post("/api/meals/{meal_id}/relog", status_code=201)
def relog_meal(meal_id: int, payload: RelogMealRequest):
    created = db.relog_meal(meal_id, payload.target_date, payload.meal_type)
    if not created:
        raise HTTPException(status_code=404, detail="Původní jídlo nebylo nalezeno.")
    return created


@app.get("/api/favorites")
def list_favorites():
    return {"items": db.get_favorites()}


@app.get("/api/recent")
def list_recent(limit: int = Query(default=15, ge=1, le=50)):
    return {"items": db.get_recent_meals(limit=limit)}


# --- Goals & Weekly Stats endpoints ---


@app.get("/api/goals")
def get_goals():
    return db.get_goals().model_dump()


@app.put("/api/goals")
def update_goals(goals: UserGoals):
    return db.update_goals(goals).model_dump()


@app.get("/api/stats/week")
def get_week_stats(end_date: Optional[date] = None):
    target = end_date or date.today()
    return db.get_weekly_stats(target, days=7)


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
    return FileResponse(index_file)
