"""SQLite 轻量状态账本：负责消息去重、任务队列追踪与笔记路径映射。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class NoteRecord:
    id: int
    feishu_msg_id: str
    canonical_url: str | None
    content_type: str
    title: str
    note_path: str
    asset_dir: str | None
    remarks: list[str]


class StateDB:
    """线程安全 SQLite 状态账本（WAL 模式）。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    feishu_msg_id TEXT NOT NULL,
                    canonical_url TEXT,
                    content_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    note_path TEXT UNIQUE NOT NULL,
                    asset_dir TEXT,
                    remarks_json TEXT NOT NULL DEFAULT '[]',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_notes_msg_id ON notes(feishu_msg_id);
                CREATE INDEX IF NOT EXISTS idx_notes_url ON notes(canonical_url);

                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    feishu_msg_id TEXT UNIQUE NOT NULL,
                    chat_id TEXT NOT NULL,
                    parent_msg_id TEXT,
                    raw_text TEXT NOT NULL,
                    remark_text TEXT,
                    status TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    error_msg TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bot_replies (
                    reply_msg_id TEXT PRIMARY KEY,
                    user_msg_id TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def enqueue_task_if_new(
        self,
        *,
        feishu_msg_id: str,
        chat_id: str,
        parent_msg_id: str | None,
        raw_text: str,
        remark_text: str | None = None,
    ) -> bool:
        """仅当飞书消息未入库时插入并返回 True，用于幂等去重与 72h 回补。"""
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO tasks
                (feishu_msg_id, chat_id, parent_msg_id, raw_text, remark_text, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (feishu_msg_id, chat_id, parent_msg_id, raw_text, remark_text, now, now),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def update_task_status(
        self,
        feishu_msg_id: str,
        status: str,
        *,
        error_msg: str | None = None,
        retry_count: int | None = None,
    ) -> None:
        now = int(time.time())
        with self._lock:
            if retry_count is not None:
                self._conn.execute(
                    "UPDATE tasks SET status=?, error_msg=?, retry_count=?, updated_at=? WHERE feishu_msg_id=?",
                    (status, error_msg, retry_count, now, feishu_msg_id),
                )
            else:
                self._conn.execute(
                    "UPDATE tasks SET status=?, error_msg=?, updated_at=? WHERE feishu_msg_id=?",
                    (status, error_msg, now, feishu_msg_id),
                )
            self._conn.commit()

    def record_note(
        self,
        *,
        feishu_msg_id: str,
        canonical_url: str | None,
        content_type: str,
        title: str,
        note_path: Path | str,
        asset_dir: Path | str | None,
        remark: str | None = None,
    ) -> int:
        now = int(time.time())
        remarks = [remark] if remark else []
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO notes
                (feishu_msg_id, canonical_url, content_type, title, note_path, asset_dir, remarks_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    feishu_msg_id,
                    canonical_url,
                    content_type,
                    title,
                    str(note_path),
                    str(asset_dir) if asset_dir else None,
                    json.dumps(remarks, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def _row_to_note(self, row: sqlite3.Row) -> NoteRecord:
        return NoteRecord(
            id=int(row["id"]),
            feishu_msg_id=str(row["feishu_msg_id"]),
            canonical_url=row["canonical_url"],
            content_type=str(row["content_type"]),
            title=str(row["title"]),
            note_path=str(row["note_path"]),
            asset_dir=row["asset_dir"],
            remarks=json.loads(row["remarks_json"] or "[]"),
        )

    def find_notes_by_msg_id(self, feishu_msg_id: str) -> list[NoteRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notes WHERE feishu_msg_id = ? ORDER BY id ASC",
                (feishu_msg_id,),
            ).fetchall()
            return [self._row_to_note(r) for r in rows]

    def record_bot_reply(self, reply_msg_id: str, user_msg_id: str) -> None:
        if not reply_msg_id or not user_msg_id:
            return
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO bot_replies(reply_msg_id, user_msg_id, created_at) VALUES (?, ?, ?)",
                (reply_msg_id, user_msg_id, now),
            )
            self._conn.commit()

    def find_notes_by_msg_or_reply(self, msg_id: str) -> tuple[list[NoteRecord], str | None]:
        """按原消息 ID 或机器人回执消息 ID 查找笔记，并返回命中的原用户消息 ID。"""
        direct = self.find_notes_by_msg_id(msg_id)
        if direct:
            return direct, msg_id
        with self._lock:
            row = self._conn.execute(
                "SELECT user_msg_id FROM bot_replies WHERE reply_msg_id = ?",
                (msg_id,),
            ).fetchone()
            if not row:
                return [], None
            user_msg_id = str(row["user_msg_id"])
        return self.find_notes_by_msg_id(user_msg_id), user_msg_id

    def recover_unfinished_tasks(self) -> list[dict[str, Any]]:
        """将异常中断遗留的 running 任务重置为 pending，并返回全部待执行任务。"""
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status = 'pending', updated_at = ? WHERE status = 'running'",
                (now,),
            )
            self._conn.commit()
            rows = self._conn.execute(
                "SELECT feishu_msg_id, chat_id, parent_msg_id, raw_text FROM tasks WHERE status = 'pending' ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def find_note_by_url(self, canonical_url: str) -> NoteRecord | None:
        if not canonical_url:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM notes WHERE canonical_url = ? ORDER BY id DESC LIMIT 1",
                (canonical_url,),
            ).fetchone()
            return self._row_to_note(row) if row else None

    def find_note_by_any_url(self, urls: list[str]) -> NoteRecord | None:
        cleaned = [u for u in urls if u]
        if not cleaned:
            return None
        for u in cleaned:
            found = self.find_note_by_url(u)
            if found is not None:
                return found
        return None

    def get_task_status(self, feishu_msg_id: str) -> str | None:
        if not feishu_msg_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM tasks WHERE feishu_msg_id = ?",
                (feishu_msg_id,),
            ).fetchone()
            return str(row["status"]) if row else None

    def append_note_remark_record(self, note_id: int, remark: str) -> None:
        now = int(time.time())
        with self._lock:
            row = self._conn.execute("SELECT remarks_json FROM notes WHERE id = ?", (note_id,)).fetchone()
            if not row:
                return
            remarks = json.loads(row["remarks_json"] or "[]")
            remarks.append(remark)
            self._conn.execute(
                "UPDATE notes SET remarks_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(remarks, ensure_ascii=False), now, note_id),
            )
            self._conn.commit()

    def get_kv(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_kv(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv_state(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self._conn.commit()
