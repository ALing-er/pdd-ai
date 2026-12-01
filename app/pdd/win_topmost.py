"""Windows 原生窗口置顶控制（用于将 Copilot 伴侣小窗固定在屏幕最上方）。

Microsoft Edge / Chromium 窗口在失焦时会自动撤销外部设置的 WS_EX_TOPMOST，
因此开启置顶后由后台守护线程以 120ms 间隔静默保活（SWP_NOACTIVATE，不抢焦点）。
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from typing import Any

COPILOT_WINDOW_TITLE = "拼多多客服伴侣 Copilot 工作台"

_lock = threading.Lock()
_desired_topmost = False
_desired_title = COPILOT_WINDOW_TITLE
_keeper_thread: threading.Thread | None = None


def _win32_user32():
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    return user32


def find_window_hwnds(title_substr: str = COPILOT_WINDOW_TITLE) -> list[int]:
    if os.name != "nt":
        return []
    from ctypes import wintypes

    user32 = _win32_user32()
    hwnds: list[int] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        if title_substr in buf.value:
            hwnds.append(int(hwnd))
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return hwnds


def is_hwnd_topmost(hwnd: int) -> bool:
    if os.name != "nt":
        return False
    GWL_EXSTYLE = -20
    WS_EX_TOPMOST = 0x00000008
    ex_style = _win32_user32().GetWindowLongW(hwnd, GWL_EXSTYLE)
    return bool(ex_style & WS_EX_TOPMOST)


def _apply_once(topmost: bool, title_substr: str = COPILOT_WINDOW_TITLE) -> tuple[bool, int]:
    from ctypes import wintypes

    hwnds = find_window_hwnds(title_substr)
    if not hwnds:
        return False, 0
    HWND_TOPMOST = wintypes.HWND(-1)
    HWND_NOTOPMOST = wintypes.HWND(-2)
    SWP_NOMOVE = 0x0002
    SWP_NOSIZE = 0x0001
    SWP_NOACTIVATE = 0x0010
    flag = HWND_TOPMOST if topmost else HWND_NOTOPMOST
    user32 = _win32_user32()
    for hwnd in hwnds:
        user32.SetWindowPos(
            wintypes.HWND(hwnd), flag, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
        )
    return any(is_hwnd_topmost(h) for h in hwnds), len(hwnds)


def _keeper_loop() -> None:
    from ctypes import wintypes

    HWND_TOPMOST = wintypes.HWND(-1)
    SWP_NOMOVE = 0x0002
    SWP_NOSIZE = 0x0001
    SWP_NOACTIVATE = 0x0010
    user32 = _win32_user32()
    cached_hwnds: list[int] = []
    last_enum = 0.0

    while True:
        with _lock:
            active = _desired_topmost
            title = _desired_title
        if not active:
            time.sleep(0.25)
            continue
        now = time.monotonic()
        if not cached_hwnds or (now - last_enum) >= 1.5:
            cached_hwnds = find_window_hwnds(title)
            last_enum = now
        for hwnd in cached_hwnds:
            try:
                if user32.IsWindowVisible(hwnd) and not is_hwnd_topmost(hwnd):
                    user32.SetWindowPos(
                        wintypes.HWND(hwnd),
                        HWND_TOPMOST,
                        0,
                        0,
                        0,
                        0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                    )
            except Exception:
                pass
        time.sleep(0.12)


def _ensure_keeper() -> None:
    global _keeper_thread
    if os.name != "nt":
        return
    with _lock:
        if _keeper_thread is None or not _keeper_thread.is_alive():
            _keeper_thread = threading.Thread(
                target=_keeper_loop, name="copilot-topmost-keeper", daemon=True
            )
            _keeper_thread.start()


def get_status(title: str | None = None) -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "found": False, "topmost": False, "matched": 0}
    hwnds = find_window_hwnds(title or COPILOT_WINDOW_TITLE)
    with _lock:
        desired = _desired_topmost
    return {
        "supported": True,
        "found": bool(hwnds),
        "topmost": desired or any(is_hwnd_topmost(h) for h in hwnds),
        "matched": len(hwnds),
    }


def set_topmost(topmost: bool, title: str | None = None) -> dict[str, Any]:
    global _desired_topmost, _desired_title
    if os.name != "nt":
        return {"ok": False, "supported": False, "topmost": False, "matched": 0}
    target_title = title or COPILOT_WINDOW_TITLE
    with _lock:
        _desired_topmost = bool(topmost)
        _desired_title = target_title
    if topmost:
        _ensure_keeper()
    actual, matched = _apply_once(topmost, target_title)
    if matched == 0:
        return {
            "ok": False,
            "supported": True,
            "topmost": False,
            "matched": 0,
            "detail": "未找到 Copilot 窗口",
        }
    return {
        "ok": actual == topmost,
        "supported": True,
        "topmost": actual,
        "matched": matched,
        "detail": "" if actual == topmost else "系统拒绝修改窗口置顶状态（可能目标窗口以管理员权限运行）",
    }
