"""Isolated scheduling tests. Never install tasks, close windows or shut down a PC."""

import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import main
from src.utils import config, edge_shutdown as worker, shutdown_scheduler as scheduler
from src.utils.window_control import WindowInfo


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(scheduler, "_is_windows", lambda: True)
    monkeypatch.setattr(scheduler, "_run_schtasks", Mock(side_effect=AssertionError("No real tasks")))
    monkeypatch.setattr(worker, "_WindowsBackend", Mock(side_effect=AssertionError("No real windows")))
    monkeypatch.setattr(worker, "sys", SimpleNamespace(platform="win32", frozen=False))


@pytest.mark.parametrize(("at", "expected"), [
    ("0:00", "23:59"), ("00:01", "00:00"), ("01:00", "00:59"),
    ("23:59", "23:58"), ("7:05", "07:04"),
])
def test_one_minute_before(at, expected):
    assert scheduler.edge_close_time(at) == expected


def test_invalid_time_has_no_side_effects():
    assert not scheduler.register_shutdown_task("24:00").ok
    scheduler._run_schtasks.assert_not_called()


def test_packaged_helper_uses_quoted_executable_without_python(monkeypatch, tmp_path):
    exe = tmp_path / "업무 지원" / "WinCro.exe"
    monkeypatch.setattr(scheduler, "sys", SimpleNamespace(frozen=True, executable=str(exe)))
    assert scheduler._edge_command() == f'"{exe}" --close-edge-before-shutdown'


def test_dev_helper_uses_full_paths_with_spaces(monkeypatch, tmp_path):
    folder = tmp_path / "WinCro Dev"
    folder.mkdir()
    pythonw = folder / "pythonw.exe"
    pythonw.touch()
    monkeypatch.setattr(scheduler, "sys", SimpleNamespace(executable=str(folder / "python.exe")))
    monkeypatch.setattr(scheduler, "__file__", str(folder / "src" / "utils" / "shutdown_scheduler.py"))
    assert scheduler._edge_command() == (
        f'"{pythonw}" "{folder / "src" / "main.py"}" --close-edge-before-shutdown'
    )


@pytest.mark.parametrize("failed", [scheduler.TASK_NAME, scheduler.EDGE_TASK_NAME])
def test_removal_attempts_both_even_if_one_times_out(monkeypatch, failed):
    removed = []

    def run(args):
        if args[0] == "/Delete":
            removed.append(args[2])
            if args[2] == failed:
                raise subprocess.TimeoutExpired("schtasks", 15)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(scheduler, "_run_schtasks", run)
    result = scheduler.unregister_shutdown_task()
    assert not result.ok and result.status == "예약 해제 실패"
    assert removed == [scheduler.TASK_NAME, scheduler.EDGE_TASK_NAME]


def test_partial_registration_preserves_pc_and_reports_incomplete_pair(monkeypatch):
    def run(args):
        if args[2] == scheduler.EDGE_TASK_NAME:
            detail = "Access denied" if args[0] == "/Create" else "not found"
            return subprocess.CompletedProcess(args, 1, stderr=detail)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(scheduler, "_run_schtasks", run)
    result = scheduler.register_shutdown_task("00:00")
    assert not result.ok and "00:00" in result.detail
    status = scheduler.get_shutdown_task_status()
    assert not status.ok and status.status == "PC만 등록됨"


def test_mini_switch_persists_reloads_and_removes_both_tasks(monkeypatch, tmp_path):
    from src.ui import main_window

    # Run the actual save handler and read the JSON back via a fresh manager.
    file = tmp_path / "config.json"
    monkeypatch.setattr(config, "CONFIG_FILE", file)

    def manager():
        m = object.__new__(config.ConfigManager)
        m._config = config.AppConfig()
        m._source_read_failed = False
        m._load_status, m._load_error = "loaded", ""
        m._normalize_loaded_local_config = lambda _: False
        return m

    m = manager()
    m.get().system.shutdown_enabled = False
    m.get().system.shutdown_time = "00:00"
    assert m.save()
    tasks = {}

    def run(args):
        name = args[2]
        if args[0] == "/Create":
            tasks[name] = (args[args.index("/ST") + 1], args[args.index("/TR") + 1])
        elif args[0] == "/Delete":
            del tasks[name]
        elif name not in tasks:
            return subprocess.CompletedProcess(args, 1, stderr="not found")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(scheduler, "_run_schtasks", run)
    monkeypatch.setattr(main_window, "save_config", m.save)
    window = SimpleNamespace(
        _config=m.get(), _mini_auto_shutdown_var=Mock(), _mini_status=Mock(),
        _mini_auto_shutdown_label=Mock(), _mini_auto_shutdown_indicator=Mock(),
        _update_mini_auto_shutdown_label=Mock(),
    )
    for enabled, at, edge_at in [(True, "00:00", "23:59"), (True, "07:00", "06:59"), (False, "07:00", None)]:
        window._mini_auto_shutdown_var.get.return_value = enabled
        window._config.system.shutdown_time = at
        main_window.MainWindow._toggle_mini_auto_shutdown(window)
        restored = manager().load()
        assert restored.system == window._config.system
        assert restored.system.shutdown_enabled is enabled and restored.system.shutdown_time == at
        assert json.loads(file.read_text(encoding="utf8")) == m._config_to_dict(m.get())
        assert scheduler.get_shutdown_task_status().ok is enabled
        if enabled:
            assert tasks == {
                scheduler.TASK_NAME: (at, "shutdown.exe /s /f /t 0"),
                scheduler.EDGE_TASK_NAME: (edge_at, scheduler._edge_command()),
            }
        else:
            assert tasks == {}


def test_worker_requires_current_saved_time_and_enabled_switch(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "__file__", str(tmp_path / "src" / "utils" / "edge_shutdown.py"))
    monkeypatch.setattr(worker, "datetime", SimpleNamespace(now=lambda: datetime(2026, 1, 1, 23, 59, 1)))
    monkeypatch.setattr(worker, "is_shutdown_task_registered", lambda: True)
    path = tmp_path / "data" / "config.json"
    assert not worker._schedule_due()
    path.parent.mkdir()
    path.write_text("{", encoding="utf8")
    assert not worker._schedule_due()
    for enabled, at, due in [(False, "00:00", False), (True, "01:00", False), (True, "00:00", True)]:
        data = {"system": {"shutdown_enabled": enabled, "shutdown_time": at}}
        path.write_text(json.dumps(data), encoding="utf8")
        assert worker._schedule_due() is due
    monkeypatch.setattr(worker, "is_shutdown_task_registered", lambda: False)
    assert not worker._schedule_due()


def test_scheduled_entry_exits_before_admin_checks_or_gui(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["WinCro.exe", "--close-edge-before-shutdown"])
    monkeypatch.setattr(main, "check_dependencies", Mock(side_effect=AssertionError("No GUI")))
    monkeypatch.setattr(worker, "_schedule_due", lambda: False)
    assert main.main() == 0
    worker._WindowsBackend.assert_not_called()


@pytest.mark.parametrize(("scenario", "expected"), [
    ("open", [11, 12, 11, 12]), ("closed", [11, 12]), ("reused", [11, 12]),
    ("switched_off", [11, 12]), ("modal", []), ("webview", []),
])
def test_edge_only_graceful_close_and_bounded_retry(monkeypatch, scenario, expected):
    first = WindowInfo(11, 200, "MSEdge.exe", "Edge", process_creation_time=123)
    second = replace(first, handle=12, minimized=True)
    other = replace(first, handle=13, executable_name="msedgewebview2.exe")
    backend = Mock()
    backend.list_windows.return_value = [first, other, second]
    active = {w.handle: w for w in backend.list_windows.return_value}
    backend.get_window.side_effect = active.get
    monkeypatch.setattr(worker, "_WindowsBackend", lambda: backend)
    due = iter([True, scenario != "switched_off"])
    monkeypatch.setattr(worker, "_schedule_due", lambda: next(due))

    def wait(seconds):
        assert seconds == 10
        if scenario == "closed":
            active.clear()
        if scenario == "reused":
            active[11] = replace(first, process_creation_time=456)
            active[12] = replace(second, executable_name="other.exe")
        active[14] = replace(first, handle=14)

    monkeypatch.setattr(worker, "time", SimpleNamespace(sleep=wait))
    api = Mock()
    api.IsWindowEnabled.return_value = scenario != "modal"

    def class_name(handle, buf, length):
        buf.value = "Other" if scenario == "webview" else "Chrome_WidgetWin_1"
        return len(buf.value)

    api.GetClassNameW.side_effect = class_name
    monkeypatch.setattr(worker.ctypes, "WinDLL", lambda *a, **kw: api, raising=False)
    assert worker.close_edge_before_shutdown() == 0
    assert [c.args for c in api.PostMessageW.call_args_list] == [(h, 0x0010, 0, 0) for h in expected]
    backend.list_windows.assert_called_once_with()


def test_failed_removal_keeps_saved_off_for_next_startup(monkeypatch):
    from src.ui import main_window

    current = config.AppConfig()
    current.system.shutdown_enabled = True
    saved = []
    window = SimpleNamespace(
        _config=current, _mini_auto_shutdown_var=Mock(), _mini_status=Mock(),
        _mini_auto_shutdown_label=Mock(), _mini_auto_shutdown_indicator=Mock(),
        _update_mini_auto_shutdown_label=Mock(),
    )
    window._mini_auto_shutdown_var.get.return_value = False
    monkeypatch.setattr(main_window, "save_config", lambda: saved.append(current.system.shutdown_enabled) or True)
    monkeypatch.setattr(scheduler, "_run_schtasks", Mock(side_effect=OSError("Access denied")))
    main_window.MainWindow._toggle_mini_auto_shutdown(window)
    assert saved == [False] and current.system.shutdown_enabled is False
    assert "예약 확인 필요" in window._mini_status.configure.call_args.kwargs["text"]


def test_settings_report_partial_schedule_even_if_config_is_saved(monkeypatch):
    from src.ui import settings_view

    window = SimpleNamespace(_shutdown_status_label=Mock(), _show_message=Mock())
    monkeypatch.setattr(settings_view, "get_config", config.AppConfig)
    monkeypatch.setattr(scheduler, "sync_shutdown_task_from_config",
                        lambda _: scheduler.ShutdownScheduleResult(False, "Edge 예약 실패", "PC 예약 유지"))
    assert settings_view.SettingsView._sync_shutdown_schedule_from_settings(window) is False
    assert "Edge 예약 실패" in window._show_message.call_args.args[1]


def test_empty_desktop_does_not_sleep_or_launch_edge(monkeypatch):
    backend = Mock()
    backend.list_windows.return_value = []
    monkeypatch.setattr(worker, "_WindowsBackend", lambda: backend)
    monkeypatch.setattr(worker, "_schedule_due", lambda: True)
    monkeypatch.setattr(worker, "time", SimpleNamespace(sleep=Mock(side_effect=AssertionError("nothing to retry"))))
    assert worker.close_edge_before_shutdown() == 0
