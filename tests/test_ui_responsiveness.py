"""Behavior checks for responsive tabs and virtual lists. No Tk root or plan files."""

from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.analyzer.automation_models import AutomationRule
from src.database.models import Action
from src.ui import main_window, player_view
from src.ui.main_window import MainWindow
from src.ui.virtual_scroll import VirtualScrollFrame


def test_tab_burst_keeps_last_valid_page_and_skips_duplicate_clicks():
    host = object.__new__(MainWindow)
    host._views = {"recorder": object(), "player": object(), "guide": object()}
    host._view_factories = {}
    host._current_view = "recorder"
    host._pending_view_id = host._view_switch_after_id = None
    host._view_switch_token = 0
    queue = {}
    host.after_idle = lambda job: queue.setdefault(job, job)
    host.after_cancel = queue.pop
    host._set_nav_button_state = Mock()
    host._show_ready_view = Mock()
    for page in ["recorder", "player", "guide", "unknown", "guide"]:
        host._switch_view(page)
    assert len(queue) == 1
    next(iter(queue.values()))()
    host._set_nav_button_state.assert_called_once_with("guide")
    host._show_ready_view.assert_called_once_with(2, "guide")


def test_partial_tab_yields_ignores_stale_callback_and_resumes_once(monkeypatch):
    host = object.__new__(MainWindow)
    built = []
    page = SimpleNamespace(_layout_jobs=deque([lambda: built.append(1), lambda: built.append(2)]))
    host._views = {}
    host._building_views = {}
    host._view_factories = {"settings": Mock(return_value=page)}
    host._view_switch_token = 1
    host._resources_cleaned = False
    host.winfo_exists = lambda: True
    host._show_ready_view = Mock()
    queue = []
    host.after = lambda delay, fn, *args: queue.append(lambda: fn(*args))
    ticks = iter([0, .1, .2, .3])
    monkeypatch.setattr(main_window, "time", SimpleNamespace(perf_counter=lambda: next(ticks)))
    host._materialize_view(1, "settings", "recorder")
    assert built == [1] and "settings" not in host._views
    host._view_switch_token = 2
    queue.pop()()
    assert built == [1] and not host._show_ready_view.called
    host._materialize_view(2, "settings", "player")
    host._view_factories["settings"].assert_called_once_with()
    assert built == [1, 2] and host._views["settings"] is page
    assert not host._building_views
    host._show_ready_view.assert_called_once_with(2, "settings")


class Row:
    def __init__(self, parent=None, **config):
        self.config = config
        self.destroyed = False

    def configure(self, **config):
        self.config.update(config)

    place_configure = configure
    pack = configure

    def bind(self, *args, **kwargs):
        pass

    def destroy(self):
        self.destroyed = True

    def bind_item(self, item):
        self.item = item


def make_list():
    frame = object.__new__(VirtualScrollFrame)
    frame._container = Row()
    frame._canvas_window = 1
    frame._item_height = 80
    frame._buffer_count = 6
    frame._visible_widgets = {}
    frame._items = []
    frame._canvas = Mock()
    frame._canvas.winfo_height.return_value = 320
    frame._canvas.winfo_width.return_value = 800
    frame._canvas.yview.return_value = (0, .1)
    frame._destroy_callback = frame._update_callback = None
    frame._bind_mousewheel_recursive = lambda widget: None
    frame._origin_px = 0

    def render(parent, item, index):
        row = Row()
        row.bind_item(item)
        return row

    frame.set_render_callback(render)
    frame.enable_incremental_render(row_key=lambda item: "leaf", budget_ms=0)
    return frame


def test_long_jump_and_reload_keep_viewport_bounded_and_rebind_first():
    frame = make_list()
    frame.set_items(list(range(10000)))
    first = set(frame._visible_widgets.values())
    frame._canvas.yview.return_value = (.925, .9254)
    frame._render_visible_items()
    assert frame._visible_widgets[9250] in first
    assert len(frame._visible_widgets) < 20
    assert frame._origin_px > 0
    for index, row in frame._visible_widgets.items():
        assert row.item == index
        assert 0 <= row.config["y"] < 16000
        assert frame._origin_px + row.config["y"] == index * 80
    frame._canvas.yview.return_value = (0, 1)
    frame.set_items(["new"])
    assert frame._origin_px == 0 and frame._visible_widgets[0].item == "new"
    frame.set_items([])
    assert not frame._visible_widgets


def test_editor_same_id_reload_does_not_retain_old_model():
    frame = make_list()
    retired = []
    frame.set_destroy_callback(lambda data, *args: retired.append(data["rule"]))
    old, new = (AutomationRule(rule_id="1") for _ in range(2))
    frame.set_items([{"rule": old, "depth": 0}])
    row = frame._visible_widgets[0]
    frame.set_items([{"rule": new, "depth": 0}])
    assert row.destroyed and retired[0] is old
    assert frame._visible_widgets[0].item["rule"] is new


@pytest.mark.parametrize("kind", ["rule", "action"])
def test_compact_row_buttons_follow_current_item(monkeypatch, kind):
    for cls in ("CTkFrame", "CTkButton", "CTkLabel"):
        monkeypatch.setattr(player_view.ctk, cls, Row)
    if kind == "rule":
        dialog = object.__new__(player_view.PlanDetailDialog)
        dialog._selected_rule = dialog._running_rule_id = None
        dialog._rule_widgets = registry = {}
        dialog._edit_wait_time = edit = Mock()
        make_row = dialog._render_rule_item
        key = dialog._rule_row_key
        models = [AutomationRule(rule_id=str(i), wait_after=i) for i in (1, 2)]
    else:
        dialog = object.__new__(player_view.SequenceDetailDialog)
        dialog._selected_action = None
        dialog._action_widgets = registry = {}
        dialog._edit_wait_time_action = edit = Mock()
        make_row = dialog._render_action_item
        key = dialog._action_row_key
        models = [Action(action_type="click", action_id=str(i), wait_after=i) for i in (1, 2)]
    dialog._font = lambda *args: None
    dialog._collapsed_items = set()
    dialog._drag_data = {}
    a, b = [{kind: obj, "depth": 0, "index_str": str(i)} for i, obj in enumerate(models, 1)]
    assert key(a) is not None and key(a) == key(b)
    row = make_row(None, a, 0)
    row.bind_item(b)
    assert list(registry) == ["2"]
    button = registry["2"]["delay_btn"]
    assert button.config["text"] == player_view._format_delay_button_text(2, False)
    button.config["command"]()
    assert edit.call_args.args[0] is models[1]
    dialog._drag_data[kind] = models[1]
    assert key(b) is None
    dialog._drag_data.clear()
    models[1].children = [models[0]]
    assert key(b) is None


def test_render_budget_continues_with_latest_viewport(monkeypatch):
    from src.ui import virtual_scroll

    frame = make_list()
    frame.enable_incremental_render(budget_ms=4)
    frame._schedule_render = Mock()
    ticks = iter([0, .005, .010, .015])
    monkeypatch.setattr(virtual_scroll, "time", SimpleNamespace(perf_counter=lambda: next(ticks)))
    frame.set_items(list(range(500)))
    assert list(frame._visible_widgets) == [0]
    frame._schedule_render.assert_called_once()
    frame._canvas.yview.return_value = (.5, .51)
    frame._do_scheduled_render()
    assert list(frame._visible_widgets) == [250]


def test_late_image_result_does_not_overwrite_another_file(monkeypatch):
    from collections import OrderedDict
    from src.ui import analyzer_view, recorder_view

    queued = []
    view = object.__new__(recorder_view.RecorderView)
    view._media_thumbnail_cache = OrderedDict()
    view._media_thumbnail_refs = deque()
    view._decode_media_thumbnail = Mock(side_effect=lambda m: (m.path, 1, 1))
    monkeypatch.setattr(analyzer_view, "submit_thumbnail_task", lambda fn: fn())
    monkeypatch.setattr(recorder_view, "resolve_widget_ui_post", lambda _: queued.append)
    monkeypatch.setattr(recorder_view.ImageTk, "PhotoImage", lambda image, master: image)
    thumb = Row()
    thumb.winfo_exists = lambda: True
    a, b = [SimpleNamespace(path=x, size_bytes=3, modified_at=1, media_type="image")
            for x in ("a.png", "b.png")]
    view._render_media_thumbnail(thumb, a)
    view._render_media_thumbnail(thumb, b)
    queued[1]()
    queued[0]()
    assert thumb.image == thumb.config["image"] == b.path
    assert list(view._media_thumbnail_refs) == [b.path]
    view._render_media_thumbnail(thumb, b)
    assert view._decode_media_thumbnail.call_count == 2
    view._media_thumbnail_cache.clear()
    view._render_media_thumbnail(thumb, b)
    assert view._decode_media_thumbnail.call_count == 3


def test_collapsed_log_counts_filtered_records_without_drawing():
    from threading import Lock
    from src.ui.main_window import LogPanel

    panel = object.__new__(LogPanel)
    panel.winfo_exists = lambda: True
    panel._lock = Lock()
    panel._log_buffer = deque([("a", "INFO"), ("b", "ERROR"), ("c", "ERROR")])
    panel._selected_level = lambda: "ERROR"
    panel._expanded = False
    panel._update_count = Mock()
    panel._log_text = Mock()
    panel._flush_log_records([("c", "ERROR")])
    panel._update_count.assert_called_once_with(2)
    assert not panel._log_text.mock_calls


def test_display_scale_repositions_existing_rows_without_rebuilding(monkeypatch):
    from src.ui import virtual_scroll

    frame = make_list()
    frame._logical_item_height = frame._placed_height = 80
    frame._schedule_render = Mock()
    frame._apply_widget_scaling = lambda px: px * 1.5
    monkeypatch.setattr(virtual_scroll.ctk.CTkFrame, "_set_scaling", lambda *args: None)
    frame.set_items(list(range(1000)))
    frame._canvas.yview.return_value = (.6, .604)
    frame._render_visible_items()
    row = frame._visible_widgets[600]
    frame._set_scaling(1.5, 1.5)
    frame._canvas.yview_moveto.assert_called_with(.6)
    frame._render_visible_items()
    assert frame._item_height == 120
    assert frame._visible_widgets[600] is row
    assert row.config["y"] + frame._origin_px == 600 * 120
