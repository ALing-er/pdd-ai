from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from app import db  # noqa: E402
from app.config import settings  # noqa: E402
from app.pdd import browser, sender, store, watcher  # noqa: E402
from app.pdd.bridge import Bridge  # noqa: E402
from app.pdd.policy import AutoSendPolicy, is_text_message, sanitize_reply  # noqa: E402
from app.pdd.settings import PddSettings  # noqa: E402
from scripts.check_pdd_env import free_port  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "pdd_mock.html"


def _new_cfg(tmp: Path) -> PddSettings:
    cfg = PddSettings()
    cfg.data_dir = tmp
    cfg.selectors_path = tmp / "selectors.json"
    cfg.profile_dir = tmp / "edge-profile"
    cfg.log_path = tmp / "bridge.log"
    cfg.poll_ms = 300
    cfg.auto_send = True
    cfg.min_confidence = 0.7
    cfg.send_confirm_timeout = 5.0
    cfg.debounce_sec = 0.0
    return cfg


class _BrowserCase(unittest.TestCase):
    """真实 Edge 内核 + 本地 mock 页面，验证 DOM 采集/发送链路。"""

    @classmethod
    def setUpClass(cls) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover
            raise unittest.SkipTest(f"playwright 未安装：{exc}")
        cls.pw = sync_playwright().start()
        try:
            cls.browser = cls.pw.chromium.launch(channel="msedge", headless=True)
        except Exception as exc:  # pragma: no cover
            cls.pw.stop()
            raise unittest.SkipTest(f"Edge 不可用：{exc}")

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.browser.close()
        finally:
            cls.pw.stop()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._orig_db = settings.db_path
        self._orig_key = settings.llm_api_key
        settings.db_path = self.tmp_path / "pdd_test.db"
        settings.llm_api_key = ""  # 强制模板模式，保证测试确定性
        db.init_db()
        store.init_schema()
        self.cfg = _new_cfg(self.tmp_path)
        self.cfg.selectors()["pendingConvSelectors"] = [".conv-item.unread"]
        self.bridges = []
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 800})
        self.page.goto(FIXTURE.as_uri())
        watcher.install(self.page, self.cfg)

    def tearDown(self) -> None:
        for bridge in self.bridges:
            bridge._stop_generation()
        self.page.close()
        settings.db_path = self._orig_db
        settings.llm_api_key = self._orig_key
        self.tmp.cleanup()

    def _bridge(self) -> Bridge:
        bridge = Bridge(self.cfg)
        bridge.page = self.page
        bridge.sender = sender.ReplySender(self.page, self.cfg)
        bridge._baseline()
        self.bridges.append(bridge)
        return bridge

    def _tick_until(self, bridge, condition, timeout=6):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            bridge._tick()
            if condition():
                return
            self.page.wait_for_timeout(25)
        self.fail(f"桥接等待超时：{store.outbox_counts()}，状态 {bridge.counters}")

    # ------------------------------------------------------------------ tests
    def test_baseline_and_direction(self) -> None:
        result = watcher.scan_and_drain(self.page, 0)
        messages = [e for e in result["events"] if e["kind"] == "message"]
        self.assertTrue(messages)
        directions = {m["direction"] for m in messages}
        self.assertIn("in", directions)
        self.assertIn("out", directions)
        self.assertEqual(result["conv"]["title"], "买家A")

        # 基线之后没有新消息
        second = watcher.scan_and_drain(self.page, result["seq"])
        self.assertEqual(second["events"], [])

    def test_capture_new_buyer_message(self) -> None:
        base = watcher.scan_and_drain(self.page, 0)
        self.page.evaluate("window.addBuyerMessage('165cm 55kg 穿什么码')")
        result = watcher.scan_and_drain(self.page, base["seq"])
        incoming = [e for e in result["events"] if e["kind"] == "message" and e["direction"] == "in"]
        self.assertTrue(incoming, result)
        self.assertIn("165", incoming[-1]["text"])
        self.assertNotIn("已读", incoming[-1]["text"])

    def test_send_reply_and_confirm(self) -> None:
        watcher.scan_and_drain(self.page, 0)
        s = sender.ReplySender(self.page, self.cfg)
        out = s.send("亲，建议您选L码，宽松效果刚好～")
        self.assertTrue(out["ok"], out)
        last_bubble = self.page.locator(".msg-item.right .bubble").last.inner_text()
        self.assertIn("建议您选L码", last_bubble)
        self.assertIn("建议您选L码", self.page.evaluate("window.__mock.sent")[-1])

    def test_conversation_switch_is_detected(self) -> None:
        base = watcher.scan_and_drain(self.page, 0)
        self.page.evaluate("window.switchToBuyerB()")
        result = watcher.scan_and_drain(self.page, base["seq"])
        changes = [e for e in result["events"] if e["kind"] == "conv_change"]
        self.assertTrue(changes, result)
        self.assertEqual(changes[-1]["conv"]["title"], "买家B")
        self.assertEqual(changes[-1]["conv"]["key"], "uid:buyer-1002")

    def test_bridge_end_to_end_auto_send(self) -> None:
        bridge = self._bridge()

        self.page.evaluate("window.addBuyerMessage('你好')")
        self._tick_until(bridge, lambda: bridge.counters["sent"] == 1)

        sent = store.list_outbox(status="sent", limit=10)
        self.assertTrue(sent, store.outbox_counts())
        self.assertEqual(sent[0]["buyer_message"], "你好")
        self.assertIn("亲", sent[0]["reply"])
        self.assertIn("亲", self.page.evaluate("window.__mock.sent")[-1])

        # 同一条 DOM 消息不会重复回复
        bridge._tick()
        self.assertEqual(len(store.list_outbox(limit=20)), len(sent))

    def test_debounce_aggregates_burst_messages(self) -> None:
        self.cfg.debounce_sec = 0.25
        bridge = self._bridge()

        self.page.evaluate("window.addBuyerMessage('在吗')")
        bridge._tick()
        self.assertEqual(store.list_outbox(limit=10), [])

        self.page.evaluate("window.addBuyerMessage('你好')")
        bridge._tick()
        self.assertEqual(store.list_outbox(limit=10), [])

        self._tick_until(bridge, lambda: bridge.counters["sent"] == 1)
        sent = store.list_outbox(status="sent", limit=10)
        self.assertEqual(len(sent), 1, store.list_outbox(limit=10))
        self.assertIn("在吗", sent[0]["buyer_message"])
        self.assertIn("你好", sent[0]["buyer_message"])

    def test_offline_detection_kicked(self) -> None:
        class _FakeAttached:
            def __init__(self, page):
                self.page = page

            def close(self):
                pass

        bridge = Bridge(self.cfg)
        bridge.attached = _FakeAttached(self.page)
        bridge.page = self.page
        bridge.sender = sender.ReplySender(self.page, self.cfg)
        bridge._baseline()

        self.page.evaluate(
            "() => { const d = document.createElement('div'); d.textContent = '账户在别处登录'; document.body.appendChild(d); }"
        )
        bridge._tick()
        state = store.get_state("bridge") or {}
        self.assertEqual(state.get("status"), "kicked_offline")

    def test_send_outbox_auto_switches_conversation(self) -> None:
        class _FakeAttached:
            def __init__(self, page):
                self.page = page

            def close(self):
                pass

        bridge = Bridge(self.cfg)
        bridge.attached = _FakeAttached(self.page)
        bridge.page = self.page
        bridge.sender = sender.ReplySender(self.page, self.cfg)
        bridge._baseline()
        buyer_a_key = bridge.current_conv["key"]

        # 切换到买家B，再下发给买家A的待发送指令，应自动切回买家A并发送成功
        self.page.evaluate("window.switchToBuyerB()")
        bridge._tick()
        self.assertEqual(bridge.current_conv["key"], "uid:buyer-1002")

        ev_id, _ = store.insert_event(f"{buyer_a_key}|manual1", buyer_a_key, "买家A", "in", "测试")
        outbox_id = store.create_outbox(
            event_id=ev_id,
            session_id=None,
            conv_key=buyer_a_key,
            conv_title="买家A",
            buyer_message="测试",
            reply="亲，自动切回会话发送成功～",
            intent="chitchat",
            confidence=0.95,
            mode="template",
            handoff=False,
            handoff_reason=None,
            guardrail_hits=[],
            status="pending",
            reason="",
        )
        store.enqueue_command("send_outbox", {"outbox_id": outbox_id})
        bridge._tick()
        item = store.get_outbox(outbox_id)
        self.assertEqual(item["status"], "sent", item)
        self.assertEqual(bridge.current_conv["key"], buyer_a_key)

    def test_first_reply_ai_intro_then_manual_handoff_and_ai_takeover(self) -> None:
        self.cfg.conv_cooldown_sec = 0
        bridge = self._bridge()
        ck = bridge.current_conv["key"]

        # 1) 第一条自动回复应声明自己是 AI 客服并提示可回复「转人工」
        self.page.evaluate("window.addBuyerMessage('在吗')")
        self._tick_until(bridge, lambda: bridge.counters["sent"] == 1)
        sent1 = self.page.evaluate("window.__mock.sent")[-1]
        self.assertIn("AI", sent1)
        self.assertIn("转人工", sent1)
        self.assertEqual(store.get_conv_state(ck).get("ai_intro_sent"), 1)

        # 2) 第二条自动回复不再重复声明
        self.page.evaluate("window.addBuyerMessage('你好')")
        self._tick_until(bridge, lambda: bridge.counters["sent"] == 2)
        sent2 = self.page.evaluate("window.__mock.sent")[-1]
        self.assertNotIn("【AI智能客服】", sent2)

        # 3) 买家发「转人工」-> 进入人工接待锁定 + 发过渡提示 + 后续消息 AI 不再插嘴
        self.page.evaluate("window.addBuyerMessage('转人工')")
        bridge._tick()
        self.assertEqual(store.get_conv_state(ck).get("handoff_active"), 1)
        self.assertTrue(any(c["conv_key"] == ck for c in store.list_handoff_convs()))
        sent_count_after_handoff = len(self.page.evaluate("window.__mock.sent"))

        self.page.evaluate("window.addBuyerMessage('在吗，有人吗')")
        bridge._tick()
        self.assertEqual(len(self.page.evaluate("window.__mock.sent")), sent_count_after_handoff)

        # 4) 人工处理完成，点击「AI托管」（clear_handoff）-> AI 恢复继续自动回复
        store.clear_handoff(ck)
        self.assertEqual(store.get_conv_state(ck).get("handoff_active"), 0)
        self.page.evaluate("window.addBuyerMessage('谢谢')")
        self._tick_until(bridge, lambda: len(self.page.evaluate("window.__mock.sent")) == sent_count_after_handoff + 1)
        self.assertEqual(len(self.page.evaluate("window.__mock.sent")), sent_count_after_handoff + 1)

    def test_two_buyers_generate_in_parallel_and_send_to_the_right_chat(self) -> None:
        self.cfg.reply_workers = 2
        self.cfg.debounce_sec = 0.15
        self.cfg.conv_cooldown_sec = 0
        self.cfg.ai_intro_enabled = False
        bridge = self._bridge()
        release_a, release_b = Event(), Event()
        both_started = Event()
        lock = Lock()
        histories = {}

        def generate(*, buyer_message, history, **_):
            with lock:
                histories[buyer_message] = history
                if "A1问题" in histories and "B1问题" in histories:
                    both_started.set()
            gate = {"A1问题": release_a, "B1问题": release_b}.get(buyer_message)
            if gate is not None and not gate.wait(10):
                raise TimeoutError(buyer_message)
            return {"reply": f"回复{buyer_message}", "intent": "chitchat", "confidence": 0.99}

        with patch("app.pdd.bridge.assist_reply", side_effect=generate):
            try:
                self.page.evaluate("""() => {
                    window.addBuyerMessage('A1问题');
                    window.addBuyerMessage('B1问题', 'buyer-1002');
                }""")
                self._tick_until(bridge, both_started.is_set)
                self.page.locator('[data-uid="buyer-1001"]').click()
                self.page.evaluate("window.addBuyerMessage('A2问题')")
                bridge._tick()
                self.assertNotIn("A2问题", histories)

                release_b.set()
                self._tick_until(bridge, lambda: bridge.counters["sent"] == 1)
                self.assertEqual(self.page.evaluate("window.__mock.sentByBuyer"), [
                    {"buyer": "buyer-1002", "text": "回复B1问题"},
                ])
                self.assertNotIn("A2问题", histories)

                release_a.set()
                self._tick_until(bridge, lambda: bridge.counters["sent"] == 3)
            finally:
                release_a.set()
                release_b.set()

        self.assertEqual(self.page.evaluate("window.__mock.sentByBuyer"), [
            {"buyer": "buyer-1002", "text": "回复B1问题"},
            {"buyer": "buyer-1001", "text": "回复A1问题"},
            {"buyer": "buyer-1001", "text": "回复A2问题"},
        ])
        self.assertIn({"role": "agent", "content": "回复A1问题"}, histories["A2问题"])
        self.assertNotIn({"role": "agent", "content": "回复B1问题"}, histories["A2问题"])

    def test_parallel_send_uses_two_browser_pages_and_keeps_each_buyer_in_order(self) -> None:
        received = []
        first_a = Event()
        release_a = Event()
        first_b = Event()
        release_b = Event()
        html = FIXTURE.read_text("utf-8").replace("</body>", """<script>
            window.__mock.confirmSend = message => fetch('/send', {
                method:'POST', body:JSON.stringify(message)
            }).then(response => {if (!response.ok) throw new Error('mock send rejected');});
            </script></body>""").encode()

        class MockChat(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html)

            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((message["buyer"], message["text"]))
                if message["text"] == "回A第一条":
                    first_a.set()
                    if not release_a.wait(20):
                        self.send_error(503)
                        return
                if message["text"] == "回B第一条":
                    first_b.set()
                    if not release_b.wait(20):
                        self.send_error(503)
                        return
                self.send_response(204)
                self.end_headers()

        cfg = self.cfg
        cfg.reply_workers = cfg.send_workers = 2
        cfg.ai_intro_enabled = False
        cfg.conv_cooldown_sec = 0
        cfg.send_confirm_timeout = 15
        cfg.login_wait_sec = 10
        cfg.auto_launch_edge = False
        cdp_port = free_port()
        cfg.cdp_url = f"http://127.0.0.1:{cdp_port}"
        with ThreadingHTTPServer(("127.0.0.1", 0), MockChat) as server, tempfile.TemporaryDirectory(
            ignore_cleanup_errors=True,
        ) as profile:
            Thread(target=server.serve_forever, daemon=True).start()
            cfg.chat_url = f"http://127.0.0.1:{server.server_port}/chat"
            proc = subprocess.Popen([
                browser.find_edge(cfg), "--headless=new", f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                "--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding", cfg.chat_url,
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            bridge = Bridge(cfg)
            try:
                self.assertTrue(browser.wait_for_cdp(cfg, timeout=15))
                remote = self.pw.chromium.connect_over_cdp(browser._cdp_endpoint(cfg))
                context = remote.contexts[0]
                bridge.page = context.pages[0]
                bridge.attached = browser.Attached(self.pw, remote, context, bridge.page)
                self.assertTrue(browser.wait_for_chat(bridge.attached, cfg, timeout=10))
                bridge.sender = sender.ReplySender(bridge.page, cfg)
                bridge._baseline()

                def step_until(done):
                    deadline = time.monotonic() + 12
                    while time.monotonic() < deadline:
                        bridge._tick()
                        if done():
                            return
                        time.sleep(0.03)
                    self.fail(f"并行发送测试超时：{received} {store.outbox_counts()}")

                def generate(*, buyer_message, **_):
                    return {"reply": "回" + buyer_message, "intent": "chitchat", "confidence": 0.99}

                with patch("app.pdd.bridge.assist_reply", side_effect=generate):
                    bridge.page.evaluate("window.addBuyerMessage('A第一条')")
                    step_until(first_a.is_set)
                    bridge.page.evaluate("""() => {
                        window.addBuyerMessage('A第二条', 'buyer-1001');
                        window.addBuyerMessage('B第一条', 'buyer-1002');
                    }""")
                    step_until(first_b.is_set)
                    self.assertEqual(set(bridge._sending), {"uid:buyer-1001", "uid:buyer-1002"})
                    self.assertEqual(len(context.pages), 3)
                    release_b.set()
                    step_until(lambda: bridge.counters["sent"] == 1)
                    self.assertEqual(received, [("buyer-1001", "回A第一条"), ("buyer-1002", "回B第一条")])
                    self.assertIn("uid:buyer-1001", bridge._sending)
                    self.assertEqual(bridge.page.evaluate("window.__mock.sent"), [])
                    release_a.set()
                    step_until(lambda: bridge.counters["sent"] == 3)
                self.assertEqual(received[-1], ("buyer-1001", "回A第二条"))
                self.assertEqual(len(received), 3)
                self.assertEqual({row["conv_key"]: row["reply"] for row in store.list_outbox("sent")
                                  if row["buyer_message"].startswith("B")}, {"uid:buyer-1002": "回B第一条"})
            finally:
                release_a.set()
                release_b.set()
                try:
                    bridge._stop_generation()
                    if bridge.attached is not None:
                        session = context.new_cdp_session(bridge.page)
                        try:
                            targets = session.send("Target.getTargets")["targetInfos"]
                            self.assertEqual(sum(t["type"] == "page" and t["url"] == cfg.chat_url for t in targets), 1)
                        finally:
                            session.detach()
                finally:
                    if bridge.attached is not None:
                        bridge.attached.browser.close()
                    proc.terminate()
                    proc.wait(timeout=10)
                    server.shutdown()

    def test_sender_blocks_switch_during_click_and_keeps_buyer_b_empty(self) -> None:
        self.page.evaluate("""() => {
            const watcher = window.__ALING_PDD__;
            const armSend = watcher.armSend;
            watcher.armSend = (key, text) => {
                if (!armSend(key, text)) return false;
                window.addEventListener('pointerdown', window.switchToBuyerB, {capture: true, once: true});
                return true;
            };
        }""")
        result = sender.ReplySender(self.page, self.cfg).send("亲，给买家A的回复", conv_key="uid:buyer-1001")
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"], "conversation_changed")
        self.assertEqual(self.page.evaluate("window.__mock.sentByBuyer"), [])

    def test_unavailable_parallel_page_keeps_draft_for_review_and_returns_to_serial(self) -> None:
        self.cfg.send_workers = 2
        self.cfg.ai_intro_enabled = False
        bridge = self._bridge()
        with patch("app.pdd.browser.open_send_page", side_effect=browser.BrowserError("测试发送页不可用")):
            self.page.evaluate("window.addBuyerMessage('你好')")
            self._tick_until(bridge, lambda: bridge._parallel_stopped.is_set())
            pending = store.list_outbox("pending")
            self.assertEqual(len(pending), 1)
            self.assertIn("并行发送页不可用", pending[0]["reason"])
            self.assertEqual(bridge.page.evaluate("window.__mock.sent"), [])

            self.page.evaluate("() => { window.switchToBuyerB(); window.addBuyerMessage('谢谢'); }")
            self._tick_until(bridge, lambda: bridge.counters["sent"] == 1)
        self.assertEqual([item["buyer"] for item in self.page.evaluate("window.__mock.sentByBuyer")], ["buyer-1002"])

    def test_sender_does_not_confirm_using_identical_history(self) -> None:
        self.cfg.send_confirm_timeout = 0.1
        self.page.locator(".send-btn").evaluate("button => { button.disabled = true; }")
        text = "亲您好，欢迎光临小满衣橱！"
        self.assertTrue(watcher.outbound_matches(self.page, text, "uid:buyer-1001"))
        result = sender.ReplySender(self.page, self.cfg).send(text, conv_key="uid:buyer-1001")
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"], "send_unconfirmed")
        self.assertEqual(self.page.evaluate("window.__mock.sentByBuyer"), [])

    def test_later_reply_cannot_bypass_earlier_pending_reply(self) -> None:
        self.cfg.ai_intro_enabled = False
        bridge = self._bridge()

        def generate(*, buyer_message, **_):
            confidence = 0.4 if buyer_message == "先到的问题" else 0.99
            return {"reply": f"回复{buyer_message}", "intent": "chitchat", "confidence": confidence}

        with patch("app.pdd.bridge.assist_reply", side_effect=generate):
            self.page.evaluate("() => { window.addBuyerMessage('先到的问题'); window.addBuyerMessage('后到的问题'); }")
            self._tick_until(bridge, lambda: len(store.list_outbox()) == 2)
        later, earlier = store.list_outbox()
        self.assertEqual([earlier["status"], later["status"]], ["pending", "pending"])
        self.assertEqual(store.list_outbox(status="pending", limit=1)[0]["id"], earlier["id"])
        self.assertEqual(later["reason"], "同会话有更早的回复待处理")
        with self.assertRaisesRegex(ValueError, "更早的待确认回复"):
            bridge._run_command({"type": "send_outbox", "payload": {"outbox_id": later["id"]}})
        self.assertEqual(self.page.evaluate("window.__mock.sentByBuyer"), [])

    def test_handoff_invalidates_running_generation_even_if_ai_resumes(self) -> None:
        bridge = self._bridge()
        started, release = Event(), Event()
        def generate(**_):
            started.set()
            if not release.wait(10):
                raise TimeoutError("测试等待结束")
            return {"reply": "接管前的旧回复", "intent": "chitchat", "confidence": 0.99}

        with patch("app.pdd.bridge.assist_reply", side_effect=generate):
            try:
                self.page.evaluate("window.addBuyerMessage('第一个问题')")
                self._tick_until(bridge, started.is_set)
                self.page.evaluate("window.addBuyerMessage('转人工')")
                bridge._tick()
                self.assertTrue(store.get_conv_state("uid:buyer-1001")["handoff_active"])
                store.clear_handoff("uid:buyer-1001")
                release.set()
                self._tick_until(bridge, lambda: not bridge._generating)
            finally:
                release.set()
        self.assertEqual(self.page.evaluate("window.__mock.sent"), [self.cfg.handoff_ack_text])


class PolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_db = settings.db_path
        settings.db_path = Path(self.tmp.name) / "policy.db"
        store.init_schema()
        self.cfg = _new_cfg(Path(self.tmp.name))
        self.policy = AutoSendPolicy(self.cfg)

    def tearDown(self) -> None:
        settings.db_path = self._orig_db
        self.tmp.cleanup()

    def _result(self, **overrides):
        base = {
            "reply": "亲，这款建议选L码～",
            "intent": "size_advice",
            "confidence": 0.9,
            "handoff_suggested": False,
            "handoff_reason": None,
            "guardrail_hits": [],
        }
        base.update(overrides)
        return base

    def test_auto_send_allowed(self) -> None:
        self.assertEqual(self.policy.check(self._result(), conv_key="c1").action, "send")

    def test_in_flight_sends_reserve_rate_and_daily_quota(self) -> None:
        self.cfg.rate_per_min = 2
        self.cfg.daily_limit = 2
        self.assertEqual(self.policy.check(self._result(), conv_key="c2", in_flight=1).action, "send")
        self.assertIn("全局限速", self.policy.check(self._result(), conv_key="c2", in_flight=2).reason)
        self.cfg.rate_per_min = 3
        self.assertIn("当日", self.policy.check(self._result(), conv_key="c2", in_flight=2).reason)

    def test_manual_mode_blocks(self) -> None:
        self.cfg.auto_send = False
        self.assertEqual(self.policy.check(self._result(), conv_key="c1").action, "pending")

    def test_handoff_blocks(self) -> None:
        decision = self.policy.check(
            self._result(handoff_suggested=True, handoff_reason="投诉"), conv_key="c1"
        )
        self.assertEqual(decision.action, "pending")

    def test_intent_not_allowed(self) -> None:
        decision = self.policy.check(self._result(intent="complaint_handoff"), conv_key="c1")
        self.assertEqual(decision.action, "pending")

    def test_low_confidence_blocks(self) -> None:
        self.assertEqual(
            self.policy.check(self._result(confidence=0.2), conv_key="c1").action, "pending"
        )

    def test_cooldown_blocks(self) -> None:
        store.mark_conv_sent("c1")
        self.assertEqual(self.policy.check(self._result(), conv_key="c1").action, "pending")

    def test_human_takeover_blocks(self) -> None:
        store.set_human_takeover("c1", minutes=10)
        self.assertEqual(self.policy.check(self._result(), conv_key="c1").action, "pending")

    def test_sanitize_removes_markdown_and_internal_note(self) -> None:
        text = "亲，建议选 **L 码**。\n（注：当前置信度偏低，需人工复核。）"
        cleaned = sanitize_reply(text, 480)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("注：", cleaned)
        self.assertIn("L 码", cleaned)

    def test_non_text_message(self) -> None:
        self.assertFalse(is_text_message("[图片]"))
        self.assertFalse(is_text_message("[微笑][微笑]"))
        self.assertTrue(is_text_message("在吗"))


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_db = settings.db_path
        settings.db_path = Path(self.tmp.name) / "store.db"
        store.init_schema()

    def tearDown(self) -> None:
        settings.db_path = self._orig_db
        self.tmp.cleanup()

    def test_event_dedup(self) -> None:
        first_id, created = store.insert_event("k|m1", "k", "买家", "in", "你好")
        self.assertTrue(created)
        second_id, created_again = store.insert_event("k|m1", "k", "买家", "in", "你好")
        self.assertFalse(created_again)
        self.assertEqual(first_id, second_id)

    def test_outbox_unique_per_event(self) -> None:
        event_id, _ = store.insert_event("k|m2", "k", "买家", "in", "在吗")
        kwargs = dict(
            event_id=event_id,
            session_id=None,
            conv_key="k",
            conv_title="买家",
            buyer_message="在吗",
            reply="亲，在的～",
            intent="chitchat",
            confidence=0.9,
            mode="template",
            handoff=False,
            handoff_reason=None,
            guardrail_hits=[],
            status="pending",
            reason="",
        )
        first = store.create_outbox(**kwargs)
        second = store.create_outbox(**kwargs)
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    def test_commands_roundtrip(self) -> None:
        store.enqueue_command("skip_outbox", {"outbox_id": 1})
        commands = store.take_commands()
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0]["type"], "skip_outbox")
        store.finish_command(commands[0]["id"], "done", {"ok": True})
        self.assertEqual(store.take_commands(), [])


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_db = settings.db_path
        settings.db_path = Path(self.tmp.name) / "api.db"
        db.init_db()
        store.init_schema()

    def tearDown(self) -> None:
        settings.db_path = self._orig_db
        self.tmp.cleanup()

    def test_status_and_outbox_approval(self) -> None:
        from fastapi.testclient import TestClient

        from app.main import app

        with TestClient(app) as client:
            resp = client.get("/api/pdd/status")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("config", resp.json())

            event_id, _ = store.insert_event("k|m9", "k", "买家", "in", "在吗")
            outbox_id = store.create_outbox(
                event_id=event_id,
                session_id=None,
                conv_key="k",
                conv_title="买家",
                buyer_message="在吗",
                reply="亲，在的～",
                intent="chitchat",
                confidence=0.9,
                mode="template",
                handoff=False,
                handoff_reason=None,
                guardrail_hits=[],
                status="pending",
                reason="",
            )
            self.assertIsNotNone(outbox_id)

            resp = client.post(f"/api/pdd/outbox/{outbox_id}/send")
            self.assertEqual(resp.status_code, 200, resp.text)
            commands = store.take_commands()
            self.assertEqual(commands[0]["type"], "send_outbox")
            self.assertEqual(commands[0]["payload"]["outbox_id"], outbox_id)

            resp = client.post("/api/pdd/outbox/99999/send")
            self.assertEqual(resp.status_code, 404)

            # 人工接管 / 交回 AI 托管接口
            r_h = client.post(
                "/api/pdd/handoff/human-takeover",
                json={"conv_key": "uid:999", "conv_title": "买家X", "reason": "买家主动请求转人工"},
            )
            self.assertEqual(r_h.status_code, 200, r_h.text)
            self.assertEqual(len(r_h.json()["handoff_convs"]), 1)

            r_ai = client.post("/api/pdd/handoff/ai-takeover", json={"conv_key": "uid:999"})
            self.assertEqual(r_ai.status_code, 200, r_ai.text)
            self.assertEqual(r_ai.json()["handoff_convs"], [])

    def test_interrupted_send_is_visible_without_allowing_a_second_send(self) -> None:
        from fastapi.testclient import TestClient
        from app.main import app

        key = "uid:interrupted"
        event, _ = store.insert_event(f"{key}|p1", key, "测试买家", "in", "测试问题")
        outbox_id = store.create_outbox(
            event_id=event, session_id=None, conv_key=key, conv_title="测试买家", buyer_message="测试问题",
            reply="已尝试发送的回复", intent="chitchat", confidence=0.95, mode="template",
            handoff=False, handoff_reason=None, guardrail_hits=[], status="pending", reason="",
        )
        self.assertTrue(store.claim_manual_send(outbox_id))
        self.assertFalse(store.claim_manual_send(outbox_id))
        self.assertEqual(store.recover_interrupted_sends(), 1)
        self.assertEqual(store.recover_interrupted_sends(), 0)
        self.assertTrue(store.get_conv_state(key)["handoff_active"])

        store.set_state("bridge", {"status": "running", "updated_at": "2020-01-01T00:00:00"})
        with TestClient(app) as client:
            self.assertFalse(client.get("/api/pdd/status").json()["bridge_online"])
            result = client.get("/api/pdd/outbox?status=review").json()["items"]
            self.assertEqual([(row["id"], row["status"]) for row in result], [(outbox_id, "uncertain")])
            self.assertEqual(client.post(f"/api/pdd/outbox/{outbox_id}/send").status_code, 400)
            client.post("/api/pdd/handoff/ai-takeover", json={"conv_key": key}).raise_for_status()
            self.assertFalse(client.get("/api/pdd/outbox?status=review").json()["items"])

    def test_expired_draft_cannot_be_approved_for_send(self) -> None:
        from fastapi.testclient import TestClient
        from app.main import app

        session_id = db.save_session(
            buyer_message="活动价多少", product_id=None, product_name=None, intent="promotion_price",
            reply="活动价59元", size_reco=None, citations=[{"valid_until": "2020-01-01 00:00:00"}],
            confidence=0.99, mode="template",
        )
        item_id = store.create_outbox(
            event_id=None, session_id=session_id, conv_key="uid:expired", conv_title="买家",
            buyer_message="活动价多少", reply="活动价59元", intent="promotion_price", confidence=0.99,
            mode="template", handoff=False, handoff_reason=None, guardrail_hits=[], status="pending", reason="",
        )
        with TestClient(app) as client:
            response = client.post(f"/api/pdd/outbox/{item_id}/send")
            self.assertEqual(response.status_code, 409, response.text)
        self.assertFalse(store.take_commands())


class MetricsAndProductCutoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_db = settings.db_path
        settings.db_path = Path(self.tmp.name) / "metrics.db"
        db.init_db()
        store.init_schema()

    def tearDown(self) -> None:
        settings.db_path = self._orig_db
        self.tmp.cleanup()

    def test_parse_compact_metrics_and_ignore_card_noise(self) -> None:
        from app.tools import parse_body_metrics

        m1 = parse_body_metrics("165，120穿多大码")
        self.assertEqual(m1["height_cm"], 165.0)
        self.assertEqual(m1["weight_jin"], 120.0)
        self.assertIsNone(m1["fit_pref"])

        m2 = parse_body_metrics(
            "165，120穿多大码\n[商品卡片] 咨询商品规格 | 260g重磅纯棉短袖T恤女正肩显瘦白色打底衫宽松上衣 | 规格:白色,S | 价格:￥89"
        )
        self.assertEqual(m2["height_cm"], 165.0)
        self.assertEqual(m2["weight_jin"], 120.0)
        self.assertIsNone(m2["fit_pref"])

    def test_product_switch_cuts_old_history_keeps_unanswered(self) -> None:
        db.upsert_product({"product_id": "P1", "name": "纯棉短袖白色T恤"})
        db.upsert_product({"product_id": "P2", "name": "高腰直筒牛仔裤"})
        cfg = _new_cfg(Path(self.tmp.name))
        bridge = Bridge(cfg, dry_run=True)

        # 旧商品 P1 的一轮问答
        store.insert_event("c1|1", "c1", "买家", "in", "T恤透吗")
        out_id, _ = store.insert_event("c1|2", "c1", "买家", "out", "这款白T不透")
        bridge._bind_product_from_text("c1", "纯棉短袖白色T恤", "买家")

        # 买家接着发未回答提问 + 切到新商品 P2
        q_id, _ = store.insert_event("c1|3", "c1", "买家", "in", "165，120穿多大码")
        card_id, _ = store.insert_event("c1|4", "c1", "买家", "in", "[商品卡片] 高腰直筒牛仔裤")
        bridge._bind_product_from_text("c1", "[商品卡片] 高腰直筒牛仔裤", "买家", {"goodsName": "高腰直筒牛仔裤"})

        state = store.get_conv_state("c1")
        self.assertEqual(state["product_id"], "P2")
        self.assertEqual(state["history_after_event_id"], out_id)

        recent = store.recent_messages("c1", limit=8, before_id=card_id, after_id=state["history_after_event_id"])
        self.assertEqual([r["id"] for r in recent], [q_id])

    def test_product_id_binding_and_ambiguous_turn(self) -> None:
        db.upsert_product({"product_id": "sku-12", "name": "棉麻短外套"})
        db.upsert_product({"product_id": "sku-123", "name": "针织套衫"})
        bridge = Bridge(_new_cfg(Path(self.tmp.name)), dry_run=True)

        bridge._bind_product_from_text("c1", "请问SKU-123什么时候发货", "买家")
        self.assertEqual(store.get_conv_state("c1")["product_id"], "sku-123")

        bridge._bind_product_from_text("c2", "[商品卡片]", "买家", {"goodsId": "sku-123"})
        self.assertEqual(store.get_conv_state("c2")["product_id"], "sku-123")
        bridge._bind_product_from_text("c3", "[商品卡片]", "买家", {"goodsId": "sku-1234"})
        self.assertIsNone(store.get_conv_state("c3").get("product_id"))

        message = "sku-12和sku-123哪个便宜"
        event_id, _ = store.insert_event("c1|new", "c1", "买家", "in", message)
        bridge._process_inbound_turn(
            conv_key="c1", conv_title="买家", event_id=event_id,
            first_event_id=event_id, text=message, card=None,
        )
        queued = store.list_outbox(status="needs_human")
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["event_id"], event_id)
        self.assertIn("多个商品 ID", queued[0]["reason"])
        self.assertEqual([conv["conv_key"] for conv in store.list_handoff_convs()], ["c1"])
        self.assertEqual(store.get_conv_state("c1")["product_id"], "sku-123")

    def test_restart_recovers_raw_and_sealed_turns_without_duplicating_outbox(self) -> None:
        cfg = _new_cfg(Path(self.tmp.name))
        cfg.debounce_sec = 0.2
        conv = {"key": "uid:recover", "title": "测试买家"}
        messages = [
            {"kind": "message", "conv": conv, "direction": "in", "mid": "p1764500000001", "text": "您好"},
            {"kind": "message", "conv": conv, "direction": "in", "mid": "p1764500000002", "text": "请问这款尺码"},
        ]
        interrupted = Bridge(cfg, dry_run=True)
        for message in messages:
            interrupted._on_message(message)
        self.assertEqual(len(store.list_reply_work()), 2)

        restarted = Bridge(cfg)
        with patch("app.pdd.bridge.watcher.scan_and_drain", return_value={"seq": 2, "conv": conv, "events": messages}):
            restarted._baseline()
        restarted._restore_reply_work()
        work = store.list_reply_work()
        self.assertEqual(len(work), 1)
        self.assertTrue(work[0]["grouped"])
        self.assertTrue(work[0]["payload"]["review_only"])

        resumed = Bridge(cfg)
        resumed._restore_reply_work()
        result = {"reply": "请提供身高体重", "intent": "chitchat", "confidence": 0.95}
        try:
            with patch("app.pdd.bridge.assist_reply", return_value=result) as generate:
                resumed._start_generation()
                for _, job in resumed._generating.values():
                    job.result(timeout=5)
                resumed._collect_replies()
                self.assertEqual(generate.call_args.kwargs["buyer_message"], "您好，请问这款尺码")
            self.assertEqual(len(store.list_outbox("pending")), 1)
            self.assertFalse(store.list_reply_work())
            again = Bridge(cfg)
            again._restore_reply_work()
            self.assertFalse(again._queued_turns)
        finally:
            resumed._stop_generation()


if __name__ == "__main__":
    unittest.main()
