from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from . import db
from .config import settings
from .kb_loader import STANDARD_REPLY_SOURCE, load_forbidden_rules
from .product_matcher import AMBIGUOUS_PRODUCT_IDS, resolve_product_match
from .retriever import HybridRetriever, get_cached_retriever
from .tools import (
    check_guardrails,
    detect_high_risk_handoff,
    normalize_ecommerce_query,
    parse_body_metrics,
    recommend_size,
)

logger = logging.getLogger(__name__)


class LlmRequestError(RuntimeError):
    pass

INTENT_RULES: list[tuple[str, tuple[str, ...]]] = [
    (
        "complaint_handoff",
        ("12315", "工商", "投诉", "差评", "仅退款", "破损", "发错", "漏发", "转人工", "找人工", "赔偿", "索赔", "赔钱", "退全款", "吊牌剪了"),
    ),
    ("size_advice", ("尺码", "码数", "穿多大", "穿什么码", "穿几码", "斤", "公斤", "kg", "身高", "体重", "偏大", "偏小")),
    ("promotion_price", ("优惠", "活动", "券", "满减", "折扣", "多少钱", "便宜", "价保", "拍立减")),
    ("logistics_shipping", ("快递", "发货", "物流", "几天到", "什么时候发", "包邮", "催发", "偏远", "发出", "明天到", "今天发", "几天能到", "顺丰")),
    ("after_sales", ("退货", "换货", "退换", "退款", "退钱", "退掉", "运费险", "无理由", "可以退", "能退吗", "吊牌", "洗了")),
    ("order_modify", ("改地址", "换颜色", "换尺码", "备注", "修改订单")),
    (
        "product_spec",
        (
            "面料", "材质", "成分", "纯棉", "起球", "缩水", "褪色", "掉色", "弹力", "厚薄", "透不透", "洗护",
            "含绒量", "充绒量", "鸭绒", "鹅绒", "克重", "怎么洗", "机洗", "手洗", "清洗", "洗涤", "内衬", "会透", "透吗",
        ),
    ),
]


def classify_intent(query: str, has_high_risk: bool = False) -> str:
    """Classify buyer query into standardized e-commerce customer service intents."""
    if has_high_risk:
        return "complaint_handoff"
    normalized = normalize_ecommerce_query(query)
    for intent, keywords in INTENT_RULES:
        if any(kw in normalized for kw in keywords):
            return intent
    if parse_body_metrics(normalized)["height_cm"] or parse_body_metrics(normalized)["weight_jin"]:
        return "size_advice"
    if any(k in normalized for k in ("在吗", "你好", "您好", "亲", "谢谢", "感谢")):
        return "chitchat"
    return "general_consult"


def rewrite_query(
    buyer_message: str,
    history: list[dict[str, str]] | None,
    product: dict[str, Any] | None,
    intent: str | None = None,
) -> str:
    """Resolve ellipses and attach product context for accurate retrieval."""
    parts: list[str] = []
    if product:
        parts.append(product["name"])
    # 仅在当前提问依赖上下文（如指代/追问）时才拼接历史买家消息，避免上一轮尺码问题污染本轮物流/优惠检索
    needs_history = intent in {None, "general_consult", "size_advice"}
    if history and needs_history:
        recent_buyer = [
            turn.get("content", "").strip()
            for turn in history[-4:]
            if turn.get("role") == "buyer" and turn.get("content")
        ]
        if recent_buyer:
            parts.append(" ".join(recent_buyer[-2:]))
    parts.append(buyer_message.strip())
    return normalize_ecommerce_query(" ".join(parts))


def build_pdd_sop(
    buyer_message: str,
    risk_keywords: list[str],
) -> dict[str, Any] | None:
    """Return Pinduoduo-specific operational SOP card for high-risk scenarios."""
    msg = buyer_message or ""
    kw_set = set(risk_keywords or [])

    if (
        kw_set & {"加微信", "加v", "加V", "加vx", "加VX", "私下转"}
        or any(k in msg for k in ("微信", "微信号", "V信", "v信", "vx", "VX", "QQ", "qq", "私下转账"))
    ):
        return {
            "scenario": "拼多多站外导流防封红线",
            "level": "critical",
            "steps": [
                "严禁在拼多多聊天窗打出“微信/V信/QQ/手机号/二维码”等任何字眼，否则易触发平台站外导流处罚甚至封店。",
                "直接委婉拒绝站外沟通，统一引导买家在拼多多站内完成发图、领券或售后处理。",
                "若买家持续索要站外联系方式，可保持站内标准话术并及时报备留证。",
            ],
            "safe_reply": "亲，按照拼多多平台规则，所有商品咨询、发图核实、优惠券发放和售后服务都需要在拼多多站内直接沟通处理哦，这样对您的订单安全也更有保障，您有什么需求直接在聊天框发我就好～",
        }

    if "仅退款" in kw_set or "仅退款" in msg:
        return {
            "scenario": "拼多多「仅退款」止损应对 SOP",
            "level": "high",
            "steps": [
                "3分钟内先做礼貌首响稳住情绪，严禁质问或激怒买家导致平台极速判责。",
                "未签收订单：立即核对物流轨迹并联系合作快递发起中途拦截。",
                "已签收订单：礼貌请买家在拼多多站内上传实物及快递面单照片，优先协商「退货退款（退货包运费）」或合理小额补差。",
                "如遇恶意仅退款，保留完整站内沟通记录与发货底单，按拼多多商家后台流程及时申诉举证。",
            ],
            "safe_reply": "亲，非常理解您的心情，实在抱歉给您带来不好的体验！请您先别着急，麻烦在拼多多站内发一张实物和包裹面单的照片，我马上为您优先核实；咱们支持退货包运费或协商最省心的处理方案，一定给您处理满意～",
        }

    if kw_set & {"12315", "工商", "消协", "投诉", "举报", "起诉", "差评", "曝光", "平台介入", "拼多多官方", "假货", "假一赔", "赔偿", "索赔", "赔钱", "退全款"}:
        return {
            "scenario": "拼多多客诉升级 / 平台介入处置 SOP",
            "level": "high",
            "steps": [
                "先致歉共情并确保在拼多多 3 分钟 SLA 内发出首响，降低纠纷介入率。",
                "核对订单号、签收时间、是否剪吊牌/下水，以及质检发货记录。",
                "尽量在拼多多站内给出明确退换或补偿方案并私下和解，避免升级平台仲裁扣分。",
            ],
            "safe_reply": "亲，让您不开心实在非常抱歉！我们非常重视您反馈的问题，已经安排售后专员优先跟进您的订单，麻烦您发一下实物照片或具体情况，我们一定在拼多多站内第一时间为您妥善解决，绝不推诿～",
        }

    if kw_set & {"破损", "发错货", "漏发", "少发", "虚假发货", "吊牌剪了"}:
        return {
            "scenario": "拼多多错发 / 漏发 / 破损售后核实 SOP",
            "level": "medium",
            "steps": [
                "请买家在拼多多站内拍摄快递面单 + 实物细节图（便于核对仓库打包视频与称重记录）。",
                "确认属实后优先引导站内补发或退货退款（质量/错发运费由店铺承担），避免延迟处理升级为仅退款。",
            ],
            "safe_reply": "亲，非常抱歉给您添麻烦了！麻烦您在拼多多站内拍一张快递外包装面单和衣物的清晰照片发我，我马上联系仓库核对打包记录，核实后第一时间为您安排补发或退换（运费由我们承担），请您放心～",
        }

    return None


def _build_template_reply(
    intent: str,
    product: dict[str, Any] | None,
    size_reco: dict[str, Any] | None,
    citations: list[dict[str, Any]],
    handoff_suggested: bool,
    handoff_reason: str | None,
    pdd_sop: dict[str, Any] | None = None,
    buyer_message: str = "",
) -> str:
    """Deterministic template fallback reply when LLM API key is absent or unavailable."""
    shop = settings.shop_name
    if pdd_sop and pdd_sop.get("safe_reply"):
        return pdd_sop["safe_reply"]

    if intent == "complaint_handoff":
        return (
            f"亲，非常理解您的心情，{shop}非常重视您反馈的问题。"
            f"这个问题已标记为优先人工处理（{handoff_reason or '售后核实'}），"
            "建议人工客服直接核对订单与照片细节后为您妥善处理。"
        )

    if intent == "chitchat":
        return f"亲您好，欢迎光临{shop}！请问您关注哪款衣服呢？可以发我商品或身高体重，我马上帮您看～"

    if intent == "promotion_price" and any(word in buyer_message for word in ("优惠", "券", "满减", "活动", "折扣")):
        product_scope = f"product:{product['product_id']}" if product else None
        promos = [ref for ref in citations if ref["category"] == "promotion"]
        scoped = [ref for ref in promos if ref["scope"] == product_scope]
        relevant = scoped or [ref for ref in promos if ref["scope"] == "global"]
        if relevant:
            return "\n".join(f"亲，为您核对到【{ref['title']}】说明：{ref['content']}" for ref in relevant[:2])

    segments: list[str] = []
    if size_reco:
        if size_reco["status"] == "matched":
            segments.append(
                f"亲，根据您的体型信息，这款建议优先考虑 **{size_reco['recommended_size']} 码**（{size_reco['reason']}）。"
            )
        elif size_reco["status"] == "needs_metrics":
            sizes = " / ".join(size_reco.get("available_sizes", []))
            segments.append(
                f"亲，这款目前有 {sizes} 码可选。麻烦告诉我您的身高和体重（斤），我帮您精准推荐一下尺码～"
            )
        else:
            segments.append(size_reco["reason"])

    if citations:
        top = citations[0]
        if not size_reco or size_reco["status"] != "matched" or len(citations) > 1:
            ref = citations[1] if (size_reco and len(citations) > 1 and top["category"] == "size_chart") else top
            segments.append(f"亲，为您核对到【{ref['title']}】说明：{ref['content']}")

    if not segments:
        prod_hint = f"（当前商品：{product['name']}）" if product else ""
        return (
            f"亲，当前知识库暂未收录该问题的明确规则{prod_hint}，"
            "为避免给您错误答复，建议由人工客服核实商品详情与后台订单后回复您。"
        )

    if handoff_suggested and handoff_reason:
        segments.append(f"（注：当前置信度偏低或需核实：{handoff_reason}，发送前请人工复核。）")

    return "\n".join(segments)


def _call_llm(
    buyer_message: str,
    rewritten_query: str,
    intent: str,
    product: dict[str, Any] | None,
    size_reco: dict[str, Any] | None,
    citations: list[dict[str, Any]],
    history: list[dict[str, str]] | None = None,
) -> str | None:
    """Call OpenAI-compatible LLM endpoint with strict grounded prompt."""
    if not settings.llm_enabled:
        return None

    context_blocks = []
    if product:
        context_blocks.append(f"当前咨询商品：{product['name']}（ID: {product['product_id']}）")
    if size_reco:
        context_blocks.append(f"尺码计算工具结果：{size_reco}")
    for i, c in enumerate(citations, start=1):
        context_blocks.append(f"[参考资料{i}] {c['title']}：{c['content']}")

    context_text = "\n".join(context_blocks) if context_blocks else "无匹配参考资料"
    history_lines = []
    for turn in (history or [])[-4:]:
        role = "买家" if turn.get("role") == "buyer" else "客服"
        content = str(turn.get("content") or "").strip()
        if content:
            history_lines.append(f"{role}：{content[:160]}")
    history_text = "\n".join(history_lines) if history_lines else "无"

    system_prompt = (
        f"你是拼多多电商女装店铺「{settings.shop_name}」的客服 Copilot 助手，负责为人工客服起草回复买家的标准话术。\n"
        "必须严格遵守以下规则：\n"
        "1. 只能依据给定的【参考资料】和【尺码计算工具结果】作答，严禁编造参考资料中没有的面料、价格、活动规则或发货承诺。\n"
        "2. 当当前商品的专属参数或专属优惠券与全店通用政策同时出现时，必须优先以当前商品的专属参数（如该商品的发货时效）和专属优惠为准。\n"
        "3. 若资料未覆盖买家问题，直接坦诚说明知识库未包含该信息并提醒人工核实。\n"
        "4. 严禁使用“绝对不起球”“百分百不缩水”“保证今天一定发出”“全额包赔”等过度承诺用语，回答时不要复述这些绝对化字眼，请正面说明材质特点、养护建议或标准时效。\n"
        "5. 【拼多多合规红线】严禁在回复中出现任何站外联系方式字样（连“微信”“V信”“QQ”“手机号”“二维码”“私下转账”等词都不要出现），统一引导在拼多多站内沟通处理。\n"
        "6. 语气亲和自然、简明扼要（通常 1~3 句话），称呼买家为“亲”。\n"
        "7. 结合【最近对话】保持连续对话：如果买家刚补充了商品卡片或尺码信息，直接衔接上一轮问题给出明确答复。"
    )
    user_prompt = (
        f"【最近对话】\n{history_text}\n\n"
        f"买家最新消息：{buyer_message}\n"
        f"上下文改写：{rewritten_query}\n"
        f"识别意图：{intent}\n\n"
        f"【可用依据】\n{context_text}\n\n"
        "请直接输出推荐给买家的话术草稿，不要输出多余解释。"
    )

    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.llm_api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": settings.llm_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 350,
    }

    try:
        with httpx.Client(timeout=settings.llm_timeout) as client:
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        content = data["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise LlmRequestError("模型返回空回复")
        return content.strip()
    except httpx.TimeoutException as exc:
        raise LlmRequestError("模型请求超时") from exc
    except httpx.HTTPStatusError as exc:
        raise LlmRequestError(f"模型接口返回 HTTP {exc.response.status_code}") from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise LlmRequestError("模型连接异常") from exc
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise LlmRequestError("模型响应格式异常") from exc


def match_custom_reply(
    buyer_message: str,
    product_id: str | None = None,
) -> dict[str, Any] | None:
    """Match merchant-defined exact/keyword custom replies stored in kb_docs (category='custom_reply')."""
    msg = normalize_ecommerce_query(buyer_message).strip().lower()
    if not msg:
        return None

    allowed_scopes = {"global"}
    if product_id:
        allowed_scopes.add(f"product:{product_id}")

    faq_msg = msg.strip(" \t\r\n。！!？?，,～~")
    best: tuple[tuple[int, int, int, int], dict[str, Any]] | None = None
    for doc in db.list_kb_docs(active_only=True):
        if doc.get("category") != "custom_reply":
            continue
        scope = doc.get("scope", "global")
        if scope not in allowed_scopes:
            continue
        is_faq = doc.get("source_type") == STANDARD_REPLY_SOURCE
        raw_triggers = str(doc.get("title") or "").replace("，", ",").replace("｜", "|")
        triggers = [
            normalize_ecommerce_query(t).strip().lower()
            for part in raw_triggers.split("|")
            for t in part.split(",")
            if t.strip()
        ]
        for trig in triggers:
            if not trig:
                continue
            exact = (faq_msg if is_faq else msg) == trig
            contains = not is_faq and len(trig) >= 2 and trig in msg
            if not exact and not contains:
                continue
            scope_prio = 2 if (product_id and scope == f"product:{product_id}") else 1
            rank = (int(not is_faq), int(exact), scope_prio, len(trig))
            if best is None or rank > best[0]:
                best = (rank, doc)

    return best[1] if best else None


def assist_reply(
    buyer_message: str,
    product_id: str | None = None,
    history: list[dict[str, str]] | None = None,
    top_k: int | None = None,
    retrieval_mode: str = "hybrid",
    enable_scope_filter: bool = True,
    handoff_threshold: float | None = None,
    persist: bool = True,
    retriever: HybridRetriever | None = None,
) -> dict[str, Any]:
    """Run full Copilot pipeline: rewrite, intent, tools, RAG, generation, guardrails, handoff."""
    start_ts = time.perf_counter()

    product_match: dict[str, Any] | None = None
    ambiguous_product_ids = False
    if not product_id:
        product_match, ambiguous_product_ids = resolve_product_match(buyer_message)
        if product_match:
            product_id = product_match["product_id"]

    product = db.get_product(product_id) if product_id else None
    rules = load_forbidden_rules()
    has_high_risk, risk_keywords = detect_high_risk_handoff(buyer_message, rules)

    intent = classify_intent(buyer_message, has_high_risk=has_high_risk)
    is_card_msg = buyer_message.startswith("[商品卡片]") or buyer_message.startswith("[订单卡片]")
    if is_card_msg and not has_high_risk:
        # 买家补发商品/订单卡片时，优先承接上一轮未答完的买家提问意图（如刚问完「165，120穿多大码」）
        prev_buyer = [
            str(t.get("content") or "").strip()
            for t in (history or [])[-4:]
            if t.get("role") == "buyer" and t.get("content")
        ]
        inherited = classify_intent(prev_buyer[-1]) if prev_buyer else "general_consult"
        if inherited in {"size_advice", "logistics_shipping", "promotion_price", "product_spec", "after_sales"}:
            intent = inherited
        else:
            intent = "product_spec"

    rewritten = rewrite_query(buyer_message, history, product, intent=intent)

    size_reco: dict[str, Any] | None = None
    size_followup = intent == "general_consult" and any(
        k in buyer_message for k in ("宽松", "修身", "合身", "贴身", "尺码", "码")
    )
    if intent == "size_advice" or size_followup:
        if product_id is None:
            size_reco = {
                "status": "needs_product",
                "reason": "亲，不同款式版型和尺码略有差别哦～麻烦把您看中的商品卡片或链接发我一下，我马上对照这款的尺码表帮您精准推荐～",
            }
        else:
            charts = db.get_size_charts(product_id)
            size_turns = [
                str(t.get("content") or "")
                for t in (history or [])
                if t.get("role") == "buyer"
                and not str(t.get("content") or "").lstrip().startswith(("[商品卡片]", "[订单卡片]", "[浏览商品]"))
            ]
            if not is_card_msg:
                size_turns.append(buyer_message)
            combined_for_size = "\n".join(size_turns)
            size_reco = recommend_size(product_id, combined_for_size, charts, product)

    custom_hit = None if has_high_risk else match_custom_reply(buyer_message, product_id)
    citations: list[dict[str, Any]] = []
    if not custom_hit or custom_hit.get("source_type") != STANDARD_REPLY_SOURCE:
        active_retriever = retriever or get_cached_retriever()
        citations = active_retriever.search(
            query=rewritten,
            product_id=product_id,
            top_k=top_k or settings.rag_top_k,
            mode=retrieval_mode,
            enable_scope_filter=enable_scope_filter,
        )

    unknown_benefits = []
    if product and intent == "after_sales" and not has_high_risk:
        question = normalize_ecommerce_query(buyer_message)
        if product["has_freight_insurance"] is None and "运费险" in question:
            unknown_benefits.append("运费险")
        if product["support_7d_return"] is None and any(word in question for word in ("无理由", "能退", "可以退", "支持退", "可退")):
            unknown_benefits.append("退换货资格")
        if unknown_benefits and custom_hit and custom_hit.get("doc_id") == "custom_default_return_exchange":
            custom_hit = None

    llm_reply = None
    llm_error = None
    if not has_high_risk and not custom_hit and not unknown_benefits:
        try:
            llm_reply = _call_llm(
                buyer_message=buyer_message, rewritten_query=rewritten, intent=intent,
                product=product, size_reco=size_reco, citations=citations, history=history,
            )
        except LlmRequestError as exc:
            llm_error = str(exc)
            logger.warning("%s，模板草稿待人工确认", llm_error)

    # Confidence calculation combines top retrieval signal and deterministic tool hit
    top_signal = max((c.get("confidence_signal", 0.0) for c in citations), default=0.0)
    if custom_hit:
        confidence = 0.99
        citations = [
            {
                "doc_id": custom_hit["doc_id"],
                "scope": custom_hit.get("scope", "global"),
                "category": "custom_reply",
                "title": f"自定义标准回复（触发词：{custom_hit['title']}）",
                "content": custom_hit["content"],
                "score": 1.0,
                "confidence_signal": 1.0,
            }
        ] + [c for c in citations if c.get("doc_id") != custom_hit["doc_id"]]
    elif size_reco and size_reco.get("status") == "matched":
        confidence = max(top_signal, 0.88)
    elif size_reco and size_reco.get("status") in {"needs_product", "needs_metrics"}:
        confidence = max(top_signal, 0.82)
    elif intent == "chitchat":
        confidence = 0.85
    elif has_high_risk:
        confidence = 0.15
    elif not citations:
        confidence = 0.15
    else:
        confidence = round(min(0.35 + 0.65 * top_signal, 0.96), 3)

    threshold = handoff_threshold if handoff_threshold is not None else settings.handoff_threshold
    handoff_reasons: list[str] = []
    if has_high_risk:
        handoff_reasons.append(f"命中高危/人工词：{'、'.join(risk_keywords)}")
    if ambiguous_product_ids:
        handoff_reasons.append(AMBIGUOUS_PRODUCT_IDS)
    if llm_error:
        handoff_reasons.append(f"{llm_error}，模板草稿待人工确认")
    if unknown_benefits and not custom_hit:
        handoff_reasons.append(f"商品保障待核实（{'、'.join(unknown_benefits)}）")
    if intent != "chitchat" and confidence < threshold and not (
        size_reco and size_reco.get("status") == "matched"
    ):
        handoff_reasons.append(f"置信度过低（{confidence:.2f} < {threshold:.2f}）")
    if size_reco and size_reco.get("status") == "no_chart":
        handoff_reasons.append("该商品缺少结构化尺码表")

    handoff_suggested = len(handoff_reasons) > 0
    handoff_reason = "；".join(handoff_reasons) if handoff_reasons else None

    pdd_sop = build_pdd_sop(buyer_message, risk_keywords)

    if custom_hit:
        mode = "custom_reply"
        raw_reply = custom_hit["content"]
    elif unknown_benefits:
        mode = "template"
        raw_reply = f"亲，这款商品的{'和'.join(unknown_benefits)}还需要核实，请以商品详情或订单页面显示为准。"
    else:
        mode = "llm" if llm_reply else "template"
        raw_reply = llm_reply or _build_template_reply(
            intent=intent,
            product=product,
            size_reco=size_reco,
            citations=citations,
            handoff_suggested=handoff_suggested,
            handoff_reason=handoff_reason,
            pdd_sop=pdd_sop,
            buyer_message=buyer_message,
        )

    guardrail_res = check_guardrails(raw_reply, rules)
    final_draft = guardrail_res["sanitized_reply"]
    guardrail_hits = [f"{h['label']}:{h['matched']}" for h in guardrail_res["hits"]]
    if guardrail_hits:
        handoff_suggested = True
        extra_reason = f"触发违禁承诺词校验（{'、'.join(guardrail_hits)}）"
        handoff_reason = f"{handoff_reason}；{extra_reason}" if handoff_reason else extra_reason

    latency_ms = int((time.perf_counter() - start_ts) * 1000)

    session_id: int | None = None
    if persist:
        session_id = db.save_session(
            buyer_message=buyer_message,
            product_id=product_id,
            product_name=product["name"] if product else None,
            intent=intent,
            reply=final_draft,
            size_reco=size_reco,
            citations=citations,
            confidence=round(float(confidence), 3),
            mode=mode,
            history=history,
            rewritten_query=rewritten,
            latency_ms=latency_ms,
            handoff_suggested=handoff_suggested,
            handoff_reason=handoff_reason,
            guardrail_hits=guardrail_hits,
            llm_error=llm_error,
        )

    return {
        "session_id": session_id,
        "buyer_message": buyer_message,
        "rewritten_query": rewritten,
        "product_id": product_id,
        "product_name": product["name"] if product else None,
        "auto_matched": bool(product_match),
        "product_match": product_match,
        "intent": intent,
        "reply": final_draft,
        "size_reco": size_reco,
        "citations": citations,
        "confidence": round(float(confidence), 3),
        "handoff_suggested": handoff_suggested,
        "handoff_reason": handoff_reason,
        "guardrail_hits": guardrail_hits,
        "pdd_sop": pdd_sop,
        "latency_ms": latency_ms,
        "mode": mode,
        "llm_error": llm_error,
    }
