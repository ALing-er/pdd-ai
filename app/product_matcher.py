"""从买家消息中自动识别咨询商品，减少人工选择商品的操作。"""

from __future__ import annotations

import re
from typing import Any

from . import db
from .config import settings


AMBIGUOUS_PRODUCT_IDS = "消息提到多个商品 ID，请人工确认咨询商品"


def products_mentioned_by_id(text: str, products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find complete catalog IDs in text, including IDs next to Chinese words."""
    matches = []
    text = text.casefold()
    for product in products:
        product_id = str(product.get("product_id") or "").strip().casefold()
        if not product_id:
            continue
        pattern = rf"(?<![a-z0-9_-])(?<![a-z0-9]\.){re.escape(product_id)}(?![a-z0-9_-]|\.[a-z0-9])"
        if re.search(pattern, text):
            matches.append(product)
    return matches


def _normalize(text: str) -> str:
    value = str(text or "").lower()
    shop = settings.shop_name.lower().strip()
    if shop:
        value = value.replace(shop, "")
    return re.sub(r"[\s\W_]+", "", value, flags=re.UNICODE)


def _bigrams(text: str) -> set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[index : index + 2] for index in range(len(text) - 1)}


def _longest_common_length(left: str, right: str) -> int:
    if not left or not right:
        return 0
    previous = [0] * (len(right) + 1)
    longest = 0
    for left_char in left:
        current = [0] * (len(right) + 1)
        for index, right_char in enumerate(right, start=1):
            if left_char == right_char:
                current[index] = previous[index - 1] + 1
                longest = max(longest, current[index])
        previous = current
    return longest


def match_product(message: str, min_score: float = 0.35) -> dict[str, Any] | None:
    """根据买家原话匹配最可能的商品；无法确定时返回 None，避免误绑定。"""
    match, _ = resolve_product_match(message, min_score)
    return match


def resolve_product_match(
    message: str, min_score: float = 0.35,
) -> tuple[dict[str, Any] | None, bool]:
    """Return the match and whether the message names multiple catalog IDs."""
    raw = str(message or "").strip()
    normalized_message = _normalize(raw)
    if not raw:
        return None, False

    products = db.list_products()
    mentioned = products_mentioned_by_id(raw, products)
    if len(mentioned) > 1:
        return None, True
    if mentioned and min_score <= 1.0:
        product = mentioned[0]
        return {
            "product_id": product["product_id"],
            "name": product["name"],
            "score": 1.0,
            "reason": "商品ID命中",
        }, False
    if not normalized_message:
        return None, False

    scored: list[tuple[float, dict[str, Any], str]] = []
    message_grams = _bigrams(normalized_message)
    for product in products:
        normalized_name = _normalize(product.get("name") or "")
        if not product.get("product_id") or not normalized_name:
            continue

        score = 0.0
        reason = ""
        common = _longest_common_length(normalized_message, normalized_name)
        if common >= 6:
            score = min(0.72 + common * 0.02, 0.96)
            reason = f"名称连续匹配 {common} 字"
        else:
            name_grams = _bigrams(normalized_name)
            overlap = name_grams & message_grams
            if overlap:
                coverage = len(overlap) / max(len(name_grams), 1)
                score = min(0.3 + 0.85 * coverage, 0.9)
                reason = f"名称片段命中 {len(overlap)} 处"

        for sku in product.get("skus") or []:
            normalized_sku = _normalize(sku)
            if len(normalized_sku) >= 4 and normalized_sku in normalized_message:
                if score < 0.8:
                    score = 0.8
                    reason = "SKU 命中"
                break

        if score > 0:
            scored.append((score, product, reason))

    if not scored:
        return None, False

    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best_product, best_reason = scored[0]
    if best_score < min_score:
        return None, False

    if len(scored) > 1:
        second_score = scored[1][0]
        # 多个商品得分接近时视为歧义，交给人工选择，避免绑定错商品
        if best_score < 0.85 and best_score - second_score < 0.06:
            return None, False
        if best_score < 0.99 and best_score - second_score < 0.03:
            return None, False

    return {
        "product_id": best_product["product_id"],
        "name": best_product.get("name") or "",
        "score": round(float(best_score), 3),
        "reason": best_reason,
    }, False
