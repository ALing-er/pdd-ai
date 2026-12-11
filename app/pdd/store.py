"""桥接层数据表：消息事件、待发送箱、会话状态、命令队列。

复用主库 data/app.db（WAL 模式），因此 FastAPI 进程与 bridge 进程可以同时读写：
- bridge 写入 pdd_events / pdd_outbox
- 工作台通过 /api/pdd/* 读取并下发 approve 命令
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from typing import Any

from ..config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS pdd_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE,
    conv_key TEXT NOT NULL,
    conv_title TEXT,
    direction TEXT NOT NULL,
    text TEXT NOT NULL,
    at TEXT NOT NULL,
    is_baseline INTEGER DEFAULT 0,
    session_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pdd_events_conv ON pdd_events(conv_key, id);

CREATE TABLE IF NOT EXISTS pdd_reply_work (
    event_id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    grouped INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pdd_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER,
    session_id INTEGER,
    conv_key TEXT NOT NULL,
    conv_title TEXT,
    buyer_message TEXT NOT NULL,
    reply TEXT NOT NULL,
    intent TEXT,
    confidence REAL,
    mode TEXT,
    handoff INTEGER DEFAULT 0,
    handoff_reason TEXT,
    guardrail_hits TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    reason TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT,
    sent_at TEXT,
    latency_ms INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pdd_outbox_event
    ON pdd_outbox(event_id) WHERE event_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_pdd_outbox_status ON pdd_outbox(status, id);
CREATE INDEX IF NOT EXISTS idx_pdd_outbox_conv_event ON pdd_outbox(conv_key, event_id);

CREATE TABLE IF NOT EXISTS pdd_conv_state (
    conv_key TEXT PRIMARY KEY,
    conv_title TEXT,
    product_id TEXT,
    history_after_event_id INTEGER DEFAULT 0,
    ai_intro_sent INTEGER DEFAULT 0,
    handoff_active INTEGER DEFAULT 0,
    handoff_revision INTEGER NOT NULL DEFAULT 0,
    handoff_reason TEXT DEFAULT '',
    handoff_at TEXT,
    last_seen_at TEXT,
    last_sent_at TEXT,
    human_takeover_until TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS pdd_state (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS pdd_commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    payload TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT,
    created_at TEXT NOT NULL,
    processed_at TEXT
);
"""


def _now() -> datetime:
    return datetime.now()


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).isoformat(timespec="seconds")


@contextmanager
def bridge_lock() -> Iterator[None]:
    """Only one bridge should claim or recover sends for a database."""
    path = settings.db_path.with_suffix(settings.db_path.suffix + ".bridge.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("该数据库已有桥接进程正在运行") from exc
        else:
            import fcntl

            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("该数据库已有桥接进程正在运行") from exc
        yield


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(settings.db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=8000")
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_schema() -> None:
    with _connect() as conn:
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(pdd_conv_state)").fetchall()}
        if "product_id" not in cols:
            conn.execute("ALTER TABLE pdd_conv_state ADD COLUMN product_id TEXT")
        if "history_after_event_id" not in cols:
            conn.execute("ALTER TABLE pdd_conv_state ADD COLUMN history_after_event_id INTEGER DEFAULT 0")
        if "ai_intro_sent" not in cols:
            conn.execute("ALTER TABLE pdd_conv_state ADD COLUMN ai_intro_sent INTEGER DEFAULT 0")
        if "handoff_active" not in cols:
            conn.execute("ALTER TABLE pdd_conv_state ADD COLUMN handoff_active INTEGER DEFAULT 0")
        if "handoff_reason" not in cols:
            conn.execute("ALTER TABLE pdd_conv_state ADD COLUMN handoff_reason TEXT DEFAULT ''")
        if "handoff_at" not in cols:
            conn.execute("ALTER TABLE pdd_conv_state ADD COLUMN handoff_at TEXT")
        if "handoff_revision" not in cols:
            conn.execute("ALTER TABLE pdd_conv_state ADD COLUMN handoff_revision INTEGER NOT NULL DEFAULT 0")


# ------------------------------------------------------------------ events
def insert_event(
    event_key: str,
    conv_key: str,
    conv_title: str | None,
    direction: str,
    text: str,
    at: str | None = None,
    is_baseline: bool = False,
    work: dict[str, Any] | None = None,
) -> tuple[int, bool]:
    """插入一条消息事件；event_key 唯一，重复返回已有 id 且 created=False。"""
    created_at = _iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO pdd_events
                (event_key, conv_key, conv_title, direction, text, at, is_baseline, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_key,
                conv_key,
                conv_title or "",
                direction,
                text,
                at or created_at,
                1 if is_baseline else 0,
                created_at,
            ),
        )
        if cur.rowcount:
            if work is not None:
                state = conn.execute("SELECT handoff_revision FROM pdd_conv_state WHERE conv_key = ?", (conv_key,)).fetchone()
                payload = {**work, "handoff_revision": state[0] if state else 0}
                conn.execute("INSERT INTO pdd_reply_work (event_id, payload) VALUES (?, ?)",
                             (cur.lastrowid, json.dumps(payload, ensure_ascii=False)))
            return int(cur.lastrowid), True
        row = conn.execute(
            "SELECT id FROM pdd_events WHERE event_key = ?", (event_key,)
        ).fetchone()
        return (int(row["id"]) if row else 0), False


def list_reply_work() -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute("""SELECT e.*, w.payload, w.grouped FROM pdd_reply_work w
                               JOIN pdd_events e ON e.id = w.event_id ORDER BY e.id""").fetchall()
    return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]


def save_reply_turn(event_ids: tuple[int, ...], turn: dict[str, Any]) -> None:
    with _connect() as conn:
        conn.executemany("DELETE FROM pdd_reply_work WHERE event_id = ?", ((event_id,) for event_id in event_ids))
        conn.execute("INSERT OR REPLACE INTO pdd_reply_work VALUES (?, ?, 1)",
                     (turn["event_id"], json.dumps(turn, ensure_ascii=False)))


def finish_reply_work(event_ids: tuple[int, ...]) -> None:
    with _connect() as conn:
        conn.executemany("DELETE FROM pdd_reply_work WHERE event_id = ?", ((event_id,) for event_id in event_ids))


def recent_duplicate(
    conv_key: str, direction: str, text: str, within_sec: int = 45
) -> bool:
    """同一会话极短时间内重复出现同样文本（DOM 重渲染）时去重。"""
    cutoff = _iso(_now() - timedelta(seconds=within_sec))
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM pdd_events
            WHERE conv_key = ? AND direction = ? AND text = ? AND created_at >= ?
              AND is_baseline = 0
            LIMIT 1
            """,
            (conv_key, direction, text, cutoff),
        ).fetchone()
    return row is not None


def recent_messages(
    conv_key: str,
    limit: int = 10,
    before_id: int | None = None,
    after_id: int = 0,
) -> list[dict[str, Any]]:
    with _connect() as conn:
        clauses = ["conv_key = ?"]
        params: list[Any] = [conv_key]
        if before_id:
            clauses.append("id < ?")
            params.append(before_id)
        if after_id and after_id > 0:
            clauses.append("id > ?")
            params.append(after_id)
        params.append(limit)
        sql = f"SELECT * FROM pdd_events WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?"
        rows = conn.execute(sql, tuple(params)).fetchall()
    return list(reversed([dict(r) for r in rows]))


def last_outbound_event_id(conv_key: str) -> int:
    """返回该会话最近一条客服发出消息的 event id（用于切换商品时截断旧上下文）。"""
    with _connect() as conn:
        row = conn.execute(
            "SELECT MAX(id) AS max_id FROM pdd_events WHERE conv_key = ? AND direction = 'out'",
            (conv_key,),
        ).fetchone()
    return int(row["max_id"] or 0) if row else 0


def turn_history(conv_key: str, first_event_id: int, after_id: int, limit: int = 8) -> list[dict[str, str]]:
    observed = recent_messages(conv_key, limit=limit, before_id=first_event_id, after_id=after_id)
    with _connect() as conn:
        sent = conn.execute(
            """SELECT event_id, reply FROM pdd_outbox
               WHERE conv_key = ? AND status = 'sent' AND event_id > ? AND event_id < ?
               ORDER BY event_id DESC LIMIT ?""",
            (conv_key, after_id, first_event_id, limit),
        ).fetchall()

    history = [(row["id"], 0, row["direction"], row["text"]) for row in observed
               if row["direction"] in {"in", "out"}]
    # When several turns arrived before the first reply, that reply's DOM event ID
    # is newer than their inbound IDs. Place it after the inbound turn it answered.
    matched = set()
    for row in sent:
        anchor = row["event_id"]
        normalized = " ".join(row["reply"].split())
        for event_id, rank, direction, text in history:
            if (rank == 0 and direction == "out" and event_id > anchor and event_id not in matched
                    and " ".join(text.split()) == normalized):
                matched.add(event_id)
                break
        else:
            history.append((anchor, 1, "out", row["reply"]))
    return [{"role": "buyer" if direction == "in" else "agent", "content": text}
            for _, _, direction, text in sorted(history)[-limit:]]

def list_events(conv_key: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    with _connect() as conn:
        if conv_key:
            rows = conn.execute(
                "SELECT * FROM pdd_events WHERE conv_key = ? ORDER BY id DESC LIMIT ?",
                (conv_key, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM pdd_events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]


def mark_event_session(event_id: int, session_id: int | None) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE pdd_events SET session_id = ? WHERE id = ?", (session_id, event_id)
        )


# ------------------------------------------------------------------ outbox
def create_outbox(
    *,
    event_id: int | None,
    session_id: int | None,
    conv_key: str,
    conv_title: str | None,
    buyer_message: str,
    reply: str,
    intent: str | None,
    confidence: float | None,
    mode: str | None,
    handoff: bool,
    handoff_reason: str | None,
    guardrail_hits: list[str] | None,
    status: str,
    reason: str | None,
) -> int | None:
    """同一 event 只建一条；返回 outbox id，已存在则返回 None。"""
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO pdd_outbox
                (event_id, session_id, conv_key, conv_title, buyer_message, reply,
                 intent, confidence, mode, handoff, handoff_reason, guardrail_hits,
                 status, reason, created_at, updated_at, latency_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                session_id,
                conv_key,
                conv_title or "",
                buyer_message,
                reply,
                intent,
                confidence,
                mode,
                1 if handoff else 0,
                handoff_reason or "",
                json.dumps(guardrail_hits or [], ensure_ascii=False),
                status,
                reason or "",
                _iso(),
                _iso(),
                0,
            ),
        )
        if event_id is not None:
            conn.execute("DELETE FROM pdd_reply_work WHERE event_id = ?", (event_id,))
        return int(cur.lastrowid) if cur.rowcount else None


def get_outbox(item_id: int) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM pdd_outbox WHERE id = ?", (item_id,)).fetchone()
    return dict(row) if row else None


def list_outbox(status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    with _connect() as conn:
        if status == "review":
            rows = conn.execute("""SELECT * FROM pdd_outbox WHERE status IN ('pending', 'uncertain', 'needs_human')
                                   ORDER BY status = 'uncertain' DESC, id ASC LIMIT ?""", (limit,)).fetchall()
        elif status:
            order = "ASC" if status == "pending" else "DESC"
            rows = conn.execute(
                f"SELECT * FROM pdd_outbox WHERE status = ? ORDER BY id {order} LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM pdd_outbox ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]


def has_earlier_pending_reply(conv_key: str, event_id: int | None) -> bool:
    if event_id is None:
        return False
    with _connect() as conn:
        return conn.execute(
            """SELECT 1 FROM pdd_outbox
               WHERE conv_key = ? AND event_id < ? AND status IN ('pending', 'uncertain') LIMIT 1""",
            (conv_key, event_id),
        ).fetchone() is not None


def update_outbox(item_id: int, **fields: Any) -> None:
    allowed = {
        "status",
        "reason",
        "error",
        "sent_at",
        "latency_ms",
        "reply",
        "handoff",
        "handoff_reason",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    updates["updated_at"] = _iso()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    with _connect() as conn:
        conn.execute(
            f"UPDATE pdd_outbox SET {assignments} WHERE id = ?",
            (*updates.values(), item_id),
        )


def claim_manual_send(item_id: int) -> bool:
    with _connect() as conn:
        return conn.execute(
            "UPDATE pdd_outbox SET status='sending', updated_at=? WHERE id=? AND status IN ('pending','needs_human')",
            (_iso(), item_id),
        ).rowcount > 0


def _hold_uncertain_send(conn: sqlite3.Connection, item: sqlite3.Row, reason: str, latency_ms: int | None = None) -> None:
    conn.execute(
        """UPDATE pdd_outbox SET status='uncertain', reason=?, error=?,
           latency_ms=COALESCE(?, latency_ms), updated_at=? WHERE id=?""",
        (reason, reason, latency_ms, _iso(), item["id"]),
    )
    state = conn.execute("SELECT handoff_active FROM pdd_conv_state WHERE conv_key=?", (item["conv_key"],)).fetchone()
    if not state or not state[0]:
        set_handoff(item["conv_key"], reason, item["conv_title"], connection=conn)


def mark_send_uncertain(item_id: int, reason: str, latency_ms: int | None = None) -> None:
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM pdd_outbox WHERE id=? AND status='sending'", (item_id,)).fetchone()
        if row:
            _hold_uncertain_send(conn, row, reason, latency_ms)


def recover_interrupted_sends() -> int:
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT * FROM pdd_outbox WHERE status='sending'").fetchall()
        for row in rows:
            _hold_uncertain_send(conn, row, "桥接在发送期间中断，请在拼多多核对发送结果")
        recovered = len(rows)
        commands = conn.execute("SELECT id, payload FROM pdd_commands WHERE type='send_outbox' AND status='running'").fetchall()
        for command in commands:
            try:
                item_id = int(json.loads(command["payload"])["outbox_id"])
            except (ValueError, TypeError, KeyError):
                item_id = -1
            item = conn.execute("SELECT * FROM pdd_outbox WHERE id=?", (item_id,)).fetchone()
            # Older versions did not claim the outbox before clicking. A running legacy command may have sent.
            if item and item["status"] in {"pending", "needs_human"}:
                _hold_uncertain_send(conn, item, "人工确认命令在中断前已开始，请核对发送结果")
                recovered += 1
            sent = bool(item and item["status"] == "sent")
            result = {"ok": True, "outbox_id": item_id} if sent else {"error": "发送命令已中断，请核对会话"}
            conn.execute("UPDATE pdd_commands SET status=?, result=?, processed_at=? WHERE id=?",
                         ("done" if sent else "failed", json.dumps(result, ensure_ascii=False), _iso(), command["id"]))
        return recovered


def outbox_counts() -> dict[str, int]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM pdd_outbox GROUP BY status"
        ).fetchall()
    return {str(r["status"]): int(r["n"]) for r in rows}


def count_sent_since(since_iso: str) -> int:
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM pdd_outbox WHERE status = 'sent' AND sent_at >= ?",
            (since_iso,),
        ).fetchone()
    return int(row["n"]) if row else 0


# -------------------------------------------------------------- conv state
def get_conv_state(conv_key: str) -> dict[str, Any]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM pdd_conv_state WHERE conv_key = ?", (conv_key,)
        ).fetchone()
    return dict(row) if row else {}


def touch_conv(conv_key: str, conv_title: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO pdd_conv_state (conv_key, conv_title, last_seen_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(conv_key) DO UPDATE SET
                conv_title = excluded.conv_title,
                last_seen_at = excluded.last_seen_at,
                updated_at = excluded.updated_at
            """,
            (conv_key, conv_title or "", _iso(), _iso()),
        )


def mark_conv_sent(conv_key: str, conv_title: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO pdd_conv_state (conv_key, conv_title, last_sent_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(conv_key) DO UPDATE SET
                conv_title = excluded.conv_title,
                last_sent_at = excluded.last_sent_at,
                updated_at = excluded.updated_at
            """,
            (conv_key, conv_title or "", _iso(), _iso()),
        )


def set_human_takeover(conv_key: str, minutes: int) -> None:
    until = _iso(_now() + timedelta(minutes=minutes))
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO pdd_conv_state (conv_key, human_takeover_until, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(conv_key) DO UPDATE SET
                human_takeover_until = excluded.human_takeover_until,
                updated_at = excluded.updated_at
            """,
            (conv_key, until, _iso()),
        )


def mark_ai_intro_sent(conv_key: str, conv_title: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO pdd_conv_state (conv_key, conv_title, ai_intro_sent, updated_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(conv_key) DO UPDATE SET
                conv_title = CASE WHEN excluded.conv_title != '' THEN excluded.conv_title ELSE pdd_conv_state.conv_title END,
                ai_intro_sent = 1,
                updated_at = excluded.updated_at
            """,
            (conv_key, conv_title or "", _iso()),
        )


def set_handoff(
    conv_key: str, reason: str, conv_title: str | None = None, *, connection: sqlite3.Connection | None = None,
) -> None:
    """标记该会话进入人工接待状态，直到人工手动点击「AI托管」才恢复自动回复。"""
    now_iso = _iso()
    with (nullcontext(connection) if connection is not None else _connect()) as conn:
        conn.execute(
            """
            INSERT INTO pdd_conv_state (conv_key, conv_title, handoff_active, handoff_revision, handoff_reason, handoff_at, updated_at)
            VALUES (?, ?, 1, 1, ?, ?, ?)
            ON CONFLICT(conv_key) DO UPDATE SET
                conv_title = CASE WHEN excluded.conv_title != '' THEN excluded.conv_title ELSE pdd_conv_state.conv_title END,
                handoff_active = 1,
                handoff_revision = pdd_conv_state.handoff_revision + 1,
                handoff_reason = excluded.handoff_reason,
                handoff_at = excluded.handoff_at,
                updated_at = excluded.updated_at
            """,
            (conv_key, conv_title or "", reason or "人工接待中", now_iso, now_iso),
        )


def clear_handoff(conv_key: str, *, resolve_outbox: bool = True) -> dict[str, Any]:
    """人工接待完成，手动交回 AI 托管：解除锁定并清理该会话的待处理转人工项。"""
    now_iso = _iso()
    resolved = 0
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO pdd_conv_state (conv_key, handoff_active, handoff_reason, handoff_at, human_takeover_until, updated_at)
            VALUES (?, 0, '', NULL, NULL, ?)
            ON CONFLICT(conv_key) DO UPDATE SET
                handoff_active = 0,
                handoff_reason = '',
                handoff_at = NULL,
                human_takeover_until = NULL,
                updated_at = excluded.updated_at
            """,
            (conv_key, now_iso),
        )
        if resolve_outbox:
            cur = conn.execute(
                """
                UPDATE pdd_outbox
                SET status = 'skipped', reason = '人工处理完成，已交回AI托管', updated_at = ?
                WHERE conv_key = ? AND status IN ('pending', 'needs_human', 'uncertain')
                """,
                (now_iso, conv_key),
            )
            resolved = int(cur.rowcount or 0)
    return {"conv_key": conv_key, "resolved_outbox": resolved}


def list_handoff_convs() -> list[dict[str, Any]]:
    """列出所有当前处于人工接待中（含转人工锁定与临时人工接管）的会话。"""
    now_iso = _iso()
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM pdd_conv_state
            WHERE COALESCE(handoff_active, 0) = 1
               OR (human_takeover_until IS NOT NULL AND human_takeover_until > ?)
            ORDER BY COALESCE(handoff_at, updated_at) DESC
            """,
            (now_iso,),
        ).fetchall()
    return [dict(r) for r in rows]


def set_conv_product(
    conv_key: str,
    product_id: str,
    conv_title: str | None = None,
    history_after_event_id: int | None = None,
) -> None:
    with _connect() as conn:
        if history_after_event_id is None:
            conn.execute(
                """
                INSERT INTO pdd_conv_state (conv_key, conv_title, product_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(conv_key) DO UPDATE SET
                    conv_title = CASE WHEN excluded.conv_title != '' THEN excluded.conv_title ELSE pdd_conv_state.conv_title END,
                    product_id = excluded.product_id,
                    updated_at = excluded.updated_at
                """,
                (conv_key, conv_title or "", product_id, _iso()),
            )
        else:
            conn.execute(
                """
                INSERT INTO pdd_conv_state (conv_key, conv_title, product_id, history_after_event_id, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(conv_key) DO UPDATE SET
                    conv_title = CASE WHEN excluded.conv_title != '' THEN excluded.conv_title ELSE pdd_conv_state.conv_title END,
                    product_id = excluded.product_id,
                    history_after_event_id = excluded.history_after_event_id,
                    updated_at = excluded.updated_at
                """,
                (conv_key, conv_title or "", product_id, int(history_after_event_id), _iso()),
            )


# ------------------------------------------------------------------- state
def set_state(key: str, value: Any) -> None:
    payload = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO pdd_state (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, payload, _iso()),
        )


def get_state(key: str, default: Any = None) -> Any:
    with _connect() as conn:
        row = conn.execute("SELECT value FROM pdd_state WHERE key = ?", (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row["value"])
    except (TypeError, ValueError):
        return row["value"]


# ---------------------------------------------------------------- commands
def enqueue_command(cmd_type: str, payload: dict[str, Any] | None = None) -> int:
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO pdd_commands (type, payload, created_at) VALUES (?, ?, ?)",
            (cmd_type, json.dumps(payload or {}, ensure_ascii=False), _iso()),
        )
        return int(cur.lastrowid)


def requeue_stale_commands(seconds: int = 120) -> int:
    """bridge 崩溃时可能留下 running 命令，超时后重新排队，避免审批被永久卡住。"""
    cutoff = _iso(_now() - timedelta(seconds=seconds))
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE pdd_commands SET status = 'pending' WHERE status = 'running' AND created_at <= ?",
            (cutoff,),
        )
        return int(cur.rowcount)


def take_commands(limit: int = 20) -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM pdd_commands WHERE status = 'pending' ORDER BY id LIMIT ?",
            (limit,),
        ).fetchall()
        items = [dict(r) for r in rows]
        for item in items:
            conn.execute(
                "UPDATE pdd_commands SET status = 'running' WHERE id = ?", (item["id"],)
            )
    for item in items:
        try:
            item["payload"] = json.loads(item.get("payload") or "{}")
        except (TypeError, ValueError):
            item["payload"] = {}
    return items


def finish_command(cmd_id: int, status: str, result: Any = None) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE pdd_commands SET status = ?, result = ?, processed_at = ? WHERE id = ?",
            (
                status,
                json.dumps(result, ensure_ascii=False) if result is not None else "",
                _iso(),
                cmd_id,
            ),
        )
