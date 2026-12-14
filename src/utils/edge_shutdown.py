"""Interactive, best-effort Edge close for the minute before PC shutdown."""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from .json_utils import load_json_file
from .shutdown_scheduler import edge_close_time, is_shutdown_task_registered
from .window_control import WindowInfo, _WindowsBackend


def _schedule_due() -> bool:
    # Read only. Loading ConfigManager here would also start config migration.
    if getattr(sys, "frozen", False):
        root = Path(sys.executable).parent / "_internal"
    else:
        root = Path(__file__).resolve().parents[2]
    try:
        config = load_json_file(root / "data" / "config.json")
        system = config["system"]
        if system["shutdown_enabled"] is not True:
            return False
        scheduled = edge_close_time(system["shutdown_time"])
        return scheduled == datetime.now().strftime("%H:%M") and is_shutdown_task_registered()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _is_same_edge(original: WindowInfo, current: WindowInfo | None) -> bool:
    return (
        current is not None
        and current.executable_name.casefold() == "msedge.exe"
        and current.handle == original.handle
        and current.process_id == original.process_id
        and current.thread_id == original.thread_id
        and current.process_creation_time == original.process_creation_time
    )


def _request_close(backend, original: WindowInfo) -> bool:
    """Post the normal window close request, without activating or killing it."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.IsWindowEnabled.argtypes = [wintypes.HWND]
    user32.IsWindowEnabled.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL

    hwnd = original.handle
    class_name = ctypes.create_unicode_buffer(128)
    if not user32.GetClassNameW(hwnd, class_name, len(class_name)):
        return False
    # Leave confirmation dialogs alone, including a disabled owner window.
    if class_name.value != "Chrome_WidgetWin_1" or not user32.IsWindowEnabled(hwnd):
        return False
    if not _is_same_edge(original, backend.get_window(hwnd)):
        return False
    return bool(user32.PostMessageW(hwnd, 0x0010, 0, 0))  # WM_CLOSE


def close_edge_before_shutdown() -> int:
    """Scheduled process entry point. Never initiate PC shutdown here."""
    if sys.platform != "win32" or not _schedule_due():
        return 0
    try:
        backend = _WindowsBackend()
        windows = [w for w in backend.list_windows() if w.executable_name.casefold() == "msedge.exe"]
        if not windows:
            return 0
        for window in windows:
            _request_close(backend, window)
        time.sleep(10)
        # The user might have turned the switch off or opened a new window.
        if _schedule_due():
            for window in windows:
                _request_close(backend, window)
        return 0
    except OSError:
        return 1
