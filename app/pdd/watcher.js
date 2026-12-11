/*
 * 拼多多商家工作台 · 页面内消息监听器
 *
 * 设计要点（对应 docs/PDD无接口实时接入方案.md）：
 * 1. 不依赖页面定时器：由 Python 侧每 700ms 调用 scan()，避免浏览器后台标签页
 *    setInterval 被节流导致「实时」失效。
 * 2. 只扫描消息列表最后 10 行：向上滚动加载历史不会误判为新消息。
 * 3. 每条消息分配 data-aling-mid 唯一 id，重复扫描只发一次事件。
 * 4. 选择器全部可配置，找不到时退化为几何启发式（左右气泡位置判断收发方向）。
 */
(function () {
  var KEY = "__ALING_PDD__";
  if (window[KEY] && window[KEY].version >= 9) return;

  var CFG = window.__ALING_PDD_CONFIG__ || {};
  var cfg = {
    messageListSelectors: CFG.messageListSelectors || [],
    rowSelectors: CFG.rowSelectors || [],
    convHeaderSelectors: CFG.convHeaderSelectors || [],
    conversationListSelectors: CFG.conversationListSelectors || [],
    composerSelectors: CFG.composerSelectors || [],
    // 以下来自 probe 报告（真实拼多多工作台结构），未配置时退化为启发式
    inboundSelectors: CFG.inboundSelectors || [],
    outboundSelectors: CFG.outboundSelectors || [],
    textSelectors: CFG.textSelectors || [],
    activeConvSelectors: CFG.activeConvSelectors || [],
    pendingConvSelectors: CFG.pendingConvSelectors || [],
    strictList: String((CFG.strictList || [])[0] || "") === "true",
    maxQueue: CFG.maxQueue || 400
  };

  function firstVisible(selectors, root) {
    for (var i = 0; i < selectors.length; i++) {
      var els;
      try { els = (root || document).querySelectorAll(selectors[i]); } catch (e) { continue; }
      for (var j = 0; j < els.length; j++) {
        if (isVisible(els[j])) return els[j];
      }
    }
    return null;
  }

  function matchesAny(row, selectors) {
    for (var i = 0; i < selectors.length; i++) {
      try {
        if (row.matches(selectors[i]) || row.querySelector(selectors[i])) return true;
      } catch (e) { /* 非法选择器忽略 */ }
    }
    return false;
  }

  var state = {
    version: 9,
    seq: 0,
    mid: 0,
    startedAt: Date.now(),
    convChangedAt: 0,
    events: [],
    seen: {},
    seenCount: 0,
    list: null,
    listScannedAt: 0,
    rows: 0,
    listFound: false,
    conv: null,
    error: null,
    updatedAt: Date.now()
  };

  function now() { return Date.now(); }

  function textOf(el) {
    if (!el) return "";
    var t = el.innerText || el.textContent || "";
    return String(t).replace(/\u00a0/g, " ").replace(/[ \t]+/g, " ").trim();
  }

  function classOf(el) {
    if (!el) return "";
    var c = el.className;
    if (typeof c === "string") return c;
    if (c && c.baseVal) return String(c.baseVal);
    return "";
  }

  function rect(el) { return el.getBoundingClientRect(); }

  function isVisible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    var r = rect(el);
    if (r.width < 4 || r.height < 4) return false;
    var s = window.getComputedStyle(el);
    if (s.display === "none" || s.visibility === "hidden") return false;
    return parseFloat(s.opacity || "1") > 0.05;
  }

  // ------------------------------------------------------------- 消息列表定位
  function listScore(el) {
    if (!isVisible(el)) return null;
    var r = rect(el);
    if (r.width < 280 || r.height < 150) return null;
    if (r.height > window.innerHeight * 3) return null;
    var kids = Array.prototype.slice.call(el.children);
    if (kids.length < 2) return null;

    var total = 0, msgish = 0, lefts = 0, rights = 0;
    var midX = r.left + r.width / 2;
    kids.slice(-30).forEach(function (k) {
      var kr = rect(k);
      if (kr.height < 14 || kr.width < 100) return;
      total++;
      var c = classOf(k) + " " + classOf(k.firstElementChild);
      if (/msg|message|bubble|chat|content|dialog|right|left|self|other|buyer|seller/i.test(c)) {
        msgish++;
      }
      var bubble = k.querySelector('[class*="bubble"],[class*="content"],[class*="text"]') || k;
      var br = rect(bubble);
      if (br.left >= midX - 4) rights++;
      else if (br.right <= midX + 4) lefts++;
    });
    if (total < 2) return null;

    var score = total + msgish * 2;
    if (/message|msg|chat.*list|dialog|conversation/i.test(classOf(el))) score += 8;
    var oy = window.getComputedStyle(el).overflowY;
    if (/auto|scroll/.test(oy)) score += 3;
    if (lefts > 0 && rights > 0) score += 10;
    return { el: el, score: score, total: total, msgish: msgish, lefts: lefts, rights: rights };
  }

  function pickList(force) {
    var t = now();
    if (!force && state.list && document.contains(state.list) && isVisible(state.list) &&
        (t - state.listScannedAt) < 4000) {
      return state.list;
    }
    // 1) 优先使用配置的选择器（真实页面已校准）
    var configured = firstVisible(cfg.messageListSelectors);
    if (configured || cfg.strictList) {
      // strictList：没打开会话时宁可「找不到」，也不能把左侧会话列表误当成消息列表
      state.list = configured;
      state.listScannedAt = t;
      return state.list;
    }
    // 2) 启发式兜底
    var best = null;
    var els = document.querySelectorAll("div,ul,section,main");
    for (var i = 0; i < els.length; i++) {
      var cand = listScore(els[i]);
      if (!cand) continue;
      if (!best || cand.score > best.score) best = cand;
    }
    state.list = best ? best.el : null;
    state.listScannedAt = t;
    return state.list;
  }

  function rowNodes(list) {
    var i, j, nodes, out;
    for (i = 0; i < cfg.rowSelectors.length; i++) {
      try {
        nodes = list.querySelectorAll(cfg.rowSelectors[i]);
      } catch (e) { continue; }
      out = Array.prototype.filter.call(nodes, function (n) {
        return isVisible(n) && rect(n).height >= 12;
      });
      if (out.length >= 2) return out;
    }
    out = Array.prototype.filter.call(list.children, function (n) {
      return isVisible(n) && rect(n).height >= 12;
    });
    if (out.length >= 2) return out;

    // 列表外面还包了一层容器
    for (i = 0; i < list.children.length; i++) {
      var kids = list.children[i].children;
      if (!kids || kids.length < 2) continue;
      out = Array.prototype.filter.call(kids, function (n) {
        return isVisible(n) && rect(n).height >= 12;
      });
      if (out.length >= 2) return out;
    }
    return [];
  }

  // ------------------------------------------------------------- 消息解析
  function skipRow(row) {
    var cls = classOf(row) + " " + classOf(row.parentElement);
    if (/time|date|divider|notice|system|tip|loading|empty|placeholder|scrollbar/i.test(cls)) {
      return true;
    }
    if (row.querySelector && row.querySelector(".msg-system")) {
      return true;
    }
    var t = textOf(row);
    if (!t) return true;
    // 行内有正文节点或商品/订单卡片（真实页面已校准）时，不再用「日期开头且很短」规则误杀短消息
    if (cfg.textSelectors.length && matchesAny(row, cfg.textSelectors)) return false;
    if (row.querySelector && row.querySelector(".lego-card,.good-card,.commonCard,.order-card,[class*='lego_card'],[class*='GoodsSkuCard'],[class*='orderCard']")) return false;
    if (/^\d{4}年\d{1,2}月\d{1,2}日/.test(t) && t.length < 30) return true;
    if (/^\d{1,2}:\d{2}(:\d{2})?$/.test(t)) return true;
    if (/^(以上为历史消息|暂无消息|加载中|对方正在输入|下拉加载更多)/.test(t)) return true;
    return false;
  }

  function extractCard(row) {
    if (!row || !row.querySelector) return null;
    var cardEl = row.querySelector(
      ".lego-card,.good-card,.commonCard,.order-card,[class*='lego_card'],[class*='GoodsSkuCard'],[class*='goodsSku'],[class*='orderCard']"
    );
    if (!cardEl) return null;
    var raw = textOf(cardEl);
    if (!raw) return null;
    var q = function (sel) {
      var el = cardEl.querySelector(sel);
      return el ? textOf(el) : "";
    };
    var cardTitle = q("[class*='__title__'],.title,[class*='card-title'],[class*='cardTitle']");
    var goodsName = q(
      ".good-name,.good-content p,[class*='goodsName'],[class*='goods-name'],[class*='goodsTitle'],[class*='goods-title']"
    );
    var goodsSpec = q("[class*='goodsSpec'],[class*='goods-spec'],[class*='skuText']");
    var goodsPrice = q(".good-price,.good-content span,[class*='goodsPrice'],[class*='goods-price'],[class*='orderPrice']");
    var goodsIdMatch = /商品ID[：:]\s*(\d{5,})/.exec(raw);
    var goodsId = goodsIdMatch ? goodsIdMatch[1] : "";
    var orderMatch = /\b(\d{6}-\d{12,})\b/.exec(raw);
    var orderSn = orderMatch ? orderMatch[1] : "";
    var isContext = cardEl.classList && cardEl.classList.contains("commonCard");
    var isOrder = !!(orderSn || /订单/.test(cardTitle) || /订单号|实付|待发货|已发货|已签收|退款/.test(raw));
    return {
      kind: isContext ? "context" : (isOrder ? "order" : "goods"),
      title: cardTitle,
      goodsId: goodsId,
      goodsName: goodsName,
      goodsSpec: goodsSpec,
      goodsPrice: goodsPrice,
      orderSn: orderSn,
      rawText: raw.slice(0, 400)
    };
  }

  function formatCardText(card) {
    var tag = card.kind === "order" ? "[订单卡片]" : (card.kind === "context" ? "[浏览商品]" : "[商品卡片]");
    var parts = [];
    if (card.title) parts.push(card.title);
    if (card.goodsId) parts.push("商品ID:" + card.goodsId);
    if (card.goodsName) parts.push(card.goodsName);
    if (card.goodsSpec) parts.push("规格:" + card.goodsSpec);
    if (card.goodsPrice) parts.push("价格:" + card.goodsPrice);
    if (card.orderSn) parts.push("订单号:" + card.orderSn);
    return tag + " " + (parts.length ? parts.join(" | ") : card.rawText);
  }

  function cleanText(row, card) {
    if (card) return formatCardText(card);
    if (cfg.textSelectors.length) {
      var parts = [];
      for (var i = 0; i < cfg.textSelectors.length; i++) {
        var els;
        try { els = row.querySelectorAll(cfg.textSelectors[i]); } catch (e) { continue; }
        for (var j = 0; j < els.length; j++) {
          var s = textOf(els[j]);
          if (s) parts.push(s);
        }
        if (parts.length) break;
      }
      if (parts.length) return parts.join(" ").replace(/\s+/g, " ").trim();
      // 有正文选择器但没命中：图片/表情/其他卡片
      if (row.querySelector("img:not(.avatar)")) return "[图片]";
    }
    var t = textOf(row);
    t = t.replace(/\d{4}年\d{1,2}月\d{1,2}日\s*\d{1,2}:\d{2}(:\d{2})?/g, " ");
    t = t.replace(/(^|\s)\d{1,2}:\d{2}(:\d{2})?(\s|$)/g, " ");
    t = t.replace(/(^|\s)(已读|未读|发送失败|发送中)(\s|$)/g, " ");
    t = t.replace(/对方正在输入[.。…]*/g, " ");
    return t.replace(/\s+/g, " ").trim();
  }

  function directionOf(row, listRect) {
    var isIn = cfg.inboundSelectors.length && matchesAny(row, cfg.inboundSelectors);
    var isOut = cfg.outboundSelectors.length && matchesAny(row, cfg.outboundSelectors);
    if (isIn && !isOut) return "in";
    if (isOut && !isIn) return "out";
    var c = classOf(row);
    var outCls = /(^|[\s_-])(right|self|mine|send|sender|out|outbound)([\s_-]|$)/i.test(c);
    var inCls = /(^|[\s_-])(left|other|buyer|receive|received|inbound)([\s_-]|$)/i.test(c);
    if (outCls && !inCls) return "out";
    if (inCls && !outCls) return "in";

    var bubble = row.querySelector(
      '[class*="bubble"],[class*="content"],[class*="text"],[class*="body"]'
    ) || row;
    var br = rect(bubble);
    var midX = listRect.left + listRect.width / 2;
    if (br.left > midX + 2) return "out";
    if (br.right < midX - 2) return "in";
    return "unknown";
  }

  // ------------------------------------------------------------- 会话定位
  function headerText() {
    for (var i = 0; i < cfg.convHeaderSelectors.length; i++) {
      var el;
      try {
        el = document.querySelector(cfg.convHeaderSelectors[i]);
      } catch (e) { continue; }
      if (!el || !isVisible(el)) continue;
      var t = textOf(el);
      if (t && t.length <= 80) return t;
    }
    return "";
  }

  function convListNode() {
    for (var i = 0; i < cfg.conversationListSelectors.length; i++) {
      var el;
      try {
        el = document.querySelector(cfg.conversationListSelectors[i]);
      } catch (e) { continue; }
      if (el) return el;
    }
    var list = state.list;
    if (!list) return null;
    var lr = rect(list);
    var best = null;
    var els = document.querySelectorAll("div,ul");
    for (var j = 0; j < els.length; j++) {
      var node = els[j];
      if (node === list || node.contains(list) || list.contains(node)) continue;
      var r = rect(node);
      if (r.width < 140 || r.width > 460 || r.height < 180) continue;
      if (r.right > lr.left + 30) continue;
      var n = node.children.length;
      if (n < 2) continue;
      if (!best || n > best.children.length) best = node;
    }
    return best;
  }

  function activeConvNode(header) {
    var el = convListNode();
    if (!el) return null;
    var kids = Array.prototype.slice.call(el.children);
    for (var i = kids.length - 1; i >= 0; i--) {
      var c = classOf(kids[i]) + " " + classOf(kids[i].firstElementChild);
      if (/(^|[\s_-])(active|selected|current|checked|on)([\s_-]|$)/i.test(c)) return kids[i];
      if (kids[i].getAttribute("aria-selected") === "true") return kids[i];
      if (kids[i].querySelector('[aria-selected="true"]')) return kids[i];
    }
    // 没有 active 类时，用聊天头部昵称反查左侧会话项
    if (header) {
      for (var j = kids.length - 1; j >= 0; j--) {
        if (textOf(kids[j]).indexOf(header) >= 0) return kids[j];
      }
    }
    return null;
  }

  function panelBuyerUid(list) {
    // 拼多多：消息气泡组件带 currentuid；左侧会话项 data-random="<uid>-0-unTimeout"
    var el = list && list.querySelector("[currentuid]");
    var v = el && el.getAttribute("currentuid");
    return v && /^\d{4,}$/.test(v) ? v : "";
  }

  function activeBuyerUid(active) {
    if (!active) return "";
    var box = active.matches("[data-random]") ? active : active.querySelector("[data-random]");
    var r = box && box.getAttribute("data-random");
    var m = r && /^(\d{4,})-/.exec(r);
    if (m) return m[1];
    var attrs = ["data-uid", "data-id", "data-key", "data-buyer-id", "data-customer-id", "data-uin"];
    for (var i = 0; i < attrs.length; i++) {
      var v = active.getAttribute(attrs[i]);
      if (v) return v;
    }
    return "";
  }

  function isSendTarget(key) {
    var list = pickList(true);
    if (!list || detectOffline()) return false;
    var activeUid = activeBuyerUid(firstVisible(cfg.activeConvSelectors) || activeConvNode());
    var panelUid = panelBuyerUid(list);
    return !!activeUid && key === "uid:" + activeUid && (panelUid ? panelUid === activeUid : !cfg.strictList);
  }

  function convInfo() {
    var header = headerText();
    var active = firstVisible(cfg.activeConvSelectors) || activeConvNode(header);
    var title = header;
    if (!title && active) title = textOf(active).slice(0, 40);

    var key = "";
    var uid = panelBuyerUid(state.list) || activeBuyerUid(active);
    if (uid) key = "uid:" + uid;
    if (!key && active) {
      // 退化为 DOM 节点标记：同一会话在页面不重渲染时保持稳定
      var marker = active.getAttribute("data-aling-conv");
      if (!marker) {
        marker = "c" + (++state.mid);
        active.setAttribute("data-aling-conv", marker);
      }
      key = "dom:" + marker;
    }
    if (!key) {
      // 只保留“非全星号”的昵称，避免 PDD 脱敏后的 ** 撞车
      if (header && /[^\s*]/.test(header)) key = "hdr:" + header;
      else key = "url:" + location.pathname;
    }
    return { key: key, title: title || key };
  }

  // ------------------------------------------------------------- 事件队列
  function push(ev) {
    ev.seq = ++state.seq;
    state.events.push(ev);
    if (state.events.length > cfg.maxQueue) {
      state.events = state.events.slice(-cfg.maxQueue);
    }
  }

  function messageId(row) {
    var rid = row.id && /(\d{10,})$/.exec(row.id);
    if (rid) return "p" + rid[1];
    var mid = row.getAttribute("data-aling-mid2");
    if (!mid) {
      mid = "m" + (++state.mid);
      row.setAttribute("data-aling-mid2", mid);
    }
    return mid;
  }

  function scan() {
    try {
      var list = pickList(false);
      state.listFound = !!list;
      if (!list) {
        state.rows = 0;
        state.updatedAt = now();
        state.error = null;
        return;
      }
      var listRect = rect(list);
      var activeUid = activeBuyerUid(firstVisible(cfg.activeConvSelectors) || activeConvNode());
      var panelUid = panelBuyerUid(list);
      if (activeUid && panelUid && activeUid !== panelUid) return;
      var conv = convInfo();
      var convChanged = false;
      if (!state.conv || state.conv.key !== conv.key) {
        state.conv = conv;
        convChanged = true;
        state.convChangedAt = now();
        push({ kind: "conv_change", conv: conv });
      }

      var nodes = rowNodes(list);
      state.rows = nodes.length;
      var start = Math.max(0, nodes.length - 10);
      var settling = convChanged || (now() - state.convChangedAt) < 2500;

      // 切换会话 / 历史消息刚加载时，只把「最后一条客服消息之后」的买家消息当作待回复，其余标记 baseline。
      var lastOut = -1;
      if (settling) {
        for (var k = nodes.length - 1; k >= start; k--) {
          if (!skipRow(nodes[k]) && directionOf(nodes[k], listRect) === "out") { lastOut = k; break; }
        }
      }

      for (var i = start; i < nodes.length; i++) {
        var row = nodes[i];
        if (skipRow(row)) continue;
        // 拼多多行 id 形如 middlePanel_list_<毫秒时间戳>，跨刷新稳定，优先使用
        var rid = row.id && /(\d{10,})$/.exec(row.id);
        var msgTs = rid ? Number(rid[1]) : 0;
        var mid = messageId(row);
        var eventKey = conv.key + "|" + mid;
        if (state.seen[eventKey]) continue;
        state.seen[eventKey] = 1;
        state.seenCount++;

        var card = extractCard(row);
        var text = cleanText(row, card);
        if (!text || text.length > 2000) continue;
        var dir = directionOf(row, listRect);
        var nickEl = row.querySelector && row.querySelector(".nickname");
        var nickText = nickEl ? textOf(nickEl) : "";
        var isAutoReply = dir === "out" && /自动回复|机器人|系统回复/.test(nickText);
        // 1) 切会话加载窗口内、处于最后一条客服回复之前的消息视为历史；
        // 2) 客服发出时间早于监听器启动时间的消息一定是历史，绝不能触发「人工接管」。
        var isHistOut = dir === "out" && msgTs > 1600000000000 && msgTs < (state.startedAt - 3000);
        var isBaseline = (settling && i <= lastOut) || isHistOut;
        var msgEv = {
          kind: "message",
          mid: mid,
          conv: conv,
          direction: dir,
          text: text,
          baseline: isBaseline,
          at: now()
        };
        if (isAutoReply) msgEv.autoReply = true;
        if (card) msgEv.card = card;
        push(msgEv);
      }

      if (state.seenCount > 4000) {
        state.seen = {};
        state.seenCount = 0;
      }
      state.updatedAt = now();
      state.error = null;
    } catch (e) {
      state.error = String((e && e.message) || e);
    }
  }

  function detectOffline() {
    try {
      // innerText 仅包含可见文本，能准确捕捉异地顶号/断网提示弹窗
      var txt = (document.body && document.body.innerText) || "";
      if (/账户在别处登录|账号在其他地方登录|账号在别处登录|被迫下线|登录已失效/.test(txt)) {
        return "kicked";
      }
      if (/网络出现问题，请检查后刷新|连接已断开|网络已断开/.test(txt)) {
        return "network";
      }
    } catch (e) { /* 忽略 */ }
    return "";
  }

  function findConvItem(convKey, convTitle) {
    var root = convListNode() || document;
    var nodes = root.querySelectorAll(
      ".chat-item-box, [data-uid], [data-id], [data-buyer-id], [data-customer-id], [data-aling-conv], li"
    );
    var targetUid = convKey && convKey.indexOf("uid:") === 0 ? convKey.slice(4) : "";
    var targetDom = convKey && convKey.indexOf("dom:") === 0 ? convKey.slice(4) : "";
    var usableTitle = convTitle && /[^\s*]/.test(convTitle) ? convTitle.trim() : "";

    var matchEl = null;
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      if (!isVisible(el)) continue;
      var r = rect(el);
      if (r.width < 40 || r.height < 18 || r.height > 140) continue;

      if (targetUid) {
        var box = el.matches("[data-random]") ? el : el.querySelector("[data-random]");
        var rnd = box && box.getAttribute("data-random");
        if (rnd && rnd.indexOf(targetUid + "-") === 0) { matchEl = el; break; }
        var attrs = ["data-uid", "data-id", "data-key", "data-buyer-id", "data-customer-id", "data-uin"];
        var hit = false;
        for (var a = 0; a < attrs.length; a++) {
          if (el.getAttribute(attrs[a]) === targetUid) { hit = true; break; }
        }
        if (hit) { matchEl = el; break; }
      } else if (targetDom) {
        if (el.getAttribute("data-aling-conv") === targetDom) { matchEl = el; break; }
      } else if (usableTitle) {
        var nick = el.querySelector(".nickname-span,[class*='nickname'],[class*='name']");
        var nt = textOf(nick || el);
        if (nt === usableTitle || nt.indexOf(usableTitle) >= 0) { matchEl = el; break; }
      }
    }
    if (!matchEl) return null;
    try { matchEl.scrollIntoView({ block: "center" }); } catch (e) { /* 忽略 */ }
    var mr = rect(matchEl);
    var cls = classOf(matchEl) + " " + classOf(matchEl.firstElementChild);
    var active = /(^|[\s_-])(active|selected|current)([\s_-]|$)/i.test(cls) ||
      matchEl.getAttribute("aria-selected") === "true";
    return {
      found: true,
      active: active,
      x: Math.round(mr.left + mr.width / 2),
      y: Math.round(mr.top + mr.height / 2)
    };
  }

  function drain(after) {
    var afterSeq = Number(after || 0);
    var out = [];
    for (var i = 0; i < state.events.length; i++) {
      if (state.events[i].seq > afterSeq) out.push(state.events[i]);
    }
    return {
      seq: state.seq,
      events: out,
      conv: state.conv,
      listFound: state.listFound,
      rows: state.rows,
      offlineReason: detectOffline(),
      error: state.error,
      updatedAt: state.updatedAt
    };
  }

  function norm(s) {
    return String(s || "").replace(/\s+/g, " ").trim();
  }

  function containsOutbound(text) {
    return outboundMatches(text).length > 0;
  }

  function outboundMatches(text, key) {
    if (key && !isSendTarget(key)) return null;
    var target = norm(text);
    if (!target) return [];
    var list = pickList(false);
    if (!list) return [];
    var rows = rowNodes(list);
    var lr = rect(list);
    var ids = [];
    for (var i = rows.length - 1; i >= 0; i--) {
      if (directionOf(rows[i], lr) !== "out") continue;
      if (norm(cleanText(rows[i])) === target) ids.push(messageId(rows[i]));
    }
    return ids;
  }

  function composer() {
    for (var i = 0; i < cfg.composerSelectors.length; i++) {
      var els;
      try {
        els = document.querySelectorAll(cfg.composerSelectors[i]);
      } catch (e) { continue; }
      for (var j = els.length - 1; j >= 0; j--) {
        var el = els[j];
        if (!isVisible(el)) continue;
        if (rect(el).top < window.innerHeight * 0.4) continue;
        return el;
      }
    }
    return null;
  }

  var sendGuard = null;
  var sendEvents = ["pointerdown", "mousedown", "pointerup", "mouseup", "click", "keydown"];

  function disarmSend() {
    if (!sendGuard) return false;
    for (var i = 0; i < sendEvents.length; i++) {
      window.removeEventListener(sendEvents[i], sendGuard.listener, true);
    }
    var blocked = sendGuard.blocked;
    sendGuard = null;
    return blocked;
  }

  function armSend(key, text) {
    disarmSend();
    function matches() {
      var input = composer();
      return !!input && isSendTarget(key) && norm(input.value || textOf(input)) === norm(text);
    }
    if (!matches()) return false;
    sendGuard = { blocked: false, listener: function (event) {
      if (event.type === "keydown" && event.key !== "Enter") return;
      if (!sendGuard.blocked && matches()) return;
      sendGuard.blocked = true;
      event.preventDefault();
      event.stopImmediatePropagation();
    }};
    for (var i = 0; i < sendEvents.length; i++) {
      window.addEventListener(sendEvents[i], sendGuard.listener, true);
    }
    return true;
  }

  function pendingConvs() {
    var out = [];
    var seen = {};
    for (var i = 0; i < cfg.pendingConvSelectors.length; i++) {
      var els;
      try { els = document.querySelectorAll(cfg.pendingConvSelectors[i]); } catch (e) { continue; }
      for (var j = 0; j < els.length; j++) {
        var el = els[j];
        if (!isVisible(el)) continue;
        var r = rect(el);
        if (r.width < 40 || r.height < 20) continue;
        var uid = "";
        var box = el.matches("[data-random]") ? el : el.querySelector("[data-random]");
        var rnd = box && box.getAttribute("data-random");
        var m = rnd && /^(\d{4,})-/.exec(rnd);
        if (m) uid = m[1];
        if (!uid) {
          uid = el.getAttribute("data-uid") || el.getAttribute("data-id") || "";
        }
        var nickEl = el.querySelector(".nickname-span,[class*='nickname'],[class*='name']");
        var title = textOf(nickEl) || textOf(el).slice(0, 30);
        var msgEl = el.querySelector(".chat-message-content,[class*='message-content'],[class*='preview']");
        var preview = textOf(msgEl).slice(0, 60);
        var key = uid ? ("uid:" + uid) : ("pos:" + Math.round(r.top) + ":" + title);
        if (seen[key]) continue;
        seen[key] = 1;
        var cls = classOf(el);
        var active = /(^|[\s_-])(active|selected|current)([\s_-]|$)/i.test(cls);
        out.push({
          key: key,
          title: title || key,
          preview: preview,
          active: active,
          x: Math.round(r.left + r.width / 2),
          y: Math.round(r.top + r.height / 2)
        });
      }
      if (out.length) break;
    }
    return out;
  }

  function health() {
    return {
      version: state.version,
      listFound: state.listFound,
      rows: state.rows,
      conv: state.conv,
      composerFound: !!composer(),
      // 已登录的工作台（左侧会话列表在）——此时即使没点开任何会话也算就绪
      chatPage: !!firstVisible(cfg.conversationListSelectors),
      pendingCount: pendingConvs().length,
      offlineReason: detectOffline(),
      error: state.error,
      seq: state.seq,
      updatedAt: state.updatedAt
    };
  }

  window[KEY] = {
    version: 9,
    scan: scan,
    drain: drain,
    health: health,
    pendingConvs: pendingConvs,
    findConvItem: findConvItem,
    containsOutbound: containsOutbound,
    outboundMatches: outboundMatches,
    isSendTarget: isSendTarget,
    armSend: armSend,
    disarmSend: disarmSend,
    rescan: function () { state.list = null; state.listScannedAt = 0; return scan(); },
    conv: function () { return state.conv; },
    reset: function () {
      state.seen = {};
      state.seenCount = 0;
      state.events = [];
      state.seq = 0;
    }
  };
})();
