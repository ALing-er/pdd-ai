"""拼多多商家工作台桥接层配置。

全部通过环境变量覆盖，默认值面向「单店铺、单客服号、人工确认优先」的落地场景。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from ..config import settings as app_settings

DEFAULT_CHAT_URL = "https://mms.pinduoduo.com/chat-merchant/index.html"

# 选择器默认值只做「兜底」。真实店铺页面请在 probe 报告基础上写入
# data/pdd/selectors.json 覆盖，无需改代码。
DEFAULT_SELECTORS: dict[str, list[str]] = {
    "messageListSelectors": [
        "#chatMessageList",
        "[class*='message-list']",
        "[class*='messageList']",
        "[class*='msg-list']",
        "[class*='chat-content']",
        "[class*='chatContent']",
    ],
    "rowSelectors": [
        "[class*='msg-item']",
        "[class*='message-item']",
        "[class*='messageItem']",
        "[class*='chat-item']",
        "[class*='chatItem']",
        "[class*='msg-row']",
    ],
    "convHeaderSelectors": [
        "[class*='chat-header'] [class*='name']",
        "[class*='chatHeader'] [class*='name']",
        "[class*='conversation-header']",
        "[class*='header'] [class*='title']",
    ],
    "conversationListSelectors": [
        "[class*='conversation-list']",
        "[class*='conv-list']",
        "[class*='chat-list']",
        "[class*='session-list']",
    ],
    "composerSelectors": [
        "[class*='chat-input'] [contenteditable='true']",
        "[class*='input-area'] [contenteditable='true']",
        "[class*='editor'] [contenteditable='true']",
        "[contenteditable='true']",
        "[class*='chat-input'] textarea",
        "textarea",
    ],
}


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on", "y"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name) or default)
    except ValueError:
        return default


def _env_path(name: str, default: Path) -> Path:
    raw = _env(name)
    if not raw:
        return default
    path = Path(raw)
    return path if path.is_absolute() else (app_settings.base_dir / path)


class PddSettings:
    """桥接运行参数（可变，方便测试覆盖）。"""

    def __init__(self) -> None:
        self.data_dir = _env_path("PDD_DATA_DIR", app_settings.data_dir / "pdd")
        self.selectors_path = _env_path("PDD_SELECTORS_PATH", self.data_dir / "selectors.json")
        self.profile_dir = _env_path("PDD_PROFILE_DIR", self.data_dir / "edge-profile")
        self.log_path = _env_path("PDD_LOG_PATH", self.data_dir / "bridge.log")

        self.cdp_url = _env("PDD_CDP_URL", "http://127.0.0.1:9222").rstrip("/")
        self.chat_url = _env("PDD_CHAT_URL", DEFAULT_CHAT_URL)
        self.edge_path = _env("PDD_EDGE_PATH")
        self.auto_launch_edge = _env_bool("PDD_AUTO_LAUNCH", True)

        self.poll_ms = max(_env_int("PDD_POLL_MS", 700), 200)
        self.reply_workers = min(16, max(1, _env_int("PDD_REPLY_WORKERS", 4)))
        self.send_workers = min(4, max(1, _env_int("PDD_SEND_WORKERS", 1)))
        self.reconnect_backoff_sec = _env_int("PDD_RECONNECT_BACKOFF", 10)
        self.login_wait_sec = _env_int("PDD_LOGIN_WAIT", 900)

        self.auto_send = _env_bool("PDD_AUTO_SEND", False)
        self.allowed_intents = {
            item.strip()
            for item in _env(
                "PDD_AUTO_SEND_INTENTS",
                "chitchat,size_advice,product_spec,logistics_shipping,promotion_price",
            ).split(",")
            if item.strip()
        }
        self.min_confidence = _env_float("PDD_MIN_CONFIDENCE", 0.55)
        self.conv_cooldown_sec = _env_int("PDD_CONV_COOLDOWN_SEC", 8)
        self.rate_per_min = _env_int("PDD_RATE_PER_MIN", 6)
        self.daily_limit = _env_int("PDD_DAILY_LIMIT", 500)
        self.human_takeover_min = _env_int("PDD_HUMAN_TAKEOVER_MIN", 10)

        self.product_id = _env("PDD_PRODUCT_ID")
        self.product_autopick = _env("PDD_PRODUCT_AUTOPICK", "single").lower()

        self.max_reply_chars = _env_int("PDD_MAX_REPLY_CHARS", 480)
        self.send_confirm_timeout = _env_float("PDD_SEND_CONFIRM_TIMEOUT", 8.0)
        self.auto_switch = _env_bool("PDD_AUTO_SWITCH", True)
        self.debounce_sec = max(_env_float("PDD_DEBOUNCE_SEC", 2.5), 0.0)
        self.ai_intro_enabled = _env_bool("PDD_AI_INTRO", True)
        self.ai_intro_text = _env(
            "PDD_AI_INTRO_TEXT",
            "【AI智能客服】您好，我是店铺AI客服，如需人工服务请回复“转人工”。",
        )
        self.handoff_ack_text = _env(
            "PDD_HANDOFF_ACK_TEXT",
            "亲您好，已为您呼叫人工客服，请稍等片刻，马上由真人客服为您接待～",
        )

        self._selectors_cache: dict[str, list[str]] | None = None

    # ---------------------------------------------------------------- selectors
    def selectors(self) -> dict[str, list[str]]:
        if self._selectors_cache is not None:
            return self._selectors_cache
        merged = {key: list(value) for key, value in DEFAULT_SELECTORS.items()}
        if self.selectors_path.exists():
            try:
                raw = json.loads(self.selectors_path.read_text("utf-8"))
                for key, value in raw.items():
                    if isinstance(value, list) and all(isinstance(v, str) for v in value):
                        # 用户配置优先：放在默认值前面
                        merged[key] = [v for v in value if v.strip()] + [
                            v for v in merged.get(key, []) if v not in value
                        ]
            except Exception:
                pass
        self._selectors_cache = merged
        return merged

    def save_selectors(self, selectors: dict[str, list[str]]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.selectors_path.write_text(
            json.dumps(selectors, ensure_ascii=False, indent=2), "utf-8"
        )
        self._selectors_cache = None

    def as_public_dict(self) -> dict[str, object]:
        """供 /api/pdd/status 展示，不泄露本机路径。"""
        return {
            "cdp_url": self.cdp_url,
            "chat_url": self.chat_url,
            "auto_send": self.auto_send,
            "allowed_intents": sorted(self.allowed_intents),
            "min_confidence": self.min_confidence,
            "conv_cooldown_sec": self.conv_cooldown_sec,
            "rate_per_min": self.rate_per_min,
            "daily_limit": self.daily_limit,
            "human_takeover_min": self.human_takeover_min,
            "product_id": self.product_id or None,
            "auto_switch": self.auto_switch,
            "debounce_sec": self.debounce_sec,
            "reply_workers": self.reply_workers,
            "send_workers": self.send_workers,
            "ai_intro_enabled": self.ai_intro_enabled,
            "selectors_path": str(self.selectors_path),
        }


def load_pdd_settings() -> PddSettings:
    return PddSettings()
