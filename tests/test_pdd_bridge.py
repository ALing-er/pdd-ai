from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from app import db  # noqa: E402
from app.config import settings  # noqa: E402
from app.pdd import sender, store, watcher  # noqa: E402
from app.pdd.bridge import Bridge  # noqa: E402
from app.pdd.policy import AutoSendPolicy, is_text_message, sanitize_reply  # noqa: E402
from app.pdd.settings import PddSettings  # noqa: E402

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
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 800})
        self.page.goto(FIXTURE.as_uri())
        watcher.install(self.page, self.cfg)

    def tearDown(self) -> None:
        self.page.close()
        settings.db_path = self._orig_db
        settings.llm_api_key = self._orig_key
        self.tmp.cleanup()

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

        self.page.evaluate("window.addBuyerMessage('你好')")
        bridge._tick()

        sent = store.list_outbox(status="sent", limit=10)
        self.assertTrue(sent, store.outbox_counts())
        self.assertEqual(sent[0]["buyer_message"], "你好")
        self.assertIn("亲", sent[0]["reply"])
        self.assertIn("亲", self.page.evaluate("window.__mock.sent")[-1])

        # 同一条 DOM 消息不会重复回复
        bridge._tick()
        self.assertEqual(len(store.list_outbox(limit=20)), len(sent))

    def test_debounce_aggregates_burst_messages(self) -> None:
        import time as _time

        class _FakeAttached:
            def __init__(self, page):
                self.page = page

            def close(self):
                pass

        self.cfg.debounce_sec = 0.25
        bridge = Bridge(self.cfg)
        bridge.attached = _FakeAttached(self.page)
        bridge.page = self.page
        bridge.sender = sender.ReplySender(self.page, self.cfg)
        bridge._baseline()

        self.page.evaluate("window.addBuyerMessage('在吗')")
        bridge._tick()
        self.assertEqual(store.list_outbox(limit=10), [])

        self.page.evaluate("window.addBuyerMessage('你好')")
        bridge._tick()
        self.assertEqual(store.list_outbox(limit=10), [])

        _time.sleep(0.3)
        bridge._tick()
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
        class _FakeAttached:
            def __init__(self, page):
                self.page = page

            def close(self):
                pass

        self.cfg.conv_cooldown_sec = 0
        bridge = Bridge(self.cfg)
        bridge.attached = _FakeAttached(self.page)
        bridge.page = self.page
        bridge.sender = sender.ReplySender(self.page, self.cfg)
        bridge._baseline()
        ck = bridge.current_conv["key"]

        # 1) 第一条自动回复应声明自己是 AI 客服并提示可回复「转人工」
        self.page.evaluate("window.addBuyerMessage('在吗')")
        bridge._tick()
        sent1 = self.page.evaluate("window.__mock.sent")[-1]
        self.assertIn("AI", sent1)
        self.assertIn("转人工", sent1)
        self.assertEqual(store.get_conv_state(ck).get("ai_intro_sent"), 1)

        # 2) 第二条自动回复不再重复声明
        self.page.evaluate("window.addBuyerMessage('你好')")
        bridge._tick()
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
        bridge._tick()
        self.assertEqual(len(self.page.evaluate("window.__mock.sent")), sent_count_after_handoff + 1)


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


if __name__ == "__main__":
    unittest.main()
