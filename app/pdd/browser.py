"""浏览器会话：附着到真实登录态 Edge，或按需拉起一个专用实例。

为什么不自己 new_context：拼多多的登录态在用户数据目录的 Cookie / Storage 里，
只有附着到同一个 user-data-dir 才能复用，扫码登录一次即可长期使用。
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

from . import watcher
from .settings import PddSettings


class BrowserError(RuntimeError):
    pass


def _is_local_cdp(url: str) -> bool:
    return urlsplit(url).hostname in {"localhost", "127.0.0.1", "::1"}


def _cdp_version(cfg: PddSettings, timeout: float) -> httpx.Response:
    return httpx.get(
        f"{cfg.cdp_url}/json/version",
        timeout=timeout,
        trust_env=not _is_local_cdp(cfg.cdp_url),
    )


def _edge_candidates() -> list[Path]:
    candidates: list[Path] = []
    for env in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        root = os.environ.get(env)
        if not root:
            continue
        candidates.append(Path(root) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    return candidates


def find_edge(cfg: PddSettings) -> str:
    if cfg.edge_path:
        path = Path(cfg.edge_path)
        if path.exists():
            return str(path)
        raise BrowserError(f"PDD_EDGE_PATH 不存在：{path}")
    for path in _edge_candidates():
        if path.exists():
            return str(path)
    raise BrowserError("未找到 msedge.exe，请设置 PDD_EDGE_PATH")


def cdp_alive(cfg: PddSettings, timeout: float = 1.5) -> bool:
    try:
        return _cdp_version(cfg, timeout).status_code == 200
    except Exception:
        return False


def launch_edge(cfg: PddSettings) -> str:
    """拉起专用 Edge（独立 profile + CDP 端口）。返回可执行文件路径。"""
    edge = find_edge(cfg)
    cfg.profile_dir.mkdir(parents=True, exist_ok=True)
    args = [
        edge,
        f"--remote-debugging-port={_port_of(cfg.cdp_url)}",
        f"--user-data-dir={cfg.profile_dir}",
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=msEdgeFirstRunExperience,msImplicitSignin",
        # 这三项很关键：避免窗口最小化/失焦后渲染进程被节流
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--start-maximized",
        cfg.chat_url,
    ]
    popen_kwargs: dict[str, Any] = {"close_fds": True}
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 3  # SW_SHOWMAXIMIZED：即使从无窗口进程拉起也显示桌面窗口
        popen_kwargs["startupinfo"] = si
    subprocess.Popen(args, **popen_kwargs)  # noqa: S603 - 用户本机固定路径
    return edge


def wait_for_cdp(cfg: PddSettings, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cdp_alive(cfg):
            return True
        time.sleep(0.8)
    return False


def _port_of(cdp_url: str) -> int:
    try:
        return int(cdp_url.rsplit(":", 1)[1].split("/")[0])
    except (IndexError, ValueError):
        return 9222


def _cdp_endpoint(cfg: PddSettings) -> str:
    if not _is_local_cdp(cfg.cdp_url):
        return cfg.cdp_url
    try:
        response = _cdp_version(cfg, timeout=5)
        response.raise_for_status()
        return response.json()["webSocketDebuggerUrl"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise BrowserError(f"无法获取本机 Edge 的 CDP WebSocket 地址：{cfg.cdp_url}") from exc


def page_target_id(page: Page) -> str:
    session = page.context.new_cdp_session(page)
    try:
        return str(session.send("Target.getTargetInfo")["targetInfo"]["targetId"])
    finally:
        session.detach()


def open_send_page(cfg: PddSettings, source_target: str) -> tuple[Playwright, Page]:
    """Open an owned send tab alongside the exact primary page in its browser context."""
    endpoint = _cdp_endpoint(cfg)
    pw = sync_playwright().start()
    page = None
    try:
        remote = pw.chromium.connect_over_cdp(endpoint, timeout=8_000)
        for context in remote.contexts:
            for candidate in context.pages:
                if page_target_id(candidate) == source_target:
                    page = context.new_page()
                    page.goto(cfg.chat_url, wait_until="domcontentloaded", timeout=8_000)
                    watcher.install(page, cfg)
                    return pw, page
        raise BrowserError("主聊天页不在当前 Edge 会话中")
    except Exception:
        try:
            if page is not None:
                page.close()
        finally:
            pw.stop()
        raise


class Attached:
    """一次 CDP 附着的句柄。关闭时只断开连接，不关用户的浏览器。"""

    def __init__(self, pw: Playwright, browser: Browser, context: BrowserContext, page: Page):
        self.pw = pw
        self.browser = browser
        self.context = context
        self.page = page

    def close(self) -> None:
        try:
            self.browser.close()
        except Exception:
            pass
        try:
            self.pw.stop()
        except Exception:
            pass


def connect(cfg: PddSettings, *, autolaunch: bool | None = None) -> Attached:
    autolaunch = cfg.auto_launch_edge if autolaunch is None else autolaunch
    if not cdp_alive(cfg):
        if not autolaunch:
            raise BrowserError(
                f"CDP 未就绪：{cfg.cdp_url}。请先运行 scripts/start_pdd_edge.ps1"
            )
        launch_edge(cfg)
        if not wait_for_cdp(cfg):
            raise BrowserError(
                f"已尝试拉起 Edge，但 {cfg.cdp_url} 仍不可用。"
                "请检查是否已有同 profile 的 Edge 在运行。"
            )

    endpoint = _cdp_endpoint(cfg)
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.connect_over_cdp(endpoint)
    except Exception:
        pw.stop()
        raise
    contexts = browser.contexts
    context = contexts[0] if contexts else browser.new_context()
    pages = [page for ctx in contexts or [context] for page in ctx.pages]
    chat_page = next((page for page in pages if "mms.pinduoduo.com" in page.url), None)
    if chat_page is None:
        chat_page = pages[0] if pages else context.new_page()
        if "mms.pinduoduo.com" not in chat_page.url:
            try:
                chat_page.goto(cfg.chat_url, wait_until="domcontentloaded", timeout=60_000)
            except Exception:
                pass
    return Attached(pw, browser, context, chat_page)


def wait_for_chat(
    attached: Attached,
    cfg: PddSettings,
    *,
    on_status: Any | None = None,
    timeout: float | None = None,
) -> bool:
    """等待页面进入可聊天的状态（已登录 + 输入框出现），期间不碰登录流程。"""
    page = attached.page
    deadline = time.time() + (timeout if timeout is not None else cfg.login_wait_sec)
    last_reported = ""
    while time.time() < deadline:
        if page.is_closed():
            raise BrowserError("聊天页已被关闭")
        try:
            if not watcher.installed(page):
                page.wait_for_load_state("domcontentloaded", timeout=5_000)
                watcher.install(page, cfg)
            health = watcher.health(page)
            composer = bool(health.get("composerFound"))
            chat_page = bool(health.get("chatPage"))
            ready = composer or chat_page
            if ready:
                status = "chat_ready" if composer else "chat_page_no_conv"
            else:
                status = "login" if "login" in page.url.lower() else "waiting"
            if on_status and status != last_reported:
                on_status(status, page.url)
                last_reported = status
            if ready:
                return True
        except Exception:
            pass
        time.sleep(3)
    return False


def ensure_page_healthy(attached: Attached, cfg: PddSettings) -> bool:
    """页面刷新/跳转后监听器会丢失：这里就地重装，不重新连 CDP。"""
    page = attached.page
    if page.is_closed():
        return False
    try:
        if not watcher.installed(page):
            page.wait_for_load_state("domcontentloaded", timeout=5_000)
            watcher.install(page, cfg)
        health = watcher.health(page)
        return bool(health.get("composerFound") or health.get("chatPage"))
    except Exception:
        return False
