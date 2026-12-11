from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from threading import Lock
from typing import Any

from . import db
from .kb_loader import STANDARD_REPLY_SOURCE
from .tools import normalize_ecommerce_query


def _tokenize(text: str) -> list[str]:
    """Tokenize Chinese/English e-commerce text into alphanumeric words + unigrams/bigrams."""
    cleaned = text.lower().strip()
    tokens: list[str] = []
    # Preserve full numbers/models/sizes like 165, xl, 300, 7天
    tokens.extend(re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", cleaned))
    cjk_runs = re.findall(r"[\u4e00-\u9fff]+", cleaned)
    for run in cjk_runs:
        for ch in run:
            tokens.append(ch)
        for i in range(len(run) - 1):
            tokens.append(run[i : i + 2])
    return tokens


def build_corpus_chunks(
    now_str: str | None = None, *, connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Build unified retrievable knowledge chunks from SQLite tables."""
    chunks: list[dict[str, Any]] = []
    now = now_str or datetime.now().isoformat(sep=" ", timespec="seconds")

    for prod in db.list_products(connection=connection):
        pid = prod["product_id"]
        parts = [f"商品名称：{prod['name']}", f"类目：{prod.get('category', '女装')}"]
        if prod.get("price") is not None:
            parts.append(f"日常价：{prod['price']}元")
        promo_price = db.active_product_promo_price(prod, now)
        if promo_price is not None:
            parts.append(f"当前活动价：{promo_price}元")
        for label, key in (
            ("面料成分", "material"),
            ("版型", "fit_type"),
            ("弹力", "elasticity"),
            ("厚薄", "thickness"),
            ("洗护说明", "care_guide"),
            ("发货地", "ship_from"),
            ("发货时效", "ship_time"),
        ):
            if prod.get(key):
                parts.append(f"{label}：{prod[key]}")
        if prod.get("skus"):
            parts.append(f"可选规格SKU：{'、'.join(prod['skus'])}")
        return_policy = {True: "支持", False: "不支持", None: "待核实"}[prod["support_7d_return"]]
        insurance = {True: "已赠送", False: "未赠送", None: "待核实"}[prod["has_freight_insurance"]]
        parts.append(f"七天无理由退换：{return_policy}；运费险：{insurance}")
        chunks.append(
            {
                "doc_id": f"prod_{pid}",
                "scope": f"product:{pid}",
                "category": "product_spec",
                "title": f"{prod['name']}（基础参数）",
                "content": "；".join(parts),
                "valid_until": prod["promo_price_end_time"] if promo_price is not None else None,
            }
        )

        charts = db.get_size_charts(pid, connection=connection)
        if charts:
            chart_lines = []
            for row in charts:
                desc = f"{row['size_label']}码"
                if row.get("height_min") and row.get("height_max"):
                    desc += f" 身高{row['height_min']:.0f}-{row['height_max']:.0f}cm"
                if row.get("weight_min_jin") and row.get("weight_max_jin"):
                    desc += f" 体重{row['weight_min_jin']:.0f}-{row['weight_max_jin']:.0f}斤"
                if row.get("chest_cm"):
                    desc += f" 胸围{row['chest_cm']:.0f}cm"
                if row.get("length_cm"):
                    desc += f" 衣长{row['length_cm']:.0f}cm"
                if row.get("fit_note"):
                    desc += f"（{row['fit_note']}）"
                chart_lines.append(desc)
            chunks.append(
                {
                    "doc_id": f"size_{pid}",
                    "scope": f"product:{pid}",
                    "category": "size_chart",
                    "title": f"{prod['name']}（尺码参考表）",
                    "content": "\n".join(chart_lines),
                }
            )

    for promo in db.list_promotions(active_only=True, now_str=now, connection=connection):
        stack_note = "可与其他活动叠加" if promo.get("stackable") else "不可与其他优惠叠加"
        time_note = ""
        if promo.get("start_time") or promo.get("end_time"):
            time_note = f"（有效期：{promo.get('start_time') or '不限'} 至 {promo.get('end_time') or '不限'}）"
        raw_scope = str(promo.get("scope") or "global").strip()
        if raw_scope != "global" and not raw_scope.startswith("product:"):
            normalized_scope = f"product:{raw_scope}"
        else:
            normalized_scope = raw_scope
        chunks.append(
            {
                "doc_id": f"promo_{promo['promo_id']}",
                "scope": normalized_scope,
                "category": "promotion",
                "title": promo["title"],
                "content": f"{promo['description']}；{stack_note}{time_note}",
                "valid_until": promo.get("end_time"),
            }
        )

    for doc in db.list_kb_docs(active_only=True, connection=connection):
        if doc.get("source_type") == STANDARD_REPLY_SOURCE:
            continue
        chunks.append(
            {
                "doc_id": doc["doc_id"],
                "scope": doc.get("scope", "global"),
                "category": doc.get("category", "policy"),
                "title": doc["title"],
                "content": doc["content"],
            }
        )

    return chunks


class HybridRetriever:
    """Lightweight BM25 + TF-IDF Cosine hybrid retriever with metadata pre-filtering."""

    def __init__(self, chunks: list[dict[str, Any]] | None = None) -> None:
        self.chunks = chunks if chunks is not None else build_corpus_chunks()
        self._doc_tokens: list[list[str]] = [
            _tokenize(f"{c['title']} {c['content']}") for c in self.chunks
        ]
        self._doc_freqs: list[Counter[str]] = [Counter(t) for t in self._doc_tokens]
        self._df: Counter[str] = Counter()
        for freq in self._doc_freqs:
            for term in freq:
                self._df[term] += 1
        self._n_docs = max(len(self.chunks), 1)
        self._avgdl = (
            sum(len(t) for t in self._doc_tokens) / self._n_docs if self.chunks else 1.0
        )

    def _bm25_scores(self, query_tokens: list[str], indices: list[int]) -> dict[int, float]:
        k1 = 1.5
        b = 0.75
        scores: dict[int, float] = {}
        for idx in indices:
            tf_map = self._doc_freqs[idx]
            dl = max(len(self._doc_tokens[idx]), 1)
            score = 0.0
            for q in query_tokens:
                tf = tf_map.get(q, 0)
                if tf == 0:
                    continue
                df = self._df.get(q, 0)
                idf = math.log((self._n_docs - df + 0.5) / (df + 0.5) + 1.0)
                denom = tf + k1 * (1.0 - b + b * (dl / self._avgdl))
                score += idf * (tf * (k1 + 1.0) / denom)
            scores[idx] = score
        return scores

    def _vector_scores(self, query_tokens: list[str], indices: list[int]) -> dict[int, float]:
        q_tf = Counter(query_tokens)
        q_vec: dict[str, float] = {}
        for term, tf in q_tf.items():
            df = self._df.get(term, 0)
            idf = math.log((self._n_docs + 1.0) / (df + 1.0)) + 1.0
            q_vec[term] = (1.0 + math.log(tf)) * idf
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0

        scores: dict[int, float] = {}
        for idx in indices:
            d_tf = self._doc_freqs[idx]
            dot = 0.0
            d_norm_sq = 0.0
            for term, tf in d_tf.items():
                df = self._df.get(term, 0)
                idf = math.log((self._n_docs + 1.0) / (df + 1.0)) + 1.0
                w = (1.0 + math.log(tf)) * idf
                d_norm_sq += w * w
                if term in q_vec:
                    dot += w * q_vec[term]
            d_norm = math.sqrt(d_norm_sq) or 1.0
            scores[idx] = dot / (q_norm * d_norm)
        return scores

    @staticmethod
    def _normalize_map(score_map: dict[int, float]) -> dict[int, float]:
        if not score_map:
            return {}
        max_val = max(score_map.values())
        if max_val <= 0:
            return {k: 0.0 for k in score_map}
        return {k: v / max_val for k, v in score_map.items()}

    def search(
        self,
        query: str,
        product_id: str | None = None,
        top_k: int = 4,
        mode: str = "hybrid",
        enable_scope_filter: bool = True,
    ) -> list[dict[str, Any]]:
        """Retrieve ranked knowledge chunks using bm25, vector, or hybrid scoring."""
        if not self.chunks:
            return []

        normalized_query = normalize_ecommerce_query(query)
        q_tokens = _tokenize(normalized_query)
        if not q_tokens:
            return []

        if enable_scope_filter and product_id:
            allowed_scopes = {f"product:{product_id}", "global"}
            candidate_indices = [
                i for i, c in enumerate(self.chunks) if c.get("scope") in allowed_scopes
            ]
        elif enable_scope_filter and not product_id:
            candidate_indices = list(range(len(self.chunks)))
        else:
            candidate_indices = list(range(len(self.chunks)))

        if not candidate_indices:
            return []

        bm25_raw = self._bm25_scores(q_tokens, candidate_indices)
        vec_raw = self._vector_scores(q_tokens, candidate_indices)
        bm25_norm = self._normalize_map(bm25_raw)
        vec_norm = self._normalize_map(vec_raw)

        results: list[dict[str, Any]] = []
        for idx in candidate_indices:
            if mode == "bm25":
                score = bm25_norm.get(idx, 0.0)
                raw_signal = min(bm25_raw.get(idx, 0.0) / 8.0, 1.0)
            elif mode == "vector":
                score = vec_raw.get(idx, 0.0)
                raw_signal = vec_raw.get(idx, 0.0)
            else:
                score = 0.55 * bm25_norm.get(idx, 0.0) + 0.45 * vec_norm.get(idx, 0.0)
                # Blend absolute relevance signal so irrelevant queries do not get high confidence
                raw_signal = min(
                    0.5 * vec_raw.get(idx, 0.0) + 0.5 * min(bm25_raw.get(idx, 0.0) / 8.0, 1.0),
                    1.0,
                )

            # Slight boost for chunks matching the selected product directly
            if product_id and self.chunks[idx].get("scope") == f"product:{product_id}":
                score = min(score * 1.12, 1.2)
                raw_signal = min(raw_signal * 1.15, 1.0)

            chunk = self.chunks[idx]
            results.append(
                {
                    "doc_id": chunk["doc_id"],
                    "scope": chunk["scope"],
                    "category": chunk["category"],
                    "title": chunk["title"],
                    "content": chunk["content"],
                    "score": round(float(score), 4),
                    "confidence_signal": round(float(raw_signal), 4),
                    "valid_until": chunk.get("valid_until"),
                }
            )

        results.sort(key=lambda x: x["score"], reverse=True)
        return [r for r in results[:top_k] if r["score"] > 0]


@dataclass(frozen=True)
class _IndexSnapshot:
    revision: bytes
    built_at: str
    next_start: str | None
    next_end: str | None
    retriever: HybridRetriever

    def is_current(self, revision: bytes, now: str) -> bool:
        return (
            self.revision == revision
            and self.built_at <= now
            and (self.next_start is None or now < self.next_start)
            # Promotion end timestamps are inclusive in list_promotions().
            and (self.next_end is None or now <= self.next_end)
        )


_index_lock = Lock()
_index_snapshot: _IndexSnapshot | None = None


def get_cached_retriever(*, now_str: str | None = None) -> HybridRetriever:
    """Reuse a process-local index while the shared catalog and promotion window remain valid."""
    global _index_snapshot
    with _index_lock, db.read_knowledge_snapshot() as (connection, revision):
        now = now_str or datetime.now().isoformat(sep=" ", timespec="seconds")
        current = _index_snapshot
        if current is not None and current.is_current(revision, now):
            return current.retriever

        next_start, next_end = db.promotion_boundaries(now, connection)
        chunks = build_corpus_chunks(now, connection=connection)
        retriever = HybridRetriever(chunks)
        _index_snapshot = _IndexSnapshot(revision, now, next_start, next_end, retriever)
        return retriever
