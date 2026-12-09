"""拼多多实时接待桥接进程。

一条命令跑起来：
    .\\.venv\\Scripts\\python.exe -m app.pdd.bridge run

职责：
  1. 附着到已登录的拼多多商家工作台（CDP）；
  2. 增量抓取买家消息（DOM 监听，无官方接口）；
  3. 调用既有 RAG/工具/护栏流水线生成回复；
  4. 按策略自动发送或进入待确认箱（工作台审批）；
  5. 记录全链路事件，便于复盘「3 分钟回复率」。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
from collections import deque
from datetime import datetime
from typing import Any

from playwright.sync_api import Error as PlaywrightError

from .. import db
from ..agent import assist_reply
from ..product_matcher import AMBIGUOUS_PRODUCT_IDS, products_mentioned_by_id
from . import browser, probe, sender, store, watcher
from .policy import (
    AutoSendPolicy,
    is_manual_handoff_request,
    is_text_message,
    prepend_ai_intro,
    sanitize_reply,
)
from .settings import PddSettings, load_pdd_settings

logger = logging.getLogger("pdd.bridge")


# --------------------------------------------------------------------- utils
def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _setup_logging(cfg: PddSettings) -> None:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    try:
        handlers.append(logging.FileHandler(cfg.log_path, encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s | %(message)s",
        handlers=handlers,
        force=True,
    )


def _norm(text: str) -> str:
    return " ".join((text or "").split())


class Bridge:
    def __init__(
        self,
        cfg: PddSettings,
        *,
        dry_run: bool = False,
        once: bool = False,
        watch_only: bool = False,
    ) -> None:
        self.cfg = cfg
        self.dry_run = dry_run or watch_only
        self.once = once
        self.watch_only = watch_only

        self.attached: browser.Attached | None = None
        self.page: Any = None
        self.sender: sender.ReplySender | None = None
        self.auto = AutoSendPolicy(cfg)

        self.seq = 0
        self.current_conv: dict[str, Any] = {}
        self.sent_texts: deque[str] = deque(maxlen=80)
        self.running = True
        self.started_at = _now_iso()
        self.last_error: str | None = None
        self.counters = {"in": 0, "out": 0, "sent": 0, "failed": 0, "pending": 0}
        self._last_switch_at = 0.0
        self._conv_switched_at: dict[str, float] = {}
        self._pending_burst: dict[str, dict[str, Any]] = {}
        self._last_offline_warn = 0.0
        self._last_reload_at = 0.0

    # ------------------------------------------------------------------ run
    def run(self) -> None:
        store.init_schema()
        requeued = store.requeue_stale_commands(120)
        if requeued:
            logger.warning("重新排队 %s 条上次未执行完的审批命令", requeued)
        self._connect()
        self._baseline()
        self._heartbeat(status="running")
        logger.info(
            "桥接已启动：auto_send=%s dry_run=%s poll=%sms conv=%s",
            self.cfg.auto_send,
            self.dry_run,
            self.cfg.poll_ms,
            self.current_conv.get("title"),
        )
        failures = 0
        try:
            while self.running:
                try:
                    self._tick()
                    failures = 0
                except (watcher.WatcherError, PlaywrightError, browser.BrowserError) as exc:
                    failures += 1
                    self.last_error = f"{type(exc).__name__}:{exc}"
                    logger.error("链路异常（第 %s 次）：%s", failures, exc)
                    self._heartbeat(status="disconnected")
                    if failures >= 30:
                        raise
                    time.sleep(min(self.cfg.reconnect_backoff_sec * failures, 60))
                    self._reconnect()
                    failures = 0
                if self.once:
                    break
                time.sleep(self.cfg.poll_ms / 1000)
        except KeyboardInterrupt:
            logger.info("收到中断，准备退出")
        finally:
            self._heartbeat(status="stopped")
            if self.attached:
                self.attached.close()

    def _reconnect(self) -> None:
        logger.info("尝试重新连接浏览器与聊天页 ...")
        try:
            if self.attached:
                self.attached.close()
        except Exception:
            pass
        self._connect()
        self._baseline()
        self._heartbeat(status="running")
        logger.info("重连成功，当前会话：%s", self.current_conv.get("title"))

    # -------------------------------------------------------------- connect
    def _connect(self) -> None:
        self.attached = browser.connect(self.cfg)
        self.page = self.attached.page
        self.sender = sender.ReplySender(self.page, self.cfg)

        def on_status(status: str, url: str) -> None:
            logger.info("页面状态：%s (%s)", status, url)

        if not browser.wait_for_chat(self.attached, self.cfg, on_status=on_status):
            self._heartbeat(status="login_timeout")
            raise RuntimeError(
                "等待登录超时：请在自动打开的 Edge 窗口里扫码登录拼多多商家后台，"
                "并停留在「客服工作台」聊天页。"
            )

    def _baseline(self) -> None:
        """启动基线：把当前屏幕上的历史消息记为 baseline，绝不回复旧消息。"""
        result = watcher.scan_and_drain(self.page, 0)
        self.seq = int(result.get("seq") or 0)
        conv = result.get("conv") or {}
        if conv:
            self.current_conv = conv
        count = 0
        for ev in result.get("events") or []:
            if ev.get("kind") != "message":
                continue
            item = ev.get("conv") or {}
            ck = item.get("key", "unknown")
            store.insert_event(
                event_key=f"{ck}|{ev.get('mid')}",
                conv_key=ck,
                conv_title=item.get("title"),
                direction=ev.get("direction", "unknown"),
                text=ev.get("text", ""),
                is_baseline=True,
            )
            if ev.get("card"):
                self._bind_product_from_text(ck, ev.get("text", ""), item.get("title") or "", ev.get("card"))
            count += 1
        logger.info("基线完成：已忽略 %s 条历史消息，当前会话=%s", count, self.current_conv.get("title"))

    # ----------------------------------------------------------------- tick
    def _tick(self) -> None:
        try:
            result = watcher.scan_and_drain(self.page, self.seq)
        except watcher.WatcherError as exc:
            logger.warning("监听器失联（页面可能刷新）：%s", exc)
            if browser.ensure_page_healthy(self.attached, self.cfg):
                logger.info("已重新注入监听器，重建基线")
                self._baseline()
                return
            raise

        new_seq = int(result.get("seq") or 0)
        events = result.get("events") or []
        if result.get("conv"):
            self.current_conv = result["conv"]
        if result.get("error"):
            logger.debug("页面内错误：%s", result["error"])

        offline_reason = str(result.get("offlineReason") or "")
        if offline_reason:
            self._handle_offline(offline_reason)
            return

        if events:
            first = int(events[0].get("seq") or 0)
            if first > self.seq + 1:
                logger.warning("事件队列出现断层（%s -> %s），可能因主进程暂停过久", self.seq, first)
        self.seq = new_seq

        # 1) 同批次里先按时间顺序处理卡片绑定（含「当前用户来自 商品详情页」），确保最新商品生效
        has_text_in_conv: set[str] = set()
        for ev in events:
            if ev.get("kind") != "message":
                continue
            c = ev.get("conv") or self.current_conv or {}
            ck = str(c.get("key") or "unknown")
            if ev.get("card"):
                self._bind_product_from_text(ck, str(ev.get("text") or ""), str(c.get("title") or ""), ev.get("card"))
            elif ev.get("direction") == "in" and not ev.get("baseline") and is_text_message(str(ev.get("text") or "")):
                has_text_in_conv.add(ck)

        for ev in events:
            try:
                # 同一批次里买家既发了商品卡片又发了文字提问：卡片已完成绑定，只针对文字提问回复一次，避免触发冷却
                if (
                    ev.get("kind") == "message"
                    and ev.get("direction") == "in"
                    and ev.get("card")
                    and not ev.get("baseline")
                ):
                    ck = str((ev.get("conv") or self.current_conv or {}).get("key") or "unknown")
                    if ck in has_text_in_conv:
                        ev = {**ev, "baseline": True}
                self._dispatch(ev)
            except Exception as exc:  # noqa: BLE001 - 单条消息失败不能拖垮整条链路
                self.last_error = str(exc)
                logger.exception("处理消息失败：%s", exc)

        self._flush_ready_bursts(force=self.once)
        self._handle_commands()
        self._maybe_switch_pending()
        self._heartbeat(status="running")

    def _handle_offline(self, reason: str) -> None:
        """检测到异地顶号或断网弹窗：告警并按情况自动刷新恢复。"""
        now_ts = time.time()
        if reason == "kicked":
            self.last_error = "kicked_offline:账户在别处登录，请关闭其他聊天页并在本窗口刷新登录"
            if now_ts - self._last_offline_warn >= 30.0:
                logger.warning("⚠ 检测到拼多多账号在别处登录（本窗口已被踢下线），请关闭其他聊天窗口并在本窗口按 F5 刷新！")
                self._last_offline_warn = now_ts
            self._heartbeat(status="kicked_offline")
            return

        self.last_error = "network_offline:页面网络断开，等待自动刷新恢复"
        self._heartbeat(status="network_offline")
        if now_ts - self._last_reload_at >= 30.0:
            self._last_reload_at = now_ts
            logger.warning("⚠ 检测到拼多多页面网络断开，尝试自动刷新恢复 ...")
            try:
                self.page.reload(wait_until="domcontentloaded", timeout=30_000)
                if browser.ensure_page_healthy(self.attached, self.cfg):
                    self._baseline()
                    logger.info("页面已自动刷新并恢复监听")
            except Exception as exc:  # noqa: BLE001
                logger.warning("自动刷新失败：%s", exc)

    def _dispatch(self, ev: dict[str, Any]) -> None:
        if ev.get("kind") == "conv_change":
            conv = ev.get("conv") or {}
            self.current_conv = conv
            logger.info("切换会话：%s (%s)", conv.get("title"), conv.get("key"))
            return
        if ev.get("kind") == "message":
            self._on_message(ev)

    # ------------------------------------------------------------- messages
    def _on_message(self, ev: dict[str, Any]) -> None:
        conv = ev.get("conv") or self.current_conv or {}
        conv_key = str(conv.get("key") or "unknown")
        conv_title = str(conv.get("title") or "")
        mid = str(ev.get("mid") or "")
        direction = str(ev.get("direction") or "unknown")
        text = str(ev.get("text") or "").strip()
        if not mid or not text:
            return

        event_key = f"{conv_key}|{mid}"

        if ev.get("baseline"):
            # 切换会话时屏幕上已有、且客服已回复过的历史消息：只记录，不回复（但有商品卡片仍绑定商品）
            store.insert_event(
                event_key=event_key,
                conv_key=conv_key,
                conv_title=conv_title,
                direction=direction,
                text=text,
                is_baseline=True,
            )
            if ev.get("card"):
                self._bind_product_from_text(conv_key, text, conv_title, ev.get("card"))
            return

        if direction == "out":
            _, created = store.insert_event(
                event_key=event_key,
                conv_key=conv_key,
                conv_title=conv_title,
                direction="out",
                text=text,
            )
            if ev.get("autoReply"):
                logger.info("忽略拼多多官方自动回复（不触发人工接管）：%s", text[:50])
                return
            if created and not self._is_our_text(text):
                store.set_human_takeover(conv_key, self.cfg.human_takeover_min)
                store.set_handoff(conv_key, "人工客服已介入", conv_title)
                logger.info(
                    "检测到人工客服在会话「%s」发言，已切换为人工接待（完成后请在 Copilot 点击「AI托管」恢复）",
                    conv_title or conv_key,
                )
            return

        self.counters["in"] += 1
        if direction != "in":
            # 方向无法判断时不冒然回复，只记录（但「当前用户来自 商品详情页」等卡片仍可绑定商品）
            store.insert_event(
                event_key=event_key,
                conv_key=conv_key,
                conv_title=conv_title,
                direction="unknown",
                text=text,
            )
            if ev.get("card"):
                self._bind_product_from_text(conv_key, text, conv_title, ev.get("card"))
            else:
                logger.info("方向未知，仅记录：%s", text[:60])
            return

        # 有拼多多真实消息 ID（p<ms>）时已靠 event_key 唯一去重，不再按文本 45s 误杀跨商品的同句追问
        if not mid.startswith("p") and store.recent_duplicate(conv_key, "in", text, within_sec=45):
            logger.debug("重复消息已忽略：%s", text[:40])
            return

        event_id, created = store.insert_event(
            event_key=event_key,
            conv_key=conv_key,
            conv_title=conv_title,
            direction="in",
            text=text,
        )
        if not created:
            return
        store.touch_conv(conv_key, conv_title)
        logger.info("买家消息 [%s]：%s", conv_title or conv_key, text[:120])

        if self.watch_only:
            return

        if not is_text_message(text):
            store.set_handoff(conv_key, "买家发送图片/非文本消息", conv_title)
            self._queue_needs_human(
                event_id, conv_key, conv_title, text, "非文本消息（图片/表情/系统占位）需人工查看"
            )
            return

        # 买家明确要求「转人工」：不等防抖，立刻进入人工接待并通知 Copilot 提醒
        if is_manual_handoff_request(text):
            self._pending_burst.pop(conv_key, None)
            self._enter_manual_handoff(event_id, conv_key, conv_title, text, "买家主动请求转人工")
            return

        # 已处于人工接待锁定时，只记录消息与绑定商品，不打扰人工聊单，等待人工点「AI托管」恢复
        conv_state = store.get_conv_state(conv_key)
        if conv_state.get("handoff_active"):
            card = ev.get("card") if isinstance(ev.get("card"), dict) else None
            if card:
                self._bind_product_from_text(conv_key, text, conv_title, card=card)
            logger.info("会话 [%s] 人工接待中，已静默记录消息（完成后请点「AI托管」恢复）", conv_title or conv_key)
            return

        card = ev.get("card") if isinstance(ev.get("card"), dict) else None
        if self.cfg.debounce_sec > 0 and not self.once:
            buf = self._pending_burst.get(conv_key)
            if not buf:
                buf = {"conv_title": conv_title, "items": [], "updated_at": time.time()}
                self._pending_burst[conv_key] = buf
            buf["conv_title"] = conv_title or buf["conv_title"]
            buf["items"].append({"event_id": event_id, "text": text, "card": card})
            buf["updated_at"] = time.time()
            return

        self._process_inbound_turn(
            conv_key=conv_key,
            conv_title=conv_title,
            event_id=event_id,
            first_event_id=event_id,
            text=text,
            card=card,
        )

    def _flush_ready_bursts(self, *, force: bool = False) -> None:
        """把静默超过 debounce_sec 的买家连发短消息合并成一轮统一生成并回复。"""
        if not self._pending_burst:
            return
        now_ts = time.time()
        ready_keys = [
            ck
            for ck, buf in self._pending_burst.items()
            if force or len(buf["items"]) >= 5 or (now_ts - buf["updated_at"]) >= self.cfg.debounce_sec
        ]
        for conv_key in ready_keys:
            buf = self._pending_burst.pop(conv_key, None)
            if not buf or not buf["items"]:
                continue
            items = buf["items"]
            conv_title = str(buf.get("conv_title") or "")
            first_event_id = int(items[0]["event_id"])
            last_event_id = int(items[-1]["event_id"])
            latest_card = next((it["card"] for it in reversed(items) if it.get("card")), None)
            non_card_texts = [it["text"] for it in items if not it.get("card")]
            if non_card_texts:
                # 合并连续短消息（如「在吗」+「165 120」+「穿多大码」-> 一句完整提问）
                combined_text = "，".join(non_card_texts)
            else:
                combined_text = str(items[-1]["text"])
            if len(items) > 1:
                logger.info(
                    "已合并买家连发 %s 条消息 [%s]：%s",
                    len(items),
                    conv_title or conv_key,
                    combined_text[:120],
                )
            try:
                self._process_inbound_turn(
                    conv_key=conv_key,
                    conv_title=conv_title,
                    event_id=last_event_id,
                    first_event_id=first_event_id,
                    text=combined_text,
                    card=latest_card,
                )
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                logger.exception("处理聚合消息失败：%s", exc)

    def _process_inbound_turn(
        self,
        *,
        conv_key: str,
        conv_title: str,
        event_id: int,
        first_event_id: int,
        text: str,
        card: dict[str, Any] | None,
    ) -> None:
        product_id, ambiguous = self._resolve_product(conv_key, text, conv_title, card=card)
        if ambiguous:
            store.set_handoff(conv_key, AMBIGUOUS_PRODUCT_IDS, conv_title)
            self._queue_needs_human(event_id, conv_key, conv_title, text, AMBIGUOUS_PRODUCT_IDS)
            return
        conv_state = store.get_conv_state(conv_key)
        history_after = int(conv_state.get("history_after_event_id") or 0)
        history = [
            {
                "role": "buyer" if row["direction"] == "in" else "agent",
                "content": row["text"],
            }
            for row in store.recent_messages(
                conv_key, limit=8, before_id=first_event_id, after_id=history_after
            )
            if row["direction"] in {"in", "out"}
        ]

        try:
            result = assist_reply(
                buyer_message=text,
                product_id=product_id,
                history=history,
                persist=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("生成回复失败：%s", exc)
            self._queue_needs_human(event_id, conv_key, conv_title, text, f"生成回复失败：{exc}")
            return

        reply = sanitize_reply(str(result.get("reply") or ""), self.cfg.max_reply_chars)
        store.mark_event_session(event_id, result.get("session_id"))
        if not reply:
            self._queue_needs_human(event_id, conv_key, conv_title, text, "生成为空回复")
            return

        # 高危/投诉意图同步标记人工接待，提醒人工及时介入
        if result.get("intent") == "complaint_handoff":
            store.set_handoff(
                conv_key,
                str(result.get("handoff_reason") or "高危客诉需人工介入"),
                conv_title,
            )

        decision = self.auto.check({**result, "reply": reply}, conv_key=conv_key)
        needs_intro = (
            decision.action == "send"
            and self.cfg.ai_intro_enabled
            and not conv_state.get("ai_intro_sent")
        )
        if needs_intro:
            reply = prepend_ai_intro(reply, self.cfg.ai_intro_text, self.cfg.max_reply_chars)

        outbox_id = store.create_outbox(
            event_id=event_id,
            session_id=result.get("session_id"),
            conv_key=conv_key,
            conv_title=conv_title,
            buyer_message=text,
            reply=reply,
            intent=result.get("intent"),
            confidence=result.get("confidence"),
            mode=result.get("mode"),
            handoff=bool(result.get("handoff_suggested")),
            handoff_reason=result.get("handoff_reason"),
            guardrail_hits=result.get("guardrail_hits"),
            status="pending" if decision.action != "send" else "sending",
            reason=decision.reason,
        )
        if outbox_id is None:
            return

        if decision.action != "send" or self.dry_run:
            self.counters["pending"] += 1
            logger.info(
                "进入待确认（%s）：%s -> %s",
                decision.reason or ("dry-run" if self.dry_run else ""),
                text[:40],
                reply[:60],
            )
            return

        self._send_outbox(
            outbox_id,
            reply,
            conv_key,
            conv_title,
            result.get("latency_ms") or 0,
            mark_intro=needs_intro,
        )

    def _enter_manual_handoff(
        self,
        event_id: int,
        conv_key: str,
        conv_title: str,
        buyer_message: str,
        reason: str,
    ) -> None:
        """买家请求转人工：锁定人工接待、通知 Copilot 提醒，并向买家发一次礼貌过渡提示。"""
        prev_state = store.get_conv_state(conv_key)
        already_handoff = bool(prev_state.get("handoff_active"))
        store.set_handoff(conv_key, reason, conv_title)
        self._queue_needs_human(event_id, conv_key, conv_title, buyer_message, reason)
        logger.warning("🔔 需要人工接待 [%s]（%s）：%s", conv_title or conv_key, reason, buyer_message[:60])

        # 首次进入转人工时发一句过渡话术（保住 3 分钟回复率并告知买家等待人工）
        ack = sanitize_reply(self.cfg.handoff_ack_text, self.cfg.max_reply_chars)
        if (
            not already_handoff
            and ack
            and self.cfg.auto_send
            and not self.dry_run
            and self.sender is not None
        ):
            if self._ensure_on_conv(conv_key, conv_title):
                res = self.sender.send(ack)
                if res.get("ok"):
                    store.mark_conv_sent(conv_key, conv_title)
                    self.sent_texts.append(_norm(ack))
                    logger.info("已发送转人工过渡提示 [%s]：%s", conv_title or conv_key, ack[:60])

    def _queue_needs_human(
        self,
        event_id: int,
        conv_key: str,
        conv_title: str,
        buyer_message: str,
        reason: str,
    ) -> None:
        store.create_outbox(
            event_id=event_id,
            session_id=None,
            conv_key=conv_key,
            conv_title=conv_title,
            buyer_message=buyer_message,
            reply="",
            intent=None,
            confidence=None,
            mode=None,
            handoff=True,
            handoff_reason=reason,
            guardrail_hits=None,
            status="needs_human",
            reason=reason,
        )
        self.counters["pending"] += 1
        logger.info("转人工：%s（%s）", buyer_message[:40], reason)

    # -------------------------------------------------------------- sending
    def _ensure_on_conv(self, conv_key: str, conv_title: str = "", timeout: float = 3.0) -> bool:
        """确保页面当前停在目标买家会话；若不在则尝试在左侧列表自动点击切换。"""
        if not conv_key:
            return True
        live = watcher.conv(self.page) or self.current_conv or {}
        if live.get("key") == conv_key:
            return True
        item = watcher.find_conv_item(self.page, conv_key, conv_title)
        if not item:
            return False
        if not item.get("active"):
            x, y = int(item.get("x") or 0), int(item.get("y") or 0)
            if x <= 0 or y <= 0:
                return False
            logger.info("自动切换至目标会话发送：%s (%s)", conv_title or conv_key, conv_key)
            self.page.mouse.click(x, y)
        deadline = time.time() + max(timeout, 0.5)
        while time.time() < deadline:
            try:
                self.page.evaluate("() => window.__ALING_PDD__ && window.__ALING_PDD__.scan()")
            except Exception:
                pass
            cur = watcher.conv(self.page) or {}
            if cur.get("key") == conv_key:
                self.current_conv = cur
                return True
            self.page.wait_for_timeout(200)
        return False

    def _send_outbox(
        self,
        outbox_id: int,
        reply: str,
        conv_key: str,
        conv_title: str,
        gen_latency_ms: int,
        *,
        mark_intro: bool = False,
    ) -> None:
        assert self.sender is not None
        if not self._ensure_on_conv(conv_key, conv_title):
            store.update_outbox(
                outbox_id,
                status="pending",
                reason="发送前会话已切换且未能自动切回，请人工确认",
            )
            self.counters["pending"] += 1
            logger.warning("会话已切换且未能自动切回 %s，已转待确认 #%s", conv_key, outbox_id)
            return
        res = self.sender.send(reply)
        total_latency = int(gen_latency_ms) + int(res.get("elapsed_ms") or 0)
        if res.get("ok"):
            store.update_outbox(
                outbox_id,
                status="sent",
                sent_at=_now_iso(),
                latency_ms=total_latency,
                error="",
            )
            store.mark_conv_sent(conv_key, conv_title)
            if mark_intro:
                store.mark_ai_intro_sent(conv_key, conv_title)
            self.auto.record_send()
            self.sent_texts.append(_norm(reply))
            self.counters["sent"] += 1
            logger.info("已发送（%sms）：%s", total_latency, reply[:80])
        else:
            store.update_outbox(
                outbox_id,
                status="failed",
                latency_ms=total_latency,
                error=str(res.get("error") or "unknown"),
            )
            self.counters["failed"] += 1
            self._save_failure_shot()
            logger.warning("发送失败：%s（%s）", res.get("error"), reply[:80])

    def _is_our_text(self, text: str) -> bool:
        target = _norm(text)
        for sent in self.sent_texts:
            if sent == target:
                return True
            if len(sent) > 10 and (target.startswith(sent[:10]) or sent.startswith(target[:10])):
                return True
        return False

    def _save_failure_shot(self) -> None:
        try:
            folder = self.cfg.data_dir / "failures"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"send_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            self.page.screenshot(path=str(path), full_page=False)
            logger.info("已保存失败现场截图：%s", path)
        except Exception:
            pass

    # -------------------------------------------------------- auto switch
    def _maybe_switch_pending(self) -> None:
        """左侧「待回复」列表有未打开会话时自动点开，避免多买家漏回或停在空白页。"""
        if not self.cfg.auto_switch or self.watch_only:
            return
        # 有买家连发消息正在聚合等待回复时不切走
        if self._pending_burst:
            return
        now_ts = time.time()
        if now_ts - self._last_switch_at < 3.0:
            return
        # 人工正在输入框打字时不切走，避免打断
        if self.sender and self.sender.composer_text().strip():
            return
        pending = watcher.pending_convs(self.page)
        if not pending:
            return
        now_dt = datetime.now()
        for item in pending:
            if item.get("active"):
                continue
            key = str(item.get("key") or "")
            if not key:
                continue
            if now_ts - self._conv_switched_at.get(key, 0.0) < 20.0:
                continue
            state = store.get_conv_state(key)
            if state.get("handoff_active"):
                continue
            takeover = state.get("human_takeover_until")
            if takeover:
                try:
                    if datetime.fromisoformat(str(takeover)) > now_dt:
                        continue
                except ValueError:
                    pass
            x, y = int(item.get("x") or 0), int(item.get("y") or 0)
            if x <= 0 or y <= 0:
                continue
            try:
                self.page.mouse.click(x, y)
                self._last_switch_at = now_ts
                self._conv_switched_at[key] = now_ts
                logger.info(
                    "自动切换至待回复会话：%s (%s) 预览=%s",
                    item.get("title") or key,
                    key,
                    str(item.get("preview") or "")[:30],
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("切换待回复会话失败：%s", exc)
            return

    # ------------------------------------------------------------- commands
    def _handle_commands(self) -> None:
        for cmd in store.take_commands():
            try:
                result = self._run_command(cmd)
                store.finish_command(cmd["id"], "done", result)
            except Exception as exc:  # noqa: BLE001
                logger.warning("命令执行失败 #%s %s：%s", cmd["id"], cmd["type"], exc)
                store.finish_command(cmd["id"], "failed", {"error": str(exc)})

    def _run_command(self, cmd: dict[str, Any]) -> dict[str, Any]:
        cmd_type = cmd.get("type")
        payload = cmd.get("payload") or {}
        if cmd_type == "skip_outbox":
            item_id = int(payload.get("outbox_id") or 0)
            item = store.get_outbox(item_id)
            if not item:
                raise ValueError(f"待发送项不存在：{item_id}")
            if item["status"] != "pending":
                raise ValueError(f"状态不可跳过：{item['status']}")
            store.update_outbox(item_id, status="skipped", reason="人工跳过")
            logger.info("人工跳过 #%s", item_id)
            return {"ok": True, "outbox_id": item_id}

        if cmd_type == "send_outbox":
            item_id = int(payload.get("outbox_id") or 0)
            item = store.get_outbox(item_id)
            if not item:
                raise ValueError(f"待发送项不存在：{item_id}")
            if item["status"] not in {"pending", "needs_human"}:
                raise ValueError(f"状态不可发送：{item['status']}")
            if not str(item["reply"]).strip():
                raise ValueError("该条没有可用回复（需人工撰写）")
            if self.dry_run:
                raise ValueError("dry-run 模式不会真正发送")
            if not self._ensure_on_conv(str(item["conv_key"]), str(item.get("conv_title") or "")):
                raise ValueError("未在左侧会话列表找到该买家，请先在工作台手动切换到该买家会话后再点发送")
            assert self.sender is not None
            res = self.sender.send(str(item["reply"]))
            if not res.get("ok"):
                store.update_outbox(item_id, status="failed", error=str(res.get("error")))
                self._save_failure_shot()
                raise RuntimeError(f"发送失败：{res.get('error')}")
            store.update_outbox(
                item_id,
                status="sent",
                sent_at=_now_iso(),
                latency_ms=int(res.get("elapsed_ms") or 0),
                error="",
            )
            store.mark_conv_sent(item["conv_key"], item.get("conv_title"))
            self.sent_texts.append(_norm(str(item["reply"])))
            logger.info("人工确认后已发送 #%s：%s", item_id, str(item["reply"])[:80])
            return {"ok": True, "outbox_id": item_id}

        raise ValueError(f"未知命令：{cmd_type}")

    # ------------------------------------------------------------- helpers
    def _match_product(
        self, text: str, card: dict[str, Any] | None = None, *, conv_title: str = "",
    ) -> tuple[dict[str, Any] | None, bool]:
        try:
            products = db.list_products()
        except Exception:
            return None, False
        if not products:
            return None, False

        card_id = str((card or {}).get("goodsId") or "").strip()
        card_name = str((card or {}).get("goodsName") or "").strip()
        card_raw = str((card or {}).get("rawText") or "").strip()
        if card_id:
            exact_product = next((p for p in products if p["product_id"] == card_id), None)
            if exact_product is not None:
                return exact_product, False

        mentioned = products_mentioned_by_id(f"{text}\n{card_name}\n{card_raw}", products)
        if len(mentioned) > 1:
            return None, True
        if mentioned:
            return mentioned[0], False

        # 商品名称允许卡片标题截断或包含店名前缀。
        for probe_text in (card_name, card_raw, f"{text} {conv_title}"):
            clean_probe = probe_text.rstrip(".… ").strip()
            if len(clean_probe) < 3:
                continue
            for p in products:
                pname = str(p.get("name") or "").strip()
                if not pname:
                    continue
                if pname == clean_probe or pname in clean_probe or clean_probe in pname:
                    return p, False

        # 2) 仅在有商品/订单卡片时做字符重合度模糊匹配（应对标题略有差异）
        if card_name and len(card_name) >= 4:
            probe_chars = set(card_name.replace(" ", ""))
            best_p: dict[str, Any] | None = None
            best_score = 0.0
            for p in products:
                pname = str(p.get("name") or "").replace(" ", "")
                if not pname:
                    continue
                overlap = len(probe_chars & set(pname)) / max(len(probe_chars), 1)
                if overlap > best_score:
                    best_score = overlap
                    best_p = p
            if best_p and best_score >= 0.6:
                return best_p, False
        return None, False

    def _bind_product_from_text(
        self, conv_key: str, text: str, conv_title: str, card: dict[str, Any] | None = None
    ) -> tuple[str | None, bool]:
        matched, ambiguous = self._match_product(text, card=card, conv_title=conv_title)
        if not matched:
            return None, ambiguous
        pid = str(matched["product_id"])
        prev_state = store.get_conv_state(conv_key)
        prev_pid = str(prev_state.get("product_id") or "")
        history_cutoff: int | None = None
        if prev_pid and prev_pid != pid:
            # 同一买家切换到另一款商品时，截断旧商品的已答上下文（保留本轮刚发的未答提问）
            history_cutoff = store.last_outbound_event_id(conv_key)
        store.set_conv_product(conv_key, pid, conv_title, history_after_event_id=history_cutoff)
        if prev_pid != pid:
            logger.info(
                "已自动绑定会话商品 [%s]：%s (%s)%s",
                conv_title or conv_key,
                matched["name"],
                pid,
                f"（已切换，截断旧商品上下文至 #{history_cutoff}）" if history_cutoff else "",
            )
        return pid, False

    def _resolve_product(
        self,
        conv_key: str,
        text: str,
        conv_title: str,
        card: dict[str, Any] | None = None,
    ) -> tuple[str | None, bool]:
        # 1) 本条消息/商品卡片明确提到某款商品 -> 优先绑定并持久化到该会话
        bound, ambiguous = self._bind_product_from_text(conv_key, text, conv_title, card=card)
        if bound or ambiguous:
            return bound, ambiguous
        # 2) 复用该会话之前通过商品/订单卡片绑定的商品
        state = store.get_conv_state(conv_key)
        if state.get("product_id"):
            return str(state["product_id"]), False
        # 3) 全局默认商品或单品自动选择
        if self.cfg.product_id:
            return self.cfg.product_id, False
        try:
            products = db.list_products()
        except Exception:
            return None, False
        if len(products) == 1 and self.cfg.product_autopick == "single":
            return products[0]["product_id"], False
        return None, False

    def _heartbeat(self, status: str) -> None:
        store.set_state(
            "bridge",
            {
                "status": status,
                "pid": os.getpid(),
                "started_at": self.started_at,
                "updated_at": _now_iso(),
                "auto_send": self.cfg.auto_send,
                "dry_run": self.dry_run,
                "watch_only": self.watch_only,
                "current_conv": self.current_conv,
                "seq": self.seq,
                "counters": self.counters,
                "last_error": self.last_error,
            },
        )


# ----------------------------------------------------------------------- cli
def _print_status(cfg: PddSettings) -> None:
    store.init_schema()
    bridge_state = store.get_state("bridge") or {}
    payload = {
        "bridge": bridge_state,
        "cdp_alive": browser.cdp_alive(cfg),
        "outbox": store.outbox_counts(),
        "config": cfg.as_public_dict(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.pdd.bridge",
        description="拼多多商家工作台实时接待桥接（无官方接口，基于 CDP + DOM）",
    )
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="启动实时接待循环")
    run_p.add_argument("--once", action="store_true", help="只跑一轮，便于调试")
    run_p.add_argument("--dry-run", action="store_true", help="只生成不发送")
    run_p.add_argument("--no-launch", action="store_true", help="CDP 未就绪时不自动拉起 Edge")

    watch_p = sub.add_parser("watch", help="只监听并打印消息（不生成、不发送）")
    watch_p.add_argument("--once", action="store_true")

    probe_p = sub.add_parser("probe", help="导出页面 DOM/选择器/WebSocket 报告")
    probe_p.add_argument("--seconds", type=int, default=20, help="WebSocket 采集时长")
    probe_p.add_argument("--reload", action="store_true", help="重载页面以捕获新建 WebSocket")

    sub.add_parser("status", help="查看桥接状态与待发送队列")

    args = parser.parse_args(argv)
    cfg = load_pdd_settings()
    _setup_logging(cfg)

    if args.command == "probe":
        probe.run_probe(cfg, seconds=args.seconds, reload_page=args.reload)
        return 0

    if args.command == "status":
        _print_status(cfg)
        return 0

    if args.command == "watch":
        bridge = Bridge(cfg, watch_only=True, once=args.once)
    elif args.command == "run":
        bridge = Bridge(cfg, dry_run=args.dry_run, once=args.once)
        if args.no_launch:
            cfg.auto_launch_edge = False
    else:
        parser.print_help()
        return 2

    def _stop(_signum: int, _frame: Any) -> None:
        bridge.running = False

    try:
        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)
    except (ValueError, OSError):
        pass

    try:
        bridge.run()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
