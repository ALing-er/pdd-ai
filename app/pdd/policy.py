"""自动发送策略：哪些回复可以直接发给买家，哪些必须人工确认。"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from . import store
from .settings import PddSettings

# 只清理「我们自己生成」的内部备注，不做激进的正则替换
_NOTE_RE = re.compile(r"[（(]\s*注\s*[:：].*?[）)]", re.S)
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


def sanitize_reply(text: str, max_chars: int = 480) -> str:
    cleaned = (text or "").replace("\r", "")
    cleaned = _MD_BOLD_RE.sub(r"\1", cleaned)
    cleaned = _NOTE_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{2,}", "\n", cleaned)
    cleaned = cleaned.strip()
    if max_chars and len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned


def is_text_message(text: str) -> bool:
    """纯图片/表情/系统占位不算可自动回复的文本。"""
    t = (text or "").strip()
    if not t:
        return False
    if re.fullmatch(r"(\[[^\]]{1,8}\]\s*)+", t):
        return False
    if re.fullmatch(r"[?？!！.。,，~～…\s]+", t):
        return False
    return True


_HANDOFF_REQ_RE = re.compile(
    r"(转人工|找人工|要人工|人工客服|真人客服|人工服务|人工接待|叫人工|来个人工|转真人)"
)


def is_manual_handoff_request(text: str) -> bool:
    """判断买家是否主动要求转人工接待。"""
    t = re.sub(r"[\s?？!！.。,，~～…]+", "", text or "")
    if not t:
        return False
    if t in {"人工", "真人", "客服"}:
        return True
    return bool(_HANDOFF_REQ_RE.search(t))


def prepend_ai_intro(reply: str, intro: str, max_chars: int = 480) -> str:
    """首次自动回复前加上 AI 客服身份声明与转人工引导。"""
    clean_intro = (intro or "").strip()
    clean_reply = (reply or "").strip()
    if not clean_intro or not clean_reply:
        return clean_reply
    if clean_intro in clean_reply or "AI客服" in clean_reply or "AI智能客服" in clean_reply:
        return sanitize_reply(clean_reply, max_chars)
    return sanitize_reply(f"{clean_intro} {clean_reply}", max_chars)


@dataclass
class Decision:
    action: str  # send / pending
    reason: str = ""


class AutoSendPolicy:
    def __init__(self, cfg: PddSettings) -> None:
        self.cfg = cfg
        self._sent: deque[float] = deque(maxlen=200)

    def check(
        self,
        result: dict[str, Any],
        *,
        conv_key: str,
        now: datetime | None = None,
        in_flight: int = 0,
    ) -> Decision:
        now = now or datetime.now()
        cfg = self.cfg

        if not cfg.auto_send:
            return Decision("pending", "人工确认模式（PDD_AUTO_SEND=0）")

        reply = (result.get("reply") or "").strip()
        if not reply:
            return Decision("pending", "回复为空")
        if result.get("llm_error"):
            return Decision("pending", f"{result['llm_error']}，模板草稿待人工确认")
        if result.get("handoff_suggested"):
            return Decision("pending", f"建议转人工：{result.get('handoff_reason') or ''}".strip())
        if result.get("guardrail_hits"):
            return Decision("pending", f"触发护栏：{'、'.join(result['guardrail_hits'])}")

        intent = str(result.get("intent") or "")
        is_custom = result.get("mode") == "custom_reply"
        if intent == "complaint_handoff" or (intent not in cfg.allowed_intents and not is_custom):
            return Decision("pending", f"意图 {intent or '-'} 不在自动发送白名单")

        confidence = float(result.get("confidence") or 0.0)
        if confidence < cfg.min_confidence:
            return Decision("pending", f"置信度 {confidence:.2f} < {cfg.min_confidence:.2f}")

        state = store.get_conv_state(conv_key)
        if state.get("handoff_active"):
            reason = state.get("handoff_reason") or "等待点击「AI托管」恢复"
            return Decision("pending", f"人工接待中（{reason}）")
        takeover_until = _parse_dt(state.get("human_takeover_until"))
        if takeover_until and takeover_until > now:
            return Decision("pending", "人工正在接管该会话")

        last_sent = _parse_dt(state.get("last_sent_at"))
        if last_sent and (now - last_sent).total_seconds() < cfg.conv_cooldown_sec:
            return Decision("pending", f"会话冷却中（{cfg.conv_cooldown_sec}s）")

        self._prune(now)
        if len(self._sent) + in_flight >= cfg.rate_per_min:
            return Decision("pending", f"全局限速（{cfg.rate_per_min}/min）")

        since = (now - timedelta(days=1)).isoformat(timespec="seconds")
        if store.count_sent_since(since) + in_flight >= cfg.daily_limit:
            return Decision("pending", f"已达当日自动发送上限 {cfg.daily_limit}")

        return Decision("send", "")

    def record_send(self, now: datetime | None = None) -> None:
        self._sent.append((now or datetime.now()).timestamp())

    def _prune(self, now: datetime) -> None:
        cutoff = now.timestamp() - 60
        while self._sent and self._sent[0] < cutoff:
            self._sent.popleft()


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None
