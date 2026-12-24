"""SQLite-хранилище мока Битрикс24 (без зависимостей от app.*)."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SEED_USERS = [
    (900, "Администратор", None),
    (901, "Трекер", None),
    (101, "Специалист по реализации", None),
    (102, "Резервный специалист по реализации", None),
    (103, "Главный бухгалтер", None),
]

SEED_COMPANIES = [
    ("1", "ООО Ромашка"),
    ("2", "ООО Лютик"),
]


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class BitrixStorage:
    """Хранилище задач, комментариев, пользователей, компаний и очереди сбоев."""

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
                    CREATE TABLE IF NOT EXISTS users (
                        id INTEGER PRIMARY KEY,
                        name TEXT NOT NULL,
                        email TEXT,
                        active INTEGER NOT NULL DEFAULT 1
                    );
                    CREATE TABLE IF NOT EXISTS companies (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS tasks (
                        id INTEGER PRIMARY KEY,
                        title TEXT NOT NULL,
                        description TEXT NOT NULL,
                        responsible_id INTEGER NOT NULL,
                        created_by INTEGER NOT NULL,
                        deadline TEXT,
                        priority INTEGER NOT NULL,
                        status INTEGER NOT NULL,
                        tags TEXT NOT NULL,
                        uf_crm_task TEXT NOT NULL,
                        uf_fields TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS comments (
                        id INTEGER PRIMARY KEY,
                        task_id INTEGER NOT NULL,
                        author_id INTEGER NOT NULL,
                        post_message TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS faults (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        method TEXT,
                        remaining INTEGER NOT NULL,
                        status_code INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS state (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    """
                )
                for user_id, name, email in SEED_USERS:
                    conn.execute(
                        "INSERT OR IGNORE INTO users (id, name, email, active) VALUES (?, ?, ?, 1)",
                        (user_id, name, email),
                    )
                for company_id, title in SEED_COMPANIES:
                    conn.execute(
                        "INSERT OR IGNORE INTO companies (id, title) VALUES (?, ?)",
                        (company_id, title),
                    )
                conn.execute(
                    "INSERT OR IGNORE INTO state (key, value) VALUES ('next_task_id', '1000')"
                )
                conn.execute(
                    "INSERT OR IGNORE INTO state (key, value) VALUES ('next_comment_id', '1')"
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

    @staticmethod
    def _next_counter(conn: sqlite3.Connection, key: str) -> int:
        row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        value = int(row["value"]) if row is not None else 0
        conn.execute(
            "INSERT INTO state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value + 1)),
        )
        return value

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "name": row["name"],
            "email": row["email"],
            "active": bool(row["active"]),
        }

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "title": row["title"],
            "description": row["description"],
            "responsibleId": int(row["responsible_id"]),
            "createdBy": int(row["created_by"]),
            "deadline": row["deadline"],
            "priority": int(row["priority"]),
            "status": int(row["status"]),
            "tags": json.loads(row["tags"]),
            "ufCrmTask": json.loads(row["uf_crm_task"]),
            "ufFields": json.loads(row["uf_fields"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    @staticmethod
    def _row_to_comment(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "taskId": int(row["task_id"]),
            "authorId": int(row["author_id"]),
            "postMessage": row["post_message"],
            "createdAt": row["created_at"],
        }

    # --- Пользователи и компании ---

    def list_users(self) -> list[dict[str, Any]]:
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
        return [self._row_to_user(row) for row in rows]

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._row_to_user(row) if row is not None else None

    def user_exists(self, user_id: int) -> bool:
        return self.get_user(user_id) is not None

    def list_companies(self) -> list[dict[str, str]]:
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM companies ORDER BY id").fetchall()
        return [{"ID": row["id"], "TITLE": row["title"]} for row in rows]

    # --- Задачи ---

    def create_task(self, data: dict[str, Any]) -> dict[str, Any]:
        self._ensure_initialized()
        now = utcnow_iso()
        with self._connect() as conn:
            task_id = self._next_counter(conn, "next_task_id")
            conn.execute(
                """
                INSERT INTO tasks (
                    id, title, description, responsible_id, created_by, deadline,
                    priority, status, tags, uf_crm_task, uf_fields, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    data["title"],
                    data["description"],
                    data["responsible_id"],
                    data["created_by"],
                    data.get("deadline"),
                    data["priority"],
                    data["status"],
                    json.dumps(data.get("tags", []), ensure_ascii=False),
                    json.dumps(data.get("uf_crm_task", []), ensure_ascii=False),
                    json.dumps(data.get("uf_fields", {}), ensure_ascii=False),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row)

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row is not None else None

    def update_task(self, task_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
        self._ensure_initialized()
        now = utcnow_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE tasks
                SET title = ?, description = ?, responsible_id = ?, created_by = ?,
                    deadline = ?, priority = ?, status = ?, tags = ?, uf_crm_task = ?,
                    uf_fields = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    data["title"],
                    data["description"],
                    data["responsible_id"],
                    data["created_by"],
                    data.get("deadline"),
                    data["priority"],
                    data["status"],
                    json.dumps(data.get("tags", []), ensure_ascii=False),
                    json.dumps(data.get("uf_crm_task", []), ensure_ascii=False),
                    json.dumps(data.get("uf_fields", {}), ensure_ascii=False),
                    now,
                    task_id,
                ),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(updated)

    def list_tasks(self) -> list[dict[str, Any]]:
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
        return [self._row_to_task(row) for row in rows]

    # --- Комментарии ---

    def add_comment(self, task_id: int, author_id: int, post_message: str) -> int:
        self._ensure_initialized()
        with self._connect() as conn:
            comment_id = self._next_counter(conn, "next_comment_id")
            conn.execute(
                """
                INSERT INTO comments (id, task_id, author_id, post_message, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (comment_id, task_id, author_id, post_message, utcnow_iso()),
            )
        return comment_id

    def list_comments(self, task_id: int) -> list[dict[str, Any]]:
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM comments WHERE task_id = ? ORDER BY id", (task_id,)
            ).fetchall()
        return [self._row_to_comment(row) for row in rows]

    # --- Сбои ---

    def add_fault(self, *, method: str | None, fail_next: int, status_code: int) -> None:
        self._ensure_initialized()
        with self._connect() as conn:
            if fail_next <= 0:
                if method is None:
                    conn.execute("DELETE FROM faults")
                else:
                    conn.execute("DELETE FROM faults WHERE method = ?", (method,))
                return
            conn.execute(
                "INSERT INTO faults (method, remaining, status_code) VALUES (?, ?, ?)",
                (method, fail_next, status_code),
            )

    def list_faults(self) -> list[dict[str, Any]]:
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM faults WHERE remaining > 0 ORDER BY id").fetchall()
        return [
            {
                "method": row["method"],
                "fail_next": int(row["remaining"]),
                "status_code": int(row["status_code"]),
            }
            for row in rows
        ]

    def consume_fault(self, method: str) -> int | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM faults
                WHERE remaining > 0 AND (method IS NULL OR method = ?)
                ORDER BY id LIMIT 1
                """,
                (method,),
            ).fetchone()
            if row is None:
                return None
            remaining = int(row["remaining"]) - 1
            if remaining <= 0:
                conn.execute("DELETE FROM faults WHERE id = ?", (row["id"],))
            else:
                conn.execute(
                    "UPDATE faults SET remaining = ? WHERE id = ?",
                    (remaining, row["id"]),
                )
            return int(row["status_code"])

    # --- Служебное ---

    def reset(self) -> None:
        self._ensure_initialized()
        with self._connect() as conn:
            conn.execute("DELETE FROM tasks")
            conn.execute("DELETE FROM comments")
            conn.execute("DELETE FROM faults")
            conn.execute(
                "INSERT INTO state (key, value) VALUES ('next_task_id', '1000') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
            conn.execute(
                "INSERT INTO state (key, value) VALUES ('next_comment_id', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
            for user_id, name, email in SEED_USERS:
                conn.execute(
                    "INSERT OR IGNORE INTO users (id, name, email, active) VALUES (?, ?, ?, 1)",
                    (user_id, name, email),
                )
            for company_id, title in SEED_COMPANIES:
                conn.execute(
                    "INSERT OR IGNORE INTO companies (id, title) VALUES (?, ?)",
                    (company_id, title),
                )
