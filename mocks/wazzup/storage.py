"""SQLite-хранилище мока Wazzup (без зависимостей от app.*)."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class WazzupStorage:
    """Хранилище событий, попыток доставки, исходящих сообщений и сбоев."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._initialized = False
        self._lock = threading.Lock()

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            if self.db_path != ":memory:":
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS events (
                        event_id TEXT PRIMARY KEY,
                        channel TEXT NOT NULL,
                        chat_id TEXT NOT NULL,
                        message_id TEXT NOT NULL,
                        body TEXT NOT NULL,
                        signature TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS deliveries (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_id TEXT NOT NULL,
                        ok INTEGER NOT NULL,
                        status_code INTEGER,
                        response TEXT,
                        error TEXT,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS messages (
                        message_id TEXT PRIMARY KEY,
                        channel TEXT NOT NULL,
                        chat_id TEXT NOT NULL,
                        text TEXT NOT NULL,
                        message_type TEXT NOT NULL,
                        status TEXT NOT NULL,
                        idempotency_key TEXT,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS fault_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        fail_next_outbound INTEGER NOT NULL DEFAULT 0,
                        status_code INTEGER NOT NULL DEFAULT 503
                    );
                    INSERT OR IGNORE INTO fault_state (id, fail_next_outbound, status_code)
                    VALUES (1, 0, 503);
                    """
                )
                columns = {
                    row["name"] for row in conn.execute("PRAGMA table_info(messages)").fetchall()
                }
                if "idempotency_key" not in columns:
                    conn.execute("ALTER TABLE messages ADD COLUMN idempotency_key TEXT")
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_messages_idempotency_key "
                    "ON messages(idempotency_key) WHERE idempotency_key IS NOT NULL"
                )
            self._initialized = True

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def save_event(
        self,
        *,
        event_id: str,
        channel: str,
        chat_id: str,
        message_id: str,
        body: str,
        signature: str,
    ) -> None:
        self._ensure_initialized()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO events (
                    event_id, channel, chat_id, message_id, body, signature, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, channel, chat_id, message_id, body, signature, utcnow_iso()),
            )

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_events(
        self, *, channel: str | None = None, chat_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        self._ensure_initialized()
        clauses = []
        params: list[Any] = []
        if channel:
            clauses.append("channel = ?")
            params.append(channel)
        if chat_id:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT * FROM events {where} ORDER BY created_at, event_id LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def add_delivery(self, event_id: str, delivery: dict[str, Any]) -> list[dict[str, Any]]:
        self._ensure_initialized()
        response = delivery.get("response")
        response_text = None if response is None else json.dumps(response, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO deliveries (event_id, ok, status_code, response, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    1 if delivery.get("ok") else 0,
                    delivery.get("status_code"),
                    response_text,
                    delivery.get("error"),
                    utcnow_iso(),
                ),
            )
        return self.get_deliveries(event_id)

    def get_deliveries(self, event_id: str) -> list[dict[str, Any]]:
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM deliveries WHERE event_id = ? ORDER BY id", (event_id,)
            ).fetchall()
        deliveries = []
        for row in rows:
            response = None
            if row["response"] is not None:
                try:
                    response = json.loads(row["response"])
                except json.JSONDecodeError:
                    response = row["response"]
            deliveries.append(
                {
                    "id": row["id"],
                    "event_id": row["event_id"],
                    "ok": bool(row["ok"]),
                    "status_code": row["status_code"],
                    "response": response,
                    "error": row["error"],
                    "created_at": row["created_at"],
                }
            )
        return deliveries

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "message_id": row["message_id"],
            "channel": row["channel"],
            "chat_id": row["chat_id"],
            "text": row["text"],
            "message_type": row["message_type"],
            "status": row["status"],
            "idempotency_key": row["idempotency_key"],
            "created_at": row["created_at"],
        }

    def get_message_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM messages WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
        return self._row_to_message(row) if row is not None else None

    def save_message(
        self,
        *,
        message_id: str,
        channel: str,
        chat_id: str,
        text: str,
        message_type: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._ensure_initialized()
        if idempotency_key:
            existing = self.get_message_by_idempotency_key(idempotency_key)
            if existing is not None:
                return {**existing, "duplicate": True}
        created_at = utcnow_iso()
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO messages (
                        message_id, channel, chat_id, text, message_type, status,
                        idempotency_key, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        message_id,
                        channel,
                        chat_id,
                        text,
                        message_type,
                        "accepted",
                        idempotency_key,
                        created_at,
                    ),
                )
        except sqlite3.IntegrityError:
            if idempotency_key:
                existing = self.get_message_by_idempotency_key(idempotency_key)
                if existing is not None:
                    return {**existing, "duplicate": True}
            raise
        return {
            "message_id": message_id,
            "channel": channel,
            "chat_id": chat_id,
            "text": text,
            "message_type": message_type,
            "status": "accepted",
            "idempotency_key": idempotency_key,
            "created_at": created_at,
            "duplicate": False,
        }

    def list_messages(
        self, *, channel: str | None = None, chat_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        self._ensure_initialized()
        clauses = []
        params: list[Any] = []
        if channel:
            clauses.append("channel = ?")
            params.append(channel)
        if chat_id:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT * FROM messages {where} ORDER BY created_at, message_id LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_message(row) for row in rows]

    def set_faults(self, *, fail_next_outbound: int, status_code: int) -> dict[str, int]:
        self._ensure_initialized()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE fault_state
                SET fail_next_outbound = ?, status_code = ?
                WHERE id = 1
                """,
                (fail_next_outbound, status_code),
            )
        return {"fail_next_outbound": fail_next_outbound, "status_code": status_code}

    def get_faults(self) -> dict[str, int]:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM fault_state WHERE id = 1").fetchone()
        return {
            "fail_next_outbound": int(row["fail_next_outbound"]),
            "status_code": int(row["status_code"]),
        }

    def consume_fault(self) -> int | None:
        """Если активен сбой — уменьшить счётчик и вернуть status_code."""
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM fault_state WHERE id = 1").fetchone()
            remaining = int(row["fail_next_outbound"])
            if remaining <= 0:
                return None
            status_code = int(row["status_code"])
            conn.execute(
                "UPDATE fault_state SET fail_next_outbound = ? WHERE id = 1",
                (remaining - 1,),
            )
        return status_code

    def reset(self) -> None:
        self._ensure_initialized()
        with self._connect() as conn:
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM deliveries")
            conn.execute("DELETE FROM messages")
            conn.execute(
                "UPDATE fault_state SET fail_next_outbound = 0, status_code = 503 WHERE id = 1"
            )
