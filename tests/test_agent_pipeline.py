from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from openpyxl import Workbook

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from app import db  # noqa: E402
from app.config import settings  # noqa: E402
from app.kb_loader import import_products_list, load_kb_from_disk  # noqa: E402
from app.main import app  # noqa: E402
from app.pdd.policy import AutoSendPolicy  # noqa: E402
from app.pdd.settings import PddSettings  # noqa: E402
from app.retriever import HybridRetriever, get_cached_retriever  # noqa: E402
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

    def test_upload_imports_valid_excel_rows_and_reports_original_row_numbers(self) -> None:
        db.upsert_product({"product_id": "IMPORT-EXISTING", "name": "旧商品名", "material": "原面料", "extra": {"note": "保留"}})
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["商品ID", "商品名称", "日常价", "尺码表"])
        sheet.append(["IMPORT-NEW-1", "测试商品一", 89, '[{"size_label":"M","height_min":160}]'])
        sheet.append([])
        sheet.append(["IMPORT-NEW-1", "重复商品", 98])
        sheet.append(["IMPORT-EXISTING", "新商品名", 69])
        sheet.append([None, "缺少编号", 39])
        sheet.append(["IMPORT-NO-NAME", None, 45])
        sheet.append(["IMPORT-NEW-2", "测试商品二", 99])
        sheet.append(["IMPORT-BAD-SIZE", "尺码错误", 99, '[{"size_label":"M","chest_cm":"待核对"}]'])
        content = BytesIO()
        workbook.save(content)

        with TestClient(app) as client:
            previous_index = get_cached_retriever()
            upload = {"file": ("混合商品表.xlsx", content.getvalue())}
            result = client.post("/api/import/upload", files=upload)
            self.assertEqual(result.status_code, 200, result.text)
            result = result.json()
            self.assertEqual(result["imported"], 3)
            self.assertEqual(result["summary"], {"total": 7, "new": 2, "update": 1, "error": 4})
            self.assertEqual([err["row"] for err in result["errors"]], [4, 6, 7, 9])

            self.assertEqual(db.get_product("IMPORT-NEW-1")["price"], 89)
            self.assertEqual(db.get_size_charts("IMPORT-NEW-1")[0]["height_min"], 160)
            existing = db.get_product("IMPORT-EXISTING")
            self.assertEqual((existing["name"], existing["price"], existing["material"]), ("新商品名", 69, "原面料"))
            self.assertEqual(existing["extra"], {"note": "保留"})
            self.assertIsNotNone(db.get_product("IMPORT-NEW-2"))
            self.assertIsNone(db.get_product("IMPORT-NO-NAME"))
            self.assertIsNone(db.get_product("IMPORT-BAD-SIZE"))
            self.assertIsNot(get_cached_retriever(), previous_index)

            result = client.post("/api/import/upload", files=upload).json()
            self.assertEqual(result["summary"], {"total": 7, "new": 0, "update": 3, "error": 4})
            self.assertEqual(len(db.get_size_charts("IMPORT-NEW-1")), 1)

    def test_upload_retains_document_confirmation_and_standalone_product_preview(self) -> None:
        with TestClient(app) as client:
            doc = client.post("/api/import/upload", files={"file": ("规则.md", "## 上传测试规则\n测试内容".encode())})
            self.assertEqual(doc.status_code, 200, doc.text)
            preview = doc.json()
            self.assertEqual(preview["kind"], "kb_doc")
            self.assertNotIn(preview["items"][0]["doc_id"], {row["doc_id"] for row in db.list_kb_docs()})
            confirmation = client.post("/api/import/commit", json={"kind": "kb_doc", "items": preview["items"]})
            self.assertEqual(confirmation.json()["imported"], 1)
            doc_json = client.post("/api/import/upload", files={
                "file": ("docs.json", b'[{"id":"DOC-TEST","title":"Rule","content":"Keep as preview"}]'),
            }).json()
            self.assertEqual(doc_json["kind"], "kb_doc")
            self.assertIsNone(db.get_product("DOC-TEST"))

            product = client.post("/api/import/preview", files={"file": ("products.csv", b"product_id,name\nPREVIEW-ONLY,Preview Only\n")})
            self.assertEqual(product.json()["summary"]["new"], 1)
            self.assertIsNone(db.get_product("PREVIEW-ONLY"))

    def test_missing_product_benefits_stay_unknown_and_require_review(self) -> None:
        with TestClient(app) as client:
            response = client.post("/api/import/upload", files={
                "file": ("products.csv", b"product_id,name\nUNKNOWN-BENEFITS,Fixture\n"),
            })
            self.assertEqual(response.json()["imported"], 1)
            saved = db.get_product("UNKNOWN-BENEFITS")
            self.assertIsNone(saved["has_freight_insurance"])
            self.assertIsNone(saved["support_7d_return"])
            chunk = next(c for c in get_cached_retriever().chunks if c["doc_id"] == "prod_UNKNOWN-BENEFITS")
            self.assertIn("运费险：待核实", chunk["content"])
            with patch("app.agent._call_llm") as model:
                result = client.post("/api/assist", json={
                    "product_id": saved["product_id"], "buyer_message": "这款支持七天无理由和运费险吗？",
                }).json()
            model.assert_not_called()
            self.assertTrue(result["handoff_suggested"])
            self.assertIn("还需要核实", result["reply"])

    def test_limited_product_price_appears_only_inside_its_window(self) -> None:
        db.upsert_product({"product_id": "UNTIMED", "name": "旧商品", "price": 100, "promo_price": 80})
        db.upsert_product({
            "product_id": "TIMED", "name": "限时商品", "price": 100, "promo_price": 59,
            "promo_price_start_time": "2031-06-01T10:00:00", "promo_price_end_time": "2031-06-01 11:00:00",
        })
        windows = (("09:59:59", False), ("10:00:00", True), ("11:00:00", True), ("11:00:01", False))
        for clock, active in windows:
            with self.subTest(clock=clock):
                chunks = {c["doc_id"]: c["content"] for c in get_cached_retriever(now_str=f"2031-06-01 {clock}").chunks}
                self.assertEqual("当前活动价：59" in chunks["prod_TIMED"], active)
                self.assertNotIn("当前活动价", chunks["prod_UNTIMED"])
                self.assertIn("日常价：100", chunks["prod_UNTIMED"])

    def test_restarting_preserves_changes_and_deletions_to_bundled_kb(self) -> None:
        with TestClient(app) as client:
            promo = next(p for p in db.list_promotions(False) if p["promo_id"] == "PROMO_2026_WINTER")
            changed = "保留操作员修改的活动说明"
            self.assertEqual(client.post("/api/promotions", json={**promo, "description": changed}).status_code, 200)
            self.assertEqual(client.delete("/api/kb/custom_faq_greeting").status_code, 200)
        with TestClient(app):
            self.assertEqual(next(p for p in db.list_promotions(False) if p["promo_id"] == promo["promo_id"])["description"], changed)
            self.assertNotIn("custom_faq_greeting", {row["doc_id"] for row in db.list_kb_docs(False)})

    def test_model_timeout_produces_visible_draft_and_disables_autosend(self) -> None:
        with TestClient(app) as client, patch.multiple(settings, llm_base_url="https://mock.invalid", llm_api_key="test", llm_model="mock"):
            with patch("app.agent.httpx.Client.post", side_effect=httpx.ReadTimeout("fixture timeout")) as model:
                # Use request() so the mock only intercepts the outbound model call.
                result = client.request("POST", "/api/assist", json={"buyer_message": "您好客服，请问现在有人在吗？"}).json()
            self.assertEqual(model.call_count, 1)
            self.assertEqual((result["mode"], result["llm_error"]), ("template", "模型请求超时"))
            self.assertTrue(result["handoff_suggested"])
            self.assertEqual(db.get_session(result["session_id"])["llm_error"], "模型请求超时")
            cfg = PddSettings()
            cfg.auto_send = True
            self.assertEqual(AutoSendPolicy(cfg).check(result, conv_key="uid:test").action, "pending")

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

    def test_index_reuse_and_refresh_after_catalog_writes(self) -> None:
        now = "2031-06-01 09:00:00"
        with TestClient(app) as client:
            first = get_cached_retriever(now_str=now)
            db.save_feedback(1, 5, "不影响知识库")
            self.assertIs(get_cached_retriever(now_str=now), first)

            response = client.post("/api/products", json={"product_id": "CACHE-TEST", "name": "索引测试款"})
            self.assertEqual(response.status_code, 200)
            with ThreadPoolExecutor(max_workers=4) as pool:
                refreshed = list(pool.map(lambda _: get_cached_retriever(now_str=now), range(4)))
            second = refreshed[0]
            self.assertIsNot(second, first)
            self.assertTrue(all(index is second for index in refreshed))
            self.assertTrue(any(chunk["doc_id"] == "prod_CACHE-TEST" for chunk in second.chunks))

            subprocess.run(
                [sys.executable, "-c", "import sqlite3, sys\n"
                 "with sqlite3.connect(sys.argv[1]) as conn:\n"
                 "    conn.execute('INSERT INTO size_charts (product_id, size_label) VALUES (?, ?)',"
                 " ('CACHE-TEST', 'XL'))", str(settings.db_path)],
                check=True,
            )
            third = get_cached_retriever(now_str=now)
            self.assertIsNot(third, second)
            self.assertTrue(any(chunk["doc_id"] == "size_CACHE-TEST" and "XL" in chunk["content"]
                                for chunk in third.chunks))

            rule = {"doc_id": "cache-rule", "title": "索引测试规则", "content": "新规则甲"}
            self.assertEqual(client.post("/api/kb", json=rule).status_code, 200)
            fourth = get_cached_retriever(now_str=now)
            self.assertTrue(any(chunk["doc_id"] == "cache-rule" for chunk in fourth.chunks))
            self.assertEqual(client.delete("/api/kb/cache-rule").status_code, 200)
            fifth = get_cached_retriever(now_str=now)
            self.assertFalse(any(chunk["doc_id"] == "cache-rule" for chunk in fifth.chunks))

    def test_index_expires_at_promotion_boundaries_without_writes(self) -> None:
        db.upsert_promotion({
            "promo_id": "TIMED", "title": "定时优惠", "description": "专属优惠测试",
            "start_time": "2031-06-01 10:00:00", "end_time": "2031-06-01 11:00:00",
        })
        before = get_cached_retriever(now_str="2031-06-01 09:59:59")
        start = get_cached_retriever(now_str="2031-06-01 10:00:00")
        end = get_cached_retriever(now_str="2031-06-01 11:00:00")
        expired = get_cached_retriever(now_str="2031-06-01 11:00:01")
        self.assertIsNot(before, start)
        self.assertIs(start, end)
        self.assertIsNot(end, expired)
        for index, active in ((before, False), (start, True), (expired, False)):
            self.assertEqual(any(chunk["doc_id"] == "promo_TIMED" for chunk in index.chunks), active)

    def test_fixed_questions_skip_model_and_preserve_custom_reply_priority(self) -> None:
        with TestClient(app) as client, patch("app.agent._call_llm", return_value="亲，请查看商品详情。") as model:
            for question in ("你好！", "谢谢啦～", "怎么申请退货？", "在哪里看物流？", "运费险在哪里看？"):
                response = client.post("/api/assist", json={"buyer_message": question}).json()
                self.assertEqual(response["mode"], "custom_reply", question)
                self.assertFalse(response["handoff_suggested"], question)
            model.assert_not_called()

            for question in ("你好，这款面料是什么", "现在有优惠吗", "这款可以退吗"):
                response = client.post("/api/assist", json={"buyer_message": question}).json()
                self.assertEqual(response["mode"], "llm", question)
            self.assertEqual(model.call_count, 3)

            response = client.post("/api/assist", json={"buyer_message": "你好，我要投诉"}).json()
            self.assertTrue(response["handoff_suggested"])
            self.assertEqual(model.call_count, 3)

            rule = {"category": "custom_reply", "title": "看物流", "content": "亲，请从店铺订单进入物流详情。"}
            self.assertEqual(client.post("/api/kb", json=rule).status_code, 200)
            response = client.post("/api/assist", json={"buyer_message": "在哪里看物流？"}).json()
            self.assertEqual(response["reply"], rule["content"])
            self.assertEqual(model.call_count, 3)


if __name__ == "__main__":
    unittest.main()
