let currentSessionId = null;
let currentPddSop = null;
let editingBlindSessionId = null;

// --- Pinduoduo 3-Minute Reply Rate SLA Timer ---
const SLA_SECONDS = 180;
let slaRemaining = SLA_SECONDS;
let slaInterval = null;
let slaRunning = false;
let slaMetCount = 0;
let slaTotalCount = 0;

let toastTimer = null;
function showToast(msg, type = "info") {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.className = `toast ${type === "error" ? "toast-error" : type === "ok" ? "toast-ok" : ""}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
}

function formatClock(sec) {
  const safe = Math.max(0, sec);
  const m = String(Math.floor(safe / 60)).padStart(2, "0");
  const s = String(safe % 60).padStart(2, "0");
  return `${m}:${s}`;
}

function updateSlaUi() {
  const bar = document.getElementById("pddSlaBar");
  const clock = document.getElementById("slaClock");
  const status = document.getElementById("slaStatusText");
  clock.textContent = formatClock(slaRemaining);
  document.getElementById("slaMetCount").textContent = slaMetCount;
  document.getElementById("slaTotalCount").textContent = slaTotalCount;

  bar.classList.remove("sla-idle", "sla-ok", "sla-warn", "sla-danger");
  if (!slaRunning) {
    bar.classList.add("sla-idle");
    return;
  }
  if (slaRemaining <= 0) {
    bar.classList.add("sla-danger");
    status.textContent = "已超时！可能拉低拼多多 3 分钟回复率，请立即回复！";
  } else if (slaRemaining <= 30) {
    bar.classList.add("sla-danger");
    status.textContent = "高危预警（不足30秒）！可点右侧「复制应急首响」保回复率";
  } else if (slaRemaining <= 60) {
    bar.classList.add("sla-warn");
    status.textContent = "即将超时（不足1分钟），请尽快确认话术发送";
  } else {
    bar.classList.add("sla-ok");
    status.textContent = "计时中 · 处于拼多多 3 分钟安全响应区间";
  }
}

function startSlaTimer() {
  clearInterval(slaInterval);
  slaRemaining = SLA_SECONDS;
  slaRunning = true;
  updateSlaUi();
  slaInterval = setInterval(() => {
    if (slaRemaining > 0) {
      slaRemaining -= 1;
    }
    updateSlaUi();
  }, 1000);
}

function completeSlaTurn(actionLabel) {
  if (!slaRunning) return;
  clearInterval(slaInterval);
  const usedSec = SLA_SECONDS - slaRemaining;
  slaRunning = false;
  slaTotalCount += 1;
  const met = slaRemaining > 0;
  if (met) slaMetCount += 1;
  const bar = document.getElementById("pddSlaBar");
  bar.classList.remove("sla-idle", "sla-ok", "sla-warn", "sla-danger");
  bar.classList.add(met ? "sla-ok" : "sla-danger");
  document.getElementById("slaStatusText").textContent = met
    ? `✅ ${actionLabel} · 用时 ${usedSec} 秒，已达标拼多多 3 分钟回复率`
    : `⚠ ${actionLabel} · 已超出 3 分钟考核线`;
  document.getElementById("slaMetCount").textContent = slaMetCount;
  document.getElementById("slaTotalCount").textContent = slaTotalCount;
}

function resetSlaTimer() {
  clearInterval(slaInterval);
  slaRunning = false;
  slaRemaining = SLA_SECONDS;
  document.getElementById("slaStatusText").textContent = "待机中（粘贴买家消息自动开始倒计时）";
  updateSlaUi();
}

// --- Window Always-On-Top (Windows native via FastAPI) ---
let windowTopmost = false;

function renderTopmostBtn(enabled) {
  windowTopmost = Boolean(enabled);
  const btn = document.getElementById("toggleTopmostBtn");
  if (!btn) return;
  btn.classList.toggle("active", windowTopmost);
  btn.textContent = windowTopmost ? "📌 已置顶" : "📍 窗口置顶";
}

async function loadTopmostState() {
  try {
    const res = await api("/api/window/topmost");
    const btn = document.getElementById("toggleTopmostBtn");
    if (!res.supported && btn) {
      btn.classList.add("hidden");
      return;
    }
    renderTopmostBtn(res.topmost);
  } catch {
    // ignore
  }
}

async function toggleWindowTopmost() {
  const target = !windowTopmost;
  try {
    const res = await api("/api/window/topmost", {
      method: "POST",
      body: JSON.stringify({ topmost: target }),
    });
    if (!res.ok) {
      return showToast(res.detail || "未找到当前 Copilot 窗口，请确保窗口未最小化", "warn");
    }
    renderTopmostBtn(res.topmost);
    showToast(
      res.topmost ? "📌 已固定在屏幕最上方，点其他页面也不会遮挡" : "已取消窗口置顶",
      "ok"
    );
  } catch (err) {
    showToast(`置顶操作失败：${err.message}`, "error");
  }
}

// --- Companion Narrow Sidebar Mode ---
function setCompanionMode(enabled) {
  document.body.classList.toggle("companion-mode", enabled);
  const btn = document.getElementById("toggleCompanionBtn");
  btn.classList.toggle("active", enabled);
  btn.textContent = enabled ? "🖥️ 退出侧边栏" : "📌 窄屏侧边栏";
  const citeDetails = document.getElementById("citationsCollapse");
  if (citeDetails) citeDetails.open = !enabled;
}

async function api(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!resp.ok) {
    const err = await resp.text();
    throw new Error(err || `HTTP ${resp.status}`);
  }
  return resp.json();
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function parseHistoryInput(raw) {
  const lines = raw.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  return lines.map((line) => {
    if (line.startsWith("客服:") || line.startsWith("客服：")) {
      return { role: "agent", content: line.slice(3).trim() };
    }
    if (line.startsWith("买家:") || line.startsWith("买家：")) {
      return { role: "buyer", content: line.slice(3).trim() };
    }
    return { role: "buyer", content: line };
  });
}

async function copyTextToClipboard(text) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  document.body.appendChild(ta);
  ta.select();
  document.execCommand("copy");
  document.body.removeChild(ta);
}

async function loadHealth() {
  const data = await api("/api/health");
  document.getElementById("shopTitle").textContent = `${data.shop_name} · 客服 Copilot`;
  const badge = document.getElementById("modeBadge");
  badge.textContent = data.llm_enabled ? `LLM: ${data.llm_model}` : "模板降级模式";
}

let allProducts = [];
let editingProductId = null;
let uploadSelectedFile = null;
let uploadPreviewData = null;

const IMPORT_KIND_LABELS = { product: "商品", promotion: "优惠活动", kb_doc: "知识文档" };

async function loadProducts() {
  const data = await api("/api/products");
  allProducts = data.items || [];
  const select = document.getElementById("productSelect");
  const prev = select.value;
  select.innerHTML = `<option value="">（通用规则 / 未绑定具体商品）</option>`;
  allProducts.forEach((p) => {
    const opt = document.createElement("option");
    opt.value = p.product_id;
    opt.textContent = `${p.name} [${p.product_id}]`;
    select.appendChild(opt);
  });
  if (prev) select.value = prev;
  renderProductTable();
}

function renderProductTable() {
  const searchEl = document.getElementById("productSearch");
  const query = (searchEl?.value || "").trim().toLowerCase();
  const items = query
    ? allProducts.filter(
        (p) =>
          String(p.product_id).toLowerCase().includes(query) ||
          String(p.name || "").toLowerCase().includes(query)
      )
    : allProducts;

  document.getElementById("productCount").textContent = allProducts.length;
  const rows = items
    .map(
      (p) => `<tr>
        <td>${escapeHtml(p.product_id)}</td>
        <td>${escapeHtml(p.name)}</td>
        <td>${p.promo_price ?? p.price ?? "-"}</td>
        <td>${escapeHtml(p.material || "-")}</td>
        <td>${(p.size_charts || []).length}档</td>
        <td class="nowrap">
          <button class="btn small" data-edit-product="${escapeHtml(p.product_id)}">编辑</button>
          <button class="btn small danger-outline" data-delete-product="${escapeHtml(p.product_id)}">删除</button>
        </td>
      </tr>`
    )
    .join("");

  document.getElementById("productTable").innerHTML = rows
    ? `<table><thead><tr><th>ID</th><th>名称</th><th>价格</th><th>面料</th><th>尺码表</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table>`
    : `<div class="hint">${
        query ? "没有匹配的商品" : "暂无商品，请通过上方文件上传或「+ 新增商品」添加。"
      }</div>`;
}

function setFieldValue(id, value) {
  const el = document.getElementById(id);
  if (el) el.value = value ?? "";
}

function openProductEditor(productId = null) {
  const product = productId ? allProducts.find((p) => p.product_id === productId) : null;
  editingProductId = product ? product.product_id : null;

  document.getElementById("productEditorTitle").textContent = product
    ? `编辑商品：${product.name}`
    : "新增商品";
  const idEl = document.getElementById("pfProductId");
  idEl.value = product ? product.product_id : "";
  idEl.disabled = Boolean(product);

  setFieldValue("pfName", product?.name);
  setFieldValue("pfCategory", product?.category);
  setFieldValue("pfPrice", product?.price);
  setFieldValue("pfPromoPrice", product?.promo_price);
  setFieldValue("pfMaterial", product?.material);
  setFieldValue("pfFitType", product?.fit_type);
  setFieldValue("pfElasticity", product?.elasticity);
  setFieldValue("pfThickness", product?.thickness);
  setFieldValue("pfCareGuide", product?.care_guide);
  setFieldValue("pfShipFrom", product?.ship_from);
  setFieldValue("pfShipTime", product?.ship_time);
  setFieldValue("pfSkus", (product?.skus || []).join(", "));
  document.getElementById("pfReturn").checked = product
    ? Boolean(product.support_7d_return)
    : true;
  document.getElementById("pfInsurance").checked = product
    ? Boolean(product.has_freight_insurance)
    : true;
  document.getElementById("pfSizeCharts").value =
    product && (product.size_charts || []).length
      ? JSON.stringify(product.size_charts, null, 2)
      : "";
  document.getElementById("productEditorMsg").textContent = "";

  const editor = document.getElementById("productEditor");
  editor.classList.remove("hidden");
  editor.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function closeProductEditor() {
  editingProductId = null;
  document.getElementById("productEditor").classList.add("hidden");
}

function parsePriceField(id) {
  const raw = document.getElementById(id).value.trim();
  if (!raw) return null;
  const parsed = Number(raw.replace(/[^\d.-]/g, ""));
  if (!Number.isFinite(parsed)) {
    throw new Error("价格必须是数字");
  }
  return parsed;
}

async function saveProduct() {
  const productId = document.getElementById("pfProductId").value.trim();
  const name = document.getElementById("pfName").value.trim();
  if (!productId || !name) {
    return showToast("商品ID和商品名称必填", "error");
  }

  let charts = [];
  const rawCharts = document.getElementById("pfSizeCharts").value.trim();
  if (rawCharts) {
    try {
      charts = JSON.parse(rawCharts);
      if (!Array.isArray(charts)) throw new Error();
    } catch {
      return showToast("尺码表必须是合法的 JSON 数组", "error");
    }
  }

  let payload;
  try {
    payload = {
      product_id: productId,
      name,
      category: document.getElementById("pfCategory").value.trim() || "女装",
      price: parsePriceField("pfPrice"),
      promo_price: parsePriceField("pfPromoPrice"),
      material: document.getElementById("pfMaterial").value.trim() || null,
      fit_type: document.getElementById("pfFitType").value.trim() || null,
      elasticity: document.getElementById("pfElasticity").value.trim() || null,
      thickness: document.getElementById("pfThickness").value.trim() || null,
      care_guide: document.getElementById("pfCareGuide").value.trim() || null,
      ship_from: document.getElementById("pfShipFrom").value.trim() || null,
      ship_time: document.getElementById("pfShipTime").value.trim() || null,
      support_7d_return: document.getElementById("pfReturn").checked,
      has_freight_insurance: document.getElementById("pfInsurance").checked,
      skus: document
        .getElementById("pfSkus")
        .value.split(/[,，、;；]+/)
        .map((item) => item.trim())
        .filter(Boolean),
      size_charts: charts,
    };
  } catch (err) {
    return showToast(err.message, "error");
  }

  try {
    await api("/api/products", { method: "POST", body: JSON.stringify(payload) });
    showToast(editingProductId ? "商品已更新" : "商品已新增", "ok");
    closeProductEditor();
    await loadProducts();
  } catch (err) {
    showToast(`保存失败：${err.message}`, "error");
  }
}

async function deleteProduct(productId) {
  const product = allProducts.find((p) => p.product_id === productId);
  const label = product ? `${product.name} [${productId}]` : productId;
  if (!window.confirm(`确认删除商品「${label}」及其尺码表？\n该操作不可撤销。`)) {
    return;
  }
  try {
    await api(`/api/products/${encodeURIComponent(productId)}`, { method: "DELETE" });
    if (editingProductId === productId) closeProductEditor();
    await loadProducts();
    showToast("商品已删除", "ok");
  } catch (err) {
    showToast(`删除失败：${err.message}`, "error");
  }
}

async function loadPromotions() {
  const tableEl = document.getElementById("promoTable");
  if (!tableEl) return;
  try {
    const data = await api("/api/promotions?active_only=false");
    const items = data.items || [];
    document.getElementById("promoCount").textContent = items.length;
    const rows = items
      .map((p) => {
        const threshold = p.threshold_amount ? `满${p.threshold_amount}` : "";
        const discount = p.discount_amount ? `减${p.discount_amount}` : "";
        const rule = [threshold, discount].filter(Boolean).join(" ") || p.rule_type || "-";
        const validity =
          p.start_time || p.end_time
            ? `${p.start_time || "不限"} ~ ${p.end_time || "不限"}`
            : "长期有效";
        return `<tr>
          <td>${escapeHtml(p.promo_id)}</td>
          <td>${escapeHtml(p.title)}</td>
          <td>${escapeHtml(p.scope || "global")}</td>
          <td>${escapeHtml(rule)}</td>
          <td>${escapeHtml(validity)}</td>
        </tr>`;
      })
      .join("");
    tableEl.innerHTML = rows
      ? `<table><thead><tr><th>活动ID</th><th>名称</th><th>作用域</th><th>优惠</th><th>有效期</th></tr></thead><tbody>${rows}</tbody></table>`
      : `<div class="hint">暂无优惠活动，可上传 Excel/CSV/JSON 导入。</div>`;
  } catch (err) {
    tableEl.innerHTML = `<div class="hint">读取失败：${escapeHtml(err.message)}</div>`;
  }
}

function formatFileSize(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(2)} MB`;
}

function setUploadFile(file) {
  uploadSelectedFile = file || null;
  uploadPreviewData = null;
  document.getElementById("uploadPreview").innerHTML = "";
  document.getElementById("uploadPreview").classList.add("hidden");
  document.getElementById("commitUploadBtn").classList.add("hidden");
  document.getElementById("uploadMsg").textContent = "";
  document.getElementById("uploadFileName").textContent = file
    ? `${file.name}（${formatFileSize(file.size)}）`
    : "点击选择文件，或把文件拖拽到这里";
  document.getElementById("previewUploadBtn").disabled = !file;
}

function resetUpload() {
  uploadSelectedFile = null;
  uploadPreviewData = null;
  const input = document.getElementById("uploadFile");
  if (input) input.value = "";
  document.getElementById("uploadPreview").innerHTML = "";
  document.getElementById("uploadPreview").classList.add("hidden");
  document.getElementById("commitUploadBtn").classList.add("hidden");
  document.getElementById("uploadMsg").textContent = "";
  document.getElementById("uploadFileName").textContent = "点击选择文件，或把文件拖拽到这里";
  document.getElementById("previewUploadBtn").disabled = false;
}

async function readJsonResponse(resp) {
  const text = await resp.text();
  let data = null;
  try {
    data = JSON.parse(text);
  } catch {
    data = null;
  }
  if (!resp.ok) {
    const detail = data?.detail
      ? typeof data.detail === "string"
        ? data.detail
        : JSON.stringify(data.detail)
      : "";
    throw new Error(detail || text || `HTTP ${resp.status}`);
  }
  return data;
}

function statusBadge(status) {
  return status === "update"
    ? `<span class="status-badge update">更新</span>`
    : `<span class="status-badge new">新增</span>`;
}

function renderUploadPreview(data) {
  const box = document.getElementById("uploadPreview");
  const summary = data.summary || {};
  const items = data.items || [];
  const errors = data.errors || [];

  let html = `<div class="summary-chips">
    <span class="summary-chip">类型：${escapeHtml(IMPORT_KIND_LABELS[data.kind] || data.kind)}</span>
    <span class="summary-chip">共 ${summary.total || 0} 条</span>
    <span class="summary-chip ok">新增 ${summary.new || 0}</span>
    <span class="summary-chip info">更新 ${summary.update || 0}</span>
    <span class="summary-chip warn">错误 ${summary.error || 0}</span>
  </div>`;

  if (errors.length) {
    html += `<div class="preview-errors"><strong>以下行不会导入：</strong><ul>${errors
      .slice(0, 10)
      .map((item) => `<li>第 ${item.row} 行：${escapeHtml(item.message)}</li>`)
      .join("")}${
      errors.length > 10 ? `<li>…… 另有 ${errors.length - 10} 条错误</li>` : ""
    }</ul></div>`;
  }

  const shown = items.slice(0, 20);
  if (shown.length && data.kind === "product") {
    html += `<div class="table-wrap preview-table"><table><thead><tr><th>状态</th><th>商品ID</th><th>名称</th><th>价格</th><th>变更字段</th></tr></thead><tbody>${shown
      .map(
        (row) => `<tr>
          <td>${statusBadge(row._status)}</td>
          <td>${escapeHtml(row.product_id)}</td>
          <td>${escapeHtml(row.name)}</td>
          <td>${row.promo_price ?? row.price ?? "-"}</td>
          <td>${escapeHtml((row._changed || []).join("、") || "-")}</td>
        </tr>`
      )
      .join("")}</tbody></table></div>`;
  } else if (shown.length && data.kind === "promotion") {
    html += `<div class="table-wrap preview-table"><table><thead><tr><th>状态</th><th>活动ID</th><th>名称</th><th>作用域</th><th>有效期</th></tr></thead><tbody>${shown
      .map(
        (row) => `<tr>
          <td>${statusBadge(row._status)}</td>
          <td>${escapeHtml(row.promo_id)}</td>
          <td>${escapeHtml(row.title)}</td>
          <td>${escapeHtml(row.scope || "global")}</td>
          <td>${escapeHtml(
            `${row.start_time || "不限"} ~ ${row.end_time || "不限"}`
          )}</td>
        </tr>`
      )
      .join("")}</tbody></table></div>`;
  } else if (shown.length) {
    html += `<div class="table-wrap preview-table"><table><thead><tr><th>状态</th><th>标题 / 触发词</th><th>分类</th><th>作用域</th><th>内容摘要</th></tr></thead><tbody>${shown
      .map(
        (row) => `<tr>
          <td>${statusBadge(row._status)}</td>
          <td>${escapeHtml(row.title)}</td>
          <td>${escapeHtml(row.category || "-")}</td>
          <td>${escapeHtml(row.scope || "global")}</td>
          <td>${escapeHtml(String(row.content || "").slice(0, 60))}</td>
        </tr>`
      )
      .join("")}</tbody></table></div>`;
  }

  if (items.length > shown.length) {
    html += `<div class="hint mt-8">仅展示前 20 条，确认导入时会写入全部 ${items.length} 条。</div>`;
  }

  box.innerHTML = html;
  box.classList.remove("hidden");
}

async function previewUpload() {
  if (!uploadSelectedFile) {
    return showToast("请先选择要上传的文件", "error");
  }
  const btn = document.getElementById("previewUploadBtn");
  const oldText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "解析中...";
  try {
    const form = new FormData();
    form.append("file", uploadSelectedFile);
    form.append(
      "default_scope",
      document.getElementById("uploadDocScope").value.trim() || "global"
    );
    form.append(
      "default_category",
      document.getElementById("uploadDocCategory").value || "policy"
    );
    const resp = await fetch("/api/import/preview", { method: "POST", body: form });
    const data = await readJsonResponse(resp);
    uploadPreviewData = data;
    renderUploadPreview(data);
    document.getElementById("uploadMsg").textContent = `已解析：${data.filename} · ${
      IMPORT_KIND_LABELS[data.kind] || data.kind
    }`;
    document
      .getElementById("commitUploadBtn")
      .classList.toggle("hidden", !(data.items || []).length);
  } catch (err) {
    uploadPreviewData = null;
    showToast(`解析失败：${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = oldText;
  }
}

async function commitUpload() {
  if (!uploadPreviewData) {
    return showToast("请先解析并预览文件", "error");
  }
  const btn = document.getElementById("commitUploadBtn");
  const oldText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "导入中...";
  try {
    const res = await api("/api/import/commit", {
      method: "POST",
      body: JSON.stringify({
        kind: uploadPreviewData.kind,
        items: uploadPreviewData.items,
      }),
    });
    const errorCount = (res.errors || []).length;
    const message = `导入完成：成功 ${res.imported} 条${
      res.skipped ? `，跳过 ${res.skipped} 条` : ""
    }${errorCount ? `，失败 ${errorCount} 条` : ""}`;
    document.getElementById("uploadMsg").textContent = message;
    showToast(message, errorCount ? "error" : "ok");
    uploadPreviewData = null;
    document.getElementById("uploadPreview").classList.add("hidden");
    btn.classList.add("hidden");
    await Promise.all([loadProducts(), loadKbDocs(), loadPromotions()]);
  } catch (err) {
    showToast(`导入失败：${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = oldText;
  }
}


async function loadKbDocs() {
  const data = await api("/api/kb");
  document.getElementById("kbCount").textContent = data.items.length;
  const rows = data.items
    .map((d) => {
      const catLabel =
        d.category === "custom_reply"
          ? "⭐ 自定义回复"
          : d.category === "qa"
          ? "问答参考"
          : d.category;
      return `<tr>
        <td>${escapeHtml(d.scope)}</td>
        <td>${escapeHtml(catLabel)}</td>
        <td>${escapeHtml(d.title)}</td>
        <td>${escapeHtml(d.content.slice(0, 48))}${d.content.length > 48 ? "..." : ""}</td>
        <td><button class="btn small del-kb-btn" data-id="${escapeHtml(d.doc_id)}">删除</button></td>
      </tr>`;
    })
    .join("");
  document.getElementById("kbTable").innerHTML = rows
    ? `<table><thead><tr><th>作用域</th><th>类型</th><th>触发词/标题</th><th>回复/摘要</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table>`
    : `<div class="hint">暂无知识文档。</div>`;

  document.querySelectorAll(".del-kb-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const docId = btn.dataset.id;
      await api(`/api/kb/${encodeURIComponent(docId)}`, { method: "DELETE" });
      showToast("已删除该知识/自定义回复", "ok");
      loadKbDocs();
    });
  });
}

async function loadRecentSessions() {
  const data = await api("/api/sessions?limit=15");
  const ul = document.getElementById("recentSessionsList");
  ul.innerHTML = data.items
    .map(
      (s) => `<li>
        <strong>[${escapeHtml(s.intent)}]</strong> ${escapeHtml(s.buyer_message.slice(0, 32))}
        <span class="hint">(${escapeHtml(s.adopt_status)} · ${s.latency_ms}ms)</span>
      </li>`
    )
    .join("");
}

function renderAssistResult(res) {
  currentSessionId = res.session_id;
  currentPddSop = res.pdd_sop || null;
  document.getElementById("emptyResult").classList.add("hidden");
  document.getElementById("resultPanel").classList.remove("hidden");

  const handoffEl = document.getElementById("handoffBanner");
  if (res.handoff_suggested) {
    handoffEl.textContent = `⚠ 建议人工接管 / 复核：${res.handoff_reason || "请人工确认后发送"}`;
    handoffEl.classList.remove("hidden");
  } else {
    handoffEl.classList.add("hidden");
  }

  const sopEl = document.getElementById("pddSopBox");
  if (res.pdd_sop) {
    const stepsHtml = (res.pdd_sop.steps || []).map((s) => `<li>${escapeHtml(s)}</li>`).join("");
    sopEl.className = `sop-box ${res.pdd_sop.level === "critical" ? "critical" : ""}`;
    sopEl.innerHTML = `
      <div class="sop-title">
        <span>🛡️ ${escapeHtml(res.pdd_sop.scenario)}</span>
        <button id="useSopReplyBtn" class="btn small">填入安全话术</button>
      </div>
      <ol class="sop-steps">${stepsHtml}</ol>
    `;
    document.getElementById("useSopReplyBtn").addEventListener("click", () => {
      document.getElementById("replyDraft").value = res.pdd_sop.safe_reply;
      document.getElementById("guardrailBox").classList.add("hidden");
      showToast("已填入拼多多合规安全话术", "ok");
    });
  } else {
    sopEl.classList.add("hidden");
  }

  document.getElementById("resIntent").textContent = res.intent;
  document.getElementById("resConfidence").textContent = res.confidence;
  document.getElementById("resLatency").textContent = res.latency_ms;
  document.getElementById("resMode").textContent = res.mode;
  document.getElementById("resRewritten").textContent = `检索改写：${res.rewritten_query}`;

  const autoProductEl = document.getElementById("resAutoProduct");
  if (res.auto_matched && res.product_name) {
    autoProductEl.textContent = `自动识别商品：${res.product_name}`;
    autoProductEl.classList.remove("hidden");
    const select = document.getElementById("productSelect");
    if (
      res.product_id &&
      Array.from(select.options).some((opt) => opt.value === res.product_id)
    ) {
      select.value = res.product_id;
    }
  } else {
    autoProductEl.classList.add("hidden");
  }

  const sizeEl = document.getElementById("sizeRecoBox");
  if (res.size_reco) {
    const sr = res.size_reco;
    sizeEl.innerHTML =
      sr.status === "matched"
        ? `<strong>尺码推荐：${escapeHtml(sr.recommended_size)} 码</strong>（${escapeHtml(sr.reason)}）`
        : `<strong>尺码提示：</strong>${escapeHtml(sr.reason)}`;
    sizeEl.classList.remove("hidden");
  } else {
    sizeEl.classList.add("hidden");
  }

  const guardEl = document.getElementById("guardrailBox");
  if (res.guardrail_hits && res.guardrail_hits.length > 0) {
    guardEl.textContent = `🚫 拼多多合规拦截：命中风险词（${res.guardrail_hits.join("，")}），请修改后再复制发送！`;
    guardEl.classList.remove("hidden");
  } else {
    guardEl.classList.add("hidden");
  }

  document.getElementById("replyDraft").value = res.reply;

  const citeList = document.getElementById("citationsList");
  citeList.innerHTML = (res.citations || []).length
    ? res.citations
        .map(
          (c) => `<div class="citation-item">
            <div class="citation-title">[${escapeHtml(c.scope)}] ${escapeHtml(c.title)} (score: ${c.score})</div>
            <div>${escapeHtml(c.content)}</div>
          </div>`
        )
        .join("")
    : `<div class="hint">未命中知识库切片。</div>`;
}

async function generateAssistReply() {
  const buyerMessage = document.getElementById("buyerMessage").value.trim();
  if (!buyerMessage) {
    showToast("请先输入或粘贴拼多多买家提问", "error");
    return;
  }
  if (!slaRunning) startSlaTimer();

  const btn = document.getElementById("generateBtn");
  const prevText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "生成中...";
  try {
    const history = parseHistoryInput(document.getElementById("historyInput").value);
    const res = await api("/api/assist", {
      method: "POST",
      body: JSON.stringify({
        buyer_message: buyerMessage,
        product_id: document.getElementById("productSelect").value || null,
        history,
        retrieval_mode: document.getElementById("retrievalMode").value,
      }),
    });
    renderAssistResult(res);
    loadRecentSessions();
  } catch (err) {
    showToast(`生成失败：${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = prevText;
  }
}

async function pasteFromClipboardAndGenerate() {
  try {
    if (!navigator.clipboard?.readText) {
      showToast("浏览器暂不支持直接读取剪贴板，请在输入框按 Ctrl+V 粘贴", "error");
      return;
    }
    const text = (await navigator.clipboard.readText()).trim();
    if (!text) {
      showToast("剪贴板为空，请先在拼多多客服窗口复制买家提问", "error");
      return;
    }
    document.getElementById("buyerMessage").value = text;
    startSlaTimer();
    await generateAssistReply();
  } catch {
    showToast("未授予剪贴板读取权限，请直接点输入框按 Ctrl+V 粘贴", "error");
  }
}

async function checkDraftBeforeCopy(text) {
  const res = await api("/api/guardrail-check", {
    method: "POST",
    body: JSON.stringify({ text }),
  });
  const guardEl = document.getElementById("guardrailBox");
  if (!res.passed) {
    const labels = res.hits.map((h) => `${h.label}:${h.matched}`).join("，");
    guardEl.textContent = `🚫 发送前拦截！草稿包含拼多多高危/违禁词（${labels}），已阻止复制，请删改后再发送！`;
    guardEl.classList.remove("hidden");
    showToast(`拦截到违禁词：${labels}`, "error");
    return false;
  }
  guardEl.classList.add("hidden");
  return true;
}

async function loadAnalytics() {
  const data = await api("/api/analytics");
  document.getElementById("kpiTotal").textContent = data.total_sessions;
  document.getElementById("kpiDirectAdopt").textContent = `${(data.direct_adopt_rate * 100).toFixed(1)}%`;
  document.getElementById("kpiUsableAdopt").textContent = `${(data.usable_adopt_rate * 100).toFixed(1)}%`;
  document.getElementById("kpiHandoff").textContent = `${(data.handoff_rate * 100).toFixed(1)}%`;
  document.getElementById("kpiLatency").textContent = `${data.avg_latency_ms} ms`;

  const maxIntent = Math.max(...(data.intent_distribution || []).map((i) => i.count), 1);
  document.getElementById("intentChart").innerHTML = (data.intent_distribution || [])
    .map(
      (i) => `<div class="bar-row">
        <div>${escapeHtml(i.intent)}：${i.count}</div>
        <div class="bar-track"><div class="bar-fill" style="width:${(i.count / maxIntent) * 100}%"></div></div>
      </div>`
    )
    .join("") || `<div class="hint">暂无会话统计数据</div>`;

  const blindItems = data.blind_spots || [];
  const blindRows = blindItems
    .map(
      (b, idx) => `<tr>
        <td>${escapeHtml(b.created_at)}</td>
        <td>${escapeHtml(b.product_name || "-")}</td>
        <td>${escapeHtml(b.buyer_message)}</td>
        <td>${escapeHtml(b.adopt_status)}</td>
        <td>${escapeHtml(b.handoff_reason || "-")}</td>
        <td><button class="btn small warn-btn bs-custom-btn" data-idx="${idx}">✏️ 自定义回复</button></td>
      </tr>`
    )
    .join("");
  document.getElementById("blindSpotsList").innerHTML = blindRows
    ? `<table><thead><tr><th>时间</th><th>商品</th><th>买家提问</th><th>采纳状态</th><th>预警原因</th><th>操作</th></tr></thead><tbody>${blindRows}</tbody></table>`
    : `<div class="hint">暂无知识盲区记录</div>`;

  document.querySelectorAll(".bs-custom-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const b = blindItems[Number(btn.dataset.idx)];
      if (!b) return;
      editingBlindSessionId = b.id;
      document.getElementById("bsTriggerInput").value = b.buyer_message || "";
      document.getElementById("bsScopeInput").value = "global";
      document.getElementById("bsReplyInput").value = b.final_reply || "";
      document.getElementById("blindSpotEditor").classList.remove("hidden");
      document.getElementById("bsReplyInput").focus();
    });
  });

  const fbRows = (data.low_feedback || [])
    .map(
      (f) => `<tr>
        <td>${f.rating}分</td>
        <td>${escapeHtml(f.buyer_message || "-")}</td>
        <td>${escapeHtml(f.note || "-")}</td>
      </tr>`
    )
    .join("");
  document.getElementById("lowFeedbackList").innerHTML = fbRows
    ? `<table><thead><tr><th>评分</th><th>原问题</th><th>备注归因</th></tr></thead><tbody>${fbRows}</tbody></table>`
    : `<div class="hint">暂无低分差评记录</div>`;
}

// --- PDD Live Bridge & Human Handoff Alerts ---
let liveTimer = null;
let handoffPollTimer = null;
let latestBridgeState = {};
const seenHandoffTokens = new Set();
let handoffInitialized = false;

function playHandoffChime() {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    [880, 1174.66].forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = freq;
      const t = ctx.currentTime + idx * 0.16;
      gain.gain.setValueAtTime(0.001, t);
      gain.gain.exponentialRampToValueAtTime(0.18, t + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, t + 0.22);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(t);
      osc.stop(t + 0.24);
    });
  } catch {
    // 浏览器未交互前可能禁止自动播放，忽略即可
  }
}

function sendDesktopNotify(title, body) {
  try {
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    new Notification(title, { body });
  } catch {
    // ignore
  }
}

function buildHandoffRowHtml(c) {
  const name = escapeHtml(c.conv_title || c.conv_key || "未知买家");
  const reason = escapeHtml(c.handoff_reason || "人工接管中");
  const at = escapeHtml(String(c.handoff_at || c.updated_at || "").replace("T", " "));
  const keyAttr = escapeHtml(c.conv_key || "");
  return `<div class="handoff-row">
    <div class="handoff-row-info">
      <strong>${name} · ${reason}</strong>
      <span class="handoff-row-meta">${keyAttr}${at ? ` · ${at}` : ""}</span>
    </div>
    <button class="btn small btn-ai-takeover" data-ai-takeover="${keyAttr}">🤖 交回 AI 托管</button>
  </div>`;
}

function renderHandoffUI(handoffConvs, bridge) {
  latestBridgeState = bridge || {};
  const list = Array.isArray(handoffConvs) ? handoffConvs : [];

  // 更新顶部「实时接待」标签上的提醒数量
  const liveTabBtn = document.querySelector('.tab-btn[data-tab="live"]');
  if (liveTabBtn) {
    liveTabBtn.textContent = list.length ? `实时接待 (${list.length})` : "实时接待";
  }

  // 检测是否有新的人工接待请求 -> 发提示音 + 桌面弹窗
  let hasNew = false;
  let newest = null;
  for (const c of list) {
    const token = `${c.conv_key}|${c.handoff_at || c.human_takeover_until || ""}`;
    if (!seenHandoffTokens.has(token)) {
      seenHandoffTokens.add(token);
      if (handoffInitialized) {
        hasNew = true;
        newest = c;
      }
    }
  }
  handoffInitialized = true;

  if (hasNew && newest) {
    playHandoffChime();
    const who = newest.conv_title || newest.conv_key;
    const reason = newest.handoff_reason || "买家请求人工接待";
    sendDesktopNotify("🔔 拼多多客服需要人工接待", `${who}：${reason}`);
    showToast(`🔔 需要人工接待：${who}（${reason}）`, "warn");
  }

  // 1) 全局顶部红框提醒条（任意标签页可见）
  const bar = document.getElementById("handoffAlertBar");
  const titleEl = document.getElementById("handoffAlertTitle");
  const listEl = document.getElementById("handoffAlertList");
  const notifyBtn = document.getElementById("enableNotifyBtn");
  if (notifyBtn) {
    const canAsk = "Notification" in window && Notification.permission === "default";
    notifyBtn.classList.toggle("hidden", !canAsk);
  }
  if (bar && listEl) {
    if (!list.length) {
      bar.classList.add("hidden");
      listEl.innerHTML = "";
    } else {
      bar.classList.remove("hidden");
      if (titleEl) titleEl.textContent = `🔔 有 ${list.length} 个会话需要人工接待（完成后请点「AI托管」恢复自动回复）`;
      listEl.innerHTML = list.map(buildHandoffRowHtml).join("");
    }
  }

  // 2) 「实时接待」页里的托管控制区
  const box = document.getElementById("liveHandoffBox");
  if (box) {
    if (!list.length) {
      box.innerHTML = `<div class="handoff-ok-box">✅ 当前所有会话均由 AI 自动托管中。有买家发送「转人工」时会立刻声音 + 弹窗提醒。</div>`;
    } else {
      box.innerHTML = `<div class="handoff-alert-list">${list.map(buildHandoffRowHtml).join("")}</div>`;
    }
  }
}

async function resumeAiTakeover(convKey) {
  if (!convKey) return;
  try {
    const res = await api("/api/pdd/handoff/ai-takeover", {
      method: "POST",
      body: JSON.stringify({ conv_key: convKey }),
    });
    renderHandoffUI(res.handoff_convs || [], latestBridgeState);
    showToast("🤖 已交回 AI 托管！该买家后续消息将由 AI 继续自动回复", "ok");
    if (document.getElementById("tab-live")?.classList.contains("active")) {
      loadLive();
    }
  } catch (err) {
    showToast(`交回 AI 托管失败：${err.message}`, "error");
  }
}

async function manualTakeoverCurrent() {
  const cur = latestBridgeState?.current_conv;
  if (!cur || !cur.key) {
    return showToast("当前未检测到打开的买家会话，请先在专用 Edge 中点开一个买家会话", "warn");
  }
  try {
    const res = await api("/api/pdd/handoff/human-takeover", {
      method: "POST",
      body: JSON.stringify({
        conv_key: cur.key,
        conv_title: cur.title || "",
        reason: "人工主动接管",
      }),
    });
    renderHandoffUI(res.handoff_convs || [], latestBridgeState);
    showToast(`✋ 已人工接管会话「${cur.title || cur.key}」，接待完成后点击「AI托管」即可恢复`, "ok");
  } catch (err) {
    showToast(`人工接管失败：${err.message}`, "error");
  }
}

async function pollHandoffAlerts() {
  try {
    const status = await api("/api/pdd/status");
    renderHandoffUI(status.handoff_convs || [], status.bridge || {});
  } catch {
    // 静默重试
  }
}

function startGlobalHandoffPolling() {
  if (handoffPollTimer) clearInterval(handoffPollTimer);
  pollHandoffAlerts();
  handoffPollTimer = setInterval(pollHandoffAlerts, 5000);
}

function bridgeStatusLabel(bridge, online) {
  const status = bridge?.status;
  const map = {
    running: "运行中",
    stopped: "已停止",
    disconnected: "连接断开",
    kicked_offline: "⚠ 账号在别处登录（已下线）",
    network_offline: "⚠ 网络断开（尝试重连）",
    login_timeout: "等待登录超时",
  };
  if (map[status]) return map[status];
  return online ? "运行中" : "未启动";
}

function renderLiveOutbox(items) {
  const wrap = document.getElementById("liveOutbox");
  if (!items.length) {
    wrap.innerHTML = `<div class="hint">暂无待确认回复。买家新消息会实时出现在这里。</div>`;
    return;
  }
  const rows = items
    .map((item) => {
      const reply = String(item.reply || "").trim();
      const canSend = Boolean(reply);
      return `<tr>
        <td>${escapeHtml(String(item.created_at || "").replace("T", " "))}</td>
        <td>${escapeHtml(item.conv_title || "-")}</td>
        <td>${escapeHtml(item.buyer_message || "")}</td>
        <td>${escapeHtml(reply || "（需人工撰写）")}</td>
        <td>${escapeHtml(item.intent || "-")} · ${item.confidence == null ? "—" : Number(item.confidence).toFixed(2)}</td>
        <td class="nowrap">
          <button class="btn small pdd-primary" data-action="send" data-id="${item.id}" ${canSend ? "" : "disabled"}>发送</button>
          <button class="btn small" data-action="skip" data-id="${item.id}">忽略</button>
        </td>
      </tr>`;
    })
    .join("");
  wrap.innerHTML = `<table><thead><tr><th>时间</th><th>会话</th><th>买家问题</th><th>建议回复</th><th>意图·置信度</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table>`;
}

function renderLiveEvents(items) {
  const wrap = document.getElementById("liveEvents");
  if (!items.length) {
    wrap.innerHTML = `<div class="hint">尚未抓取到消息，请确认 bridge 已启动且 Edge 停留在客服工作台。</div>`;
    return;
  }
  const dirLabel = { in: "买家", out: "客服", unknown: "未知" };
  const rows = items
    .map(
      (item) => `<tr>
        <td>${escapeHtml(String(item.created_at || "").replace("T", " "))}</td>
        <td>${escapeHtml(item.conv_title || "-")}</td>
        <td>${escapeHtml(dirLabel[item.direction] || item.direction || "-")}</td>
        <td>${escapeHtml(item.text || "")}</td>
      </tr>`
    )
    .join("");
  wrap.innerHTML = `<table><thead><tr><th>时间</th><th>会话</th><th>方向</th><th>内容</th></tr></thead><tbody>${rows}</tbody></table>`;
}

async function loadLive() {
  try {
    const [status, outbox, events] = await Promise.all([
      api("/api/pdd/status"),
      api("/api/pdd/outbox?status=pending&limit=20"),
      api("/api/pdd/events?limit=20"),
    ]);
    const bridge = status.bridge || {};
    document.getElementById("liveBridgeStatus").textContent = bridgeStatusLabel(
      bridge,
      status.bridge_online
    );
    document.getElementById("liveConv").textContent = bridge.current_conv?.title || "--";
    const autoSendOn =
      typeof bridge.auto_send === "boolean" ? bridge.auto_send : Boolean(status.config?.auto_send);
    document.getElementById("liveAutoSend").textContent = autoSendOn
      ? "开启（白名单）"
      : "关闭（人工确认）";
    document.getElementById("livePendingCount").textContent =
      (status.outbox?.pending || 0) + (status.outbox?.needs_human || 0);
    document.getElementById("liveSentCount").textContent = status.outbox?.sent || 0;
    renderHandoffUI(status.handoff_convs || [], bridge);
    renderLiveOutbox(outbox.items || []);
    renderLiveEvents(events.items || []);
  } catch (err) {
    document.getElementById("liveBridgeStatus").textContent = "读取失败";
    document.getElementById("liveOutbox").innerHTML = `<div class="hint">无法读取 /api/pdd/status：${escapeHtml(
      err.message
    )}</div>`;
  }
}

function stopLivePolling() {
  if (liveTimer) {
    clearInterval(liveTimer);
    liveTimer = null;
  }
}

function startLivePolling() {
  stopLivePolling();
  const toggle = document.getElementById("liveAutoRefresh");
  if (toggle && toggle.checked) {
    liveTimer = setInterval(loadLive, 5000);
  }
}

async function actOnOutbox(id, action) {
  try {
    const res = await api(`/api/pdd/outbox/${id}/${action}`, { method: "POST" });
    showToast(
      res.bridge_online
        ? "命令已下发，bridge 将在 1 秒内执行"
        : "命令已排队：请先启动 bridge 进程",
      "ok"
    );
    setTimeout(loadLive, 1200);
  } catch (err) {
    showToast(`操作失败：${err.message}`, "error");
  }
}

function setupTabs() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
      if (btn.dataset.tab === "analytics") loadAnalytics();
      if (btn.dataset.tab === "kb") {
        loadProducts();
        loadKbDocs();
        loadPromotions();
      }
      if (btn.dataset.tab === "live") {
        loadLive();
        startLivePolling();
      } else {
        stopLivePolling();
      }
    });
  });
}

// --- Event Bindings ---
document.getElementById("toggleTopmostBtn")?.addEventListener("click", toggleWindowTopmost);
window.addEventListener("blur", () => {
  // Edge 窗口失焦时会撤销外部设置的 TOPMOST，立刻通知后端补钉一次
  if (windowTopmost) {
    fetch("/api/window/topmost", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ topmost: true }),
      keepalive: true,
    }).catch(() => {});
  }
});
document.getElementById("toggleCompanionBtn").addEventListener("click", () => {
  setCompanionMode(!document.body.classList.contains("companion-mode"));
});

document.getElementById("popupCompanionBtn").addEventListener("click", () => {
  window.open(
    `${window.location.origin}/?companion=1&v=${Date.now()}`,
    "pdd_copilot_sidebar",
    "width=450,height=860,resizable=yes,scrollbars=yes"
  );
});

document.getElementById("slaStartBtn").addEventListener("click", startSlaTimer);
document.getElementById("slaResetBtn").addEventListener("click", resetSlaTimer);
document.getElementById("slaQuickReplyBtn").addEventListener("click", async () => {
  const quickMsg = "亲您好，已经收到您的消息，正在马上为您核实，请稍等片刻哦～";
  await copyTextToClipboard(quickMsg).catch(() => {});
  completeSlaTurn("应急首响已复制");
  showToast("已复制应急首响话术，请切回拼多多 Ctrl+V 发送保 3 分钟回复率！", "ok");
});

document.getElementById("pasteAndGenBtn").addEventListener("click", pasteFromClipboardAndGenerate);
document.getElementById("clearInputBtn").addEventListener("click", () => {
  document.getElementById("buyerMessage").value = "";
  document.getElementById("buyerMessage").focus();
});

document.getElementById("buyerMessage").addEventListener("paste", () => {
  if (!slaRunning) startSlaTimer();
});

document.getElementById("buyerMessage").addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    generateAssistReply();
  }
});

document.addEventListener("keydown", (e) => {
  if (e.altKey && (e.key === "v" || e.key === "V")) {
    e.preventDefault();
    pasteFromClipboardAndGenerate();
  }
});

document.querySelectorAll(".chip-btn").forEach((chip) => {
  chip.addEventListener("click", () => {
    const pid = chip.dataset.pid || "";
    const msg = chip.dataset.msg || "";
    if (pid) document.getElementById("productSelect").value = pid;
    document.getElementById("buyerMessage").value = msg;
    startSlaTimer();
    generateAssistReply();
  });
});

document.getElementById("generateBtn").addEventListener("click", generateAssistReply);

document.getElementById("copyAdoptBtn").addEventListener("click", async () => {
  if (!currentSessionId) return;
  const text = document.getElementById("replyDraft").value.trim();
  if (!text) return showToast("话术草稿不能为空", "error");

  const safe = await checkDraftBeforeCopy(text);
  if (!safe) return;

  await copyTextToClipboard(text).catch(() => {});
  await api(`/api/sessions/${currentSessionId}/adopt`, {
    method: "POST",
    body: JSON.stringify({ adopt_status: "adopted", final_reply: text }),
  });
  completeSlaTurn("话术已复制采纳");
  loadRecentSessions();
  showToast("✅ 已通过拼多多红线校验并复制到剪贴板，切回拼多多 Ctrl+V 发送", "ok");
});

document.getElementById("saveEditBtn").addEventListener("click", async () => {
  if (!currentSessionId) return;
  const text = document.getElementById("replyDraft").value.trim();
  if (!text) return showToast("话术草稿不能为空", "error");

  const safe = await checkDraftBeforeCopy(text);
  if (!safe) return;

  await copyTextToClipboard(text).catch(() => {});
  await api(`/api/sessions/${currentSessionId}/adopt`, {
    method: "POST",
    body: JSON.stringify({ adopt_status: "edited", final_reply: text, promote_to_kb: true }),
  });
  completeSlaTurn("修改话术已复制并沉淀QA");
  loadRecentSessions();
  showToast("💾 已通过红线校验、复制并沉淀至 QA 知识库", "ok");
});

document.getElementById("rejectBtn").addEventListener("click", async () => {
  if (!currentSessionId) return;
  await api(`/api/sessions/${currentSessionId}/adopt`, {
    method: "POST",
    body: JSON.stringify({ adopt_status: "rejected" }),
  });
  loadRecentSessions();
  showToast("已标记为知识盲区，可在运营看板统一补充");
});

document.getElementById("feedbackBtn").addEventListener("click", async () => {
  if (!currentSessionId) return;
  await api(`/api/sessions/${currentSessionId}/feedback`, {
    method: "POST",
    body: JSON.stringify({
      rating: Number(document.getElementById("feedbackRating").value),
      note: document.getElementById("feedbackNote").value.trim() || null,
    }),
  });
  showToast("反馈已记录", "ok");
});

document.getElementById("importCsvBtn").addEventListener("click", async () => {
  const csvText = document.getElementById("csvInput").value.trim();
  if (!csvText) return showToast("请先粘贴 CSV 内容", "error");
  const res = await api("/api/products/import-csv", {
    method: "POST",
    body: JSON.stringify({ csv_text: csvText }),
  });
  document.getElementById("kbImportMsg").textContent = `成功导入 ${res.imported} 款商品`;
  loadProducts();
  showToast(`成功导入 ${res.imported} 款商品`, "ok");
});

document.getElementById("reloadKbBtn").addEventListener("click", async () => {
  const res = await api("/api/kb/reload", { method: "POST" });
  document.getElementById("kbImportMsg").textContent = `已从 data/kb 重载：${JSON.stringify(res.loaded)}`;
  loadProducts();
  loadKbDocs();
  loadPromotions();
  showToast("已重载磁盘知识库", "ok");
});

// --- Product management ---
document.getElementById("productSearch").addEventListener("input", renderProductTable);
document.getElementById("newProductBtn").addEventListener("click", () => openProductEditor());
document.getElementById("cancelProductBtn").addEventListener("click", closeProductEditor);
document.getElementById("saveProductBtn").addEventListener("click", saveProduct);
document.getElementById("productTable").addEventListener("click", (event) => {
  const editBtn = event.target.closest("button[data-edit-product]");
  if (editBtn) {
    openProductEditor(editBtn.dataset.editProduct);
    return;
  }
  const deleteBtn = event.target.closest("button[data-delete-product]");
  if (deleteBtn) {
    deleteProduct(deleteBtn.dataset.deleteProduct);
  }
});

// --- File upload import ---
document.getElementById("uploadFile").addEventListener("change", (event) => {
  setUploadFile(event.target.files?.[0] || null);
});
const uploadDropEl = document.getElementById("uploadDrop");
["dragenter", "dragover"].forEach((eventName) => {
  uploadDropEl.addEventListener(eventName, (event) => {
    event.preventDefault();
    uploadDropEl.classList.add("dragging");
  });
});
["dragleave", "drop"].forEach((eventName) => {
  uploadDropEl.addEventListener(eventName, (event) => {
    event.preventDefault();
    uploadDropEl.classList.remove("dragging");
  });
});
uploadDropEl.addEventListener("drop", (event) => {
  const file = event.dataTransfer?.files?.[0];
  if (file) setUploadFile(file);
});
document.getElementById("previewUploadBtn").addEventListener("click", previewUpload);
document.getElementById("commitUploadBtn").addEventListener("click", commitUpload);
document.getElementById("clearUploadBtn").addEventListener("click", resetUpload);

document.getElementById("closeBlindEditorBtn").addEventListener("click", () => {
  editingBlindSessionId = null;
  document.getElementById("blindSpotEditor").classList.add("hidden");
});

document.getElementById("saveBlindCustomBtn").addEventListener("click", async () => {
  const trigger = document.getElementById("bsTriggerInput").value.trim();
  const scope = document.getElementById("bsScopeInput").value.trim() || "global";
  const reply = document.getElementById("bsReplyInput").value.trim();
  if (!trigger || !reply) return showToast("请填写触发关键词和自定义回复话术", "error");

  const guard = await api("/api/guardrail-check", {
    method: "POST",
    body: JSON.stringify({ text: reply }),
  });
  if (!guard.passed) {
    const labels = guard.hits.map((h) => `${h.label}:${h.matched}`).join("，");
    return showToast(`自定义回复包含拼多多违禁词（${labels}），请修改后再保存！`, "error");
  }

  await api("/api/kb", {
    method: "POST",
    body: JSON.stringify({
      scope,
      category: "custom_reply",
      title: trigger,
      content: reply,
    }),
  });
  if (editingBlindSessionId) {
    await api(`/api/sessions/${editingBlindSessionId}/adopt`, {
      method: "POST",
      body: JSON.stringify({ adopt_status: "edited", final_reply: reply, promote_to_kb: false }),
    }).catch(() => {});
  }
  editingBlindSessionId = null;
  document.getElementById("blindSpotEditor").classList.add("hidden");
  showToast("✅ 已保存为自定义回复！下次买家提问命中该词将直接输出你的话术", "ok");
  loadAnalytics();
});

document.getElementById("addKbBtn").addEventListener("click", async () => {
  const category = document.getElementById("kbCategory").value || "custom_reply";
  const title = document.getElementById("kbTitle").value.trim();
  const content = document.getElementById("kbContent").value.trim();
  if (!title || !content) return showToast("请填写触发词/标题和正文", "error");

  if (category === "custom_reply") {
    const guard = await api("/api/guardrail-check", {
      method: "POST",
      body: JSON.stringify({ text: content }),
    });
    if (!guard.passed) {
      const labels = guard.hits.map((h) => `${h.label}:${h.matched}`).join("，");
      return showToast(`自定义回复包含拼多多违禁词（${labels}），请修改后再保存！`, "error");
    }
  }

  await api("/api/kb", {
    method: "POST",
    body: JSON.stringify({
      scope: document.getElementById("kbScope").value.trim() || "global",
      category,
      title,
      content,
    }),
  });
  document.getElementById("kbTitle").value = "";
  document.getElementById("kbContent").value = "";
  loadKbDocs();
  showToast(
    category === "custom_reply"
      ? "✅ 自定义回复已生效！下次命中关键词将优先直出"
      : "新知识已保存到知识库",
    "ok"
  );
});

document.getElementById("refreshAnalyticsBtn").addEventListener("click", loadAnalytics);

// --- PDD Live Bridge bindings ---
document.getElementById("refreshLiveBtn").addEventListener("click", loadLive);
document.getElementById("liveAutoRefresh").addEventListener("change", startLivePolling);
document.getElementById("liveOutbox").addEventListener("click", (event) => {
  const btn = event.target.closest("button[data-action]");
  if (!btn || btn.disabled) return;
  actOnOutbox(btn.dataset.id, btn.dataset.action);
});
document.addEventListener("click", (event) => {
  const aiBtn = event.target.closest("button[data-ai-takeover]");
  if (aiBtn) {
    resumeAiTakeover(aiBtn.dataset.aiTakeover);
  }
});
document.getElementById("manualTakeoverCurrentBtn")?.addEventListener("click", manualTakeoverCurrent);
document.getElementById("goLiveFromAlertBtn")?.addEventListener("click", () => {
  document.querySelector('.tab-btn[data-tab="live"]')?.click();
});
document.getElementById("enableNotifyBtn")?.addEventListener("click", async () => {
  if ("Notification" in window) {
    const perm = await Notification.requestPermission();
    if (perm === "granted") {
      showToast("✅ 已开启桌面弹窗提醒", "ok");
      document.getElementById("enableNotifyBtn")?.classList.add("hidden");
    }
  }
});

// --- Init ---
setupTabs();
const initParams = new URLSearchParams(window.location.search);
// 默认小窗伴侣模式启动，传 ?full=1 或点「退出侧边栏」可切全屏
setCompanionMode(initParams.get("full") !== "1");
if (initParams.get("tab") === "live") {
  document.querySelector('.tab-btn[data-tab="live"]')?.click();
}
updateSlaUi();
loadHealth();
loadProducts();
loadRecentSessions();
loadTopmostState();
startGlobalHandoffPolling();
