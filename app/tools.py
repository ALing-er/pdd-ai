from __future__ import annotations

import re
from typing import Any

from .kb_loader import load_forbidden_rules

_SYNONYM_MAP: tuple[tuple[str, str], ...] = (
    ("退货包运费", "运费险"),
    ("包运费险", "运费险"),
    ("7天", "七天无理由"),
    ("七天", "七天无理由"),
    ("啥码", "什么尺码"),
    ("多大码", "什么尺码"),
    ("哪家快递", "什么快递"),
    ("发啥", "发什么快递"),
    ("啥面料", "什么面料"),
    ("什么料子", "什么面料"),
    ("掉色", "褪色"),
)


def normalize_ecommerce_query(text: str) -> str:
    """Normalize common colloquial e-commerce phrasing for better retrieval recall."""
    normalized = text.strip()
    for src, dst in _SYNONYM_MAP:
        if src in normalized and dst not in normalized:
            normalized = normalized.replace(src, dst)
    return normalized


_CARD_PREFIXES = ("[商品卡片]", "[订单卡片]", "[浏览商品]")


def strip_card_noise(text: str) -> str:
    """Remove structured product/order card lines and price/ID tokens before parsing body metrics."""
    lines = [
        line for line in (text or "").splitlines()
        if not line.strip().startswith(_CARD_PREFIXES)
    ]
    cleaned = "\n".join(lines)
    # 若卡片内容被拼成单行，去掉从卡片标签到句末的噪声片段
    cleaned = re.sub(r"\[(?:商品卡片|订单卡片|浏览商品)\][^\n]*", " ", cleaned)
    cleaned = re.sub(r"商品ID[：:]\s*\d+", " ", cleaned)
    cleaned = re.sub(r"[¥￥]\s*\d+(?:\.\d+)?", " ", cleaned)
    return cleaned.strip()


def parse_body_metrics(text: str) -> dict[str, Any]:
    """Extract height (cm), weight (jin), and fit preference from colloquial text."""
    clean = strip_card_noise(text)
    height_cm: float | None = None
    weight_jin: float | None = None
    fit_pref: str | None = None

    # e.g. 1米65 / 1.65m / 165cm / 身高165
    m_meter = re.search(r"(?<!\d)1[米\.]\s*([4-9]\d)(?!\d)", clean)
    if m_meter:
        height_cm = 100.0 + float(m_meter.group(1))
    else:
        m_cm = re.search(r"(?:身高|高)?\s*(?<!\d)(1[4-9]\d(?:\.\d+)?)\s*(?:cm|厘米|公分)?(?!\d)", clean, re.I)
        if m_cm:
            height_cm = float(m_cm.group(1))

    # e.g. 55kg / 55公斤 / 110斤
    m_kg = re.search(r"(?:体重|重)?\s*(?<!\d)(\d{2,3}(?:\.\d+)?)\s*(?:kg|公斤)", clean, re.I)
    if m_kg:
        weight_jin = float(m_kg.group(1)) * 2.0
    else:
        m_jin = re.search(r"(?:体重|重)?\s*(?<!\d)(\d{2,3}(?:\.\d+)?)\s*斤", clean)
        if m_jin:
            weight_jin = float(m_jin.group(1))
        else:
            # Handle compact format like "165 110", "165/55", "165，120穿多大码" (no \b since CJK chars are \w)
            m_pair = re.search(
                r"(?<!\d)1[4-9]\d(?:\s*(?:cm|厘米))?\s*[/\s,，、]+\s*(\d{2,3})(?!\d)",
                clean,
                re.I,
            )
            if m_pair:
                val = float(m_pair.group(1))
                if 35 <= val <= 260:
                    weight_jin = val if val >= 75 else val * 2.0

    if any(k in clean for k in ("宽松", "大一码", "大点", "遮肉")):
        fit_pref = "loose"
    elif any(k in clean for k in ("修身", "贴身", "小一码", "显瘦")):
        fit_pref = "slim"

    return {
        "height_cm": height_cm,
        "weight_jin": weight_jin,
        "fit_pref": fit_pref,
    }


def _score_chart_row(
    row: dict[str, Any],
    height_cm: float | None,
    weight_jin: float | None,
) -> float:
    """Compute distance penalty (lower is better) for a size chart row."""
    penalty = 0.0
    if weight_jin is not None:
        w_min = row.get("weight_min_jin")
        w_max = row.get("weight_max_jin")
        if w_min is not None and weight_jin < w_min:
            penalty += (w_min - weight_jin) * 2.0
        elif w_max is not None and weight_jin > w_max:
            penalty += (weight_jin - w_max) * 2.0
    if height_cm is not None:
        h_min = row.get("height_min")
        h_max = row.get("height_max")
        if h_min is not None and height_cm < h_min:
            penalty += (h_min - height_cm) * 0.5
        elif h_max is not None and height_cm > h_max:
            penalty += (height_cm - h_max) * 0.5
    return penalty


def recommend_size(
    product_id: str | None,
    query: str,
    charts: list[dict[str, Any]],
    product: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Deterministically recommend clothing size using product size_charts."""
    metrics = parse_body_metrics(query)
    has_metrics = metrics["height_cm"] is not None or metrics["weight_jin"] is not None
    asks_size = any(
        k in query for k in ("尺码", "码数", "穿多大", "穿什么码", "穿几码", "合身", "偏大", "偏小")
    )

    if not has_metrics and not asks_size:
        return None

    if not charts:
        return {
            "status": "no_chart",
            "product_id": product_id,
            "metrics": metrics,
            "recommended_size": None,
            "reason": "当前商品暂未录入结构化尺码表，请人工核对详情页尺码图。",
        }

    if not has_metrics:
        labels = [c["size_label"] for c in charts]
        return {
            "status": "needs_metrics",
            "product_id": product_id,
            "metrics": metrics,
            "available_sizes": labels,
            "recommended_size": None,
            "reason": "缺少买家的身高或体重数据，建议追问身高体重后再精确匹配。",
        }

    ranked = sorted(
        enumerate(charts),
        key=lambda pair: (_score_chart_row(pair[1], metrics["height_cm"], metrics["weight_jin"]), pair[0]),
    )
    best_idx, best_row = ranked[0]
    chosen_idx = best_idx

    # Adjust by fit preference when requested
    if metrics["fit_pref"] == "loose" and best_idx + 1 < len(charts):
        chosen_idx = best_idx + 1
    elif metrics["fit_pref"] == "slim" and best_idx - 1 >= 0:
        chosen_idx = best_idx - 1

    chosen = charts[chosen_idx]
    fit_type = (product or {}).get("fit_type") or ""
    reason_parts = []
    if metrics["height_cm"] is not None:
        reason_parts.append(f"身高 {metrics['height_cm']:.0f}cm")
    if metrics["weight_jin"] is not None:
        reason_parts.append(f"体重 {metrics['weight_jin']:.0f}斤")
    if chosen.get("weight_min_jin") and chosen.get("weight_max_jin"):
        reason_parts.append(
            f"对应 {chosen['size_label']} 码建议体重 {chosen['weight_min_jin']:.0f}-{chosen['weight_max_jin']:.0f}斤"
        )
    if metrics["fit_pref"] == "loose" and chosen_idx != best_idx:
        reason_parts.append("按宽松偏好上调一码")
    elif fit_type:
        reason_parts.append(f"版型：{fit_type}")
    if chosen.get("fit_note"):
        reason_parts.append(chosen["fit_note"])

    return {
        "status": "matched",
        "product_id": product_id,
        "metrics": metrics,
        "recommended_size": chosen["size_label"],
        "chest_cm": chosen.get("chest_cm"),
        "length_cm": chosen.get("length_cm"),
        "reason": "；".join(reason_parts),
    }


def detect_high_risk_handoff(
    text: str,
    rules: dict[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    """Detect high-risk dispute, complaint, or explicit human-agent requests."""
    active_rules = rules or load_forbidden_rules()
    keywords = active_rules.get("high_risk_handoff_keywords", [])
    hits = [kw for kw in keywords if kw and kw in text]
    return bool(hits), hits


NEGATION_PREFIXES = (
    "无法",
    "不能",
    "没法",
    "很难",
    "难以",
    "不做",
    "不会",
    "并非",
    "避免",
    "不可",
    "不敢",
    "不承诺",
)


def check_guardrails(
    reply: str,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Scan generated reply for over-promising phrases and flag violations."""
    active_rules = rules or load_forbidden_rules()
    patterns = active_rules.get("overpromise_patterns", [])
    hits: list[dict[str, str]] = []
    sanitized = reply

    for item in patterns:
        pattern = item.get("pattern")
        label = item.get("label", "合规风险")
        strict = bool(item.get("strict", False))
        if not pattern:
            continue
        for match in re.finditer(pattern, sanitized):
            # Strict rules (e.g., PDD off-platform diversion) never allow negation bypass
            if not strict:
                prefix = sanitized[max(0, match.start() - 8) : match.start()]
                same_clause_prefix = re.split(r"[，。！？；,\.!?;]", prefix)[-1]
                if any(neg in same_clause_prefix for neg in NEGATION_PREFIXES):
                    continue
            matched_text = match.group(0)
            hits.append({"label": label, "matched": matched_text})

    for hit in hits:
        sanitized = sanitized.replace(hit["matched"], f"【需核实:{hit['matched']}】")

    return {
        "passed": len(hits) == 0,
        "hits": hits,
        "sanitized_reply": sanitized,
    }
