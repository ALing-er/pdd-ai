"""把回复写进拼多多聊天输入框并点发送，最后做发送确认。

关键点：
- 用 `keyboard.insert_text` 触发可信的 input 事件，Vue/React 受控输入框才会更新状态；
- 发送按钮优先用坐标点击（trusted 事件），找不到按钮才退回 Enter；
- 发送后用 DOM 里是否出现同文气泡做确认，绝不在「不确定是否已发出」时盲目重试。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from playwright.sync_api import Page

from . import watcher
from .settings import PddSettings

logger = logging.getLogger(__name__)

_FIND_COMPOSER = """
() => {
  const cfg = window.__ALING_PDD_CONFIG__ || {};
  const sels = cfg.composerSelectors || [];
  const pick = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 60 || r.height < 12) return null;
    const s = getComputedStyle(el);
    if (s.display === "none" || s.visibility === "hidden") return null;
    if (r.top < innerHeight * 0.4) return null;
    return { x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height,
             tag: el.tagName, editable: el.getAttribute("contenteditable") === "true" };
  };
  for (const sel of sels) {
    let els = [];
    try { els = Array.from(document.querySelectorAll(sel)); } catch (e) { continue; }
    for (let i = els.length - 1; i >= 0; i--) {
      const hit = pick(els[i]);
      if (hit) return hit;
    }
  }
  return null;
}
"""

_COMPOSER_TEXT = """
() => {
  const cfg = window.__ALING_PDD_CONFIG__ || {};
  const sels = cfg.composerSelectors || [];
  for (const sel of sels) {
    let els = [];
    try { els = Array.from(document.querySelectorAll(sel)); } catch (e) { continue; }
    for (let i = els.length - 1; i >= 0; i--) {
      const el = els[i];
      const r = el.getBoundingClientRect();
      if (r.width < 60 || r.height < 12) continue;
      if (r.top < innerHeight * 0.4) continue;
      if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") return el.value || "";
      return el.innerText || el.textContent || "";
    }
  }
  return "";
}
"""

_FIND_SEND = """
() => {
  const cfg = window.__ALING_PDD_CONFIG__ || {};
  const sels = cfg.sendButtonSelectors || [];
  for (const sel of sels) {
    let els = [];
    try { els = Array.from(document.querySelectorAll(sel)); } catch (e) { continue; }
    for (let i = els.length - 1; i >= 0; i--) {
      const el = els[i];
      const r = el.getBoundingClientRect();
      if (r.width < 24 || r.height < 18) continue;
      const s = getComputedStyle(el);
      if (s.display === "none" || s.visibility === "hidden" || parseFloat(s.opacity || "1") < 0.2) continue;
      return { x: r.left + r.width / 2, y: r.top + r.height / 2, area: r.width * r.height, tag: el.tagName };
    }
  }
  const vh = innerHeight, vw = innerWidth;
  let best = null;
  const nodes = document.querySelectorAll("button,a,div,span");
  for (const el of nodes) {
    const txt = (el.innerText || el.textContent || "").replace(/\\s+/g, "");
    if (!/^发送(\\([^)]{1,10}\\))?$/.test(txt)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 24 || r.height < 18) continue;
    if (r.top < vh * 0.45) continue;
    const s = getComputedStyle(el);
    if (s.display === "none" || s.visibility === "hidden" || parseFloat(s.opacity || "1") < 0.2) continue;
    const area = r.width * r.height;
    if (!best || area < best.area) {
      best = { x: r.left + r.width / 2, y: r.top + r.height / 2, area, tag: el.tagName };
    }
  }
  return best;
}
"""


class SendError(RuntimeError):
    pass


class ReplySender:
    def __init__(self, page: Page, cfg: PddSettings) -> None:
        self.page = page
        self.cfg = cfg

    # ------------------------------------------------------------- helpers
    def find_composer(self) -> dict[str, Any] | None:
        try:
            return self.page.evaluate(_FIND_COMPOSER)
        except Exception:
            return None

    def composer_text(self) -> str:
        try:
            return str(self.page.evaluate(_COMPOSER_TEXT) or "")
        except Exception:
            return ""

    def clear(self) -> None:
        box = self.find_composer()
        if not box:
            raise SendError("未找到聊天输入框，请检查选择器或页面是否已登录")
        self.page.mouse.click(box["x"], box["y"])
        self.page.keyboard.press("Control+A")
        self.page.keyboard.press("Backspace")
        self.page.wait_for_timeout(80)

    def select_conversation(self, key: str, title: str = "", timeout: float = 3.0) -> bool:
        if not key.startswith("uid:"):
            return False
        if watcher.is_send_target(self.page, key):
            return True
        if self.composer_text().strip():
            return False
        item = watcher.find_conv_item(self.page, key, title)
        if not item:
            return False
        if not item.get("active"):
            x, y = int(item.get("x") or 0), int(item.get("y") or 0)
            if x <= 0 or y <= 0:
                return False
            logger.info("切换至目标买家发送：%s (%s)", title or key, key)
            self.page.mouse.click(x, y)
        deadline = time.monotonic() + max(timeout, 0.5)
        while time.monotonic() < deadline:
            if watcher.is_send_target(self.page, key):
                return True
            self.page.wait_for_timeout(150)
        return False

    # ---------------------------------------------------------------- send
    def send(
        self, text: str, *, conv_key: str | None = None, before_dispatch: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """发送一条回复，返回 {ok, error, confirmed, composer_text, elapsed_ms}。"""
        started = time.perf_counter()
        text = _normalize_outgoing(text)
        if not text:
            return {"ok": False, "error": "empty_reply", "confirmed": False, "elapsed_ms": 0}

        def rejected(error: str) -> dict[str, Any]:
            return {"ok": False, "error": error, "confirmed": False,
                    "elapsed_ms": int((time.perf_counter() - started) * 1000)}

        old_matches = None
        if conv_key is not None:
            old_matches = watcher.outbound_matches(self.page, text, conv_key)
            if old_matches is None:
                return rejected("conversation_changed")
            if self.composer_text().strip():
                return rejected("composer_busy")

        box = self.find_composer()
        if not box:
            return {
                "ok": False,
                "error": "composer_not_found",
                "confirmed": False,
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }

        try:
            if before_dispatch is not None and not before_dispatch():
                return rejected("send_cancelled")
            self.page.mouse.click(box["x"], box["y"])
            if conv_key is not None:
                if not watcher.is_send_target(self.page, conv_key):
                    return rejected("conversation_changed")
                if self.composer_text().strip():
                    return rejected("composer_busy")
            else:
                self.page.keyboard.press("Control+A")
                self.page.keyboard.press("Backspace")
                self.page.wait_for_timeout(60)
            self.page.keyboard.insert_text(text)
            self.page.wait_for_timeout(120)

            typed = self.composer_text().strip()
            if not typed:
                return {
                    "ok": False,
                    "error": "insert_failed",
                    "confirmed": False,
                    "elapsed_ms": int((time.perf_counter() - started) * 1000),
                }

            send_btn = self.page.evaluate(_FIND_SEND)
            if before_dispatch is not None and not before_dispatch():
                return rejected("send_cancelled")
            if conv_key is not None and not self.page.evaluate(
                "([k,t]) => window.__ALING_PDD__.armSend(k,t)", [conv_key, text],
            ):
                return rejected("conversation_changed")
            try:
                if send_btn:
                    self.page.mouse.click(send_btn["x"], send_btn["y"])
                else:
                    self.page.keyboard.press("Enter")
            finally:
                blocked = conv_key is not None and self.page.evaluate("() => window.__ALING_PDD__.disarmSend()")
            if blocked:
                return rejected("conversation_changed")

            confirmed = self._wait_confirm(text, self.cfg.send_confirm_timeout, conv_key, old_matches)
            if not confirmed and conv_key is None:
                # 点击可能没命中（按钮被遮挡/未启用）：若输入框仍有内容，再用 Enter 兜底一次
                remaining = self.composer_text().strip()
                if remaining:
                    self.page.mouse.click(box["x"], box["y"])
                    self.page.keyboard.press("Enter")
                    confirmed = self._wait_confirm(text, timeout=4.0)

            elapsed = int((time.perf_counter() - started) * 1000)
            if not confirmed:
                return {
                    "ok": False,
                    "error": "send_unconfirmed",
                    "confirmed": False,
                    "composer_text": self.composer_text().strip(),
                    "elapsed_ms": elapsed,
                }
            # 发送成功后输入框应被清空；若未清空说明命中了「发送」但页面未消费，标记告警
            leftover = self.composer_text().strip()
            return {
                "ok": True,
                "error": None,
                "confirmed": True,
                "composer_leftover": leftover,
                "elapsed_ms": elapsed,
            }
        except Exception as exc:  # noqa: BLE001 - 自动化失败要原样上报
            return {
                "ok": False,
                "error": f"exception:{exc}",
                "confirmed": False,
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }

    def _wait_confirm(
        self, text: str, timeout: float, conv_key: str | None = None, old_matches: set[str] | None = None,
    ) -> bool:
        deadline = time.time() + max(timeout, 1.0)
        while time.time() < deadline:
            if conv_key is None:
                if watcher.contains_outbound(self.page, text):
                    return True
            else:
                matches = watcher.outbound_matches(self.page, text, conv_key)
                if matches is None:
                    return False
                if matches - (old_matches or set()):
                    return True
            self.page.wait_for_timeout(300)
        return False


def _normalize_outgoing(text: str) -> str:
    """聊天框里不允许换行直接提交，统一压成单行，并去掉内部备注。"""
    cleaned = (text or "").replace("\r", " ").replace("\n", " ")
    cleaned = " ".join(cleaned.split())
    return cleaned.strip()
