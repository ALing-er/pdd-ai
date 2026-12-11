"""统一文件导入：商品、优惠活动、政策/规则知识文档。

支持 .xlsx / .csv / .json / .md / .txt。解析与写入分开，商品可在上传时连续完成这两步。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

from . import db

SUPPORTED_EXTENSIONS = {".xlsx", ".csv", ".json", ".md", ".txt"}
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_ITEMS = 2000

PRODUCT_ID_ALIASES = ("product_id", "商品id", "商品编号", "商品编码", "sku_id", "id")
PRODUCT_NAME_ALIASES = ("name", "商品名称", "商品名", "标题", "title")
PROMO_ID_ALIASES = ("promo_id", "活动id", "活动编号", "优惠id", "券id")

PRODUCT_TEXT_FIELDS: dict[str, tuple[str, ...]] = {
    "category": ("category", "类目", "品类"),
    "material": ("material", "面料", "面料成分", "材质"),
    "fit_type": ("fit_type", "版型", "款式版型"),
    "elasticity": ("elasticity", "弹力"),
    "thickness": ("thickness", "厚薄", "厚度"),
    "care_guide": ("care_guide", "洗护说明", "洗涤说明", "护理说明"),
    "ship_from": ("ship_from", "发货地", "仓库"),
    "ship_time": ("ship_time", "发货时效", "发货时间"),
}
PRODUCT_NUMBER_FIELDS: dict[str, tuple[str, ...]] = {
    "price": ("price", "日常价", "售价", "原价"),
    "promo_price": ("promo_price", "活动价", "促销价", "现价"),
}
PRODUCT_TIME_FIELDS = {
    "promo_price_start_time": ("promo_price_start_time", "活动价开始时间"),
    "promo_price_end_time": ("promo_price_end_time", "活动价结束时间"),
}
PRODUCT_BOOL_FIELDS: dict[str, tuple[str, ...]] = {
    "support_7d_return": ("support_7d_return", "七天无理由", "7天无理由", "支持七天无理由"),
    "has_freight_insurance": ("has_freight_insurance", "运费险", "是否运费险"),
}
PRODUCT_DB_FIELDS = [
    "product_id",
    "name",
    "category",
    "price",
    "promo_price",
    *PRODUCT_TIME_FIELDS,
    "material",
    "fit_type",
    "elasticity",
    "thickness",
    "care_guide",
    "ship_from",
    "ship_time",
    "support_7d_return",
    "has_freight_insurance",
    "skus",
]


def _norm_key(value: Any) -> str:
    return re.sub(r"[\s_\-]+", "", str(value or "").strip().lower())


def _get(row: dict[str, Any], *aliases: str) -> Any:
    for alias in aliases:
        key = _norm_key(alias)
        if key in row and row[key] not in (None, ""):
            return row[key]
    return None


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    text = (
        text.replace(",", "")
        .replace("，", "")
        .replace("¥", "")
        .replace("￥", "")
        .replace("元", "")
    )
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(match.group()) if match else None


def _to_bool(value: Any, default: bool | None = True) -> bool | None:
    if value is None or str(value).strip() == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"否", "不支持", "无", "不含", "不赠送", "0", "false", "no", "n"}:
        return False
    if text in {"1", "true", "yes", "y", "是", "支持", "有", "包含", "含", "赠送"}:
        return True
    return default


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _split_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = _to_text(value)
    if not text:
        return []
    return [part.strip() for part in re.split(r"[,，、;；\n]+", text) if part.strip()]


# ---------------------------------------------------------------------------
# 文件读取
# ---------------------------------------------------------------------------
def _read_csv(content: bytes) -> tuple[list[tuple[int, dict[str, Any]]], list[str]]:
    text = None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("CSV 编码无法识别，请另存为 UTF-8 编码后再上传")

    reader = csv.reader(io.StringIO(text, newline=""))
    headers = [name.strip() for name in next(reader, [])]
    if not headers:
        raise ValueError("CSV 文件为空或缺少表头")
    rows: list[tuple[int, dict[str, Any]]] = []
    while True:
        row_no = reader.line_num + 1
        values = next(reader, None)
        if values is None:
            break
        row = dict(zip(headers, values))
        if any(_to_text(value) for value in row.values()):
            rows.append((row_no, row))
    return rows, headers


def _read_xlsx(content: bytes) -> tuple[list[tuple[int, dict[str, Any]]], list[str]]:
    try:
        from openpyxl import load_workbook
        from openpyxl.utils.exceptions import InvalidFileException
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的友好提示
        raise ImportError(
            "服务器缺少 openpyxl，暂时无法解析 Excel。请在项目虚拟环境执行 "
            "pip install openpyxl，或先把表格另存为 CSV 再上传。"
        ) from exc

    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except (BadZipFile, InvalidFileException) as exc:
        raise ValueError("无法读取 Excel 文件，请检查文件是否为有效的 .xlsx 工作簿") from exc
    try:
        if not workbook.sheetnames:
            raise ValueError("Excel 文件里没有工作表")
        sheet = workbook[workbook.sheetnames[0]]
        rows_iter = sheet.iter_rows(values_only=True)
        try:
            header_row = next(rows_iter)
        except StopIteration:
            raise ValueError("Excel 文件为空，至少需要一行表头")

        headers = [str(cell).strip() if cell is not None else "" for cell in header_row]
        while headers and not headers[-1]:
            headers.pop()
        if not any(headers):
            raise ValueError("Excel 第一行必须是表头，例如 product_id / name / price")

        rows: list[tuple[int, dict[str, Any]]] = []
        for row_no, values in enumerate(rows_iter, start=2):
            if values is None:
                continue
            row: dict[str, Any] = {}
            for index, header in enumerate(headers):
                if not header:
                    continue
                row[header] = values[index] if index < len(values) else None
            if any(_to_text(value) for value in row.values()):
                rows.append((row_no, row))
        return rows, headers
    finally:
        workbook.close()


def _read_json(content: bytes) -> list[dict[str, Any]]:
    text = None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("JSON 编码无法识别，请保存为 UTF-8 编码")
    if not text.strip():
        raise ValueError("JSON 文件为空")

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 格式错误：第 {exc.lineno} 行 {exc.msg}") from exc

    if isinstance(data, list):
        return [item if isinstance(item, dict) else {} for item in data]
    if isinstance(data, dict):
        for key in ("products", "promotions", "docs", "documents", "items", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return [item if isinstance(item, dict) else {} for item in value]
        return [data]
    raise ValueError("JSON 顶层必须是对象或数组")


# ---------------------------------------------------------------------------
# 类型识别
# ---------------------------------------------------------------------------
def _filename_hint(filename: str) -> str | None:
    name = filename.lower()
    if any(key in name for key in ("promo", "coupon", "活动", "优惠", "券")):
        return "promotion"
    if any(key in name for key in ("policy", "rule", "faq", "规则", "政策", "话术", "知识", "客服", "售后")):
        return "kb_doc"
    if any(key in name for key in ("product", "sku", "商品", "货品")):
        return "product"
    return None


def _detect_tabular_kind(headers: list[str], filename: str) -> str:
    keys = {_norm_key(header) for header in headers if _norm_key(header)}
    product_ids = {_norm_key(alias) for alias in PRODUCT_ID_ALIASES}
    if keys & (product_ids - {"id"}):
        return "product"
    if keys & {_norm_key(alias) for alias in PROMO_ID_ALIASES}:
        return "promotion"
    if {"title", "content"} <= keys:
        return "kb_doc"
    if "id" in keys:
        return "product"
    if ("name" in keys or "商品名称" in keys) and ("price" in keys or "日常价" in keys or "售价" in keys):
        return "product"
    hint = _filename_hint(filename)
    if hint:
        return hint
    raise ValueError(
        "无法识别文件类型：商品表需要包含 product_id/商品ID 列；"
        "优惠活动表需要包含 promo_id/活动ID 列；政策规则请上传 .md/.txt 文件。"
    )


def _detect_json_kind(items: list[dict[str, Any]], filename: str) -> str:
    if not items:
        raise ValueError("JSON 数组中没有可导入的对象")
    sample = [item for item in items if item][:5]
    keys = {_norm_key(key) for item in sample for key in item}
    product_ids = {_norm_key(alias) for alias in PRODUCT_ID_ALIASES}
    if keys & (product_ids - {"id"}):
        return "product"
    if keys & {_norm_key(alias) for alias in PROMO_ID_ALIASES}:
        return "promotion"
    if {"title", "content"} <= keys:
        return "kb_doc"
    if "id" in keys:
        return "product"
    hint = _filename_hint(filename)
    if hint:
        return hint
    raise ValueError(
        "无法识别 JSON 内容：商品需要 product_id/name，活动需要 promo_id/title，"
        "知识文档需要 title/content。"
    )


# ---------------------------------------------------------------------------
# 记录标准化
# ---------------------------------------------------------------------------
_SIZE_CHART_METRICS = (
    "height_min", "height_max", "weight_min_jin", "weight_max_jin",
    "chest_cm", "length_cm", "shoulder_cm", "waist_cm",
)


def _normalize_size_charts(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("尺码表不是合法的 JSON 数组") from exc
    if not isinstance(raw, list):
        raise ValueError("尺码表必须是 JSON 数组")

    charts = []
    for chart in raw:
        label = _to_text(chart.get("size_label")) if isinstance(chart, dict) else ""
        if not label:
            raise ValueError("尺码表缺少尺码名称（size_label）")
        normalized: dict[str, Any] = {"size_label": label, "fit_note": _to_text(chart.get("fit_note")) or None}
        for field in _SIZE_CHART_METRICS:
            metric = chart.get(field)
            if metric not in (None, ""):
                value = _to_float(metric)
                if value is None or not math.isfinite(value):
                    raise ValueError(f"尺码 {label} 的 {field} 不是有效数字")
                normalized[field] = value
        charts.append(normalized)
    return charts


def _normalize_product(row: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    norm = {_norm_key(key): value for key, value in row.items()}
    product_id = _to_text(_get(norm, *PRODUCT_ID_ALIASES))
    name = _to_text(_get(norm, *PRODUCT_NAME_ALIASES))
    if not product_id:
        return None, "缺少商品ID（product_id / 商品ID）"
    if not name:
        return None, "缺少商品名称（name / 商品名称）"

    provided = ["product_id", "name"]
    item: dict[str, Any] = {
        "product_id": product_id,
        "name": name,
        "category": "女装",
        "price": None,
        "promo_price": None,
        "material": None,
        "fit_type": None,
        "elasticity": None,
        "thickness": None,
        "care_guide": None,
        "ship_from": None,
        "ship_time": None,
        "support_7d_return": None,
        "has_freight_insurance": None,
        "skus": [],
    }

    for field, aliases in PRODUCT_TEXT_FIELDS.items():
        raw = _get(norm, *aliases)
        if raw not in (None, ""):
            provided.append(field)
            item[field] = _to_text(raw) or None
    for field, aliases in PRODUCT_NUMBER_FIELDS.items():
        raw = _get(norm, *aliases)
        if raw not in (None, ""):
            value = _to_float(raw)
            if value is None or not math.isfinite(value):
                return None, f"{aliases[1]}不是有效数字"
            provided.append(field)
            item[field] = value
    for field, aliases in PRODUCT_BOOL_FIELDS.items():
        raw = _get(norm, *aliases)
        if raw not in (None, ""):
            provided.append(field)
            item[field] = _to_bool(raw, None)
    for field, aliases in PRODUCT_TIME_FIELDS.items():
        raw = _get(norm, *aliases)
        if raw is not None:
            try:
                item[field] = db.normalize_catalog_time(raw)
            except ValueError:
                return None, f"{aliases[1]}格式无效，请使用 YYYY-MM-DD HH:MM:SS"
            provided.append(field)

    skus_raw = _get(norm, "skus", "规格", "sku", "可选规格")
    if skus_raw not in (None, ""):
        provided.append("skus")
        item["skus"] = _split_list(skus_raw)

    charts_raw = _get(norm, "size_charts", "尺码表", "尺码参考")
    if charts_raw not in (None, ""):
        try:
            charts = _normalize_size_charts(charts_raw)
        except ValueError as exc:
            return None, str(exc)
        if charts:
            item["size_charts"] = charts

    item["_provided"] = provided
    return item, None


def _normalize_promotion(row: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    norm = {_norm_key(key): value for key, value in row.items()}
    promo_id = _to_text(_get(norm, *PROMO_ID_ALIASES))
    title = _to_text(_get(norm, "title", "活动名称", "标题", "名称"))
    if not promo_id:
        return None, "缺少活动ID（promo_id / 活动ID）"
    if not title:
        return None, "缺少活动名称（title / 活动名称）"

    provided = ["promo_id", "title"]
    item: dict[str, Any] = {
        "promo_id": promo_id,
        "title": title,
        "scope": "global",
        "rule_type": "coupon",
        "threshold_amount": 0.0,
        "discount_amount": 0.0,
        "stackable": False,
        "start_time": None,
        "end_time": None,
        "description": "",
    }
    text_fields = {
        "scope": ("scope", "作用域", "适用范围"),
        "rule_type": ("rule_type", "活动类型", "类型"),
        "start_time": ("start_time", "开始时间", "生效时间"),
        "end_time": ("end_time", "结束时间", "失效时间"),
        "description": ("description", "活动说明", "描述", "规则说明", "内容"),
    }
    for field, aliases in text_fields.items():
        raw = _get(norm, *aliases)
        if raw not in (None, ""):
            provided.append(field)
            item[field] = _to_text(raw) or None
    number_fields = {
        "threshold_amount": ("threshold_amount", "门槛金额", "满减门槛", "门槛"),
        "discount_amount": ("discount_amount", "优惠金额", "减免金额", "折扣金额"),
    }
    for field, aliases in number_fields.items():
        raw = _get(norm, *aliases)
        if raw not in (None, ""):
            provided.append(field)
            item[field] = _to_float(raw) or 0.0
    stackable_raw = _get(norm, "stackable", "可叠加", "是否叠加")
    if stackable_raw not in (None, ""):
        provided.append("stackable")
        item["stackable"] = _to_bool(stackable_raw, False)

    item["_provided"] = provided
    return item, None


def _normalize_kb_item(
    row: dict[str, Any],
    *,
    scope: str,
    category: str,
    doc_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    norm = {_norm_key(key): value for key, value in row.items()}
    title = _to_text(_get(norm, "title", "标题", "触发词", "关键词"))
    content = _to_text(_get(norm, "content", "内容", "正文", "回复", "话术"))
    if not title or not content:
        return None, "知识条目缺少标题（title）或内容（content）"
    return (
        {
            "doc_id": _to_text(_get(norm, "doc_id", "文档id", "id")) or doc_id,
            "scope": _to_text(_get(norm, "scope", "作用域")) or scope,
            "category": _to_text(_get(norm, "category", "分类", "类型")) or category,
            "title": title,
            "content": content,
            "source_type": "upload",
            "active": _to_bool(_get(norm, "active", "启用"), True),
        },
        None,
    )


# ---------------------------------------------------------------------------
# 文档拆分
# ---------------------------------------------------------------------------
def _file_prefix(filename: str) -> str:
    digest = hashlib.sha1(filename.strip().encode("utf-8")).hexdigest()[:8]
    return f"upload_{digest}"


def _chunk_text(text: str, limit: int = 1200) -> list[str]:
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    chunks: list[str] = []
    buffer = ""
    for paragraph in paragraphs:
        if len(buffer) + len(paragraph) + 2 <= limit:
            buffer = f"{buffer}\n\n{paragraph}".strip()
            continue
        if buffer:
            chunks.append(buffer)
        while len(paragraph) > limit:
            chunks.append(paragraph[:limit])
            paragraph = paragraph[limit:]
        buffer = paragraph
    if buffer:
        chunks.append(buffer)
    return chunks or [text.strip()]


def _split_markdown(text: str, filename: str) -> list[tuple[str, str]]:
    default_title = Path(filename).stem
    sections: list[tuple[str, str]] = []
    title: str | None = None
    buffer: list[str] = []

    def flush() -> None:
        body = "\n".join(line for line in buffer if line.strip()).strip()
        if body:
            sections.append((title or default_title, body))

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            if level <= 2 and stripped.lstrip("#").strip():
                flush()
                title = stripped.lstrip("#").strip()
                buffer = []
                continue
        if stripped:
            if title is None:
                title = default_title
            buffer.append(line.rstrip())

    flush()
    if not sections and text.strip():
        sections.append((default_title, text.strip()))

    expanded: list[tuple[str, str]] = []
    for section_title, body in sections:
        if len(body) <= 1500:
            expanded.append((section_title, body))
            continue
        for index, chunk in enumerate(_chunk_text(body), start=1):
            expanded.append((f"{section_title}（第{index}段）", chunk))
    return expanded


# ---------------------------------------------------------------------------
# 预览
# ---------------------------------------------------------------------------
def _changed_fields(
    existing: dict[str, Any],
    incoming: dict[str, Any],
    provided: list[str] | None = None,
) -> list[str]:
    ignored = {"size_charts", "updated_at"}
    changed = []
    for key in provided or incoming.keys():
        if key in ignored or key.startswith("_"):
            continue
        value = incoming.get(key)
        old = existing.get(key)
        if isinstance(old, float) and value is None:
            old = None
        if old != value:
            changed.append(key)
    return changed


def _summarize(items: list[dict[str, Any]], errors: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(items) + len(errors),
        "new": sum(1 for item in items if item.get("_status") == "new"),
        "update": sum(1 for item in items if item.get("_status") == "update"),
        "error": len(errors),
    }


def build_preview(
    filename: str,
    content: bytes,
    *,
    default_scope: str = "global",
    default_category: str = "policy",
) -> dict[str, Any]:
    """解析上传文件并返回差异预览，不写入数据库。"""
    extension = Path(filename).suffix.lower()
    if extension not in SUPPORTED_EXTENSIONS:
        raise ValueError(
            f"不支持的文件类型 {extension or '（无扩展名）'}，"
            "请上传 .xlsx / .csv / .json / .md / .txt 文件。"
        )
    if len(content) > MAX_FILE_BYTES:
        raise ValueError("文件超过 10MB，请拆分后再上传。")

    if extension in {".md", ".txt"}:
        kind = "kb_doc"
        text = content.decode("utf-8-sig", errors="replace")
        sections = _split_markdown(text, filename)
        prefix = _file_prefix(filename)
        rows = [
            (index, {"title": title, "content": body, "doc_id": f"{prefix}_{index:03d}"})
            for index, (title, body) in enumerate(sections, start=1)
        ]
    elif extension == ".json":
        records = _read_json(content)
        kind = _detect_json_kind(records, filename)
        rows = list(enumerate(records, start=1))
    else:
        rows, headers = _read_csv(content) if extension == ".csv" else _read_xlsx(content)
        kind = _detect_tabular_kind(headers, filename)

    if len(rows) > MAX_ITEMS:
        raise ValueError(f"单次最多导入 {MAX_ITEMS} 条，请拆分文件后重试。")

    items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    if kind == "product":
        existing = {product["product_id"]: product for product in db.list_products()}
        seen: set[str] = set()
        for row_no, row in rows:
            item, error = _normalize_product(row)
            if error:
                errors.append({"row": row_no, "message": error})
                continue
            assert item is not None
            product_id = item["product_id"]
            if product_id in seen:
                errors.append({"row": row_no, "message": f"商品ID 在文件内重复：{product_id}"})
                continue
            seen.add(product_id)
            current = existing.get(product_id)
            item["_row"] = row_no
            item["_status"] = "update" if current else "new"
            item["_changed"] = (
                _changed_fields(current, item, item.get("_provided")) if current else []
            )
            items.append(item)

    elif kind == "promotion":
        existing = {promo["promo_id"]: promo for promo in db.list_promotions(active_only=False)}
        seen = set()
        for row_no, row in rows:
            item, error = _normalize_promotion(row)
            if error:
                errors.append({"row": row_no, "message": error})
                continue
            assert item is not None
            promo_id = item["promo_id"]
            if promo_id in seen:
                errors.append({"row": row_no, "message": f"活动ID 在文件内重复：{promo_id}"})
                continue
            seen.add(promo_id)
            current = existing.get(promo_id)
            item["_status"] = "update" if current else "new"
            item["_changed"] = (
                _changed_fields(current, item, item.get("_provided")) if current else []
            )
            items.append(item)

    else:
        existing = {doc["doc_id"]: doc for doc in db.list_kb_docs(active_only=False)}
        prefix = _file_prefix(filename)
        for index, (row_no, row) in enumerate(rows, start=1):
            item, error = _normalize_kb_item(
                row,
                scope=default_scope,
                category=default_category,
                doc_id=f"{prefix}_{index:03d}",
            )
            if error:
                errors.append({"row": row_no, "message": error})
                continue
            assert item is not None
            current = existing.get(item["doc_id"])
            item["_status"] = "update" if current else "new"
            item["_changed"] = (
                _changed_fields(current, item, item.get("_provided")) if current else []
            )
            items.append(item)

    return {
        "ok": True,
        "filename": filename,
        "kind": kind,
        "summary": _summarize(items, errors),
        "items": items,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# 确认导入
# ---------------------------------------------------------------------------
def _commit_products(items: list[dict[str, Any]], overwrite: bool) -> dict[str, Any]:
    added = updated = skipped = 0
    errors = []
    with db.write_transaction() as conn:
        for index, item in enumerate(items, start=1):
            row_no = item.get("_row", index)
            product_id = _to_text(item.get("product_id"))
            name = _to_text(item.get("name"))
            if not product_id or not name:
                errors.append({"row": row_no, "message": "缺少商品ID或商品名称"})
                continue
            current = db.get_product(product_id, connection=conn)
            if not overwrite and current:
                skipped += 1
                continue

            charts = item.get("size_charts")
            if charts not in (None, ""):
                try:
                    charts = _normalize_size_charts(charts)
                except ValueError as exc:
                    errors.append({"row": row_no, "message": str(exc)})
                    continue

            payload = dict(current or {})
            provided = item.get("_provided") or PRODUCT_DB_FIELDS
            for field in provided:
                if field in PRODUCT_DB_FIELDS and field in item:
                    payload[field] = item[field]
            payload["product_id"] = product_id
            payload["name"] = name
            payload["category"] = payload.get("category") or "女装"
            payload["skus"] = payload.get("skus") or []
            try:
                db.upsert_product(payload, connection=conn)
            except ValueError:
                errors.append({"row": row_no, "message": "活动价有效时间无效，请检查开始和结束时间"})
                continue
            if charts:
                db.replace_size_charts(product_id, charts, connection=conn)
            if current is None:
                added += 1
            else:
                updated += 1
    return {"imported": added + updated, "new": added, "update": updated, "skipped": skipped, "errors": errors}


def commit_import(
    kind: str,
    items: list[dict[str, Any]],
    *,
    overwrite: bool = True,
) -> dict[str, Any]:
    """把预览确认后的数据写入 SQLite。"""
    if kind not in {"product", "promotion", "kb_doc"}:
        raise ValueError("未知的导入类型")
    if kind == "product":
        return _commit_products(items, overwrite)

    imported = 0
    skipped = 0
    errors: list[dict[str, Any]] = []

    if kind == "promotion":
        existing_promos = {
            promo["promo_id"]: promo for promo in db.list_promotions(active_only=False)
        }
        for index, item in enumerate(items, start=1):
            promo_id = _to_text(item.get("promo_id"))
            title = _to_text(item.get("title"))
            if not promo_id or not title:
                errors.append({"row": index, "message": "缺少活动ID或活动名称"})
                continue
            current = existing_promos.get(promo_id)
            payload = {
                "promo_id": promo_id,
                "title": title,
                "scope": "global",
                "rule_type": "coupon",
                "threshold_amount": 0.0,
                "discount_amount": 0.0,
                "stackable": False,
                "start_time": None,
                "end_time": None,
                "description": title,
            }
            if current:
                payload.update(
                    {
                        "scope": current.get("scope") or "global",
                        "rule_type": current.get("rule_type") or "coupon",
                        "threshold_amount": current.get("threshold_amount") or 0,
                        "discount_amount": current.get("discount_amount") or 0,
                        "stackable": bool(current.get("stackable")),
                        "start_time": current.get("start_time"),
                        "end_time": current.get("end_time"),
                        "description": current.get("description") or title,
                    }
                )
            for field in item.get("_provided") or payload.keys():
                if field in payload and field in item:
                    payload[field] = item[field]
            payload["promo_id"] = promo_id
            payload["title"] = title
            payload["description"] = payload.get("description") or title
            db.upsert_promotion(payload)
            imported += 1

    else:
        incoming_ids: set[str] = set()
        for index, item in enumerate(items, start=1):
            doc_id = _to_text(item.get("doc_id"))
            title = _to_text(item.get("title"))
            content = _to_text(item.get("content"))
            if not doc_id or not title or not content:
                errors.append({"row": index, "message": "缺少 doc_id、标题或内容"})
                continue
            db.upsert_kb_doc(
                {
                    "doc_id": doc_id,
                    "scope": item.get("scope") or "global",
                    "category": item.get("category") or "policy",
                    "title": title,
                    "content": content,
                    "source_type": "upload",
                    "active": bool(item.get("active", True)),
                }
            )
            incoming_ids.add(doc_id)
            imported += 1

        # 同一文件重新上传时，清理该文件已不存在的旧切片
        prefixes = {
            doc_id.rsplit("_", 1)[0]
            for doc_id in incoming_ids
            if doc_id.startswith("upload_") and "_" in doc_id
        }
        if prefixes:
            for doc in db.list_kb_docs(active_only=False):
                doc_id = str(doc.get("doc_id") or "")
                if (
                    doc_id.startswith("upload_")
                    and doc_id.rsplit("_", 1)[0] in prefixes
                    and doc_id not in incoming_ids
                ):
                    db.delete_kb_doc(doc_id)

    return {"imported": imported, "skipped": skipped, "errors": errors}
