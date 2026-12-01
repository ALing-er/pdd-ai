r"""
Playwright 浏览器自动化学习示例（仅访问本地 Copilot 工作台 http://127.0.0.1:8000）

演示完整 E2E 流程：
1. 打开本地工作台 http://127.0.0.1:8000
2. 等待异步商品列表 /api/products 加载完成，并选择一款商品
3. 填入虚构买家消息：「165 cm、55 kg，穿什么码？」
4. 点击「生成合规话术」按钮并监听 /api/assist 接口返回
5. 使用 Playwright Web-First 断言自动等待尺码建议与引用依据出现
6. 打印结构化结果、保存页面截图并正常退出（失败时自动保存排查截图与 Trace）

运行前准备（在项目根目录 PowerShell 执行）：
  1) 安装 Playwright 与 Chromium 浏览器内核：
     .\.venv\Scripts\pip.exe install playwright
     .\.venv\Scripts\playwright.exe install chromium
  2) 启动本地 Copilot 后端服务（单独一个终端窗口）：
     .\.venv\Scripts\uvicorn.exe app.main:app --port 8000
  3) 运行本学习脚本（默认有界面模式，方便观察每一步操作）：
     .\.venv\Scripts\python.exe scripts/learn_playwright_copilot.py
     # 如需无头模式（不弹浏览器窗口）：
     .\.venv\Scripts\python.exe scripts/learn_playwright_copilot.py --headless
"""

from __future__ import annotations

import argparse
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import expect, sync_playwright

BASE_URL = "http://127.0.0.1:8000"
DEMO_MESSAGE = "165 cm、55 kg，穿什么码？"
ROOT_DIR = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT_DIR / "assets"


def ensure_local_url(url: str) -> None:
    """安全护栏：确保本学习脚本只访问本地回环地址，绝不访问外部站点。"""
    parsed = urlparse(url)
    if parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError(f"本学习示例仅允许访问本地工作台，已拒绝目标地址：{url}")


def run_demo(
    base_url: str = BASE_URL,
    product_id: str | None = None,
    headless: bool = False,
    slow_mo: int = 300,
    save_trace: bool = True,
) -> None:
    ensure_local_url(base_url)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = OUT_DIR / "playwright_copilot_demo.png"
    failure_shot_path = OUT_DIR / "playwright_copilot_failure.png"
    trace_path = OUT_DIR / "playwright_copilot_trace.zip"

    console_errors: list[str] = []
    failed_requests: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, slow_mo=0 if headless else slow_mo)
        context = browser.new_context(viewport={"width": 1366, "height": 900})

        # 开启 Trace 录制：失败时可用 `playwright show-trace assets/playwright_copilot_trace.zip` 回放每一步 DOM 快照与网络请求
        if save_trace:
            context.tracing.start(screenshots=True, snapshots=True, sources=True)

        page = context.new_page()

        # 监听浏览器控制台报错和网络失败，便于失败排查
        page.on(
            "console",
            lambda msg: console_errors.append(f"[{msg.type}] {msg.text}")
            if msg.type == "error"
            else None,
        )
        page.on("pageerror", lambda err: console_errors.append(f"[pageerror] {err}"))
        page.on(
            "requestfailed",
            lambda req: failed_requests.append(
                f"{req.method} {req.url} -> {req.failure}"
            ),
        )

        try:
            # 1. 打开本地工作台，并同时等待页面初始化的 /api/products 返回成功
            print(f"[1/6] 打开本地工作台：{base_url}")
            with page.expect_response(
                lambda resp: "/api/products" in resp.url and resp.status == 200,
                timeout=10_000,
            ):
                page.goto(base_url, wait_until="domcontentloaded", timeout=10_000)

            # 2. 选择商品（先等待下拉框里的商品 <option> 渲染完成，避免选中空项）
            #    定位器说明：get_by_label 依赖 web/index.html 中的 <label for="productSelect">
            product_select = page.get_by_label("当前咨询商品")
            expect(product_select).to_be_visible()

            # 等待至少出现 2 个选项（第 0 项是默认空项“通用规则”，第 1 项起为已入库商品）
            page.wait_for_function(
                "() => document.querySelectorAll('#productSelect option').length >= 2",
                timeout=10_000,
            )

            if product_id:
                product_select.select_option(value=product_id)
                chosen_value = product_id
            else:
                # 默认选中第一个已入库商品（index=1）
                product_select.select_option(index=1)
                chosen_value = product_select.input_value()

            chosen_label = product_select.locator("option:checked").inner_text()
            print(f"[2/6] 已选择商品：{chosen_label} (value={chosen_value})")

            # 3. 填入虚构买家消息
            #    定位器说明：用语义化 label 定位 <textarea id="buyerMessage">
            buyer_input = page.get_by_label("买家最新提问（Ctrl+Enter 快速生成）")
            expect(buyer_input).to_be_editable()
            buyer_input.fill(DEMO_MESSAGE)
            print(f"[3/6] 已填入虚构买家消息：{DEMO_MESSAGE}")

            # 4. 点击「生成合规话术」按钮，同时等待后端 POST /api/assist 响应完成
            #    定位器说明：get_by_role("button", name=...) 是 Playwright 官方最推荐的可访问性定位器
            generate_btn = page.get_by_role("button", name="生成合规话术")
            print("[4/6] 点击「生成合规话术」并等待 /api/assist 返回...")
            with page.expect_response(
                lambda resp: resp.url.endswith("/api/assist")
                and resp.request.method == "POST",
                timeout=25_000,
            ) as assist_resp_info:
                generate_btn.click()

            assist_resp = assist_resp_info.value
            if assist_resp.status != 200:
                raise RuntimeError(
                    f"/api/assist 返回异常状态码 {assist_resp.status}: {assist_resp.text()}"
                )

            # 5. 使用 Web-First 自动等待断言，确认结果面板、尺码建议、引用依据和草稿都已渲染
            #    注意：不要写 time.sleep()！expect(...) 会在超时时间内自动轮询直到条件满足。
            print("[5/6] 等待尺码建议与引用依据出现...")
            result_panel = page.locator("#resultPanel")
            size_reco_box = page.locator("#sizeRecoBox")
            first_citation = page.locator("#citationsList .citation-item").first
            reply_draft = page.locator("#replyDraft")

            expect(result_panel).to_be_visible(timeout=20_000)
            expect(size_reco_box).to_be_visible(timeout=20_000)
            expect(size_reco_box).to_contain_text("尺码推荐", timeout=20_000)
            expect(first_citation).to_be_visible(timeout=20_000)
            expect(reply_draft).not_to_have_value("", timeout=20_000)

            # 读取页面实际展示的结果
            intent_text = page.locator("#resIntent").inner_text()
            confidence_text = page.locator("#resConfidence").inner_text()
            mode_text = page.locator("#resMode").inner_text()
            size_text = size_reco_box.inner_text()
            citation_count = page.locator("#citationsList .citation-item").count()
            draft_text = reply_draft.input_value()

            print("\n=== 本地工作台返回结果 ===")
            print(f"意图：{intent_text} | 置信度：{confidence_text} | 模式：{mode_text}")
            print(f"尺码建议：{size_text}")
            print(f"引用依据条数：{citation_count}")
            print(f"推荐话术草稿：{draft_text}")

            # 6. 截图并结束
            page.screenshot(path=str(screenshot_path), full_page=True)
            print(f"\n[6/6] 完成！截图已保存至：{screenshot_path}")

            if save_trace:
                context.tracing.stop()

        except (PlaywrightTimeoutError, PlaywrightError, Exception) as exc:
            print(f"\n❌ 执行失败：{exc}")
            try:
                page.screenshot(path=str(failure_shot_path), full_page=True)
                print(f"已保存失败现场截图：{failure_shot_path}")
            except Exception:
                pass
            if save_trace:
                try:
                    context.tracing.stop(path=str(trace_path))
                    print(
                        f"已保存排查 Trace：{trace_path}\n"
                        f"可用命令回放：.\\.venv\\Scripts\\playwright.exe show-trace {trace_path}"
                    )
                except Exception:
                    pass
            if console_errors:
                print("浏览器控制台错误：", *console_errors, sep="\n  - ")
            if failed_requests:
                print("网络请求失败：", *failed_requests, sep="\n  - ")
            raise
        finally:
            context.close()
            browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Playwright 本地 Copilot 工作台 E2E 学习示例"
    )
    parser.add_argument("--url", default=BASE_URL, help="本地工作台地址（仅限 localhost/127.0.0.1）")
    parser.add_argument("--product-id", default=None, help="指定商品 ID（不填默认选第一款商品）")
    parser.add_argument("--headless", action="store_true", help="无头模式运行（不显示浏览器窗口）")
    parser.add_argument("--slow-mo", type=int, default=300, help="有头模式下每步放慢毫秒数，方便观察")
    args = parser.parse_args()

    run_demo(
        base_url=args.url,
        product_id=args.product_id,
        headless=args.headless,
        slow_mo=args.slow_mo,
    )


if __name__ == "__main__":
    main()
