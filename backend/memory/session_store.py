"""
backend/memory/session_store.py
--------------------------------
SQLite persistence layer — three tables:

  sessions  → one row per browser session (session_id, created_at, updated_at)
  messages  → full conversation history (role, content, timestamp)
  entities  → extracted user facts (name, budget, dietary, pace, style, etc.)

All operations are async via aiosqlite.
The DB file lives at database/sessions.db (set in config.py).

Usage:
    store = await get_session_store()
    await store.save_message(session_id, "user", "I'm vegetarian")
    history = await store.get_history(session_id)
    entities = await store.get_entities(session_id)
    await store.upsert_entities(session_id, {"dietary": ["vegetarian"]})
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import aiosqlite
import structlog

logger = structlog.get_logger(__name__)

# ── Schema ─────────────────────────────────────────────────────────────────────

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS sessions (
    session_id   TEXT PRIMARY KEY,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    message_count INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   TEXT NOT NULL,
    role         TEXT NOT NULL CHECK(role IN ('user','assistant','system')),
    content      TEXT NOT NULL,
    timestamp    TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS entities (
    session_id              TEXT PRIMARY KEY,
    name                    TEXT,
    home_city               TEXT,
    budget_usd              INTEGER,
    pace                    TEXT,
    travel_style            TEXT,   -- JSON array
    dietary_restrictions    TEXT,   -- JSON array
    accessibility_needs     TEXT,   -- JSON array
    companion_type          TEXT,   -- solo/couple/family/group
    trip_duration_days      INTEGER,
    preferred_accommodation TEXT,   -- budget/mid/luxury
    updated_at              TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conversation_summaries (
    session_id   TEXT PRIMARY KEY,
    summary      TEXT NOT NULL,
    covers_up_to INTEGER NOT NULL,  -- message id up to which was summarised
    updated_at   TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id);
CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp);
"""


# ── Store class ────────────────────────────────────────────────────────────────

class SessionStore:
    """Async SQLite session store."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._initialised = False

    async def _ensure_db(self) -> None:
        if self._initialised:
            return
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self._db_path) as db:
            await db.executescript(_SCHEMA)
            await db.commit()
        self._initialised = True
        logger.info("session_db_ready", path=self._db_path)

    # ── Session lifecycle ──────────────────────────────────────────────────────

    async def ensure_session(self, session_id: str) -> None:
        """Create session row if it doesn't exist."""
        await self._ensure_db()
        now = _now()
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                """
                INSERT OR IGNORE INTO sessions (session_id, created_at, updated_at)
                VALUES (?, ?, ?)
                """,
                (session_id, now, now),
            )
            await db.commit()

    async def delete_session(self, session_id: str) -> None:
        """Delete session and all related data (cascade)."""
        await self._ensure_db()
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            await db.commit()
        logger.info("session_deleted", session_id=session_id)

    async def list_sessions(self, limit: int = 50) -> list[dict]:
        await self._ensure_db()
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit,)
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ── Message history ────────────────────────────────────────────────────────

    async def save_message(self, session_id: str, role: str, content: str) -> int:
        """Append a message to the session history. Returns the new message id."""
        await self.ensure_session(session_id)
        now = _now()
        async with aiosqlite.connect(self._db_path) as db:
            cur = await db.execute(
                """
                INSERT INTO messages (session_id, role, content, timestamp)
                VALUES (?, ?, ?, ?)
                """,
                (session_id, role, content, now),
            )
            await db.execute(
                """
                UPDATE sessions
                SET updated_at = ?, message_count = message_count + 1
                WHERE session_id = ?
                """,
                (now, session_id),
            )
            await db.commit()
            return cur.lastrowid

    async def get_history(
        self,
        session_id: str,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, str]]:
        """
        Return message history as a list of {role, content, timestamp} dicts.
        Most recent `limit` messages, ordered oldest-first for LLM consumption.
        """
        await self._ensure_db()
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT role, content, timestamp
                FROM messages
                WHERE session_id = ?
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (session_id, limit, offset),
            ) as cur:
                rows = await cur.fetchall()
        # Reverse so oldest is first (correct order for LLM)
        return [dict(r) for r in reversed(rows)]

    async def get_message_count(self, session_id: str) -> int:
        await self._ensure_db()
        async with aiosqlite.connect(self._db_path) as db:
            async with db.execute(
                "SELECT message_count FROM sessions WHERE session_id = ?",
                (session_id,),
            ) as cur:
                row = await cur.fetchone()
        return row[0] if row else 0

    async def clear_history(self, session_id: str) -> None:
        """Delete all messages but keep the session and entities."""
        await self._ensure_db()
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                "DELETE FROM messages WHERE session_id = ?", (session_id,)
            )
            await db.execute(
                "UPDATE sessions SET message_count = 0 WHERE session_id = ?",
                (session_id,),
            )
            await db.commit()

    # ── Entity / user profile ──────────────────────────────────────────────────

    async def get_entities(self, session_id: str) -> dict[str, Any]:
        """
        Return the stored user profile for a session.
        JSON array fields (dietary, travel_style, etc.) are decoded to Python lists.
        Returns an empty dict if no entities stored yet.
        """
        await self._ensure_db()
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM entities WHERE session_id = ?", (session_id,)
            ) as cur:
                row = await cur.fetchone()

        if not row:
            return {}

        data = dict(row)
        data.pop("session_id", None)
        data.pop("updated_at", None)

        # Decode JSON array fields
        for field in ("travel_style", "dietary_restrictions", "accessibility_needs"):
            raw = data.get(field)
            if raw:
                try:
                    data[field] = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    data[field] = []
            else:
                data[field] = []

        # Remove None values for a clean dict
        return {k: v for k, v in data.items() if v is not None and v != []}

    async def upsert_entities(self, session_id: str, updates: dict[str, Any]) -> None:
        """
        Merge `updates` into the entity row for this session.
        Lists are merged (union), scalars are overwritten.
        Ignores None values — partial updates are safe.
        """
        await self.ensure_session(session_id)

        # Load existing
        existing = await self.get_entities(session_id)

        # Merge: lists union, scalars overwrite
        merged = dict(existing)
        for key, value in updates.items():
            if value is None:
                continue
            if isinstance(value, list) and isinstance(merged.get(key), list):
                # Union, preserve order, deduplicate
                merged[key] = list(dict.fromkeys(merged[key] + value))
            else:
                merged[key] = value

        now = _now()

        # Serialise lists to JSON strings
        def _ser(v: Any) -> Any:
            return json.dumps(v) if isinstance(v, list) else v

        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                """
                INSERT INTO entities (
                    session_id, name, home_city, budget_usd, pace,
                    travel_style, dietary_restrictions, accessibility_needs,
                    companion_type, trip_duration_days, preferred_accommodation,
                    updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(session_id) DO UPDATE SET
                    name                    = excluded.name,
                    home_city               = excluded.home_city,
                    budget_usd              = excluded.budget_usd,
                    pace                    = excluded.pace,
                    travel_style            = excluded.travel_style,
                    dietary_restrictions    = excluded.dietary_restrictions,
                    accessibility_needs     = excluded.accessibility_needs,
                    companion_type          = excluded.companion_type,
                    trip_duration_days      = excluded.trip_duration_days,
                    preferred_accommodation = excluded.preferred_accommodation,
                    updated_at              = excluded.updated_at
                """,
                (
                    session_id,
                    merged.get("name"),
                    merged.get("home_city"),
                    merged.get("budget_usd"),
                    merged.get("pace"),
                    _ser(merged.get("travel_style", [])),
                    _ser(merged.get("dietary_restrictions", [])),
                    _ser(merged.get("accessibility_needs", [])),
                    merged.get("companion_type"),
                    merged.get("trip_duration_days"),
                    merged.get("preferred_accommodation"),
                    now,
                ),
            )
            await db.commit()

        logger.debug("entities_upserted", session_id=session_id, keys=list(updates.keys()))

    # ── Conversation summary ───────────────────────────────────────────────────

    async def save_summary(self, session_id: str, summary: str, covers_up_to: int) -> None:
        await self.ensure_session(session_id)
        now = _now()
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                """
                INSERT INTO conversation_summaries
                    (session_id, summary, covers_up_to, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    summary      = excluded.summary,
                    covers_up_to = excluded.covers_up_to,
                    updated_at   = excluded.updated_at
                """,
                (session_id, summary, covers_up_to, now),
            )
            await db.commit()

    async def get_summary(self, session_id: str) -> Optional[dict]:
        await self._ensure_db()
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT summary, covers_up_to, updated_at FROM conversation_summaries WHERE session_id = ?",
                (session_id,),
            ) as cur:
                row = await cur.fetchone()
        return dict(row) if row else None


# ── Helpers ────────────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Singleton ──────────────────────────────────────────────────────────────────

_store_instance: Optional[SessionStore] = None


async def get_session_store() -> SessionStore:
    """Return the singleton SessionStore, initialised on first call."""
    global _store_instance
    if _store_instance is None:
        from backend.config import get_settings
        settings = get_settings()
        _store_instance = SessionStore(settings.db_path)
        await _store_instance._ensure_db()
    return _store_instance