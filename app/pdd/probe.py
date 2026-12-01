"""页面探针：把真实工作台的 DOM 结构、候选选择器、WebSocket 帧导出成报告。

用途：拼多多前端类名不公开且会变，先跑一次 probe，用报告里的候选路径
覆盖 data/pdd/selectors.json，再启动 bridge。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import WebSocket

from . import browser, watcher
from .settings import PddSettings

_PROBE_JS = r"""
() => {
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width >= 4 && r.height >= 4 && s.display !== "none" &&
           s.visibility !== "hidden" && parseFloat(s.opacity || "1") > 0.05;
  };
  const path = (el) => {
    const parts = [];
    let cur = el;
    let guard = 0;
    while (cur && cur.nodeType === 1 && guard++ < 8) {
      let p = cur.tagName.toLowerCase();
      if (cur.id) { parts.unshift(p + "#" + cur.id); break; }
      const cls = (typeof cur.className === "string" ? cur.className : "")
        .trim().split(/\s+/).filter(Boolean).slice(0, 2);
      if (cls.length) p += "." + cls.join(".");
      parts.unshift(p);
      if (p === "body") break;
      cur = cur.parentElement;
    }
    return parts.join(" > ");
  };
  const cls = (el) => (typeof el.className === "string" ? el.className : "").trim();
  const sample = (el) => (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 80);

  const lists = [];
  for (const el of document.querySelectorAll("div,ul,section,main")) {
    if (!vis(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 280 || r.height < 150) continue;
    const kids = Array.from(el.children).filter((k) => {
      const kr = k.getBoundingClientRect();
      return kr.height >= 14 && kr.width >= 100;
    });
    if (kids.length < 2) continue;
    const ks = kids.slice(-5);
    lists.push({
      path: path(el), cls: cls(el), x: Math.round(r.left), y: Math.round(r.top),
      w: Math.round(r.width), h: Math.round(r.height),
      childCount: el.children.length, rowLike: kids.length,
      overflowY: getComputedStyle(el).overflowY,
      samples: ks.map(sample).filter(Boolean).slice(0, 3),
      rowClasses: ks.map((k) => cls(k)).filter(Boolean).slice(0, 5)
    });
  }
  lists.sort((a, b) => (b.rowLike + (b.overflowY === "auto" || b.overflowY === "scroll" ? 3 : 0))
                     - (a.rowLike + (a.overflowY === "auto" || a.overflowY === "scroll" ? 3 : 0)));

  const composers = [];
  for (const el of document.querySelectorAll("[contenteditable='true'],textarea,[role='textbox']")) {
    if (!vis(el)) continue;
    const r = el.getBoundingClientRect();
    composers.push({
      path: path(el), tag: el.tagName, cls: cls(el),
      x: Math.round(r.left), y: Math.round(r.top),
      w: Math.round(r.width), h: Math.round(r.height),
      inBottomHalf: r.top > innerHeight * 0.5,
      placeholder: el.getAttribute("placeholder") || el.getAttribute("data-placeholder") || ""
    });
  }

  const sendButtons = [];
  for (const el of document.querySelectorAll("button,a,div,span")) {
    const t = (el.innerText || el.textContent || "").replace(/\s+/g, "");
    if (t !== "发送") continue;
    if (!vis(el)) continue;
    const r = el.getBoundingClientRect();
    sendButtons.push({
      path: path(el), tag: el.tagName, cls: cls(el),
      x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height)
    });
  }

  const convCandidates = [];
  for (const el of document.querySelectorAll("div,ul")) {
    if (!vis(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 140 || r.width > 480 || r.height < 180) continue;
    if (el.children.length < 2) continue;
    convCandidates.push({
      path: path(el), cls: cls(el), w: Math.round(r.width), h: Math.round(r.height),
      childCount: el.children.length, samples: Array.from(el.children).slice(0, 3).map(sample)
    });
  }
  convCandidates.sort((a, b) => b.childCount - a.childCount);

  const activeItems = [];
  for (const el of document.querySelectorAll("[class*='active'],[class*='selected'],[class*='current']")) {
    if (!vis(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 120 || r.height < 18) continue;
    activeItems.push({
      path: path(el), cls: cls(el), w: Math.round(r.width), h: Math.round(r.height),
      text: sample(el),
      dataAttrs: Array.from(el.attributes)
        .filter((a) => a.name.startsWith("data-"))
        .map((a) => a.name + "=" + a.value).slice(0, 8)
    });
  }

  return {
    url: location.href, title: document.title,
    viewport: { w: innerWidth, h: innerHeight },
    lists: lists.slice(0, 12),
    composers: composers.slice(0, 8),
    sendButtons: sendButtons.slice(0, 6),
    convCandidates: convCandidates.slice(0, 8),
    activeItems: activeItems.slice(0, 8),
    bodyTextLen: (document.body.innerText || "").length
  };
}
"""


def _hook_socket(ws: WebSocket, frames: list[dict[str, Any]]) -> None:
    url = ws.url

    def on_frame(payload: Any) -> None:
        if len(frames) >= 400:
            return
        if isinstance(payload, bytes):
            preview = payload[:2000].decode("utf-8", errors="replace")
            kind = "bytes"
        else:
            preview = str(payload)[:2000]
            kind = "text"
        frames.append({"url": url, "kind": kind, "payload": preview})

    try:
        ws.on("framereceived", on_frame)
        ws.on("framesent", on_frame)
    except Exception:
        pass


def run_probe(
    cfg: PddSettings,
    *,
    seconds: int = 20,
    reload_page: bool = False,
    out: Callable[[str], None] = print,
) -> dict[str, Any]:
    attached = browser.connect(cfg)
    page = attached.page
    out(f"[probe] 已附着：{page.url}")

    out("[probe] 等待聊天工作台就绪（最多 60s）...")
    if not browser.wait_for_chat(
        attached, cfg, timeout=60, on_status=lambda s, u: out(f"[probe] 页面状态：{s}")
    ):
        out("[probe] 页面未进入可聊天状态（可能未登录），仍继续抓取 DOM 结构。")

    frames: list[dict[str, Any]] = []
    page.on("websocket", lambda ws: _hook_socket(ws, frames))

    if reload_page:
        out("[probe] 重新加载页面以捕获新建立的 WebSocket 连接 ...")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        watcher.install(page, cfg)

    if seconds > 0:
        out(f"[probe] 采集 WebSocket 帧 {seconds}s（可在聊天窗口发一条测试消息）...")
        page.wait_for_timeout(seconds * 1000)

    report = page.evaluate(_PROBE_JS)
    report["capturedAt"] = datetime.now().isoformat(timespec="seconds")
    report["wsFrames"] = frames

    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    report_path = cfg.data_dir / "probe_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")

    snapshot_path = cfg.data_dir / "page_snapshot.html"
    try:
        snapshot_path.write_text(page.content(), "utf-8")
    except Exception:
        pass

    out("\n=== 消息列表候选（按行数/可滚动性排序） ===")
    for item in report["lists"][:6]:
        out(
            f"- {item['cls'] or item['path']}\n"
            f"    path={item['path']}\n"
            f"    {item['w']}x{item['h']} rows={item['rowLike']} overflowY={item['overflowY']}\n"
            f"    rowClasses={item['rowClasses']} samples={item['samples']}"
        )

    out("\n=== 输入框候选 ===")
    for item in report["composers"][:5]:
        out(f"- {item['tag']} {item['cls']} bottom={item['inBottomHalf']} path={item['path']}")

    out("\n=== 发送按钮候选 ===")
    for item in report["sendButtons"][:5]:
        out(f"- {item['tag']} {item['cls']} {item['w']}x{item['h']} path={item['path']}")

    out("\n=== 会话列表/选中项候选 ===")
    for item in report["convCandidates"][:4]:
        out(f"- {item['cls']} children={item['childCount']} samples={item['samples']}")
    for item in report["activeItems"][:4]:
        out(f"- active: {item['cls']} text={item['text']} attrs={item['dataAttrs']}")

    out("\n=== WebSocket 帧 ===")
    if not frames:
        out("（未捕获。加 --reload 重载页面后再试）")
    else:
        for item in frames[:5]:
            out(f"- {item['kind']} {item['url']}\n    {item['payload'][:300]}")

    out(f"\n[probe] 报告已保存：{report_path}")
    out(f"[probe] DOM 快照：{snapshot_path}")
    out("[probe] 下一步：把上面最匹配的 class/id 写进 data/pdd/selectors.json，再运行 `watch` 验证。")

    attached.close()
    return report
