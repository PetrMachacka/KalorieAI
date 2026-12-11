"""SQLite storage layer for multi-user accounts, meal logs, favorites, daily summaries, and goals."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from .schemas import FoodItem, MealLog, MealType, UserGoals

DEFAULT_DB_PATH = Path("data/calories.db")
DEFAULT_SUPPLEMENTS = ["Kreatin 5 g", "Vitamín D", "Omega-3", "Hořčík"]
DEFAULT_WATER_GOAL_ML = 2500


class CalorieDB:
    """Lightweight multi-user SQLite persistence for the calorie tracker."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000")
        return conn

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
        return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    @classmethod
    def _ensure_columns(cls, conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
        existing = cls._table_columns(conn, table)
        for col_name, col_def in columns.items():
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def init_db(self) -> None:
        with self._connect() as conn:
            try:
                conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.DatabaseError:
                pass
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    gemini_api_key_enc TEXT,
                    use_priority INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS barcode_cache (
                    barcode TEXT PRIMARY KEY,
                    product_json TEXT NOT NULL,
                    fetched_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_habits (
                    user_id INTEGER NOT NULL,
                    logged_date TEXT NOT NULL,
                    water_ml INTEGER NOT NULL DEFAULT 0,
                    checked_json TEXT NOT NULL DEFAULT '[]',
                    day_mode TEXT NOT NULL DEFAULT 'rest',
                    PRIMARY KEY (user_id, logged_date)
                );

                CREATE TABLE IF NOT EXISTS user_goal_presets (
                    user_id INTEGER NOT NULL,
                    preset_key TEXT NOT NULL,
                    daily_kcal REAL NOT NULL DEFAULT 2200,
                    protein_g REAL NOT NULL DEFAULT 140,
                    carbs_g REAL NOT NULL DEFAULT 240,
                    sugar_g REAL NOT NULL DEFAULT 50,
                    fat_g REAL NOT NULL DEFAULT 70,
                    saturated_fat_g REAL NOT NULL DEFAULT 20,
                    fiber_g REAL NOT NULL DEFAULT 30,
                    salt_g REAL NOT NULL DEFAULT 5,
                    PRIMARY KEY (user_id, preset_key)
                );

                CREATE TABLE IF NOT EXISTS weight_logs (
                    user_id INTEGER NOT NULL,
                    logged_date TEXT NOT NULL,
                    weight_kg REAL NOT NULL,
                    PRIMARY KEY (user_id, logged_date)
                );

                CREATE TABLE IF NOT EXISTS meal_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL DEFAULT 1,
                    logged_date TEXT NOT NULL,
                    logged_at TEXT NOT NULL,
                    meal_type TEXT NOT NULL,
                    meal_name TEXT NOT NULL,
                    items_json TEXT NOT NULL,
                    assumptions_json TEXT NOT NULL DEFAULT '[]',
                    notes TEXT,
                    is_favorite INTEGER NOT NULL DEFAULT 0,
                    interaction_id TEXT,
                    total_kcal REAL NOT NULL,
                    total_protein_g REAL NOT NULL,
                    total_carbs_g REAL NOT NULL,
                    total_sugar_g REAL NOT NULL DEFAULT 0,
                    total_fat_g REAL NOT NULL,
                    total_saturated_fat_g REAL NOT NULL DEFAULT 0,
                    total_fiber_g REAL NOT NULL,
                    total_salt_g REAL NOT NULL DEFAULT 0
                );
                """
            )

            # Safe additive migrations for users & meal_logs
            self._ensure_columns(
                conn,
                "users",
                {
                    "use_priority": "INTEGER NOT NULL DEFAULT 0",
                    "accurate_model": "TEXT NOT NULL DEFAULT 'gemini-4-hydrogen'",
                    "water_goal_ml": f"INTEGER NOT NULL DEFAULT {DEFAULT_WATER_GOAL_ML}",
                    "supplements_json": f"TEXT NOT NULL DEFAULT '{json.dumps(DEFAULT_SUPPLEMENTS, ensure_ascii=False)}'",
                    "tdee_profile_json": "TEXT",
                    "recovery_key_hash": "TEXT",
                    "temp_reset_hash": "TEXT",
                    "temp_reset_expires_at": "TEXT",
                },
            )
            self._ensure_columns(
                conn,
                "daily_habits",
                {
                    "day_mode": "TEXT NOT NULL DEFAULT 'rest'",
                },
            )
            self._ensure_columns(
                conn,
                "meal_logs",
                {
                    "user_id": "INTEGER NOT NULL DEFAULT 1",
                    "total_sugar_g": "REAL NOT NULL DEFAULT 0",
                    "total_saturated_fat_g": "REAL NOT NULL DEFAULT 0",
                    "total_salt_g": "REAL NOT NULL DEFAULT 0",
                },
            )
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_meal_logs_user_date ON meal_logs (user_id, logged_date);
                CREATE INDEX IF NOT EXISTS idx_meal_logs_user_fav ON meal_logs (user_id, is_favorite);
                """
            )

            # Migrate user_goals from legacy single-row (id=1) schema to multi-user (user_id PK)
            goals_cols = self._table_columns(conn, "user_goals")
            if not goals_cols:
                conn.execute(
                    """
                    CREATE TABLE user_goals (
                        user_id INTEGER PRIMARY KEY,
                        daily_kcal REAL NOT NULL DEFAULT 2200,
                        protein_g REAL NOT NULL DEFAULT 140,
                        carbs_g REAL NOT NULL DEFAULT 240,
                        sugar_g REAL NOT NULL DEFAULT 50,
                        fat_g REAL NOT NULL DEFAULT 70,
                        saturated_fat_g REAL NOT NULL DEFAULT 20,
                        fiber_g REAL NOT NULL DEFAULT 30,
                        salt_g REAL NOT NULL DEFAULT 5
                    )
                    """
                )
            elif "user_id" not in goals_cols:
                # Legacy table exists with `id` PK — migrate cleanly preserving user 1's goals
                self._ensure_columns(
                    conn,
                    "user_goals",
                    {
                        "sugar_g": "REAL NOT NULL DEFAULT 50",
                        "saturated_fat_g": "REAL NOT NULL DEFAULT 20",
                        "salt_g": "REAL NOT NULL DEFAULT 5",
                    },
                )
                conn.executescript(
                    """
                    CREATE TABLE user_goals_new (
                        user_id INTEGER PRIMARY KEY,
                        daily_kcal REAL NOT NULL DEFAULT 2200,
                        protein_g REAL NOT NULL DEFAULT 140,
                        carbs_g REAL NOT NULL DEFAULT 240,
                        sugar_g REAL NOT NULL DEFAULT 50,
                        fat_g REAL NOT NULL DEFAULT 70,
                        saturated_fat_g REAL NOT NULL DEFAULT 20,
                        fiber_g REAL NOT NULL DEFAULT 30,
                        salt_g REAL NOT NULL DEFAULT 5
                    );
                    INSERT INTO user_goals_new (
                        user_id, daily_kcal, protein_g, carbs_g, sugar_g,
                        fat_g, saturated_fat_g, fiber_g, salt_g
                    )
                    SELECT id, daily_kcal, protein_g, carbs_g, sugar_g,
                           fat_g, saturated_fat_g, fiber_g, salt_g
                    FROM user_goals;
                    DROP TABLE user_goals;
                    ALTER TABLE user_goals_new RENAME TO user_goals;
                    """
                )

    @staticmethod
    def _compute_totals(items: list[FoodItem]) -> dict[str, float]:
        return {
            "total_kcal": round(sum(i.kcal for i in items), 1),
            "total_protein_g": round(sum(i.protein_g for i in items), 1),
            "total_carbs_g": round(sum(i.carbs_g for i in items), 1),
            "total_sugar_g": round(sum(i.sugar_g for i in items), 1),
            "total_fat_g": round(sum(i.fat_g for i in items), 1),
            "total_saturated_fat_g": round(sum(i.saturated_fat_g for i in items), 1),
            "total_fiber_g": round(sum(i.fiber_g for i in items), 1),
            "total_salt_g": round(sum(i.salt_g for i in items), 2),
        }

    @staticmethod
    def _row_to_meal_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "user_id": row["user_id"],
            "logged_date": row["logged_date"],
            "logged_at": row["logged_at"],
            "meal_type": row["meal_type"],
            "meal_name": row["meal_name"],
            "items": json.loads(row["items_json"]),
            "assumptions": json.loads(row["assumptions_json"]),
            "notes": row["notes"],
            "is_favorite": bool(row["is_favorite"]),
            "interaction_id": row["interaction_id"],
            "total_kcal": row["total_kcal"],
            "total_protein_g": row["total_protein_g"],
            "total_carbs_g": row["total_carbs_g"],
            "total_sugar_g": row["total_sugar_g"],
            "total_fat_g": row["total_fat_g"],
            "total_saturated_fat_g": row["total_saturated_fat_g"],
            "total_fiber_g": row["total_fiber_g"],
            "total_salt_g": row["total_salt_g"],
        }

    @staticmethod
    def _row_to_user_dict(row: sqlite3.Row) -> dict[str, Any]:
        raw_supps = row["supplements_json"]
        try:
            supplements = json.loads(raw_supps) if raw_supps else list(DEFAULT_SUPPLEMENTS)
        except Exception:
            supplements = list(DEFAULT_SUPPLEMENTS)
        raw_tdee = row["tdee_profile_json"] if "tdee_profile_json" in row.keys() else None
        try:
            tdee_profile = json.loads(raw_tdee) if raw_tdee else None
        except Exception:
            tdee_profile = None
        return {
            "id": row["id"],
            "username": row["username"],
            "password_hash": row["password_hash"],
            "recovery_key_hash": row["recovery_key_hash"] if "recovery_key_hash" in row.keys() else None,
            "temp_reset_hash": row["temp_reset_hash"] if "temp_reset_hash" in row.keys() else None,
            "temp_reset_expires_at": row["temp_reset_expires_at"] if "temp_reset_expires_at" in row.keys() else None,
            "gemini_api_key_enc": row["gemini_api_key_enc"],
            "use_priority": bool(row["use_priority"]),
            "accurate_model": row["accurate_model"] or "gemini-4-hydrogen",
            "water_goal_ml": int(row["water_goal_ml"] or DEFAULT_WATER_GOAL_ML),
            "supplements": supplements,
            "tdee_profile": tdee_profile,
            "created_at": row["created_at"],
        }

    # --- Users ---

    def count_users(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            return int(row["cnt"])

    def create_user(
        self,
        username: str,
        password_hash: str,
        gemini_api_key_enc: Optional[str] = None,
        recovery_key_hash: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_username = username.strip()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO users (username, password_hash, gemini_api_key_enc, recovery_key_hash, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (clean_username, password_hash, gemini_api_key_enc, recovery_key_hash, datetime.now().isoformat()),
            )
            user_id = cur.lastrowid
            # Ensure default goals row exists (preserves migrated goals for user_id=1)
            conn.execute(
                "INSERT OR IGNORE INTO user_goals (user_id) VALUES (?)",
                (user_id,),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user_dict(row)

    def get_user_by_username(self, username: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
                (username.strip(),),
            ).fetchone()
            return self._row_to_user_dict(row) if row else None

    def get_user_by_id(self, user_id: int) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user_dict(row) if row else None

    def set_user_api_key(self, user_id: int, gemini_api_key_enc: Optional[str]) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET gemini_api_key_enc = ? WHERE id = ?",
                (gemini_api_key_enc, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user_dict(row) if row else None

    def set_user_password(self, user_id: int, password_hash: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET password_hash = ?, temp_reset_hash = NULL, temp_reset_expires_at = NULL WHERE id = ?",
                (password_hash, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user_dict(row) if row else None

    def set_user_recovery_key_hash(self, user_id: int, recovery_key_hash: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET recovery_key_hash = ? WHERE id = ?",
                (recovery_key_hash, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user_dict(row) if row else None

    def set_user_temp_reset_code(
        self,
        user_id: int,
        temp_reset_hash: str,
        expires_at_iso: str,
    ) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET temp_reset_hash = ?, temp_reset_expires_at = ? WHERE id = ?",
                (temp_reset_hash, expires_at_iso, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user_dict(row) if row else None

    def reset_password_with_recovery_key(
        self,
        user_id: int,
        new_password_hash: str,
        new_recovery_key_hash: str,
    ) -> Optional[dict[str, Any]]:
        """Atomically update password hash, rotate the recovery key hash, and invalidate any temp reset code."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE users
                SET password_hash = ?, recovery_key_hash = ?,
                    temp_reset_hash = NULL, temp_reset_expires_at = NULL
                WHERE id = ?
                """,
                (new_password_hash, new_recovery_key_hash, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user_dict(row) if row else None

    def set_user_accurate_model(self, user_id: int, model_name: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET accurate_model = ? WHERE id = ?",
                (model_name, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user_dict(row) if row else None

    def set_user_habit_config(
        self,
        user_id: int,
        *,
        water_goal_ml: Optional[int] = None,
        supplements: Optional[list[str]] = None,
    ) -> Optional[dict[str, Any]]:
        user = self.get_user_by_id(user_id)
        if not user:
            return None
        new_water = max(500, min(10000, int(water_goal_ml))) if water_goal_ml is not None else user["water_goal_ml"]
        new_supps = (
            [s.strip() for s in supplements if s and s.strip()][:12]
            if supplements is not None
            else user["supplements"]
        )
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET water_goal_ml = ?, supplements_json = ? WHERE id = ?",
                (new_water, json.dumps(new_supps, ensure_ascii=False), user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user_dict(row) if row else None

    def set_user_tdee_profile(self, user_id: int, profile: dict[str, Any]) -> Optional[dict[str, Any]]:
        clean = {
            "sex": "female" if profile.get("sex") == "female" else "male",
            "age": max(14, min(100, int(profile.get("age") or 28))),
            "height_cm": max(120, min(230, int(profile.get("height_cm") or 180))),
            "weight_kg": round(max(35.0, min(250.0, float(profile.get("weight_kg") or 80))), 1),
            "activity": str(profile.get("activity") or "1.55"),
            "goal_delta": str(profile.get("goal_delta") or "0"),
        }
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET tdee_profile_json = ? WHERE id = ?",
                (json.dumps(clean, ensure_ascii=False), user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user_dict(row) if row else None

    # --- Daily habits (water & supplements) ---

    def get_daily_habits(self, target_date: date, user_id: int = 1) -> dict[str, Any]:
        user = self.get_user_by_id(user_id)
        water_goal_ml = user["water_goal_ml"] if user else DEFAULT_WATER_GOAL_ML
        supplements = user["supplements"] if user else list(DEFAULT_SUPPLEMENTS)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT water_ml, checked_json, day_mode FROM daily_habits WHERE user_id = ? AND logged_date = ?",
                (user_id, target_date.isoformat()),
            ).fetchone()
            if not row:
                return {
                    "date": target_date.isoformat(),
                    "water_ml": 0,
                    "water_goal_ml": water_goal_ml,
                    "supplements": supplements,
                    "checked": [],
                    "day_mode": "rest",
                }
            return {
                "date": target_date.isoformat(),
                "water_ml": int(row["water_ml"]),
                "water_goal_ml": water_goal_ml,
                "supplements": supplements,
                "checked": json.loads(row["checked_json"]),
                "day_mode": "training" if row["day_mode"] == "training" else "rest",
            }

    def update_daily_habits(
        self,
        target_date: date,
        user_id: int = 1,
        *,
        water_ml: Optional[int] = None,
        water_delta_ml: Optional[int] = None,
        toggle_supplement: Optional[str] = None,
        checked: Optional[list[str]] = None,
        day_mode: Optional[str] = None,
    ) -> dict[str, Any]:
        current = self.get_daily_habits(target_date, user_id=user_id)
        new_water = current["water_ml"]
        if water_ml is not None:
            new_water = max(0, min(15000, int(water_ml)))
        elif water_delta_ml is not None:
            new_water = max(0, min(15000, new_water + int(water_delta_ml)))

        new_checked = list(current["checked"])
        if checked is not None:
            new_checked = [s.strip() for s in checked if s and s.strip()]
        elif toggle_supplement is not None:
            name = toggle_supplement.strip()
            if name in new_checked:
                new_checked = [s for s in new_checked if s != name]
            elif name:
                new_checked.append(name)

        new_mode = current["day_mode"]
        if day_mode in ("rest", "training"):
            new_mode = day_mode

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_habits (user_id, logged_date, water_ml, checked_json, day_mode)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, logged_date) DO UPDATE SET
                    water_ml = excluded.water_ml,
                    checked_json = excluded.checked_json,
                    day_mode = excluded.day_mode
                """,
                (
                    user_id,
                    target_date.isoformat(),
                    new_water,
                    json.dumps(new_checked, ensure_ascii=False),
                    new_mode,
                ),
            )
        return self.get_daily_habits(target_date, user_id=user_id)

    # --- Weight tracking ---

    def log_weight(self, target_date: date, weight_kg: float, user_id: int = 1) -> dict[str, Any]:
        val = round(float(weight_kg), 1)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO weight_logs (user_id, logged_date, weight_kg)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id, logged_date) DO UPDATE SET
                    weight_kg = excluded.weight_kg
                """,
                (user_id, target_date.isoformat(), val),
            )
        return {"logged_date": target_date.isoformat(), "weight_kg": val}

    def delete_weight(self, target_date: date, user_id: int = 1) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM weight_logs WHERE user_id = ? AND logged_date = ?",
                (user_id, target_date.isoformat()),
            )
            return cur.rowcount > 0

    def get_weight_history(self, end_date: date, days: int = 30, user_id: int = 1) -> dict[str, Any]:
        start_date = end_date - timedelta(days=days - 1)
        # Fetch 6 extra days before start_date so 7-day moving average is accurate from day 1
        fetch_start = start_date - timedelta(days=6)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT logged_date, weight_kg
                FROM weight_logs
                WHERE user_id = ? AND logged_date BETWEEN ? AND ?
                ORDER BY logged_date ASC
                """,
                (user_id, fetch_start.isoformat(), end_date.isoformat()),
            ).fetchall()

        all_entries = [(date.fromisoformat(r["logged_date"]), float(r["weight_kg"])) for r in rows]
        visible: list[dict[str, Any]] = []
        for idx, (d, w) in enumerate(all_entries):
            if d < start_date:
                continue
            window_start = d - timedelta(days=6)
            window_vals = [val for (wd, val) in all_entries[: idx + 1] if wd >= window_start]
            ma7 = round(sum(window_vals) / len(window_vals), 2)
            visible.append(
                {
                    "logged_date": d.isoformat(),
                    "weight_kg": w,
                    "ma7_kg": ma7,
                }
            )

        latest = visible[-1] if visible else None
        delta_kg = (
            round(visible[-1]["weight_kg"] - visible[0]["weight_kg"], 1)
            if len(visible) >= 2
            else None
        )
        return {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "entries": visible,
            "latest": latest,
            "delta_kg": delta_kg,
        }

    # --- Barcode cache ---

    def get_cached_barcode(self, barcode: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT product_json FROM barcode_cache WHERE barcode = ?",
                (barcode,),
            ).fetchone()
            return json.loads(row["product_json"]) if row else None

    def save_cached_barcode(self, barcode: str, product: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO barcode_cache (barcode, product_json, fetched_at)
                VALUES (?, ?, ?)
                ON CONFLICT(barcode) DO UPDATE SET
                    product_json = excluded.product_json,
                    fetched_at = excluded.fetched_at
                """,
                (barcode, json.dumps(product, ensure_ascii=False), datetime.now().isoformat()),
            )

    # --- Goals (Rest & Training Presets) ---

    def _ensure_goal_presets(self, conn: sqlite3.Connection, user_id: int) -> None:
        conn.execute("INSERT OR IGNORE INTO user_goals (user_id) VALUES (?)", (user_id,))
        base = conn.execute("SELECT * FROM user_goals WHERE user_id = ?", (user_id,)).fetchone()
        # Seed 'rest' from existing user_goals and 'training' with +300 kcal / +75g carbs if missing
        conn.execute(
            """
            INSERT OR IGNORE INTO user_goal_presets (
                user_id, preset_key, daily_kcal, protein_g, carbs_g, sugar_g,
                fat_g, saturated_fat_g, fiber_g, salt_g
            )
            VALUES (?, 'rest', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                base["daily_kcal"],
                base["protein_g"],
                base["carbs_g"],
                base["sugar_g"],
                base["fat_g"],
                base["saturated_fat_g"],
                base["fiber_g"],
                base["salt_g"],
            ),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO user_goal_presets (
                user_id, preset_key, daily_kcal, protein_g, carbs_g, sugar_g,
                fat_g, saturated_fat_g, fiber_g, salt_g
            )
            VALUES (?, 'training', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                round(base["daily_kcal"] + 300, 1),
                base["protein_g"],
                round(base["carbs_g"] + 75, 1),
                base["sugar_g"],
                base["fat_g"],
                base["saturated_fat_g"],
                base["fiber_g"],
                base["salt_g"],
            ),
        )

    def get_goals(self, user_id: int = 1, preset: str = "rest") -> UserGoals:
        key = "training" if preset == "training" else "rest"
        with self._connect() as conn:
            self._ensure_goal_presets(conn, user_id)
            row = conn.execute(
                "SELECT * FROM user_goal_presets WHERE user_id = ? AND preset_key = ?",
                (user_id, key),
            ).fetchone()
            return UserGoals(
                daily_kcal=row["daily_kcal"],
                protein_g=row["protein_g"],
                carbs_g=row["carbs_g"],
                sugar_g=row["sugar_g"],
                fat_g=row["fat_g"],
                saturated_fat_g=row["saturated_fat_g"],
                fiber_g=row["fiber_g"],
                salt_g=row["salt_g"],
            )

    def get_all_goal_presets(self, user_id: int = 1) -> dict[str, dict[str, Any]]:
        return {
            "rest": self.get_goals(user_id=user_id, preset="rest").model_dump(),
            "training": self.get_goals(user_id=user_id, preset="training").model_dump(),
        }

    def update_goals(self, goals: UserGoals, user_id: int = 1, preset: str = "rest") -> UserGoals:
        key = "training" if preset == "training" else "rest"
        with self._connect() as conn:
            self._ensure_goal_presets(conn, user_id)
            conn.execute(
                """
                UPDATE user_goal_presets
                SET daily_kcal = ?, protein_g = ?, carbs_g = ?, sugar_g = ?,
                    fat_g = ?, saturated_fat_g = ?, fiber_g = ?, salt_g = ?
                WHERE user_id = ? AND preset_key = ?
                """,
                (
                    goals.daily_kcal,
                    goals.protein_g,
                    goals.carbs_g,
                    goals.sugar_g,
                    goals.fat_g,
                    goals.saturated_fat_g,
                    goals.fiber_g,
                    goals.salt_g,
                    user_id,
                    key,
                ),
            )
            if key == "rest":
                conn.execute(
                    """
                    UPDATE user_goals
                    SET daily_kcal = ?, protein_g = ?, carbs_g = ?, sugar_g = ?,
                        fat_g = ?, saturated_fat_g = ?, fiber_g = ?, salt_g = ?
                    WHERE user_id = ?
                    """,
                    (
                        goals.daily_kcal,
                        goals.protein_g,
                        goals.carbs_g,
                        goals.sugar_g,
                        goals.fat_g,
                        goals.saturated_fat_g,
                        goals.fiber_g,
                        goals.salt_g,
                        user_id,
                    ),
                )
        return self.get_goals(user_id=user_id, preset=key)

    # --- Meals CRUD ---

    def create_meal(self, meal: MealLog, user_id: int = 1) -> dict[str, Any]:
        totals = self._compute_totals(meal.items)
        items_json = json.dumps([item.model_dump() for item in meal.items], ensure_ascii=False)
        assumptions_json = json.dumps(meal.assumptions, ensure_ascii=False)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO meal_logs (
                    user_id, logged_date, logged_at, meal_type, meal_name,
                    items_json, assumptions_json, notes, is_favorite, interaction_id,
                    total_kcal, total_protein_g, total_carbs_g, total_sugar_g,
                    total_fat_g, total_saturated_fat_g, total_fiber_g, total_salt_g
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    meal.logged_date.isoformat(),
                    meal.logged_at.isoformat(),
                    meal.meal_type,
                    meal.meal_name,
                    items_json,
                    assumptions_json,
                    meal.notes,
                    1 if meal.is_favorite else 0,
                    meal.interaction_id,
                    totals["total_kcal"],
                    totals["total_protein_g"],
                    totals["total_carbs_g"],
                    totals["total_sugar_g"],
                    totals["total_fat_g"],
                    totals["total_saturated_fat_g"],
                    totals["total_fiber_g"],
                    totals["total_salt_g"],
                ),
            )
            meal_id = cur.lastrowid
            row = conn.execute(
                "SELECT * FROM meal_logs WHERE id = ? AND user_id = ?",
                (meal_id, user_id),
            ).fetchone()
            return self._row_to_meal_dict(row)

    def get_meal(self, meal_id: int, user_id: int = 1) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM meal_logs WHERE id = ? AND user_id = ?",
                (meal_id, user_id),
            ).fetchone()
            return self._row_to_meal_dict(row) if row else None

    def update_meal(
        self,
        meal_id: int,
        *,
        user_id: int = 1,
        meal_name: str,
        meal_type: MealType,
        items: list[FoodItem],
        assumptions: Optional[list[str]] = None,
        notes: Optional[str] = None,
        logged_date: Optional[date] = None,
    ) -> Optional[dict[str, Any]]:
        existing = self.get_meal(meal_id, user_id=user_id)
        if not existing:
            return None

        totals = self._compute_totals(items)
        items_json = json.dumps([item.model_dump() for item in items], ensure_ascii=False)
        assumptions_json = json.dumps(
            assumptions if assumptions is not None else existing["assumptions"],
            ensure_ascii=False,
        )
        new_date = logged_date.isoformat() if logged_date else existing["logged_date"]

        with self._connect() as conn:
            conn.execute(
                """
                UPDATE meal_logs
                SET logged_date = ?, meal_type = ?, meal_name = ?,
                    items_json = ?, assumptions_json = ?, notes = ?,
                    total_kcal = ?, total_protein_g = ?, total_carbs_g = ?, total_sugar_g = ?,
                    total_fat_g = ?, total_saturated_fat_g = ?, total_fiber_g = ?, total_salt_g = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    new_date,
                    meal_type,
                    meal_name,
                    items_json,
                    assumptions_json,
                    notes if notes is not None else existing["notes"],
                    totals["total_kcal"],
                    totals["total_protein_g"],
                    totals["total_carbs_g"],
                    totals["total_sugar_g"],
                    totals["total_fat_g"],
                    totals["total_saturated_fat_g"],
                    totals["total_fiber_g"],
                    totals["total_salt_g"],
                    meal_id,
                    user_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM meal_logs WHERE id = ? AND user_id = ?",
                (meal_id, user_id),
            ).fetchone()
            return self._row_to_meal_dict(row)

    def delete_meal(self, meal_id: int, user_id: int = 1) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM meal_logs WHERE id = ? AND user_id = ?",
                (meal_id, user_id),
            )
            return cur.rowcount > 0

    def toggle_favorite(self, meal_id: int, user_id: int = 1) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT is_favorite FROM meal_logs WHERE id = ? AND user_id = ?",
                (meal_id, user_id),
            ).fetchone()
            if not row:
                return None
            new_val = 0 if row["is_favorite"] else 1
            conn.execute(
                "UPDATE meal_logs SET is_favorite = ? WHERE id = ? AND user_id = ?",
                (new_val, meal_id, user_id),
            )
            updated = conn.execute(
                "SELECT * FROM meal_logs WHERE id = ? AND user_id = ?",
                (meal_id, user_id),
            ).fetchone()
            return self._row_to_meal_dict(updated)

    def relog_meal(
        self,
        meal_id: int,
        target_date: date,
        meal_type: Optional[MealType] = None,
        user_id: int = 1,
    ) -> Optional[dict[str, Any]]:
        existing = self.get_meal(meal_id, user_id=user_id)
        if not existing:
            return None

        items = [FoodItem.model_validate(i) for i in existing["items"]]
        new_meal = MealLog(
            logged_date=target_date,
            logged_at=datetime.now(),
            meal_type=meal_type or existing["meal_type"],
            meal_name=existing["meal_name"],
            items=items,
            assumptions=existing["assumptions"],
            notes=existing["notes"],
            is_favorite=False,
            interaction_id=None,
        )
        return self.create_meal(new_meal, user_id=user_id)

    # --- Queries & Summaries ---

    def get_meals_by_date(self, target_date: date, user_id: int = 1) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM meal_logs WHERE user_id = ? AND logged_date = ? ORDER BY logged_at ASC, id ASC",
                (user_id, target_date.isoformat()),
            ).fetchall()
            return [self._row_to_meal_dict(r) for r in rows]

    def get_daily_summary(self, target_date: date, user_id: int = 1) -> dict[str, Any]:
        habits = self.get_daily_habits(target_date, user_id=user_id)
        day_mode = habits["day_mode"]
        goals = self.get_goals(user_id=user_id, preset=day_mode)
        meals = self.get_meals_by_date(target_date, user_id=user_id)
        totals = {
            "kcal": round(sum(m["total_kcal"] for m in meals), 1),
            "protein_g": round(sum(m["total_protein_g"] for m in meals), 1),
            "carbs_g": round(sum(m["total_carbs_g"] for m in meals), 1),
            "sugar_g": round(sum(m["total_sugar_g"] for m in meals), 1),
            "fat_g": round(sum(m["total_fat_g"] for m in meals), 1),
            "saturated_fat_g": round(sum(m["total_saturated_fat_g"] for m in meals), 1),
            "fiber_g": round(sum(m["total_fiber_g"] for m in meals), 1),
            "salt_g": round(sum(m["total_salt_g"] for m in meals), 2),
        }
        remaining = {
            "kcal": round(goals.daily_kcal - totals["kcal"], 1),
            "protein_g": round(goals.protein_g - totals["protein_g"], 1),
            "carbs_g": round(goals.carbs_g - totals["carbs_g"], 1),
            "sugar_g": round(goals.sugar_g - totals["sugar_g"], 1),
            "fat_g": round(goals.fat_g - totals["fat_g"], 1),
            "saturated_fat_g": round(goals.saturated_fat_g - totals["saturated_fat_g"], 1),
            "fiber_g": round(goals.fiber_g - totals["fiber_g"], 1),
            "salt_g": round(goals.salt_g - totals["salt_g"], 2),
        }
        prev_date_str = (target_date - timedelta(days=1)).isoformat()
        with self._connect() as conn:
            prev_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM meal_logs WHERE user_id = ? AND logged_date = ?",
                (user_id, prev_date_str),
            ).fetchone()
            prev_day_meal_count = int(prev_row["cnt"]) if prev_row else 0

        return {
            "date": target_date.isoformat(),
            "day_mode": day_mode,
            "goals": goals.model_dump(),
            "totals": totals,
            "remaining": remaining,
            "meals": meals,
            "habits": habits,
            "prev_day_meal_count": prev_day_meal_count,
        }

    def copy_day_meals(
        self,
        source_date: date,
        target_date: date,
        user_id: int = 1,
    ) -> list[dict[str, Any]]:
        """Copy all meals from source_date onto target_date as new non-favorite entries."""
        source_meals = self.get_meals_by_date(source_date, user_id=user_id)
        created: list[dict[str, Any]] = []
        for m in source_meals:
            items = [FoodItem.model_validate(i) for i in m["items"]]
            new_meal = MealLog(
                logged_date=target_date,
                logged_at=datetime.now(),
                meal_type=m["meal_type"],
                meal_name=m["meal_name"],
                items=items,
                assumptions=m.get("assumptions") or [],
                notes=m.get("notes"),
                is_favorite=False,
                interaction_id=None,
            )
            created.append(self.create_meal(new_meal, user_id=user_id))
        return created

    def export_user_data(self, user_id: int) -> dict[str, Any]:
        """Export all diary meals, goal presets, daily habits, and weight logs for one user."""
        user = self.get_user_by_id(user_id)
        with self._connect() as conn:
            meals = [
                self._row_to_meal_dict(r)
                for r in conn.execute(
                    "SELECT * FROM meal_logs WHERE user_id = ? ORDER BY logged_date ASC, logged_at ASC, id ASC",
                    (user_id,),
                ).fetchall()
            ]
            habits = [
                {
                    "logged_date": r["logged_date"],
                    "water_ml": int(r["water_ml"]),
                    "checked": json.loads(r["checked_json"]),
                    "day_mode": r["day_mode"],
                }
                for r in conn.execute(
                    "SELECT logged_date, water_ml, checked_json, day_mode FROM daily_habits WHERE user_id = ? ORDER BY logged_date ASC",
                    (user_id,),
                ).fetchall()
            ]
            weights = [
                {"logged_date": r["logged_date"], "weight_kg": float(r["weight_kg"])}
                for r in conn.execute(
                    "SELECT logged_date, weight_kg FROM weight_logs WHERE user_id = ? ORDER BY logged_date ASC",
                    (user_id,),
                ).fetchall()
            ]
        return {
            "exported_at": datetime.now().isoformat(),
            "username": user["username"] if user else str(user_id),
            "goal_presets": self.get_all_goal_presets(user_id=user_id),
            "meals": meals,
            "daily_habits": habits,
            "weight_logs": weights,
        }

    def import_user_data(
        self,
        user_id: int,
        payload: dict[str, Any],
        *,
        replace_existing: bool = False,
    ) -> dict[str, int]:
        """Import a JSON backup into a user's account (merge with deduplication or full replace)."""
        meals_imported = 0
        meals_skipped = 0
        habits_imported = 0
        weights_imported = 0
        goals_updated = 0

        with self._connect() as conn:
            if replace_existing:
                conn.execute("DELETE FROM meal_logs WHERE user_id = ?", (user_id,))
                conn.execute("DELETE FROM daily_habits WHERE user_id = ?", (user_id,))
                conn.execute("DELETE FROM weight_logs WHERE user_id = ?", (user_id,))

            # 1. Goal presets
            presets = payload.get("goal_presets")
            if isinstance(presets, dict):
                self._ensure_goal_presets(conn, user_id)
                for key in ("rest", "training"):
                    raw_g = presets.get(key)
                    if isinstance(raw_g, dict):
                        g = UserGoals.model_validate(raw_g)
                        conn.execute(
                            """
                            UPDATE user_goal_presets
                            SET daily_kcal = ?, protein_g = ?, carbs_g = ?, sugar_g = ?,
                                fat_g = ?, saturated_fat_g = ?, fiber_g = ?, salt_g = ?
                            WHERE user_id = ? AND preset_key = ?
                            """,
                            (
                                g.daily_kcal,
                                g.protein_g,
                                g.carbs_g,
                                g.sugar_g,
                                g.fat_g,
                                g.saturated_fat_g,
                                g.fiber_g,
                                g.salt_g,
                                user_id,
                                key,
                            ),
                        )
                        if key == "rest":
                            conn.execute(
                                """
                                UPDATE user_goals
                                SET daily_kcal = ?, protein_g = ?, carbs_g = ?, sugar_g = ?,
                                    fat_g = ?, saturated_fat_g = ?, fiber_g = ?, salt_g = ?
                                WHERE user_id = ?
                                """,
                                (
                                    g.daily_kcal,
                                    g.protein_g,
                                    g.carbs_g,
                                    g.sugar_g,
                                    g.fat_g,
                                    g.saturated_fat_g,
                                    g.fiber_g,
                                    g.salt_g,
                                    user_id,
                                ),
                            )
                        goals_updated += 1

            # 2. Meals (deduplicate by date + timestamp + meal_name + kcal when merging)
            existing_keys: set[tuple[str, str, str, float]] = set()
            if not replace_existing:
                for r in conn.execute(
                    "SELECT logged_date, logged_at, meal_name, total_kcal FROM meal_logs WHERE user_id = ?",
                    (user_id,),
                ).fetchall():
                    existing_keys.add(
                        (r["logged_date"], r["logged_at"], r["meal_name"], round(float(r["total_kcal"]), 1))
                    )

            for raw_meal in payload.get("meals") or []:
                if not isinstance(raw_meal, dict):
                    continue
                try:
                    logged_date_str = date.fromisoformat(str(raw_meal["logged_date"])).isoformat()
                    logged_at_str = str(raw_meal.get("logged_at") or f"{logged_date_str}T12:00:00")
                    meal_type = str(raw_meal.get("meal_type") or "lunch")
                    meal_name = str(raw_meal.get("meal_name") or "Jídlo").strip() or "Jídlo"
                    items_raw = raw_meal.get("items") or []
                    items = [FoodItem.model_validate(i) for i in items_raw]
                    if items:
                        totals = self._compute_totals(items)
                        items_json = json.dumps([i.model_dump() for i in items], ensure_ascii=False)
                    else:
                        totals = {
                            "total_kcal": round(float(raw_meal.get("total_kcal") or 0), 1),
                            "total_protein_g": round(float(raw_meal.get("total_protein_g") or 0), 1),
                            "total_carbs_g": round(float(raw_meal.get("total_carbs_g") or 0), 1),
                            "total_sugar_g": round(float(raw_meal.get("total_sugar_g") or 0), 1),
                            "total_fat_g": round(float(raw_meal.get("total_fat_g") or 0), 1),
                            "total_saturated_fat_g": round(float(raw_meal.get("total_saturated_fat_g") or 0), 1),
                            "total_fiber_g": round(float(raw_meal.get("total_fiber_g") or 0), 1),
                            "total_salt_g": round(float(raw_meal.get("total_salt_g") or 0), 2),
                        }
                        items_json = "[]"

                    dedup_key = (logged_date_str, logged_at_str, meal_name, totals["total_kcal"])
                    if dedup_key in existing_keys:
                        meals_skipped += 1
                        continue
                    existing_keys.add(dedup_key)

                    assumptions = raw_meal.get("assumptions") or []
                    conn.execute(
                        """
                        INSERT INTO meal_logs (
                            user_id, logged_date, logged_at, meal_type, meal_name,
                            items_json, assumptions_json, notes, is_favorite, interaction_id,
                            total_kcal, total_protein_g, total_carbs_g, total_sugar_g,
                            total_fat_g, total_saturated_fat_g, total_fiber_g, total_salt_g
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            user_id,
                            logged_date_str,
                            logged_at_str,
                            meal_type,
                            meal_name,
                            items_json,
                            json.dumps(assumptions, ensure_ascii=False),
                            raw_meal.get("notes"),
                            1 if raw_meal.get("is_favorite") else 0,
                            raw_meal.get("interaction_id"),
                            totals["total_kcal"],
                            totals["total_protein_g"],
                            totals["total_carbs_g"],
                            totals["total_sugar_g"],
                            totals["total_fat_g"],
                            totals["total_saturated_fat_g"],
                            totals["total_fiber_g"],
                            totals["total_salt_g"],
                        ),
                    )
                    meals_imported += 1
                except Exception:
                    meals_skipped += 1

            # 3. Daily habits
            for raw_h in payload.get("daily_habits") or []:
                if not isinstance(raw_h, dict) or not raw_h.get("logged_date"):
                    continue
                try:
                    d_str = date.fromisoformat(str(raw_h["logged_date"])).isoformat()
                    water_ml = max(0, min(15000, int(raw_h.get("water_ml") or 0)))
                    checked = [str(s).strip() for s in (raw_h.get("checked") or []) if str(s).strip()]
                    day_mode = "training" if raw_h.get("day_mode") == "training" else "rest"
                    conn.execute(
                        """
                        INSERT INTO daily_habits (user_id, logged_date, water_ml, checked_json, day_mode)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(user_id, logged_date) DO UPDATE SET
                            water_ml = excluded.water_ml,
                            checked_json = excluded.checked_json,
                            day_mode = excluded.day_mode
                        """,
                        (user_id, d_str, water_ml, json.dumps(checked, ensure_ascii=False), day_mode),
                    )
                    habits_imported += 1
                except Exception:
                    continue

            # 4. Weight logs
            for raw_w in payload.get("weight_logs") or []:
                if not isinstance(raw_w, dict) or not raw_w.get("logged_date"):
                    continue
                try:
                    d_str = date.fromisoformat(str(raw_w["logged_date"])).isoformat()
                    w_val = round(float(raw_w["weight_kg"]), 1)
                    if 20 < w_val < 350:
                        conn.execute(
                            """
                            INSERT INTO weight_logs (user_id, logged_date, weight_kg)
                            VALUES (?, ?, ?)
                            ON CONFLICT(user_id, logged_date) DO UPDATE SET
                                weight_kg = excluded.weight_kg
                            """,
                            (user_id, d_str, w_val),
                        )
                        weights_imported += 1
                except Exception:
                    continue

        return {
            "meals_imported": meals_imported,
            "meals_skipped": meals_skipped,
            "habits_imported": habits_imported,
            "weights_imported": weights_imported,
            "goals_updated": goals_updated,
        }

    def get_coach_context(self, user_id: int, target_date: date) -> dict[str, Any]:
        """Build a compact snapshot of the user's diary, 14-day trends, weight, and favorites for the AI Coach."""
        user = self.get_user_by_id(user_id)
        today = self.get_daily_summary(target_date, user_id=user_id)
        stats_14d = self.get_weekly_stats(target_date, days=14, user_id=user_id)
        weight_30d = self.get_weight_history(target_date, days=30, user_id=user_id)
        favorites = self.get_favorites(user_id=user_id)[:12]

        # Concrete meal list for the previous 3 days so the Coach can inspect what drove recent macros
        prev_start = (target_date - timedelta(days=3)).isoformat()
        prev_end = (target_date - timedelta(days=1)).isoformat()
        with self._connect() as conn:
            recent_rows = conn.execute(
                """
                SELECT logged_date, meal_type, meal_name, total_kcal,
                       total_protein_g, total_carbs_g, total_fat_g
                FROM meal_logs
                WHERE user_id = ? AND logged_date BETWEEN ? AND ?
                ORDER BY logged_date DESC, id ASC
                """,
                (user_id, prev_start, prev_end),
            ).fetchall()

        recent_3d_meals: dict[str, list[dict[str, Any]]] = {}
        for r in recent_rows:
            recent_3d_meals.setdefault(r["logged_date"], []).append(
                {
                    "slot": r["meal_type"],
                    "name": r["meal_name"],
                    "kcal": r["total_kcal"],
                    "P": r["total_protein_g"],
                    "C": r["total_carbs_g"],
                    "F": r["total_fat_g"],
                }
            )

        logged_days = [d for d in stats_14d["days"] if d["meal_count"] > 0]
        n = len(logged_days)
        avg_14d = (
            {
                "logged_days": n,
                "kcal": round(sum(d["kcal"] for d in logged_days) / n, 1),
                "protein_g": round(sum(d["protein_g"] for d in logged_days) / n, 1),
                "carbs_g": round(sum(d["carbs_g"] for d in logged_days) / n, 1),
                "sugar_g": round(sum(d["sugar_g"] for d in logged_days) / n, 1),
                "fat_g": round(sum(d["fat_g"] for d in logged_days) / n, 1),
                "saturated_fat_g": round(sum(d["saturated_fat_g"] for d in logged_days) / n, 1),
                "fiber_g": round(sum(d["fiber_g"] for d in logged_days) / n, 1),
                "salt_g": round(sum(d["salt_g"] for d in logged_days) / n, 2),
            }
            if n > 0
            else {"logged_days": 0}
        )

        return {
            "today_date": target_date.isoformat(),
            "day_mode": today["day_mode"],
            "today_goals": today["goals"],
            "today_totals": today["totals"],
            "today_remaining": today["remaining"],
            "today_meals": [
                {
                    "slot": m["meal_type"],
                    "name": m["meal_name"],
                    "kcal": m["total_kcal"],
                    "P": m["total_protein_g"],
                    "C": m["total_carbs_g"],
                    "sugar": m["total_sugar_g"],
                    "F": m["total_fat_g"],
                    "sat_fat": m["total_saturated_fat_g"],
                    "fiber": m["total_fiber_g"],
                }
                for m in today["meals"]
            ],
            "today_habits": {
                "water_ml": today["habits"]["water_ml"],
                "water_goal_ml": today["habits"]["water_goal_ml"],
                "checked_supplements": today["habits"]["checked"],
                "all_supplements": today["habits"]["supplements"],
            },
            "last_14_days_averages": avg_14d,
            "recent_3_days_meals": recent_3d_meals,
            "last_14_days_daily": [
                {
                    "date": d["logged_date"],
                    "kcal": d["kcal"],
                    "P": d["protein_g"],
                    "C": d["carbs_g"],
                    "sugar": d["sugar_g"],
                    "F": d["fat_g"],
                    "sat_fat": d["saturated_fat_g"],
                    "fiber": d["fiber_g"],
                }
                for d in logged_days
            ],
            "weight_30d": {
                "latest": weight_30d["latest"],
                "delta_kg": weight_30d["delta_kg"],
                "recent": weight_30d["entries"][-10:],
            },
            "goal_presets": self.get_all_goal_presets(user_id=user_id),
            "tdee_profile": user.get("tdee_profile") if user else None,
            "favorite_meals": [
                {
                    "name": f["meal_name"],
                    "kcal": f["total_kcal"],
                    "P": f["total_protein_g"],
                    "C": f["total_carbs_g"],
                    "F": f["total_fat_g"],
                }
                for f in favorites
            ],
        }

    def get_favorites(self, user_id: int = 1) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM meal_logs WHERE user_id = ? AND is_favorite = 1 ORDER BY id DESC",
                (user_id,),
            ).fetchall()
            return [self._row_to_meal_dict(r) for r in rows]

    def get_recent_meals(self, limit: int = 15, user_id: int = 1) -> list[dict[str, Any]]:
        fetch_limit = max(limit * 5, 150)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM meal_logs WHERE user_id = ? ORDER BY logged_at DESC, id DESC LIMIT ?",
                (user_id, fetch_limit),
            ).fetchall()
        deduped: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for r in rows:
            meal = self._row_to_meal_dict(r)
            key = (meal["meal_name"].strip().lower(), meal["meal_type"])
            if key in seen:
                continue
            seen.add(key)
            deduped.append(meal)
            if len(deduped) >= limit:
                break
        return deduped

    def get_adaptive_tdee(self, end_date: date, user_id: int = 1) -> Optional[dict[str, Any]]:
        """Estimate real maintenance kcal (adaptive TDEE) from logged calories + 7d MA weight trend."""
        weight_data = self.get_weight_history(end_date, days=28, user_id=user_id)
        entries = weight_data["entries"]
        if len(entries) < 2:
            return None

        # Prefer ~14-day window if we have at least 7 days of span; otherwise widen up to 28 days
        cutoff_14 = (end_date - timedelta(days=14)).isoformat()
        recent_14 = [e for e in entries if e["logged_date"] >= cutoff_14]
        chosen = recent_14 if (
            len(recent_14) >= 2
            and (date.fromisoformat(recent_14[-1]["logged_date"]) - date.fromisoformat(recent_14[0]["logged_date"])).days >= 6
        ) else entries

        d_first = date.fromisoformat(chosen[0]["logged_date"])
        d_last = date.fromisoformat(chosen[-1]["logged_date"])
        span_days = (d_last - d_first).days
        if span_days < 6:
            return None

        with self._connect() as conn:
            kcal_rows = conn.execute(
                """
                SELECT logged_date, SUM(total_kcal) AS kcal
                FROM meal_logs
                WHERE user_id = ? AND logged_date BETWEEN ? AND ?
                GROUP BY logged_date
                HAVING SUM(total_kcal) > 0
                """,
                (user_id, d_first.isoformat(), d_last.isoformat()),
            ).fetchall()

        if len(kcal_rows) < 5:
            return None

        avg_kcal = sum(float(r["kcal"]) for r in kcal_rows) / len(kcal_rows)
        delta_ma7 = float(chosen[-1]["ma7_kg"]) - float(chosen[0]["ma7_kg"])
        daily_surplus = (delta_ma7 * 7700.0) / span_days
        estimated_tdee = round(avg_kcal - daily_surplus)
        if estimated_tdee < 1000 or estimated_tdee > 6500:
            return None

        kg_per_week = round((delta_ma7 * 7.0) / span_days, 2)
        return {
            "estimated_tdee_kcal": int(estimated_tdee),
            "avg_intake_kcal": int(round(avg_kcal)),
            "kg_per_week": kg_per_week,
            "span_days": span_days,
            "logged_calorie_days": len(kcal_rows),
            "weight_points": len(chosen),
        }

    def get_weekly_stats(self, end_date: date, days: int = 7, user_id: int = 1) -> dict[str, Any]:
        presets = self.get_all_goal_presets(user_id=user_id)
        goals = presets["rest"]
        start_date = end_date - timedelta(days=days - 1)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    logged_date,
                    ROUND(SUM(total_kcal), 1) AS kcal,
                    ROUND(SUM(total_protein_g), 1) AS protein_g,
                    ROUND(SUM(total_carbs_g), 1) AS carbs_g,
                    ROUND(SUM(total_sugar_g), 1) AS sugar_g,
                    ROUND(SUM(total_fat_g), 1) AS fat_g,
                    ROUND(SUM(total_saturated_fat_g), 1) AS saturated_fat_g,
                    ROUND(SUM(total_fiber_g), 1) AS fiber_g,
                    ROUND(SUM(total_salt_g), 2) AS salt_g,
                    COUNT(*) AS meal_count
                FROM meal_logs
                WHERE user_id = ? AND logged_date BETWEEN ? AND ?
                GROUP BY logged_date
                ORDER BY logged_date ASC
                """,
                (user_id, start_date.isoformat(), end_date.isoformat()),
            ).fetchall()
            mode_rows = conn.execute(
                """
                SELECT logged_date, day_mode
                FROM daily_habits
                WHERE user_id = ? AND logged_date BETWEEN ? AND ?
                """,
                (user_id, start_date.isoformat(), end_date.isoformat()),
            ).fetchall()

        by_date = {r["logged_date"]: dict(r) for r in rows}
        modes_by_date = {
            r["logged_date"]: ("training" if r["day_mode"] == "training" else "rest")
            for r in mode_rows
        }
        series = []
        for offset in range(days):
            d = (start_date + timedelta(days=offset)).isoformat()
            mode = modes_by_date.get(d, "rest")
            day_goal_kcal = float(presets[mode]["daily_kcal"])
            entry = by_date.get(
                d,
                {
                    "logged_date": d,
                    "kcal": 0.0,
                    "protein_g": 0.0,
                    "carbs_g": 0.0,
                    "sugar_g": 0.0,
                    "fat_g": 0.0,
                    "saturated_fat_g": 0.0,
                    "fiber_g": 0.0,
                    "salt_g": 0.0,
                    "meal_count": 0,
                },
            )
            entry["day_mode"] = mode
            entry["goal_kcal"] = day_goal_kcal
            series.append(entry)

        logged_days = [s for s in series if s["meal_count"] > 0]
        avg_kcal = (
            round(sum(s["kcal"] for s in logged_days) / len(logged_days), 1)
            if logged_days
            else 0.0
        )
        avg_protein = (
            round(sum(s["protein_g"] for s in logged_days) / len(logged_days), 1)
            if logged_days
            else 0.0
        )
        return {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "goals": goals,
            "presets": presets,
            "average_kcal": avg_kcal,
            "average_protein_g": avg_protein,
            "days": series,
        }
