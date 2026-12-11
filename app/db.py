from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime
from typing import Any

from .config import settings

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    buyer_message TEXT NOT NULL,
    history_json TEXT,
    rewritten_query TEXT,
    product_id TEXT,
    product_name TEXT,
    intent TEXT,
    reply TEXT,
    size_reco TEXT,
    citations TEXT,
    confidence REAL,
    mode TEXT,
    latency_ms INTEGER DEFAULT 0,
    handoff_suggested INTEGER DEFAULT 0,
    handoff_reason TEXT,
    guardrail_hits TEXT,
    llm_error TEXT,
    adopt_status TEXT DEFAULT 'pending',
    final_reply TEXT,
    updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    rating INTEGER NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS products (
    product_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT DEFAULT '女装',
    price REAL,
    promo_price REAL,
    promo_price_start_time TEXT,
    promo_price_end_time TEXT,
    material TEXT,
    fit_type TEXT,
    elasticity TEXT,
    thickness TEXT,
    care_guide TEXT,
    ship_from TEXT,
    ship_time TEXT,
    support_7d_return INTEGER,
    has_freight_insurance INTEGER,
    skus_json TEXT,
    extra_json TEXT,
    updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS size_charts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT NOT NULL,
    size_label TEXT NOT NULL,
    height_min REAL,
    height_max REAL,
    weight_min_jin REAL,
    weight_max_jin REAL,
    chest_cm REAL,
    length_cm REAL,
    shoulder_cm REAL,
    waist_cm REAL,
    fit_note TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS promotions (
    promo_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    scope TEXT NOT NULL,
    rule_type TEXT,
    threshold_amount REAL DEFAULT 0,
    discount_amount REAL DEFAULT 0,
    stackable INTEGER DEFAULT 0,
    start_time TEXT,
    end_time TEXT,
    description TEXT NOT NULL,
    updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS kb_docs (
    doc_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    source_type TEXT DEFAULT 'manual',
    active INTEGER DEFAULT 1,
    updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS knowledge_revision (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision BLOB NOT NULL
    )""",
)

_SESSION_MIGRATIONS: list[tuple[str, str]] = [
    ("history_json", "TEXT"),
    ("rewritten_query", "TEXT"),
    ("latency_ms", "INTEGER DEFAULT 0"),
    ("handoff_suggested", "INTEGER DEFAULT 0"),
    ("handoff_reason", "TEXT"),
    ("guardrail_hits", "TEXT"),
    ("llm_error", "TEXT"),
    ("adopt_status", "TEXT DEFAULT 'pending'"),
    ("final_reply", "TEXT"),
    ("updated_at", "TEXT"),
]


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(settings.db_path))
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


@contextmanager
def write_transaction() -> Iterator[sqlite3.Connection]:
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def init_db(
    load_initial_products: Callable[[], list[dict[str, Any]]] | None = None,
    *, seed_knowledge: Callable[[sqlite3.Connection], Any] | None = None,
    migrate_knowledge: Callable[[sqlite3.Connection], None] | None = None,
) -> None:
    """Initialize all database tables and apply non-destructive column migrations."""
    with write_transaction() as conn:
        has_catalog = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'products'"
        ).fetchone()
        for statement in SCHEMA:
            conn.execute(statement)
        conn.execute("INSERT OR IGNORE INTO knowledge_revision VALUES (1, randomblob(16))")
        for table in ("products", "size_charts", "promotions", "kb_docs"):
            for operation in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(f"""CREATE TRIGGER IF NOT EXISTS knowledge_{table}_{operation.lower()}
                    AFTER {operation} ON {table} BEGIN
                        UPDATE knowledge_revision SET revision = randomblob(16) WHERE id = 1;
                    END""")
        existing_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        for col_name, col_type in _SESSION_MIGRATIONS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE sessions ADD COLUMN {col_name} {col_type}")
        product_cols = {row["name"] for row in conn.execute("PRAGMA table_info(products)")}
        for name in ("promo_price_start_time", "promo_price_end_time"):
            if name not in product_cols:
                conn.execute(f"ALTER TABLE products ADD COLUMN {name} TEXT")
        # An existing catalog may be empty because its products were intentionally deleted.
        if has_catalog is None and load_initial_products is not None:
            import_products(load_initial_products(), connection=conn)
        if has_catalog is None and seed_knowledge is not None:
            seed_knowledge(conn)
        elif has_catalog is not None and migrate_knowledge is not None:
            migrate_knowledge(conn)


@contextmanager
def read_knowledge_snapshot() -> Iterator[tuple[sqlite3.Connection, bytes]]:
    """Read the revision and all index inputs in the same SQLite snapshot."""
    with _connect() as conn:
        conn.execute("BEGIN")
        row = conn.execute("SELECT revision FROM knowledge_revision WHERE id = 1").fetchone()
        yield conn, row["revision"]


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_catalog_time(value: Any) -> str | None:
    if value in (None, ""):
        return None
    parsed = datetime.fromisoformat(str(value).strip())
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone()
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def active_product_promo_price(product: dict[str, Any], now_str: str | None = None) -> float | None:
    now = now_str or _now()
    start, end = product.get("promo_price_start_time"), product.get("promo_price_end_time")
    if end and (not start or start <= now) and now <= end:
        return product.get("promo_price")
    return None


def _decode_session(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["citations"] = json.loads(item.get("citations") or "[]")
    item["size_reco"] = json.loads(item["size_reco"]) if item.get("size_reco") else None
    item["history"] = json.loads(item["history_json"]) if item.get("history_json") else []
    item["guardrail_hits"] = json.loads(item.get("guardrail_hits") or "[]")
    item["handoff_suggested"] = bool(item.get("handoff_suggested"))
    return item


def save_session(
    buyer_message: str,
    product_id: str | None,
    product_name: str | None,
    intent: str,
    reply: str,
    size_reco: dict[str, Any] | None,
    citations: list[dict[str, Any]],
    confidence: float,
    mode: str,
    history: list[dict[str, str]] | None = None,
    rewritten_query: str | None = None,
    latency_ms: int = 0,
    handoff_suggested: bool = False,
    handoff_reason: str | None = None,
    guardrail_hits: list[str] | None = None,
    llm_error: str | None = None,
) -> int:
    """Persist a Copilot assistance session and return its row id."""
    now = _now()
    with _connect() as conn:
        cur = conn.execute(
            """INSERT INTO sessions
               (created_at, buyer_message, history_json, rewritten_query, product_id,
                product_name, intent, reply, size_reco, citations, confidence, mode,
                latency_ms, handoff_suggested, handoff_reason, guardrail_hits, llm_error,
                adopt_status, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (
                now,
                buyer_message,
                json.dumps(history or [], ensure_ascii=False),
                rewritten_query or buyer_message,
                product_id,
                product_name,
                intent,
                reply,
                json.dumps(size_reco, ensure_ascii=False) if size_reco else None,
                json.dumps(citations, ensure_ascii=False),
                confidence,
                mode,
                latency_ms,
                1 if handoff_suggested else 0,
                handoff_reason,
                json.dumps(guardrail_hits or [], ensure_ascii=False),
                llm_error,
                now,
            ),
        )
        return int(cur.lastrowid)


def get_session(session_id: int) -> dict[str, Any] | None:
    """Fetch a single session by id."""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return _decode_session(row) if row else None


def quote_deadline(citations: list[dict[str, Any]]) -> str | None:
    return min((item["valid_until"] for item in citations if item.get("valid_until")), default=None)


def session_quote_deadline(session_id: int | None) -> str | None:
    session = get_session(session_id) if session_id is not None else None
    return quote_deadline(session["citations"]) if session and session["mode"] != "custom_reply" else None


def quote_expired(deadline: str | None) -> bool:
    return deadline is not None and _now() > deadline


def list_sessions(limit: int = 30) -> list[dict[str, Any]]:
    """Return recent Copilot sessions ordered newest first."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM sessions ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_decode_session(row) for row in rows]


def update_session_adoption(
    session_id: int,
    adopt_status: str,
    final_reply: str | None = None,
) -> bool:
    """Record agent adoption outcome ('adopted', 'edited', or 'rejected')."""
    with _connect() as conn:
        cur = conn.execute(
            """UPDATE sessions
               SET adopt_status = ?, final_reply = ?, updated_at = ?
               WHERE id = ?""",
            (adopt_status, final_reply, _now(), session_id),
        )
        return cur.rowcount > 0


def save_feedback(session_id: int, rating: int, note: str | None) -> int:
    """Persist operator or buyer satisfaction feedback for a session."""
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO feedback (session_id, rating, note, created_at) VALUES (?, ?, ?, ?)",
            (session_id, rating, note, _now()),
        )
        return int(cur.lastrowid)


def import_products(
    items: list[dict[str, Any]], *, connection: sqlite3.Connection | None = None,
) -> int:
    """Import products and their size charts as a single transaction."""
    count = 0
    with (nullcontext(connection) if connection is not None else _connect()) as conn:
        for item in items:
            product_id = str(item.get("product_id") or "").strip()
            name = str(item.get("name") or "").strip()
            if not product_id or not name:
                continue
            upsert_product(item, connection=conn)
            charts = item.get("size_charts")
            if isinstance(charts, list):
                replace_size_charts(product_id, charts, connection=conn)
            count += 1
    return count


def upsert_product(
    product: dict[str, Any], *, connection: sqlite3.Connection | None = None,
) -> None:
    """Insert or update a product record."""
    now = _now()
    start = normalize_catalog_time(product.get("promo_price_start_time"))
    end = normalize_catalog_time(product.get("promo_price_end_time"))
    if start and end and start > end:
        raise ValueError("活动价结束时间应晚于或等于开始时间")
    with (nullcontext(connection) if connection is not None else _connect()) as conn:
        conn.execute(
            """INSERT INTO products
               (product_id, name, category, price, promo_price, promo_price_start_time, promo_price_end_time, material, fit_type,
                elasticity, thickness, care_guide, ship_from, ship_time,
                support_7d_return, has_freight_insurance, skus_json, extra_json, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(product_id) DO UPDATE SET
                 name=excluded.name,
                 category=excluded.category,
                 price=excluded.price,
                 promo_price=excluded.promo_price,
                 promo_price_start_time=excluded.promo_price_start_time,
                 promo_price_end_time=excluded.promo_price_end_time,
                 material=excluded.material,
                 fit_type=excluded.fit_type,
                 elasticity=excluded.elasticity,
                 thickness=excluded.thickness,
                 care_guide=excluded.care_guide,
                 ship_from=excluded.ship_from,
                 ship_time=excluded.ship_time,
                 support_7d_return=excluded.support_7d_return,
                 has_freight_insurance=excluded.has_freight_insurance,
                 skus_json=excluded.skus_json,
                 extra_json=excluded.extra_json,
                 updated_at=excluded.updated_at""",
            (
                product["product_id"],
                product["name"],
                product.get("category", "女装"),
                product.get("price"),
                product.get("promo_price"),
                start,
                end,
                product.get("material"),
                product.get("fit_type"),
                product.get("elasticity"),
                product.get("thickness"),
                product.get("care_guide"),
                product.get("ship_from"),
                product.get("ship_time"),
                product.get("support_7d_return"),
                product.get("has_freight_insurance"),
                json.dumps(product.get("skus", []), ensure_ascii=False),
                json.dumps(product.get("extra", {}), ensure_ascii=False),
                now,
            ),
        )


def _decode_product(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["skus"] = json.loads(item.pop("skus_json") or "[]")
    item["extra"] = json.loads(item.pop("extra_json") or "{}")
    for field in ("support_7d_return", "has_freight_insurance"):
        if item.get(field) is not None:
            item[field] = bool(item[field])
    return item


def get_product(product_id: str, *, connection: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    """Get a single product by product_id."""
    with (nullcontext(connection) if connection is not None else _connect()) as conn:
        row = conn.execute(
            "SELECT * FROM products WHERE product_id = ?", (product_id,)
        ).fetchone()
    return _decode_product(row) if row else None


def list_products(*, connection: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """List all products ordered by product_id."""
    with (nullcontext(connection) if connection is not None else _connect()) as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY product_id ASC").fetchall()
    return [_decode_product(row) for row in rows]


def delete_product(product_id: str) -> bool:
    """Delete a product and its size charts."""
    with _connect() as conn:
        conn.execute("DELETE FROM size_charts WHERE product_id = ?", (product_id,))
        cur = conn.execute("DELETE FROM products WHERE product_id = ?", (product_id,))
    return cur.rowcount > 0


def replace_size_charts(
    product_id: str, charts: list[dict[str, Any]], *, connection: sqlite3.Connection | None = None,
) -> None:
    """Replace all size chart rows for a product."""
    with (nullcontext(connection) if connection is not None else _connect()) as conn:
        conn.execute("DELETE FROM size_charts WHERE product_id = ?", (product_id,))
        for row in charts:
            conn.execute(
                """INSERT INTO size_charts
                   (product_id, size_label, height_min, height_max, weight_min_jin,
                    weight_max_jin, chest_cm, length_cm, shoulder_cm, waist_cm, fit_note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    product_id,
                    row["size_label"],
                    row.get("height_min"),
                    row.get("height_max"),
                    row.get("weight_min_jin"),
                    row.get("weight_max_jin"),
                    row.get("chest_cm"),
                    row.get("length_cm"),
                    row.get("shoulder_cm"),
                    row.get("waist_cm"),
                    row.get("fit_note"),
                ),
            )


def get_size_charts(
    product_id: str, *, connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Fetch size chart rows for a product."""
    with (nullcontext(connection) if connection is not None else _connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM size_charts WHERE product_id = ? ORDER BY id ASC",
            (product_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_promotion(promo: dict[str, Any], *, connection: sqlite3.Connection | None = None) -> None:
    """Insert or update a promotion rule."""
    with (nullcontext(connection) if connection is not None else _connect()) as conn:
        conn.execute(
            """INSERT INTO promotions
               (promo_id, title, scope, rule_type, threshold_amount, discount_amount,
                stackable, start_time, end_time, description, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(promo_id) DO UPDATE SET
                 title=excluded.title,
                 scope=excluded.scope,
                 rule_type=excluded.rule_type,
                 threshold_amount=excluded.threshold_amount,
                 discount_amount=excluded.discount_amount,
                 stackable=excluded.stackable,
                 start_time=excluded.start_time,
                 end_time=excluded.end_time,
                 description=excluded.description,
                 updated_at=excluded.updated_at""",
            (
                promo["promo_id"],
                promo["title"],
                promo.get("scope", "global"),
                promo.get("rule_type", "coupon"),
                promo.get("threshold_amount", 0),
                promo.get("discount_amount", 0),
                1 if promo.get("stackable", False) else 0,
                promo.get("start_time"),
                promo.get("end_time"),
                promo["description"],
                _now(),
            ),
        )


def list_promotions(
    active_only: bool = True, now_str: str | None = None,
    *, connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """List promotions, optionally filtering to currently active rules."""
    with (nullcontext(connection) if connection is not None else _connect()) as conn:
        rows = conn.execute("SELECT * FROM promotions ORDER BY promo_id ASC").fetchall()
    now_val = now_str or _now()
    result = []
    for row in rows:
        item = dict(row)
        item["stackable"] = bool(item.get("stackable"))
        if active_only:
            start = item.get("start_time")
            end = item.get("end_time")
            if start and now_val < start:
                continue
            if end and now_val > end:
                continue
        result.append(item)
    return result


def promotion_boundaries(now_str: str, connection: sqlite3.Connection) -> tuple[str | None, str | None]:
    """Return the next start and the earliest end among currently active promotions."""
    row = connection.execute(
        """SELECT MIN(CASE WHEN start_time > ? THEN start_time END) AS next_start,
                  MIN(CASE WHEN end_time >= ? AND (COALESCE(start_time, '') <= ?)
                           THEN end_time END) AS next_end
           FROM (
              SELECT start_time, end_time FROM promotions
              UNION ALL
              SELECT promo_price_start_time, promo_price_end_time FROM products
              WHERE promo_price IS NOT NULL AND promo_price_end_time IS NOT NULL
           )""",
        (now_str, now_str, now_str),
    ).fetchone()
    return row["next_start"], row["next_end"]


def upsert_kb_doc(doc: dict[str, Any], *, connection: sqlite3.Connection | None = None) -> None:
    """Insert or update a knowledge base document."""
    with (nullcontext(connection) if connection is not None else _connect()) as conn:
        conn.execute(
            """INSERT INTO kb_docs
               (doc_id, scope, category, title, content, source_type, active, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(doc_id) DO UPDATE SET
                 scope=excluded.scope,
                 category=excluded.category,
                 title=excluded.title,
                 content=excluded.content,
                 source_type=excluded.source_type,
                 active=excluded.active,
                 updated_at=excluded.updated_at""",
            (
                doc["doc_id"],
                doc.get("scope", "global"),
                doc.get("category", "policy"),
                doc["title"],
                doc["content"],
                doc.get("source_type", "manual"),
                1 if doc.get("active", True) else 0,
                _now(),
            ),
        )


def list_kb_docs(
    active_only: bool = True, *, connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """List knowledge base documents."""
    query = "SELECT * FROM kb_docs"
    if active_only:
        query += " WHERE active = 1"
    query += " ORDER BY updated_at DESC, doc_id ASC"
    with (nullcontext(connection) if connection is not None else _connect()) as conn:
        rows = conn.execute(query).fetchall()
    return [dict(r) for r in rows]


def delete_kb_doc(doc_id: str) -> bool:
    """Delete a knowledge base document by doc_id."""
    with _connect() as conn:
        cur = conn.execute("DELETE FROM kb_docs WHERE doc_id = ?", (doc_id,))
    return cur.rowcount > 0


def get_analytics_summary() -> dict[str, Any]:
    """Compute operational and pain-point analytics across Copilot sessions and feedback."""
    with _connect() as conn:
        totals = conn.execute(
            """SELECT
                 COUNT(*) AS total_sessions,
                 COALESCE(AVG(latency_ms), 0) AS avg_latency_ms,
                 COALESCE(AVG(confidence), 0) AS avg_confidence,
                 SUM(CASE WHEN handoff_suggested = 1 THEN 1 ELSE 0 END) AS handoff_count,
                 SUM(CASE WHEN adopt_status = 'adopted' THEN 1 ELSE 0 END) AS adopted_count,
                 SUM(CASE WHEN adopt_status = 'edited' THEN 1 ELSE 0 END) AS edited_count,
                 SUM(CASE WHEN adopt_status = 'rejected' THEN 1 ELSE 0 END) AS rejected_count
               FROM sessions"""
        ).fetchone()

        intent_rows = conn.execute(
            """SELECT COALESCE(intent, 'unknown') AS intent, COUNT(*) AS count
               FROM sessions
               GROUP BY intent
               ORDER BY count DESC"""
        ).fetchall()

        blind_spots = conn.execute(
            """SELECT id, created_at, buyer_message, product_id, product_name,
                      intent, confidence, adopt_status, handoff_reason, final_reply
               FROM sessions
               WHERE adopt_status IN ('rejected', 'edited')
                  OR confidence < ?
                  OR handoff_suggested = 1
               ORDER BY id DESC
               LIMIT 25""",
            (settings.handoff_threshold,),
        ).fetchall()

        low_feedback = conn.execute(
            """SELECT f.id, f.session_id, f.rating, f.note, f.created_at,
                      s.buyer_message, s.intent, s.product_name
               FROM feedback f
               LEFT JOIN sessions s ON f.session_id = s.id
               WHERE f.rating <= 3
               ORDER BY f.id DESC
               LIMIT 20"""
        ).fetchall()

    total = int(totals["total_sessions"] or 0)
    adopted = int(totals["adopted_count"] or 0)
    edited = int(totals["edited_count"] or 0)
    rejected = int(totals["rejected_count"] or 0)
    reviewed = adopted + edited + rejected
    handoff = int(totals["handoff_count"] or 0)

    return {
        "total_sessions": total,
        "reviewed_sessions": reviewed,
        "adopted_count": adopted,
        "edited_count": edited,
        "rejected_count": rejected,
        "direct_adopt_rate": round(adopted / reviewed, 4) if reviewed else 0.0,
        "usable_adopt_rate": round((adopted + edited) / reviewed, 4) if reviewed else 0.0,
        "handoff_rate": round(handoff / total, 4) if total else 0.0,
        "avg_latency_ms": round(float(totals["avg_latency_ms"] or 0), 1),
        "avg_confidence": round(float(totals["avg_confidence"] or 0), 3),
        "intent_distribution": [dict(r) for r in intent_rows],
        "blind_spots": [dict(r) for r in blind_spots],
        "low_feedback": [dict(r) for r in low_feedback],
    }
