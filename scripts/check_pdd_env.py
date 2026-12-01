r"""离线自检：不登录拼多多，用 mock 聊天页验证「CDP 附着 -> DOM 采集 -> 发送」全链路。

用途：
  - 换电脑/升级浏览器后确认依赖与 CDP 链路是否正常；
  - 排查 bridge 报「CDP 未就绪 / 输入框找不到」时，区分是环境问题还是页面选择器问题。

运行：
  .\.venv\Scripts\python.exe scripts/check_pdd_env.py
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.pdd import browser, sender, watcher  # noqa: E402
from app.pdd.settings import PddSettings  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "pdd_mock.html"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def main() -> int:
    print(f"Python: {sys.version.split()[0]}")
    try:
        edge = browser.find_edge(PddSettings())
        print(f"Edge:   {edge}")
    except Exception as exc:
        print(f"[FAIL] 未找到 Edge：{exc}")
        return 1
    if not FIXTURE.exists():
        print(f"[FAIL] 缺少 mock 页面：{FIXTURE}")
        return 1

    port = free_port()
    tmp = Path(tempfile.mkdtemp(prefix="pdd_selftest_"))
    profile = tmp / "profile"
    cfg = PddSettings()
    cfg.cdp_url = f"http://127.0.0.1:{port}"
    cfg.chat_url = FIXTURE.as_uri()
    cfg.profile_dir = profile
    cfg.data_dir = tmp
    cfg.auto_launch_edge = False
    cfg.send_confirm_timeout = 5.0

    proc = subprocess.Popen(
        [
            edge,
            "--headless=new",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            cfg.chat_url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    attached = None
    try:
        if not browser.wait_for_cdp(cfg, timeout=25):
            print("[FAIL] Edge 启动后 CDP 端口未就绪")
            return 1
        print(f"CDP:    {cfg.cdp_url} OK")

        attached = browser.connect(cfg)
        if not browser.wait_for_chat(attached, cfg, timeout=20):
            print("[FAIL] 页面未进入可聊天状态（mock 页面也不应失败）")
            return 1
        print("页面:   已找到聊天输入框")

        base = watcher.scan_and_drain(attached.page, 0)
        print(f"基线:   捕获 {len(base['events'])} 个事件")

        attached.page.evaluate("window.addBuyerMessage('165cm 55kg 穿什么码')")
        delta = watcher.scan_and_drain(attached.page, base["seq"])
        incoming = [e for e in delta["events"] if e.get("direction") == "in"]
        if not incoming:
            print(f"[FAIL] 未捕获到新买家消息：{delta}")
            return 1
        print(f"采集:   OK -> {incoming[-1]['text']}")

        result = sender.ReplySender(attached.page, cfg).send("亲，建议您选L码～")
        if not result.get("ok"):
            print(f"[FAIL] 发送失败：{result}")
            return 1
        print("发送:   OK（DOM 已出现同文气泡）")
        print("\n[PASS] CDP + DOM 采集/发送链路可用。")
        return 0
    finally:
        if attached:
            attached.close()
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
