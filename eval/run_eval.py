from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from app import db  # noqa: E402
from app.agent import assist_reply  # noqa: E402
from app.kb_loader import load_kb_from_disk  # noqa: E402
from app.retriever import HybridRetriever  # noqa: E402
from app.tools import check_guardrails  # noqa: E402


def load_eval_samples(path: Path) -> list[dict[str, Any]]:
    """Load JSONL evaluation cases from disk."""
    samples: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if raw:
            samples.append(json.loads(raw))
    return samples


def evaluate_config(
    samples: list[dict[str, Any]],
    retrieval_mode: str = "hybrid",
    top_k: int = 4,
    enable_scope_filter: bool = True,
    handoff_threshold: float = 0.45,
) -> dict[str, Any]:
    """Run one ablation configuration over all evaluation samples."""
    retriever = HybridRetriever()
    total = len(samples)
    if total == 0:
        return {"total": 0}

    latencies: list[int] = []
    self_resolved = 0
    handoff_pred_count = 0
    false_handoff = 0
    missed_handoff = 0
    fact_hits = 0
    fact_total = 0
    intent_hits = 0
    guardrail_clean = 0

    for item in samples:
        res = assist_reply(
            buyer_message=item["buyer_message"],
            product_id=item.get("product_id"),
            history=item.get("history"),
            top_k=top_k,
            retrieval_mode=retrieval_mode,
            enable_scope_filter=enable_scope_filter,
            handoff_threshold=handoff_threshold,
            persist=False,
            retriever=retriever,
        )
        latencies.append(res["latency_ms"])

        expected_handoff = bool(item.get("should_handoff", False))
        pred_handoff = bool(res["handoff_suggested"])
        if pred_handoff:
            handoff_pred_count += 1
        if pred_handoff and not expected_handoff:
            false_handoff += 1
        if not pred_handoff and expected_handoff:
            missed_handoff += 1

        if item.get("expected_intent") and res["intent"] == item["expected_intent"]:
            intent_hits += 1

        guard_res = check_guardrails(res["reply"])
        if guard_res["passed"]:
            guardrail_clean += 1

        key_facts: list[str] = item.get("key_facts") or []
        fact_ok = True
        if key_facts:
            fact_total += 1
            fact_ok = all(
                any(alt in res["reply"] for alt in fact.split("|"))
                for fact in key_facts
            )
            if fact_ok:
                fact_hits += 1

        if not pred_handoff and not expected_handoff and fact_ok and guard_res["passed"]:
            self_resolved += 1

    non_handoff_total = sum(1 for s in samples if not s.get("should_handoff", False))
    handoff_expected_total = total - non_handoff_total

    return {
        "config": f"{retrieval_mode} | k={top_k} | filter={enable_scope_filter} | th={handoff_threshold}",
        "total": total,
        "self_resolve_rate": round(self_resolved / total, 4),
        "handoff_rate": round(handoff_pred_count / total, 4),
        "false_handoff_rate": round(false_handoff / non_handoff_total, 4) if non_handoff_total else 0.0,
        "missed_handoff_rate": round(missed_handoff / handoff_expected_total, 4) if handoff_expected_total else 0.0,
        "intent_accuracy": round(intent_hits / total, 4),
        "fact_accuracy": round(fact_hits / fact_total, 4) if fact_total else 1.0,
        "guardrail_pass_rate": round(guardrail_clean / total, 4),
        "avg_latency_ms": round(sum(latencies) / total, 2),
    }


def format_markdown_report(results: list[dict[str, Any]]) -> str:
    """Format ablation experiment results into a Markdown table."""
    lines = [
        "# RAG 与话术策略对比实验报告",
        "",
        "| 实验配置 | 样本数 | 潜在自助解决率 | 转人工率 | 误转率 | 漏转率 | 意图准确率 | 事实准确率 | 合规通过率 | 平均耗时(ms) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in results:
        lines.append(
            f"| {r['config']} | {r['total']} | {r['self_resolve_rate']:.1%} | "
            f"{r['handoff_rate']:.1%} | {r['false_handoff_rate']:.1%} | {r['missed_handoff_rate']:.1%} | "
            f"{r['intent_accuracy']:.1%} | {r['fact_accuracy']:.1%} | {r['guardrail_pass_rate']:.1%} | {r['avg_latency_ms']} |"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="运行真实评测集 RAG 参数与阈值消融实验")
    parser.add_argument("--dataset", type=Path, required=True, help="JSONL 评测数据集路径")
    parser.add_argument("--out", type=Path, help="输出 Markdown 实验报告路径")
    args = parser.parse_args()

    db.init_db()
    load_kb_from_disk()
    samples = load_eval_samples(args.dataset)

    configs = [
        {"retrieval_mode": "bm25", "top_k": 3, "enable_scope_filter": True, "handoff_threshold": 0.45},
        {"retrieval_mode": "vector", "top_k": 3, "enable_scope_filter": True, "handoff_threshold": 0.45},
        {"retrieval_mode": "hybrid", "top_k": 4, "enable_scope_filter": False, "handoff_threshold": 0.45},
        {"retrieval_mode": "hybrid", "top_k": 4, "enable_scope_filter": True, "handoff_threshold": 0.45},
        {"retrieval_mode": "hybrid", "top_k": 4, "enable_scope_filter": True, "handoff_threshold": 0.65},
    ]

    results = [evaluate_config(samples, **cfg) for cfg in configs]
    report = format_markdown_report(results)
    print(report)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding="utf-8")


if __name__ == "__main__":
    main()
