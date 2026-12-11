from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Literal

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db
from .agent import assist_reply
from .config import settings
from .importers import MAX_FILE_BYTES, build_preview, commit_import
from .kb_loader import import_products_csv, initialize_kb, load_kb_from_disk
from .pdd import store as pdd_store
from .pdd import win_topmost
from .pdd.settings import load_pdd_settings
from .tools import check_guardrails


@asynccontextmanager
async def lifespan(_app: FastAPI):
    initialize_kb()
    pdd_store.init_schema()
    yield


app = FastAPI(
    title="电商客服人机协同 Copilot 系统",
    version="1.0.0",
    lifespan=lifespan,
)


class HistoryTurn(BaseModel):
    role: Literal["buyer", "agent"]
    content: str


class AssistRequest(BaseModel):
    buyer_message: str = Field(..., min_length=1)
    product_id: str | None = None
    history: list[HistoryTurn] = Field(default_factory=list)
    top_k: int | None = Field(default=None, ge=1, le=12)
    retrieval_mode: Literal["hybrid", "bm25", "vector"] = "hybrid"
    enable_scope_filter: bool = True
    handoff_threshold: float | None = Field(default=None, ge=0.0, le=1.0)


class AdoptRequest(BaseModel):
    adopt_status: Literal["adopted", "edited", "rejected"]
    final_reply: str | None = None
    promote_to_kb: bool = False


class FeedbackRequest(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    note: str | None = None


class SizeChartItem(BaseModel):
    size_label: str
    height_min: float | None = None
    height_max: float | None = None
    weight_min_jin: float | None = None
    weight_max_jin: float | None = None
    chest_cm: float | None = None
    length_cm: float | None = None
    shoulder_cm: float | None = None
    waist_cm: float | None = None
    fit_note: str | None = None


class ProductCreateRequest(BaseModel):
    product_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    category: str = "女装"
    price: float | None = None
    promo_price: float | None = None
    promo_price_start_time: str | None = None
    promo_price_end_time: str | None = None
    material: str | None = None
    fit_type: str | None = None
    elasticity: str | None = None
    thickness: str | None = None
    care_guide: str | None = None
    ship_from: str | None = None
    ship_time: str | None = None
    support_7d_return: bool | None = None
    has_freight_insurance: bool | None = None
    skus: list[str] = Field(default_factory=list)
    size_charts: list[SizeChartItem] | None = None


class CsvImportRequest(BaseModel):
    csv_text: str = Field(..., min_length=1)


class ImportCommitRequest(BaseModel):
    kind: Literal["product", "promotion", "kb_doc"]
    items: list[dict[str, Any]]
    overwrite: bool = True


class PromotionCreateRequest(BaseModel):
    promo_id: str = Field(..., min_length=1)
    title: str = Field(..., min_length=1)
    scope: str = "global"
    rule_type: str = "coupon"
    threshold_amount: float = 0.0
    discount_amount: float = 0.0
    stackable: bool = False
    start_time: str | None = None
    end_time: str | None = None
    description: str = Field(..., min_length=1)


class KbDocCreateRequest(BaseModel):
    doc_id: str | None = None
    scope: str = "global"
    category: str = "qa"
    title: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1)


class GuardrailCheckRequest(BaseModel):
    text: str = Field(..., min_length=1)


@app.get("/api/health")
def health_check() -> dict[str, Any]:
    return {
        "status": "ok",
        "shop_name": settings.shop_name,
        "llm_enabled": settings.llm_enabled,
        "llm_model": settings.llm_model if settings.llm_enabled else "template-fallback",
    }


@app.post("/api/guardrail-check")
def run_guardrail_check(req: GuardrailCheckRequest) -> dict[str, Any]:
    """Check human-edited draft against PDD off-platform & overpromise guardrails before copying."""
    return check_guardrails(req.text)


@app.post("/api/assist")
def create_assist_reply(req: AssistRequest) -> dict[str, Any]:
    return assist_reply(
        buyer_message=req.buyer_message,
        product_id=req.product_id or None,
        history=[t.model_dump() for t in req.history],
        top_k=req.top_k,
        retrieval_mode=req.retrieval_mode,
        enable_scope_filter=req.enable_scope_filter,
        handoff_threshold=req.handoff_threshold,
        persist=True,
    )


@app.post("/api/sessions/{session_id}/adopt")
def adopt_session_reply(session_id: int, req: AdoptRequest) -> dict[str, Any]:
    session = db.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    final_text = (req.final_reply or "").strip() or session["reply"]
    db.update_session_adoption(session_id, req.adopt_status, final_text)

    promoted_doc_id = None
    if req.promote_to_kb and final_text:
        promoted_doc_id = f"custom_session_{session_id}"
        scope = f"product:{session['product_id']}" if session.get("product_id") else "global"
        db.upsert_kb_doc(
            {
                "doc_id": promoted_doc_id,
                "scope": scope,
                "category": "custom_reply",
                "title": session["buyer_message"].strip()[:60],
                "content": final_text,
                "source_type": "copilot_edited",
                "active": True,
            }
        )

    return {
        "ok": True,
        "session_id": session_id,
        "adopt_status": req.adopt_status,
        "promoted_doc_id": promoted_doc_id,
    }


@app.post("/api/sessions/{session_id}/feedback")
def add_feedback(session_id: int, req: FeedbackRequest) -> dict[str, Any]:
    if not db.get_session(session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    fid = db.save_feedback(session_id, req.rating, req.note)
    return {"ok": True, "feedback_id": fid}


@app.get("/api/sessions")
def get_sessions(limit: int = 30) -> dict[str, Any]:
    return {"items": db.list_sessions(limit=limit)}


@app.get("/api/analytics")
def get_analytics() -> dict[str, Any]:
    return db.get_analytics_summary()


@app.get("/api/products")
def get_products() -> dict[str, Any]:
    products = db.list_products()
    for p in products:
        p["active_promo_price"] = db.active_product_promo_price(p)
        p["size_charts"] = db.get_size_charts(p["product_id"])
    return {"items": products}


@app.post("/api/products")
def create_or_update_product(req: ProductCreateRequest) -> dict[str, Any]:
    payload = req.model_dump()
    charts = payload.pop("size_charts", None)
    try:
        with db.write_transaction() as conn:
            db.upsert_product(payload, connection=conn)
            if charts is not None:
                db.replace_size_charts(req.product_id, charts, connection=conn)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"请检查商品活动价有效时间（{exc}）") from exc
    return {"ok": True, "product_id": req.product_id}


@app.delete("/api/products/{product_id}")
def remove_product(product_id: str) -> dict[str, Any]:
    if not db.delete_product(product_id):
        raise HTTPException(status_code=404, detail="商品不存在")
    return {"ok": True, "product_id": product_id}


@app.post("/api/products/import-csv")
def import_products_from_csv(req: CsvImportRequest) -> dict[str, Any]:
    count = import_products_csv(req.csv_text)
    return {"ok": True, "imported": count}


def _parse_import_file(file: UploadFile, default_scope: str, default_category: str) -> dict[str, Any]:
    try:
        return build_preview(
            file.filename or "upload",
            file.file.read(MAX_FILE_BYTES + 1),
            default_scope=default_scope.strip() or "global",
            default_category=default_category.strip() or "policy",
        )
    except ImportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/import/preview")
def preview_import_file(
    file: UploadFile = File(...),
    default_scope: str = Form("global"),
    default_category: str = Form("policy"),
) -> dict[str, Any]:
    """解析上传文件并返回新增/更新/错误行预览，此步骤不写数据库。"""
    return _parse_import_file(file, default_scope, default_category)


@app.post("/api/import/upload")
def upload_import_file(
    file: UploadFile = File(...),
    default_scope: str = Form("global"),
    default_category: str = Form("policy"),
) -> dict[str, Any]:
    """上传商品后直接导入有效行，其他文件返回预览。"""
    parsed = _parse_import_file(file, default_scope, default_category)
    if parsed["kind"] != "product":
        return parsed

    result = commit_import("product", parsed["items"])
    errors = sorted(parsed["errors"] + result["errors"], key=lambda error: error["row"])
    return {
        "ok": True,
        "filename": parsed["filename"],
        "kind": "product",
        "imported": result["imported"],
        "summary": {
            "total": parsed["summary"]["total"], "new": result["new"],
            "update": result["update"], "error": len(errors),
        },
        "errors": errors,
    }


@app.post("/api/import/commit")
def commit_import_file(req: ImportCommitRequest) -> dict[str, Any]:
    """确认写入预览数据。"""
    try:
        result = commit_import(req.kind, req.items, overwrite=req.overwrite)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, **result}


@app.get("/api/promotions")
def get_promotions(active_only: bool = False) -> dict[str, Any]:
    return {"items": db.list_promotions(active_only=active_only)}


@app.post("/api/promotions")
def create_promotion(req: PromotionCreateRequest) -> dict[str, Any]:
    db.upsert_promotion(req.model_dump())
    return {"ok": True, "promo_id": req.promo_id}


@app.get("/api/kb")
def get_kb_docs() -> dict[str, Any]:
    return {"items": db.list_kb_docs(active_only=False)}


@app.post("/api/kb")
def create_kb_doc(req: KbDocCreateRequest) -> dict[str, Any]:
    doc_id = req.doc_id or f"manual_{abs(hash((req.scope, req.category, req.title))) % 1000000}"
    db.upsert_kb_doc(
        {
            "doc_id": doc_id,
            "scope": req.scope,
            "category": req.category,
            "title": req.title,
            "content": req.content,
            "source_type": "manual",
            "active": True,
        }
    )
    return {"ok": True, "doc_id": doc_id}


@app.delete("/api/kb/{doc_id}")
def remove_kb_doc(doc_id: str) -> dict[str, Any]:
    deleted = db.delete_kb_doc(doc_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="KB doc not found")
    return {"ok": True, "doc_id": doc_id}


@app.post("/api/kb/reload")
def reload_kb() -> dict[str, Any]:
    return {"ok": True, "loaded": load_kb_from_disk()}


# --------------------------------------------------------------------------
# 拼多多实时接待桥接（app/pdd）：无官方接口，CDP + DOM 采集/发送
# bridge 进程写库，这里只做读取与审批，避免 FastAPI 进程直接驱动浏览器
# --------------------------------------------------------------------------
def _bridge_online(state: dict[str, Any] | None = None) -> bool:
    state = state if state is not None else pdd_store.get_state("bridge") or {}
    if state.get("status") != "running":
        return False
    try:
        updated = datetime.fromisoformat(state["updated_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return 0 <= (datetime.now(updated.tzinfo) - updated).total_seconds() < 30


@app.get("/api/pdd/status")
def pdd_status() -> dict[str, Any]:
    cfg = load_pdd_settings()
    bridge = pdd_store.get_state("bridge") or {}
    return {
        "bridge": bridge,
        "bridge_online": _bridge_online(bridge),
        "outbox": pdd_store.outbox_counts(),
        "handoff_convs": pdd_store.list_handoff_convs(),
        "config": cfg.as_public_dict(),
    }


class ConvHandoffRequest(BaseModel):
    conv_key: str = Field(..., min_length=1)
    conv_title: str | None = None
    reason: str | None = None


@app.post("/api/pdd/handoff/ai-takeover")
def pdd_handoff_ai_takeover(req: ConvHandoffRequest) -> dict[str, Any]:
    """人工接待完成后，手动点击「AI托管」恢复该会话的 AI 自动回复。"""
    res = pdd_store.clear_handoff(req.conv_key, resolve_outbox=True)
    return {"ok": True, **res, "handoff_convs": pdd_store.list_handoff_convs()}


@app.post("/api/pdd/handoff/human-takeover")
def pdd_handoff_human_takeover(req: ConvHandoffRequest) -> dict[str, Any]:
    """手动切为人工接管该会话，暂停 AI 自动回复直到再次点击「AI托管」。"""
    pdd_store.set_handoff(req.conv_key, req.reason or "人工主动接管", req.conv_title)
    return {"ok": True, "conv_key": req.conv_key, "handoff_convs": pdd_store.list_handoff_convs()}


@app.get("/api/pdd/events")
def pdd_events(conv_key: str | None = None, limit: int = 50) -> dict[str, Any]:
    return {"items": pdd_store.list_events(conv_key, limit=min(max(limit, 1), 200))}


@app.get("/api/pdd/outbox")
def pdd_outbox(status: str | None = "pending", limit: int = 30) -> dict[str, Any]:
    items = pdd_store.list_outbox(status=status or None, limit=min(max(limit, 1), 100))
    for item in items:
        try:
            item["guardrail_hits"] = json.loads(item.get("guardrail_hits") or "[]")
        except (TypeError, ValueError):
            item["guardrail_hits"] = []
    return {"items": items, "bridge_online": _bridge_online()}


@app.post("/api/pdd/outbox/{item_id}/send")
def pdd_outbox_send(item_id: int) -> dict[str, Any]:
    item = pdd_store.get_outbox(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="待发送项不存在")
    if item["status"] not in {"pending", "needs_human"}:
        raise HTTPException(status_code=400, detail=f"当前状态不可发送：{item['status']}")
    if not str(item["reply"]).strip():
        raise HTTPException(status_code=400, detail="该条没有可用回复，需人工撰写")
    if db.quote_expired(db.session_quote_deadline(item["session_id"])):
        raise HTTPException(status_code=409, detail="草稿引用的活动已到期，请重新核对价格")
    command_id = pdd_store.enqueue_command("send_outbox", {"outbox_id": item_id})
    return {
        "ok": True,
        "command_id": command_id,
        "bridge_online": _bridge_online(),
        "note": "bridge 运行中会在 1 秒内执行；离线时会排队等待启动。",
    }


@app.post("/api/pdd/outbox/{item_id}/skip")
def pdd_outbox_skip(item_id: int) -> dict[str, Any]:
    item = pdd_store.get_outbox(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="待发送项不存在")
    if item["status"] != "pending":
        raise HTTPException(status_code=400, detail=f"当前状态不可跳过：{item['status']}")
    command_id = pdd_store.enqueue_command("skip_outbox", {"outbox_id": item_id})
    return {"ok": True, "command_id": command_id, "bridge_online": _bridge_online()}


@app.get("/api/pdd/selectors")
def pdd_selectors() -> dict[str, Any]:
    cfg = load_pdd_settings()
    return {"selectors": cfg.selectors(), "path": str(cfg.selectors_path)}


# ----------------------------------------------------------- Windows Always-On-Top
class WindowTopmostRequest(BaseModel):
    topmost: bool
    title: str | None = None


@app.get("/api/window/topmost")
def get_window_topmost(title: str | None = None) -> dict[str, Any]:
    return win_topmost.get_status(title)


@app.post("/api/window/topmost")
def set_window_topmost(req: WindowTopmostRequest) -> dict[str, Any]:
    """将本机 Copilot 浏览器窗口固定在屏幕最上方（或取消置顶），开启时后台保活防止 Edge 失焦撤销置顶。"""
    return win_topmost.set_topmost(req.topmost, req.title)


class NoCacheStaticFiles(StaticFiles):
    """本地前端文件禁用缓存，避免更新后仍加载旧页面/旧脚本。"""

    async def get_response(self, path: str, scope):  # type: ignore[override]
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response


if settings.web_dir.exists():
    app.mount("/static", NoCacheStaticFiles(directory=str(settings.web_dir)), name="static")


@app.get("/")
def serve_index():
    index_path = settings.web_dir / "index.html"
    if not index_path.exists():
        return {"message": "Copilot API running. Web UI not found."}
    return FileResponse(
        str(index_path),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )
