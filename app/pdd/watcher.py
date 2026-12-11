"""页面内监听器的 Python 封装。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from playwright.sync_api import Page

from .settings import PddSettings

_WATCHER_JS = (Path(__file__).with_name("watcher.js")).read_text("utf-8")

_INSTALL = """
(cfg) => {
  window.__ALING_PDD_CONFIG__ = cfg;
}
"""


class WatcherError(RuntimeError):
    pass


def install(page: Page, cfg: PddSettings) -> None:
    """注入监听器（幂等）。必须在已登录的聊天页上调用。"""
    page.evaluate(_INSTALL, cfg.selectors())
    page.evaluate(_WATCHER_JS)
    page.evaluate("() => window.__ALING_PDD__.scan()")


WATCHER_VERSION = 9


def installed(page: Page) -> bool:
    """已注入且为当前版本（旧版本会被重新注入覆盖）。"""
    try:
        return bool(
            page.evaluate(
                "(v) => !!(window.__ALING_PDD__ && window.__ALING_PDD__.version >= v)",
                WATCHER_VERSION,
            )
        )
    except Exception:
        return False


def scan_and_drain(page: Page, after_seq: int) -> dict[str, Any]:
    """主动扫描一次并取回增量事件。

    由 Python 驱动，不依赖页面 setInterval，因此后台标签页/最小化也不会漏消息。
    """
    try:
        return page.evaluate(
            """(after) => {
                const w = window.__ALING_PDD__;
                if (!w) throw new Error("watcher_not_installed");
                w.scan();
                return w.drain(after);
            }""",
            after_seq,
        )
    except Exception as exc:  # 页面刷新 / 导航 / 关闭
        raise WatcherError(str(exc)) from exc


def health(page: Page) -> dict[str, Any]:
    try:
        return page.evaluate("() => (window.__ALING_PDD__ ? window.__ALING_PDD__.health() : null)")
    except Exception:
        return {}


def contains_outbound(page: Page, text: str) -> bool:
    try:
        return bool(
            page.evaluate("(t) => window.__ALING_PDD__.containsOutbound(t)", text)
        )
    except Exception:
        return False


def is_send_target(page: Page, conv_key: str) -> bool:
    try:
        return bool(page.evaluate("k => window.__ALING_PDD__.isSendTarget(k)", conv_key))
    except Exception:
        return False


def outbound_matches(page: Page, text: str, conv_key: str) -> set[str] | None:
    try:
        ids = page.evaluate("([t, k]) => window.__ALING_PDD__.outboundMatches(t, k)", [text, conv_key])
        return set(ids) if isinstance(ids, list) else None
    except Exception:
        return None


def conv(page: Page) -> dict[str, Any] | None:
    try:
        return page.evaluate("() => window.__ALING_PDD__.conv()")
    except Exception:
        return None


def pending_convs(page: Page) -> list[dict[str, Any]]:
    """返回左侧「待回复」列表中的可见会话（含坐标与是否已选中）。"""
    try:
        res = page.evaluate(
            "() => (window.__ALING_PDD__ && window.__ALING_PDD__.pendingConvs ? window.__ALING_PDD__.pendingConvs() : [])"
        )
        return res if isinstance(res, list) else []
    except Exception:
        return []


def find_conv_item(page: Page, conv_key: str, conv_title: str = "") -> dict[str, Any] | None:
    """在左侧会话列表中定位目标买家会话条目（用于工作台点发送时自动切会话）。"""
    try:
        res = page.evaluate(
            "([k, t]) => (window.__ALING_PDD__ && window.__ALING_PDD__.findConvItem ? window.__ALING_PDD__.findConvItem(k, t) : null)",
            [conv_key, conv_title],
        )
        return res if isinstance(res, dict) and res.get("found") else None
    except Exception:
        return None
