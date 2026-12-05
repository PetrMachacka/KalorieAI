# Kalorie AI — Gemini Calorie Tracker

Chytrý kalorický deník inspirovaný **Kalorickými tabulkami**, poháněný Gemini Interactions API (`google-genai`) se Structured Outputs. Podporuje text, fotky hotových jídel, fotky nutričních tabulek, vkládání obrázků ze schránky (`Ctrl+V`) i následné dolaďování přes AI.

## Struktura projektu

- `app.py` — FastAPI REST API + autentizace (`APP_PASSWORD`, cookie + Bearer token) + CORS + PWA server.
- `calorie_tracker/db.py` — SQLite databáze (`data/calories.db`).
- `calorie_tracker/analyzer.py` — Multimodální klient pro Gemini Interactions API (režim **Přesný**: `gemini-4-hydrogen`, režim **Rychlý**: `gemini-3.5-flash-lite`, timeout 30 s + retry).
- `calorie_tracker/schemas.py` — Pydantic modely a JSON schema pro rozpad jídel na položky.
- `calorie_tracker/prompts.py` — Systémový prompt laděný na češtinu, skryté tuky a nutriční etikety.
- `static/` — Mobilní PWA frontend (`index.html`, `styles.css`, `app.js`, `manifest.webmanifest`, `sw.js`, `icons/`).
- `Dockerfile` — Připraveno pro nasazení na Railway / Fly.io / Render.
- `cli.py` — Terminálový prototyp pro rychlé testování promptu.

## Lokální spuštění

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Do .env vlož svůj GEMINI_API_KEY z https://aistudio.google.com/apikey
uvicorn app:app --reload --host 0.0.0.0 --port 8000
```

Otevři **http://localhost:8000**.

## Jak aplikaci dostat na Android i iOS (jako aplikaci na plochu)

### 1. Nasazení online (HTTPS) — např. Railway nebo Fly.io
1. Nahraj tento repozitář na **GitHub** (`.gitignore` už hlídá, aby se nenahrál `.env` ani databáze).
2. Vytvoř nový projekt na [Railway](https://railway.app) (nebo Fly.io / Render) z tvého GitHub repozitáře — automaticky použije přiložený `Dockerfile`.
3. V nastavení služby (Variables) přidej:
   - `GEMINI_API_KEY` = tvůj Gemini klíč
   - `APP_PASSWORD` = libovolné heslo/PIN (zamkne deník i API klíč proti cizím lidem)
4. Připoj **persistent volume** na cestu `/app/data`, aby se SQLite databáze (`/app/data/calories.db`) zachovala i po restartu nebo novém nasazení.

### 2. Instalace do telefonu
Jakmile poběží na HTTPS adrese (např. `https://kalorie-ai.up.railway.app`):
- **Android (Chrome):** otevři adresu → menu `⋮` → **Nainstalovat aplikaci** (*Přidat na plochu*).
- **iPhone (Safari):** otevři adresu → tlačítko **Sdílet** → **Přidat na plochu**.

## Budoucí vydání na App Store a Google Play
Backend (`app.py`) už funguje jako čisté REST API s podporou `Authorization: Bearer <token>` a `CORS_ORIGINS`. Až se rozhodneš jít na **App Store / Google Play**, stačí nad stejným API zabalit UI přes **Capacitor** (nebo napsat nativního klienta ve Flutteru) bez přepisování backendu a Gemini logiky.
# KalorieAI
