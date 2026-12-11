from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
from pathlib import Path
from typing import Any

from . import db
from .config import settings

STANDARD_REPLY_SOURCE = "bundled_faq"

DEFAULT_FORBIDDEN_RULES: dict[str, Any] = {
    "overpromise_patterns": [
        {
            "label": "站外导流红线(拼多多严禁)",
            "pattern": r"(加我|加一下|联系|搜|扫|发我|私聊)?[\u4e00-\u9fff]{0,2}(微信|微信号|V信|v信|vx|VX|威信|企微|企业微信|扣扣|QQ|qq|二维码|微店|淘宝|抖店|私下转账|支付宝转账)",
            "strict": True,
        },
        {
            "label": "站外手机号红线(拼多多严禁)",
            "pattern": r"(?<!\d)1[3-9]\d{9}(?!\d)",
            "strict": True,
        },
        {
            "label": "绝对化品质承诺",
            "pattern": r"(绝对|百分百|100%|永|肯定|保证)不会?(起球|缩水|褪色|掉色|变形)",
        },
        {
            "label": "绝对化发货时效承诺",
            "pattern": r"(保证|肯定|一定|必须)(今天|今晚|当天|明天)能?(发出?|送到|到达)",
        },
        {
            "label": "越界赔付承诺",
            "pattern": r"(无条件|全部|全额)(包赔|承担所有|倒贴|补偿)",
        },
    ],
    "high_risk_handoff_keywords": [
        "12315",
        "工商",
        "消协",
        "投诉",
        "举报",
        "起诉",
        "差评",
        "曝光",
        "仅退款",
        "平台介入",
        "拼多多官方",
        "假一赔",
        "假货",
        "虚假发货",
        "破损",
        "发错货",
        "漏发",
        "少发",
        "转人工",
        "找人工",
        "人工客服",
        "赔偿",
        "索赔",
        "赔钱",
        "退全款",
        "吊牌剪了",
        "加微信",
        "加v",
        "加V",
        "加vx",
        "加VX",
        "私下转",
    ],
}


def load_forbidden_rules(kb_dir: Path | None = None) -> dict[str, Any]:
    """Load over-promise guardrail regexes and high-risk handoff keywords."""
    target_dir = kb_dir or settings.kb_dir
    path = target_dir / "forbidden_words.json"
    if not path.exists():
        return DEFAULT_FORBIDDEN_RULES
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {
            "overpromise_patterns": data.get(
                "overpromise_patterns", DEFAULT_FORBIDDEN_RULES["overpromise_patterns"]
            ),
            "high_risk_handoff_keywords": data.get(
                "high_risk_handoff_keywords",
                DEFAULT_FORBIDDEN_RULES["high_risk_handoff_keywords"],
            ),
        }
    except Exception:
        return DEFAULT_FORBIDDEN_RULES


def parse_markdown_sections(md_text: str, prefix: str = "policy") -> list[dict[str, Any]]:
    """Split a Markdown document by '##' headings into individual kb_docs records."""
    sections: list[dict[str, Any]] = []
    current_title: str | None = None
    current_lines: list[str] = []
    idx = 0

    for raw_line in md_text.splitlines():
        line = raw_line.strip()
        if line.startswith("## "):
            if current_title and current_lines:
                idx += 1
                sections.append(
                    {
                        "doc_id": f"{prefix}_{idx}",
                        "scope": "global",
                        "category": "policy",
                        "title": current_title,
                        "content": "\n".join(current_lines).strip(),
                        "source_type": "markdown",
                    }
                )
            current_title = line[3:].strip()
            current_lines = []
        elif current_title is not None and line:
            current_lines.append(line)

    if current_title and current_lines:
        idx += 1
        sections.append(
            {
                "doc_id": f"{prefix}_{idx}",
                "scope": "global",
                "category": "policy",
                "title": current_title,
                "content": "\n".join(current_lines).strip(),
                "source_type": "markdown",
            }
        )
    return sections


def _parse_bool(val: Any, default: bool | None = None) -> bool | None:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    token = str(val).strip().lower()
    if token in {"1", "true", "yes", "y", "是", "支持", "有", "含", "赠送"}:
        return True
    if token in {"0", "false", "no", "n", "否", "不支持", "无", "不含", "不赠送"}:
        return False
    return default


def _parse_float(val: Any) -> float | None:
    if val is None or str(val).strip() == "":
        return None
    try:
        return float(str(val).strip())
    except ValueError:
        return None


def import_products_list(items: list[dict[str, Any]]) -> int:
    """Import structured product dicts (and optional nested size_charts) into SQLite."""
    return db.import_products(items)


def import_products_csv(csv_text: str) -> int:
    """Import products from a UTF-8 CSV string with standard Chinese/English headers."""
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    items: list[dict[str, Any]] = []
    for row in reader:
        pid = (row.get("product_id") or row.get("商品ID") or "").strip()
        name = (row.get("name") or row.get("商品名称") or row.get("标题") or "").strip()
        if not pid or not name:
            continue
        skus_raw = (row.get("skus") or row.get("规格") or "").strip()
        skus = [s.strip() for s in skus_raw.replace("，", ",").split(",") if s.strip()]
        items.append(
            {
                "product_id": pid,
                "name": name,
                "category": (row.get("category") or row.get("类目") or "女装").strip(),
                "price": _parse_float(row.get("price") or row.get("日常价")),
                "promo_price": _parse_float(row.get("promo_price") or row.get("活动价")),
                "promo_price_start_time": row.get("promo_price_start_time") or row.get("活动价开始时间"),
                "promo_price_end_time": row.get("promo_price_end_time") or row.get("活动价结束时间"),
                "material": (row.get("material") or row.get("面料") or "").strip() or None,
                "fit_type": (row.get("fit_type") or row.get("版型") or "").strip() or None,
                "elasticity": (row.get("elasticity") or row.get("弹力") or "").strip() or None,
                "thickness": (row.get("thickness") or row.get("厚薄") or "").strip() or None,
                "care_guide": (row.get("care_guide") or row.get("洗护说明") or "").strip() or None,
                "ship_from": (row.get("ship_from") or row.get("发货地") or "").strip() or None,
                "ship_time": (row.get("ship_time") or row.get("发货时效") or "").strip() or None,
                "support_7d_return": _parse_bool(
                    row.get("support_7d_return") or row.get("七天无理由")
                ),
                "has_freight_insurance": _parse_bool(
                    row.get("has_freight_insurance") or row.get("运费险")
                ),
                "skus": skus,
            }
        )
    return import_products_list(items)


def read_catalog_file(kb_dir: Path | None = None) -> list[dict[str, Any]]:
    path = (kb_dir or settings.kb_dir) / "products.json"
    if not path.exists():
        return []
    items = json.loads(path.read_text(encoding="utf-8"))
    return items if isinstance(items, list) else []


def load_kb_from_disk(
    kb_dir: Path | None = None, *, include_products: bool = True, connection: sqlite3.Connection | None = None,
) -> dict[str, int]:
    """Load policies.md, products.json, and promotions.json from disk into SQLite."""
    target_dir = kb_dir or settings.kb_dir
    stats = {"policies": 0, "products": 0, "promotions": 0}
    if not target_dir.exists():
        return stats

    policies_path = target_dir / "policies.md"
    if policies_path.exists():
        sections = parse_markdown_sections(policies_path.read_text(encoding="utf-8"))
        for doc in sections:
            db.upsert_kb_doc(doc, connection=connection)
        stats["policies"] = len(sections)

    if include_products:
        stats["products"] = db.import_products(read_catalog_file(target_dir), connection=connection)

    promotions_path = target_dir / "promotions.json"
    if promotions_path.exists():
        promos = json.loads(promotions_path.read_text(encoding="utf-8"))
        if isinstance(promos, list):
            for promo in promos:
                if promo.get("promo_id") and promo.get("title"):
                    db.upsert_promotion(promo, connection=connection)
                    stats["promotions"] += 1

    loaded_custom = load_custom_replies_from_disk(target_dir, connection=connection)
    if loaded_custom is not None:
        stats["custom_replies"] = loaded_custom

    return stats


def initialize_kb() -> None:
    db.init_db(
        read_catalog_file,
        seed_knowledge=lambda conn: load_kb_from_disk(include_products=False, connection=conn),
        migrate_knowledge=_upgrade_legacy_standard_replies,
    )


def _upgrade_legacy_standard_replies(conn: sqlite3.Connection) -> None:
    legacy_id = "custom_default_return_exchange"
    legacy = conn.execute(
        "SELECT title, content FROM kb_docs WHERE doc_id=? AND source_type='custom_file' AND active=1",
        (legacy_id,),
    ).fetchone()
    if not legacy:
        return
    fingerprint = hashlib.sha256(f"{legacy['title']}\n{legacy['content']}".encode()).hexdigest()
    # Match only the original shipped blanket return promise, never an operator edit or deletion.
    if fingerprint != "b6bdef203075d1d773e738dc6819679c328502c43c27de0f97b8cc29797fe103":
        return
    path = settings.kb_dir / "custom_replies.json"
    if not path.exists():
        return
    for item in json.loads(path.read_text("utf-8")):
        if item.get("source_type") != STANDARD_REPLY_SOURCE:
            continue
        doc_id = item["doc_id"]
        exists = conn.execute("SELECT 1 FROM kb_docs WHERE doc_id=?", (doc_id,)).fetchone()
        if doc_id == legacy_id or not exists:
            db.upsert_kb_doc(item, connection=conn)


def load_custom_replies_from_disk(
    kb_dir: Path | None = None, *, connection: sqlite3.Connection | None = None,
) -> int | None:
    custom_path = (kb_dir or settings.kb_dir) / "custom_replies.json"
    if not custom_path.exists():
        return None
    customs = json.loads(custom_path.read_text(encoding="utf-8"))
    if not isinstance(customs, list):
        return None

    loaded = 0
    for item in customs:
        if not (item.get("doc_id") and item.get("title") and item.get("content")):
            continue
        db.upsert_kb_doc(
            {
                "doc_id": str(item["doc_id"]),
                "scope": str(item.get("scope") or "global"),
                "category": str(item.get("category") or "custom_reply"),
                "title": str(item["title"]),
                "content": str(item["content"]),
                "source_type": str(item.get("source_type") or "custom_file"),
                "active": bool(item.get("active", True)),
            },
            connection=connection,
        )
        loaded += 1
    return loaded
