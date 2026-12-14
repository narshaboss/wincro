"""Windows scheduled shutdown integration for WinCro."""

from __future__ import annotations

import locale
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path


TASK_NAME = "WinCroDailyShutdown"
EDGE_TASK_NAME = "WinCroDailyEdgeClose"
_SYNC_LOCK = threading.RLock()
_TIME_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")


@dataclass(frozen=True)
class ShutdownScheduleResult:
    ok: bool
    status: str
    detail: str = ""


def normalize_shutdown_time(value: str) -> str:
    """Return a Task Scheduler compatible HH:MM time."""
    match = _TIME_RE.match(str(value or ""))
    if not match:
        raise ValueError("시간은 HH:MM 형식이어야 합니다")
    hour = int(match.group(1))
    minute = int(match.group(2))
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        raise ValueError("시간은 00:00-23:59 범위여야 합니다")
    return f"{hour:02d}:{minute:02d}"


def _is_windows() -> bool:
    return sys.platform.startswith("win")


def _run_schtasks(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["schtasks", *args],
        capture_output=True,
        text=True,
        # CREATE_NO_WINDOW uses the Windows OEM code page even if the
        # Python process was launched in UTF-8 mode.
        encoding="oem" if sys.platform == "win32" else locale.getpreferredencoding(False),
        errors="replace",
        timeout=15,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _task_missing_output(output: str) -> bool:
    """schtasks stderr is localized, so detect the common missing-task cases."""
    text = (output or "").lower()
    if any(
        marker in text
        for marker in (
            "cannot find",
            "could not find",
            "does not exist",
            "not found",
            "존재하지",
            "찾을 수 없",
        )
    ):
        return True
    return "작업이 없습니다" in text or "작업이 존재하지 않습니다" in text


def edge_close_time(shutdown_time: str) -> str:
    hour, minute = map(int, normalize_shutdown_time(shutdown_time).split(":"))
    previous = (hour * 60 + minute - 1) % (24 * 60)
    return f"{previous // 60:02d}:{previous % 60:02d}"


def _edge_command() -> str:
    # Task Scheduler does not inherit the application's working directory.
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        command = [str(executable)]
    else:
        pythonw = executable.with_name("pythonw.exe")
        script = Path(__file__).resolve().parents[1] / "main.py"
        command = [str(pythonw if pythonw.is_file() else executable), str(script)]
    return subprocess.list2cmdline([*command, "--close-edge-before-shutdown"])


def _task_operation(args: list[str], *, missing_ok=False) -> ShutdownScheduleResult:
    try:
        result = _run_schtasks(args)
    except (OSError, subprocess.SubprocessError) as exc:
        return ShutdownScheduleResult(False, "작업 오류", str(exc))
    if result.returncode == 0:
        return ShutdownScheduleResult(True, "미등록" if args[0] == "/Delete" else "등록됨")
    detail = (result.stderr or result.stdout or "").strip()
    if args[0] in ("/Query", "/Delete") and _task_missing_output(detail):
        return ShutdownScheduleResult(missing_ok, "미등록")
    return ShutdownScheduleResult(False, "작업 오류", detail)


def is_shutdown_task_registered() -> bool:
    return _is_windows() and _task_operation(["/Query", "/TN", TASK_NAME]).ok


def get_shutdown_task_status() -> ShutdownScheduleResult:
    if not _is_windows():
        return ShutdownScheduleResult(False, "미지원", "Windows에서만 지원됩니다")
    with _SYNC_LOCK:
        pc = _task_operation(["/Query", "/TN", TASK_NAME])
        edge = _task_operation(["/Query", "/TN", EDGE_TASK_NAME])
    if pc.ok and edge.ok:
        return ShutdownScheduleResult(True, "등록됨")
    if pc.status == edge.status == "미등록":
        return ShutdownScheduleResult(False, "미등록")
    if pc.status == "작업 오류" or edge.status == "작업 오류":
        return ShutdownScheduleResult(False, "조회 실패", pc.detail or edge.detail)
    return ShutdownScheduleResult(False, "PC만 등록됨" if pc.ok else "Edge만 등록됨")


def _create_daily(name: str, at: str, command: str, *, interactive=False) -> ShutdownScheduleResult:
    args = ["/Create", "/TN", name, "/SC", "DAILY", "/ST", at, "/TR", command]
    if interactive:
        args.append("/IT")  # Only the logged-in user's interactive desktop.
    return _task_operation([*args, "/F"])


def register_shutdown_task(shutdown_time: str, force: bool = True) -> ShutdownScheduleResult:
    if not _is_windows():
        return ShutdownScheduleResult(False, "미지원", "Windows에서만 지원됩니다")
    try:
        at = normalize_shutdown_time(shutdown_time)
    except ValueError as exc:
        return ShutdownScheduleResult(False, "시간 오류", str(exc))

    edge_at = edge_close_time(at)
    shutdown_args = "shutdown.exe /s" + (" /f" if force else "") + " /t 0"
    # The independent PC deadline must survive a missing or stalled browser.
    with _SYNC_LOCK:
        pc = _create_daily(TASK_NAME, at, shutdown_args)
        if not pc.ok:
            return ShutdownScheduleResult(False, "PC 예약 실패", pc.detail)
        edge = _create_daily(EDGE_TASK_NAME, edge_at, _edge_command(), interactive=True)
        if not edge.ok:
            return ShutdownScheduleResult(False, "Edge 예약 실패", f"PC {at} 예약 유지. {edge.detail}")
    return ShutdownScheduleResult(True, "등록됨", f"Edge {edge_at}, PC {at}, force={force}")


def _remove_task(name: str) -> ShutdownScheduleResult:
    query = _task_operation(["/Query", "/TN", name], missing_ok=True)
    if query.status == "미등록":
        return query
    return _task_operation(["/Delete", "/TN", name, "/F"], missing_ok=True)


def unregister_shutdown_task() -> ShutdownScheduleResult:
    if not _is_windows():
        return ShutdownScheduleResult(False, "미지원", "Windows에서만 지원됩니다")
    with _SYNC_LOCK:
        # Always attempt both, including after an access error or timeout.
        pc = _remove_task(TASK_NAME)
        edge = _remove_task(EDGE_TASK_NAME)
    failures = [f"{name} {result.detail}" for name, result in (("PC", pc), ("Edge", edge)) if not result.ok]
    if failures:
        return ShutdownScheduleResult(False, "예약 해제 실패", " / ".join(failures))
    return ShutdownScheduleResult(True, "미등록")


def sync_shutdown_task_from_config(system_config) -> ShutdownScheduleResult:
    # Startup runs in a worker. Read settings under the same lock as UI changes
    # so a late startup sync cannot reinstall a task after the user turns it off.
    with _SYNC_LOCK:
        if not bool(getattr(system_config, "shutdown_enabled", True)):
            return unregister_shutdown_task()
        at = str(getattr(system_config, "shutdown_time", "00:00") or "00:00")
        return register_shutdown_task(at, force=bool(getattr(system_config, "shutdown_force", True)))
