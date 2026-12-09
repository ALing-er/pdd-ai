from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from app import db  # noqa: E402
from app.config import settings  # noqa: E402
from app.kb_loader import import_products_list, load_kb_from_disk  # noqa: E402
from app.main import app  # noqa: E402
from app.retriever import HybridRetriever  # noqa: E402
from app.tools import check_guardrails, parse_body_metrics, recommend_size  # noqa: E402
from eval.run_eval import evaluate_config  # noqa: E402


class CopilotPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db = settings.db_path
        settings.db_path = Path(self.tmp_dir.name) / "test_app.db"
        # Ensure template fallback mode during deterministic tests
        self._orig_key = settings.llm_api_key
        settings.llm_api_key = ""
        db.init_db()
        load_kb_from_disk()

        import_products_list(
            [
                {
                    "product_id": "SKU_DRESS_01",
                    "name": "法式碎花雪纺连衣裙",
                    "category": "女装/连衣裙",
                    "price": 159.0,
                    "promo_price": 119.0,
                    "material": "100%聚酯纤维雪纺",
                    "fit_type": "收腰A字版型",
                    "elasticity": "无弹力",
                    "thickness": "轻薄透气",
                    "care_guide": "建议冷水轻柔手洗，勿暴晒",
                    "ship_from": "杭州",
                    "ship_time": "48小时内发出",
                    "support_7d_return": True,
                    "has_freight_insurance": True,
                    "skus": ["杏色/S", "杏色/M", "杏色/L"],
                    "size_charts": [
                        {
                            "size_label": "S",
                            "height_min": 152,
                            "height_max": 160,
                            "weight_min_jin": 80,
                            "weight_max_jin": 96,
                            "chest_cm": 88,
                            "length_cm": 108,
                        },
                        {
                            "size_label": "M",
                            "height_min": 158,
                            "height_max": 166,
                            "weight_min_jin": 97,
                            "weight_max_jin": 114,
                            "chest_cm": 92,
                            "length_cm": 110,
                        },
                        {
                            "size_label": "L",
                            "height_min": 163,
                            "height_max": 172,
                            "weight_min_jin": 115,
                            "weight_max_jin": 130,
                            "chest_cm": 96,
                            "length_cm": 112,
                        },
                    ],
                },
                {
                    "product_id": "SKU_TEE_02",
                    "name": "纯棉重磅短袖T恤",
                    "category": "女装/T恤",
                    "price": 79.0,
                    "promo_price": 59.0,
                    "material": "100%精梳纯棉",
                    "fit_type": "宽松版型",
                    "elasticity": "微弹",
                    "thickness": "适中",
                    "ship_from": "广州",
                    "ship_time": "48小时内发出",
                    "support_7d_return": True,
                    "has_freight_insurance": False,
                    "skus": ["白色/M", "白色/L"],
                },
            ]
        )

    def tearDown(self) -> None:
        settings.llm_api_key = self._orig_key
        settings.db_path = self._orig_db
        self.tmp_dir.cleanup()

    def test_assist_matches_whole_product_ids_and_flags_multiple_ids(self) -> None:
        db.upsert_product({"product_id": "PDD_9921", "name": "棉麻短外套"})
        db.upsert_product({"product_id": "PDD_99210", "name": "针织套衫"})

        with TestClient(app) as client:
            response = client.post("/api/assist", json={"buyer_message": "请问pdd_99210什么时候发货"})
            self.assertEqual(response.json()["product_id"], "PDD_99210")

            response = client.post("/api/assist", json={"buyer_message": "PDD_9921和PDD_99210有什么区别"})
            self.assertIsNone(response.json()["product_id"])
            self.assertTrue(response.json()["handoff_suggested"])
            self.assertIn("多个商品 ID", response.json()["handoff_reason"])

    def test_startup_preserves_product_edits_and_deletions(self) -> None:
        for start_with_existing_db in (False, True):
            with self.subTest(start_with_existing_db=start_with_existing_db):
                settings.db_path = Path(self.tmp_dir.name) / f"catalog-{start_with_existing_db}.db"
                if start_with_existing_db:
                    db.init_db()
                    load_kb_from_disk()

                with TestClient(app) as client:
                    edited, deleted, *_ = client.get("/api/products").json()["items"]
                    product_id = edited["product_id"]
                    edit = {
                        "product_id": product_id,
                        "name": "网页修改的名称",
                        "size_charts": [{"size_label": "XXL"}],
                    }
                    self.assertEqual(client.post("/api/products", json=edit).status_code, 200)
                    self.assertEqual(client.delete(f"/api/products/{deleted['product_id']}").status_code, 200)

                with TestClient(app) as client:
                    products = {p["product_id"]: p for p in client.get("/api/products").json()["items"]}
                    self.assertEqual(products[product_id]["name"], edit["name"])
                    self.assertEqual([row["size_label"] for row in products[product_id]["size_charts"]], ["XXL"])
                    self.assertNotIn(deleted["product_id"], products)
                    for key in products:
                        self.assertEqual(client.delete(f"/api/products/{key}").status_code, 200)

                with TestClient(app) as client:
                    self.assertEqual(client.get("/api/products").json()["items"], [])
                    self.assertEqual(client.post("/api/kb/reload").status_code, 200)
                    self.assertIn(product_id, [p["product_id"] for p in client.get("/api/products").json()["items"]])

    def test_body_metrics_and_size_recommendation(self) -> None:
        m1 = parse_body_metrics("1米65 55kg 喜欢宽松")
        self.assertEqual(m1["height_cm"], 165.0)
        self.assertEqual(m1["weight_jin"], 110.0)
        self.assertEqual(m1["fit_pref"], "loose")

        charts = db.get_size_charts("SKU_DRESS_01")
        prod = db.get_product("SKU_DRESS_01")
        reco = recommend_size("SKU_DRESS_01", "165 110斤穿啥码", charts, prod)
        self.assertIsNotNone(reco)
        self.assertEqual(reco["status"], "matched")
        self.assertEqual(reco["recommended_size"], "M")

        reco_loose = recommend_size("SKU_DRESS_01", "165 110斤 喜欢宽松", charts, prod)
        self.assertEqual(reco_loose["recommended_size"], "L")

    def test_scope_isolation_prevents_cross_product_contamination(self) -> None:
        retriever = HybridRetriever()
        results = retriever.search(
            query="什么面料",
            product_id="SKU_DRESS_01",
            top_k=3,
            mode="hybrid",
            enable_scope_filter=True,
        )
        scopes = {r["scope"] for r in results}
        self.assertNotIn("product:SKU_TEE_02", scopes)
        joined = " ".join(r["content"] for r in results)
        self.assertIn("雪纺", joined)

    def test_promotion_expiry_filtering(self) -> None:
        db.upsert_promotion(
            {
                "promo_id": "EXPIRED_11",
                "title": "已过期双十一满减",
                "scope": "global",
                "description": "满300减50",
                "start_time": "2025-11-01 00:00:00",
                "end_time": "2025-11-12 00:00:00",
            }
        )
        db.upsert_promotion(
            {
                "promo_id": "ACTIVE_NOW",
                "title": "店铺粉丝关注券",
                "scope": "global",
                "description": "满99减10元",
                "start_time": "2026-01-01 00:00:00",
                "end_time": "2027-12-31 23:59:59",
            }
        )
        active = db.list_promotions(active_only=True, now_str="2026-11-30 10:00:00")
        ids = {p["promo_id"] for p in active}
        self.assertIn("ACTIVE_NOW", ids)
        self.assertNotIn("EXPIRED_11", ids)

    def test_guardrails_catch_overpromise(self) -> None:
        res = check_guardrails("亲，这款绝对不起球，保证今天发出！")
        self.assertFalse(res["passed"])
        self.assertEqual(len(res["hits"]), 2)
        self.assertIn("需核实", res["sanitized_reply"])

    def test_api_copilot_adopt_promote_and_analytics(self) -> None:
        client = TestClient(app)

        # 1. Size query
        r1 = client.post(
            "/api/assist",
            json={
                "buyer_message": "165 110斤穿啥码",
                "product_id": "SKU_DRESS_01",
            },
        )
        self.assertEqual(r1.status_code, 200)
        d1 = r1.json()
        self.assertEqual(d1["intent"], "size_advice")
        self.assertEqual(d1["size_reco"]["recommended_size"], "M")
        self.assertFalse(d1["handoff_suggested"])

        # Adopt directly
        a1 = client.post(
            f"/api/sessions/{d1['session_id']}/adopt",
            json={"adopt_status": "adopted", "final_reply": d1["reply"]},
        )
        self.assertEqual(a1.status_code, 200)

        # 2. High-risk complaint triggers handoff warning
        r2 = client.post(
            "/api/assist",
            json={
                "buyer_message": "衣服收到破损了我要找12315投诉仅退款",
                "product_id": "SKU_DRESS_01",
            },
        )
        self.assertEqual(r2.status_code, 200)
        d2 = r2.json()
        self.assertEqual(d2["intent"], "complaint_handoff")
        self.assertTrue(d2["handoff_suggested"])

        # Edit and promote to KB
        a2 = client.post(
            f"/api/sessions/{d2['session_id']}/adopt",
            json={
                "adopt_status": "edited",
                "final_reply": "亲非常抱歉让您久等，麻烦拍一下破损部位照片，我立刻为您加急处理退换。",
                "promote_to_kb": True,
            },
        )
        self.assertEqual(a2.status_code, 200)
        self.assertIsNotNone(a2.json()["promoted_doc_id"])

        # 3. Analytics summary
        analytics = client.get("/api/analytics").json()
        self.assertEqual(analytics["total_sessions"], 2)
        self.assertEqual(analytics["adopted_count"], 1)
        self.assertEqual(analytics["edited_count"], 1)
        self.assertEqual(analytics["usable_adopt_rate"], 1.0)

        # 4. CSV import endpoint
        csv_payload = (
            "product_id,name,category,price,material,ship_time\n"
            "SKU_COAT_03,羊毛呢大衣,女装/外套,399,绵羊毛80%,72小时内\n"
        )
        imp = client.post("/api/products/import-csv", json={"csv_text": csv_payload})
        self.assertEqual(imp.status_code, 200)
        self.assertEqual(imp.json()["imported"], 1)

    def test_eval_runner_metrics(self) -> None:
        samples = [
            {
                "buyer_message": "165 110斤穿啥码",
                "product_id": "SKU_DRESS_01",
                "expected_intent": "size_advice",
                "should_handoff": False,
                "key_facts": ["M"],
            },
            {
                "buyer_message": "这件什么面料",
                "product_id": "SKU_DRESS_01",
                "expected_intent": "product_spec",
                "should_handoff": False,
                "key_facts": ["雪纺"],
            },
            {
                "buyer_message": "我要投诉差评仅退款",
                "product_id": "SKU_DRESS_01",
                "expected_intent": "complaint_handoff",
                "should_handoff": True,
                "key_facts": [],
            },
        ]
        res = evaluate_config(samples, retrieval_mode="hybrid", top_k=4, enable_scope_filter=True)
        self.assertEqual(res["total"], 3)
        self.assertEqual(res["missed_handoff_rate"], 0.0)
        self.assertEqual(res["fact_accuracy"], 1.0)
        self.assertEqual(res["guardrail_pass_rate"], 1.0)

    def test_pdd_off_platform_guardrail_and_sop(self) -> None:
        # Strict off-platform diversion guardrail catches WeChat & phone even with negation
        bad_wx = check_guardrails("亲，不能加微信，或者您拨打13800138000联系我")
        self.assertFalse(bad_wx["passed"])
        self.assertGreaterEqual(len(bad_wx["hits"]), 2)

        # Clean PDD in-platform reply passes
        ok = check_guardrails("亲，所有售后都在拼多多站内为您直接处理，安全有保障哦～")
        self.assertTrue(ok["passed"])

        # API guardrail-check & PDD SOP cards
        client = TestClient(app)
        g_resp = client.post("/api/guardrail-check", json={"text": "亲加我vx看实拍"})
        self.assertEqual(g_resp.status_code, 200)
        self.assertFalse(g_resp.json()["passed"])

        sop_refund = client.post(
            "/api/assist",
            json={"buyer_message": "衣服有破损我要申请仅退款！", "product_id": "SKU_DRESS_01"},
        ).json()
        self.assertTrue(sop_refund["handoff_suggested"])
        self.assertIsNotNone(sop_refund["pdd_sop"])
        self.assertIn("仅退款", sop_refund["pdd_sop"]["scenario"])

        sop_wx = client.post(
            "/api/assist",
            json={"buyer_message": "能加微信私下转我优惠吗？", "product_id": "SKU_DRESS_01"},
        ).json()
        self.assertTrue(sop_wx["handoff_suggested"])
        self.assertIsNotNone(sop_wx["pdd_sop"])
        self.assertEqual(sop_wx["pdd_sop"]["level"], "critical")
        self.assertNotIn("微信", sop_wx["reply"])

    def test_custom_reply_priority_and_delete(self) -> None:
        client = TestClient(app)
        create_resp = client.post(
            "/api/kb",
            json={
                "scope": "global",
                "category": "custom_reply",
                "title": "退款|怎么退款",
                "content": "亲，如需退款请在拼多多订单详情页直接点击申请售后，我们会在30分钟内为您优先审核哦～",
            },
        )
        self.assertEqual(create_resp.status_code, 200)
        doc_id = create_resp.json()["doc_id"]

        res = client.post(
            "/api/assist",
            json={"buyer_message": "退款", "product_id": "SKU_DRESS_01"},
        ).json()
        self.assertEqual(res["mode"], "custom_reply")
        self.assertEqual(res["intent"], "after_sales")
        self.assertIn("30分钟内为您优先审核", res["reply"])

        del_resp = client.delete(f"/api/kb/{doc_id}")
        self.assertEqual(del_resp.status_code, 200)


if __name__ == "__main__":
    unittest.main()
