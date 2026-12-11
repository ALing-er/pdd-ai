"""A send-only browser page and its owning Playwright thread."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from playwright.sync_api import Playwright

from . import browser, watcher
from .sender import ReplySender
from .settings import PddSettings

logger = logging.getLogger(__name__)


class SendPage:
    def __init__(self, cfg: PddSettings, source_target: str) -> None:
        self.cfg = cfg
        self.source_target = source_target
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pdd-send")
        self._playwright: Playwright | None = None
        self._sender: ReplySender | None = None

    def submit(
        self, key: str, title: str, text: str, can_send: Callable[[], bool],
    ) -> Future[dict[str, Any]]:
        return self.executor.submit(self._send, key, title, text, can_send)

    def close(self) -> Future[None]:
        job = self.executor.submit(self._close)
        self.executor.shutdown(wait=False)
        return job

    def _close(self) -> None:
        try:
            if self._sender is not None and not self._sender.page.is_closed():
                self._sender.page.close()
        finally:
            if self._playwright is not None:
                self._playwright.stop()
            self._sender = None
            self._playwright = None

    def _send(self, key: str, title: str, text: str, can_send: Callable[[], bool]) -> dict[str, Any]:
        if not can_send():
            return {"ok": False, "error": "send_cancelled"}
        try:
            if self._sender is None:
                self._playwright, page = browser.open_send_page(self.cfg, self.source_target)
                self._sender = ReplySender(page, self.cfg)
            sender = self._sender
            deadline = time.monotonic() + 5
            while True:
                if not can_send():
                    return {"ok": False, "error": "send_cancelled"}
                health = watcher.health(sender.page) or {}
                if health.get("offlineReason") or time.monotonic() >= deadline:
                    return {"ok": False, "error": "send_page_unavailable"}
                if health.get("composerFound") or health.get("chatPage"):
                    break
                sender.page.wait_for_timeout(150)
            if not sender.select_conversation(key, title):
                health = watcher.health(sender.page) or {}
                error = "send_page_unavailable" if not health or health.get("offlineReason") else "conversation_changed"
                return {"ok": False, "error": error}
            if not can_send():
                return {"ok": False, "error": "send_cancelled"}
        except Exception:  # noqa: BLE001 - the primary bridge can continue if a send-only tab fails
            logger.exception("发送页准备失败 [%s]", key)
            return {"ok": False, "error": "send_page_unavailable"}

        result = sender.send(text, conv_key=key, before_dispatch=can_send)
        if not result.get("ok"):
            # A stopped or uncertain attempt may have left a draft on this owned page.
            try:
                self._close()
            except Exception:  # noqa: BLE001
                logger.exception("清理发送页失败 [%s]", key)
        return result
