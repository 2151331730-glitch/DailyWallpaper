# tests/test_ui_smoke.py
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from dailywallpaper.state.machine import TickResult
from dailywallpaper.ui.commands import UiState
from dailywallpaper.ui.tray import TrayIcon


class _Service:
    def __init__(self):
        self.paused = False
        self.pauses = []
        self.changed = 0

    def snapshot(self):
        return UiState(today_changed=False, paused=self.paused, can_change=True)

    def pause(self, days):
        self.pauses.append(days)
        self.paused = True

    def resume(self):
        self.paused = False

    def change_now(self):
        self.changed += 1
        return TickResult("applied")

    def is_busy(self):
        return False

    def undo(self):
        return True


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    # Widgets outliving the QApplication crash the interpreter at exit under
    # the offscreen platform; tear them down while the app is still alive.
    app.closeAllWindows()
    for widget in QApplication.allWidgets():
        widget.deleteLater()
    app.processEvents()


def test_tray_has_the_documented_menu(qapp):
    tray = TrayIcon(_Service(), on_open=lambda: None, on_quit=lambda: None)

    labels = [action.text() for action in tray.menu.actions() if action.text()]

    assert labels[:7] == [
        "今日壁纸", "换一张", "撤销上一张", "评分…", "壁纸声音",
        "暂停自动更换", "设置",
    ]
    assert labels[-1] == "退出"


def test_pause_menu_offers_day_week_forever(qapp):
    tray = TrayIcon(_Service(), on_open=lambda: None, on_quit=lambda: None)

    labels = [action.text() for action in tray.pause_menu.actions()]

    assert labels == ["1 天", "7 天", "直到手动恢复"]


def test_pause_action_calls_the_service(qapp):
    service = _Service()
    tray = TrayIcon(service, on_open=lambda: None, on_quit=lambda: None)

    tray.pause_menu.actions()[1].trigger()

    assert service.pauses == [7]


def test_change_action_is_disabled_when_today_changed(qapp):
    class _Blocked(_Service):
        def snapshot(self):
            return UiState(today_changed=True, paused=False, can_change=False)

    tray = TrayIcon(_Blocked(), on_open=lambda: None, on_quit=lambda: None)

    assert tray.change_action.isEnabled() is False


def test_change_action_triggers_a_change(qapp):
    service = _Service()
    tray = TrayIcon(service, on_open=lambda: None, on_quit=lambda: None)

    tray.change_action.trigger()

    assert service.changed == 1


def test_state_switch_does_not_crash(qapp):
    tray = TrayIcon(_Service(), on_open=lambda: None, on_quit=lambda: None)

    for kind in ("idle", "busy", "changed", "error"):
        tray.set_state(kind)


def test_tray_tooltip_names_the_state(qapp):
    tray = TrayIcon(_Service(), on_open=lambda: None, on_quit=lambda: None)

    tray.set_state("busy")
    assert "正在更换" in tray.toolTip()

    tray.set_state("changed")
    assert "今日已更新" in tray.toolTip()

    tray.set_state("nonsense")  # unknown states fall back to idle
    assert "待机" in tray.toolTip()


def test_paused_service_offers_resume_instead_of_the_menu(qapp):
    service = _Service()
    service.paused = True
    tray = TrayIcon(service, on_open=lambda: None, on_quit=lambda: None)

    assert tray.pause_action.text() == "恢复自动更换"
    assert tray.pause_action.menu() is None
    tray.pause_action.trigger()
    assert service.paused is False


def test_folder_action_opens_the_wallpapers_dir(qapp, tmp_path, monkeypatch):
    from PySide6.QtGui import QDesktopServices

    opened = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        staticmethod(lambda url: opened.append(url.toLocalFile())),
    )
    tray = TrayIcon(
        _Service(), on_open=lambda: None, on_quit=lambda: None,
        wallpapers_dir=tmp_path,
    )

    tray.folder_action.trigger()

    assert opened == [tmp_path.as_posix()]
    assert any(action.text() == "打开壁纸文件夹" for action in tray.menu.actions())


def test_settings_action_opens_the_window(qapp):
    opened = []
    tray = TrayIcon(_Service(), on_open=lambda: opened.append(1), on_quit=lambda: None)

    tray.settings_action.trigger()

    assert opened == [1]


def test_the_tray_settings_entry_lands_on_the_settings_tab(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.commands import CommandService
    from dailywallpaper.ui.shell import UiShell

    cfg, path = _config_file(tmp_path)
    conn = connect(tmp_path / "app.db")
    migrate(conn)

    class _Clock:
        def now(self):
            from datetime import datetime

            return datetime(2026, 11, 21, 12, 0)

    service = CommandService(conn, cfg.app, _Clock(), None, None)
    service.full_config = cfg
    service.config_path = path
    shell = UiShell(service, None, on_quit=lambda: None)
    try:
        shell.tray.settings_action.trigger()
        assert shell.window.tabs.currentWidget() is shell.window.settings

        from dataclasses import replace

        shell._settings_saved(replace(cfg, budget=replace(cfg.budget, monthly_cny=25.0)))
        assert shell.window.cost.budget_cny == 25.0
        assert shell.window.config.budget.monthly_cny == 25.0
    finally:
        shell.poll_timer.stop()
        shell.window.hide()


def test_main_window_shows_the_latest_decision(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.main_window import MainWindow

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into wallpapers(source,source_id,title,created_at)"
        " values('bing','1','测试壁纸','x')"
    )
    conn.execute(
        "insert into decisions(decision_date,wallpaper_id,explore_score,personalize_score,"
        "final_score,reason,status,created_at)"
        " values('2026-10-18',1,70,80,74.5,'reason','applied','x')"
    )
    conn.commit()

    window = MainWindow(_Service(), conn)
    window.refresh()

    assert "测试壁纸" in window.title_label.text()
    assert "74.5" in window.score_label.text()


def test_refresh_resolves_the_current_wallpaper_once(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.main_window import MainWindow

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    window = MainWindow(_Service(), conn)
    calls = []
    window._current_wallpaper_id = lambda: (calls.append(1), 1)[1]

    window.refresh()

    # The poll runs every 2 s; resolving twice doubled a whole-table scan.
    assert calls == [1]


def test_closing_the_window_hides_it(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.main_window import MainWindow

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    window = MainWindow(_Service(), conn)
    window.show()
    window.close()

    assert window.isVisible() is False


def test_window_without_history_does_not_crash(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.main_window import MainWindow

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    window = MainWindow(_Service(), conn)

    assert window.title_label.text() == ""


def test_shell_wires_tray_and_window(qapp, tmp_path):
    from datetime import datetime

    from dailywallpaper.config import AppSection
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.state.machine import TickResult
    from dailywallpaper.ui.commands import CommandService
    from dailywallpaper.ui.shell import UiShell

    class _Clock:
        def now(self):
            return datetime(2026, 10, 18, 9, 0)

    class _Machine:
        def tick(self, dry_run=False):
            return TickResult("kept")

    class _Apply:
        def undo_last(self):
            return True

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    service = CommandService(conn, AppSection(), _Clock(), _Machine(), _Apply())

    shell = UiShell(service, _Machine(), on_quit=lambda: None)

    assert shell.tray is not None
    assert shell.window is not None
    shell.poll_timer.stop()


def test_worker_ticks_once_on_start_with_its_own_machine():
    import threading

    from dailywallpaper.ui.worker import Worker

    seen = threading.Event()

    class _M:
        def tick(self, dry_run=False, manual=False, startup=False):
            seen.set()

    worker = Worker(lambda: _M(), interval=60)
    worker.start()
    try:
        assert seen.wait(2) is True
    finally:
        worker.stop()


def test_worker_warms_the_shortlist_after_the_startup_tick():
    import threading
    from datetime import datetime

    from dailywallpaper.ui.worker import Worker

    warmed = threading.Event()

    class _Pipeline:
        def prepare(self, now, force=False, dry_run=False):
            warmed.set()

    class _Clock:
        def now(self):
            return datetime(2026, 10, 19, 12, 0)

    class _M:
        pipeline = _Pipeline()
        clock = _Clock()

        def tick(self, dry_run=False, manual=False, startup=False):
            pass

    worker = Worker(lambda: _M(), interval=60)
    worker.start()
    try:
        assert warmed.wait(2) is True
    finally:
        worker.stop()


def test_worker_fetches_on_boot_and_refills_from_disk_afterwards():
    """The boot pass may go to the network; every later refill may not.

    A restart empties the in-memory shortlist while the day stays marked as
    prepared, so the disk holds the only material a click can draw on. A
    network rebuild on the tick thread is what made "换一张" wait 34-65 s.
    """
    import threading
    from datetime import datetime

    from dailywallpaper.ui.worker import Worker

    parked = threading.Event()
    calls = []

    class _Pipeline:
        def __init__(self):
            self.shortlist = []

        def prepare(self, now, force=False, dry_run=False):
            calls.append("prepare")
            self.shortlist = []

        def prepare_local(self, now):
            calls.append("prepare_local")
            self.shortlist = ["candidate"]
            return True

        def prepare_next(self, now):
            parked.set()
            return True

    class _Clock:
        def now(self):
            return datetime(2026, 10, 19, 12, 0)

    class _M:
        pipeline = _Pipeline()
        clock = _Clock()

        def tick(self, dry_run=False, manual=False, startup=False):
            pass

    worker = Worker(lambda: _M(), interval=60)
    worker.start()
    try:
        assert parked.wait(2) is True
    finally:
        worker.stop()

    assert calls == ["prepare", "prepare_local"]


def test_worker_refill_after_a_click_never_touches_the_network():
    from datetime import datetime

    from dailywallpaper.ui.worker import Worker

    calls = []

    class _Pipeline:
        shortlist = []

        def prepare(self, now, force=False, dry_run=False):
            calls.append("prepare")

        def prepare_local(self, now):
            calls.append("prepare_local")
            self.shortlist = ["candidate"]
            return True

    class _Clock:
        def now(self):
            return datetime(2026, 10, 19, 12, 0)

    class _M:
        pipeline = _Pipeline()
        clock = _Clock()

    worker = Worker(lambda: _M(), interval=60)
    worker._machine = _M()
    worker._warm_shortlist()

    assert calls == ["prepare_local"]


def _warming_worker(shortlist):
    from datetime import datetime

    from dailywallpaper.ui.worker import Worker

    calls = []

    class _Pipeline:
        def __init__(self):
            self.shortlist = list(shortlist)

        def prepare(self, now, force=False, dry_run=False):
            calls.append("prepare")

        def prepare_local(self, now):
            calls.append("prepare_local")
            return True

        def prepare_next(self, now):
            calls.append("prepare_next")
            return True

    class _Clock:
        def now(self):
            return datetime(2026, 10, 19, 12, 0)

    class _M:
        def __init__(self):
            self.pipeline = _Pipeline()
            self.clock = _Clock()

    worker = Worker(lambda: _M(), interval=60)
    worker._machine = _M()
    return worker, calls


def test_a_queued_click_is_not_made_to_wait_behind_the_warm_up():
    worker, calls = _warming_worker([])
    worker._manual.set()

    worker._warm_shortlist()

    assert calls == []


def test_a_queue_that_still_holds_candidates_is_not_rebuilt_from_scratch():
    # prepare_local re-ranks the whole pool; calling it after every click put
    # ~3 s of work on the thread that answers the next click.
    worker, calls = _warming_worker(["candidate"])

    worker._warm_shortlist()

    assert calls == ["prepare_next"]


def test_a_click_on_a_long_queue_still_parks_the_next_wallpaper(monkeypatch):
    """2026-11-17 17:16: the click consumed the parked file, the queue still
    held 36, and nothing was parked again -- the next click downloaded on the
    spot (10.6 s) and the next boot waited two minutes for the network pass.
    """
    import threading
    import time

    from dailywallpaper.ui import worker as worker_mod

    monkeypatch.setattr(worker_mod, "_screen_is_busy", lambda: False)
    worker, calls = _warming_worker(["candidate"] * 36)
    parked_after_click = threading.Event()
    pipeline = worker._machine.pipeline
    original = pipeline.prepare_next

    def prepare_next(now):
        if calls.count("prepare_next") >= 1:  # the boot pass parks first
            parked_after_click.set()
        return original(now)

    pipeline.prepare_next = prepare_next

    class _Result:
        action = "applied"
        reason = ""

    machine = worker._machine
    machine.tick = lambda **kwargs: _Result()
    worker.machine_factory = lambda: machine
    worker.start()
    try:
        deadline = time.monotonic() + 2
        while "prepare_next" not in calls:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert worker.change_now() is True
        assert parked_after_click.wait(2) is True
    finally:
        worker.stop()

    assert "prepare_local" not in calls


def test_worker_is_busy_only_while_a_click_is_answered(monkeypatch):
    """Background passes run for minutes and a click cuts them short.

    Counting them as busy greyed "换一张" out as "正在更换…" for 148 s on
    2026-11-19 while a retry pass nobody asked for was running.
    """
    import threading
    import time

    from dailywallpaper.ui import worker as worker_mod
    from dailywallpaper.ui.worker import Worker

    monkeypatch.setattr(worker_mod, "_screen_is_busy", lambda: False)
    background = threading.Event()
    release_background = threading.Event()
    clicked = threading.Event()
    release_click = threading.Event()

    class _Result:
        action = "applied"
        reason = ""

    class _M:
        pipeline = None
        clock = None

        def tick(self, dry_run=False, manual=False, startup=False):
            if manual:
                clicked.set()
                release_click.wait(5)
            else:
                background.set()
                release_background.wait(5)
            return _Result()

    worker = Worker(lambda: _M(), interval=60)
    worker.start()
    try:
        assert background.wait(2) is True
        assert worker.busy() is False

        assert worker.change_now() is True
        assert worker.busy() is True
        release_background.set()
        assert clicked.wait(2) is True
        assert worker.busy() is True

        release_click.set()
        deadline = time.monotonic() + 2
        while worker.busy():
            assert time.monotonic() < deadline
            time.sleep(0.01)
    finally:
        release_background.set()
        release_click.set()
        worker.stop()


def test_a_changed_intent_reruns_today_s_pass_and_parks_from_it(
    monkeypatch, tmp_path
):
    """The pool is thrown away on the tick thread, then the network pass runs
    and parks its pick -- a new search is fetched now instead of tomorrow."""
    import time
    from datetime import datetime

    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui import worker as worker_mod
    from dailywallpaper.ui.worker import Worker

    monkeypatch.setattr(worker_mod, "_screen_is_busy", lambda: False)
    db = tmp_path / "app.db"
    ui_conn = connect(db)
    migrate(ui_conn)
    calls = []

    class _Pipeline:
        def __init__(self):
            self.shortlist = ["old"]

        def invalidate(self, now):
            calls.append("invalidate")
            self.shortlist = []

        def prepare(self, now, force=False, dry_run=False):
            calls.append("prepare")
            self.shortlist = ["fresh"]

        def prepare_local(self, now):
            calls.append("prepare_local")
            return True

        def prepare_next(self, now):
            calls.append("prepare_next")
            return True

    class _Clock:
        def now(self):
            return datetime(2026, 10, 28, 17, 42)

    class _Result:
        action = "already_changed"
        reason = ""

    class _M:
        def __init__(self):
            self.pipeline = _Pipeline()
            self.clock = _Clock()
            self.conn = connect(db)  # built on the worker's own thread

        def tick(self, dry_run=False, manual=False, startup=False):
            calls.append("tick")
            return _Result()

    worker = Worker(_M, interval=0.05)
    worker.start()
    try:
        deadline = time.monotonic() + 2
        while calls.count("tick") < 2:  # the boot tick and one periodic tick
            assert time.monotonic() < deadline
            time.sleep(0.01)
        ui_conn.execute("insert into state(key,value) values('pool_dirty','1')")
        ui_conn.commit()
        while "invalidate" not in calls or "prepare_next" not in calls[
            calls.index("invalidate"):
        ]:
            assert time.monotonic() < deadline
            time.sleep(0.01)
    finally:
        worker.stop()

    after = calls[calls.index("invalidate"):]
    assert after[:4] == ["invalidate", "tick", "prepare", "prepare_next"]


def test_poll_shows_busy_while_the_worker_works(qapp, tmp_path):
    from datetime import datetime

    from dailywallpaper.config import AppSection
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.state.machine import TickResult
    from dailywallpaper.ui.commands import CommandService
    from dailywallpaper.ui.shell import UiShell

    class _Clock:
        def now(self):
            return datetime(2026, 10, 18, 9, 0)

    class _Machine:
        def tick(self, dry_run=False):
            return TickResult("kept")

    class _Apply:
        def undo_last(self):
            return True

    class _Worker:
        last_action = ""

        def busy(self):
            return True

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    service = CommandService(conn, AppSection(), _Clock(), _Machine(), _Apply())
    shell = UiShell(service, _Machine(), on_quit=lambda: None, worker=_Worker())
    try:
        shell._poll()
        assert "正在更换" in shell.tray.toolTip()
    finally:
        shell.poll_timer.stop()


def test_worker_ignores_a_second_manual_request_while_busy():
    from dailywallpaper.ui.worker import Worker

    worker = Worker(lambda: object(), interval=60)

    assert worker.change_now() is True
    assert worker.change_now() is False


def test_worker_defers_a_tick_while_a_fullscreen_app_owns_the_screen(monkeypatch):
    from dailywallpaper.ui import worker as worker_mod
    from dailywallpaper.ui.worker import Worker

    monkeypatch.setattr(worker_mod, "_screen_is_busy", lambda: True)
    ticks = []

    class _M:
        pipeline = None
        clock = None

        def tick(self, **kwargs):
            ticks.append(kwargs)

    worker = Worker(lambda: _M(), interval=60)
    worker._machine = _M()
    worker._tick_once(manual=True)

    # No fetch, no vision, no apply: the next tick does the work.
    assert ticks == []
    assert worker.last_action == "deferred"
    assert worker.last_result == (
        "deferred", "全屏应用正在运行，退出后会补上这一张", True
    )


def test_a_deferred_click_is_run_once_the_screen_is_free(monkeypatch):
    """The click is owed a change, and owes the user exactly one message."""
    from dailywallpaper.ui import worker as worker_mod
    from dailywallpaper.ui.worker import Worker

    busy = {"on": True}
    monkeypatch.setattr(worker_mod, "_screen_is_busy", lambda: busy["on"])
    ticks = []

    class _Result:
        action = "applied"
        reason = ""

    class _M:
        pipeline = None
        clock = None

        def tick(self, **kwargs):
            ticks.append(kwargs)
            return _Result()

    worker = Worker(lambda: _M(), interval=60)
    worker._machine = _M()
    worker._tick_once(manual=True)

    assert worker._pending_manual is True
    announced = worker.result_seq

    # Still in the game: the retry waits, and it does not bubble again.
    worker._tick_once(manual=True)
    assert ticks == []
    assert worker.result_seq == announced
    assert worker._pending_manual is True

    busy["on"] = False
    worker._tick_once(manual=True)

    assert worker._pending_manual is False
    assert ticks == [{"manual": True, "startup": False}]


def test_worker_still_runs_the_startup_tick_while_the_screen_is_busy(monkeypatch):
    """The pool still gets built after a reboot; only the swap itself waits."""
    from dailywallpaper.ui import worker as worker_mod
    from dailywallpaper.ui.worker import Worker

    monkeypatch.setattr(worker_mod, "_screen_is_busy", lambda: True)
    ticks = []

    class _Result:
        action = "kept"
        reason = ""

    class _M:
        pipeline = None
        clock = None

        def tick(self, **kwargs):
            ticks.append(kwargs)
            return _Result()

    worker = Worker(lambda: _M(), interval=60)
    worker._machine = _M()
    worker._tick_once(startup=True)

    assert len(ticks) == 1
    assert worker.last_action == "kept"


def test_a_deferred_click_says_why_nothing_changed(qapp, tmp_path):
    from datetime import datetime

    from dailywallpaper.config import AppSection
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.state.machine import TickResult
    from dailywallpaper.ui.commands import CommandService
    from dailywallpaper.ui.shell import UiShell

    class _Clock:
        def now(self):
            return datetime(2026, 10, 18, 9, 0)

    class _Machine:
        def tick(self, dry_run=False):
            return TickResult("kept")

    class _Apply:
        def undo_last(self):
            return True

    class _Worker:
        last_action = "deferred"
        result_seq = 1
        last_result = ("deferred", "全屏应用正在运行，退出后会补上这一张", True)

        def busy(self):
            return False

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    service = CommandService(conn, AppSection(), _Clock(), _Machine(), _Apply())
    shell = UiShell(service, _Machine(), on_quit=lambda: None, worker=_Worker())
    messages = []
    shell.tray.notify = lambda title, message: messages.append((title, message))
    try:
        shell._poll()
    finally:
        shell.poll_timer.stop()

    assert messages == [("稍后再换", "全屏应用正在运行，退出后会补上这一张")]


def test_rating_dialog_saves_a_score_and_comment(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.recommend.ratings import RatingsService
    from dailywallpaper.ui.rating_dialog import RatingDialog

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,created_at) values('t','1','x')")
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    conn.commit()

    dialog = RatingDialog(RatingsService(conn), wid)
    dialog.comment_edit.setText("太暗")
    dialog.score_buttons[8].click()

    assert dialog.chosen == 8
    row = conn.execute("select rating, comment from ratings").fetchone()
    assert row["rating"] == 8
    assert row["comment"] == "太暗"


def test_rating_dialog_stays_open_after_saving(qapp, tmp_path):
    from PySide6.QtWidgets import QDialog

    from dailywallpaper.db import connect, migrate
    from dailywallpaper.recommend.ratings import RatingsService
    from dailywallpaper.ui.rating_dialog import RatingDialog

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,created_at) values('t','1','x')")
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    conn.commit()

    dialog = RatingDialog(RatingsService(conn), wid)
    dialog.score_buttons[8].click()

    assert dialog.chosen == 8
    assert dialog.result() != QDialog.DialogCode.Accepted
    assert "已保存" in dialog.hint_label.text()


def test_a_comment_typed_after_the_score_updates_the_saved_row(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.recommend.ratings import RatingsService
    from dailywallpaper.ui.rating_dialog import RatingDialog

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,created_at) values('t','1','x')")
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    conn.commit()

    dialog = RatingDialog(RatingsService(conn), wid)
    dialog.score_buttons[8].click()
    dialog.comment_edit.setText("太暗")
    dialog.comment_edit.editingFinished.emit()

    row = conn.execute("select rating, comment from ratings").fetchone()
    assert row["rating"] == 8
    assert row["comment"] == "太暗"


def test_rating_dialog_opens_at_the_bottom_right(qapp, tmp_path):
    from PySide6.QtGui import QGuiApplication

    from dailywallpaper.db import connect, migrate
    from dailywallpaper.recommend.ratings import RatingsService
    from dailywallpaper.ui.rating_dialog import RatingDialog, CORNER_MARGIN

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,created_at) values('t','1','x')")
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    conn.commit()

    dialog = RatingDialog(RatingsService(conn), wid)
    dialog.show()
    qapp.processEvents()
    area = QGuiApplication.primaryScreen().availableGeometry()
    try:
        assert dialog.x() == area.right() - dialog.width() - CORNER_MARGIN + 1
        assert dialog.y() == area.bottom() - dialog.height() - CORNER_MARGIN + 1
    finally:
        dialog.close()


def test_rating_dialog_has_no_quick_reasons_anymore(qapp):
    import dailywallpaper.ui.rating_dialog as dialog

    assert not hasattr(dialog, "QUICK_REASONS")


def test_history_page_lists_recent_decisions(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.recommend.ratings import RatingsService
    from dailywallpaper.ui.history_page import HistoryPage

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into wallpapers(source,source_id,title,created_at) values('bing','1','历史图','x')"
    )
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    conn.execute(
        "insert into decisions(decision_date,wallpaper_id,explore_score,"
        "personalize_score,final_score,reason,status,created_at)"
        " values('2026-10-17',?,'70','80','74.5','r','applied','x')",
        (wid,),
    )
    conn.commit()

    page = HistoryPage(RatingsService(conn), on_undo=lambda: True)
    page.refresh()

    assert page.row_count == 1


def test_main_window_has_today_and_history_tabs(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.main_window import MainWindow

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    window = MainWindow(_Service(), conn)

    assert [window.tabs.tabText(i) for i in range(window.tabs.count())] == [
        "今日", "历史", "成本"
    ]


def test_tray_keeps_quick_ratings_out_of_the_menu(qapp):
    tray = TrayIcon(_Service(), on_open=lambda: None, on_quit=lambda: None)

    labels = [action.text() for action in tray.menu.actions() if action.text()]

    assert "评分…" in labels
    assert "喜欢" not in labels
    assert "中性" not in labels
    assert "不喜欢" not in labels


def test_tray_rate_action_calls_back(qapp):
    seen = []
    tray = TrayIcon(
        _Service(), on_open=lambda: None, on_quit=lambda: None,
        on_rate=lambda: seen.append(1),
    )

    tray.rate_action.trigger()

    assert seen == [1]


def test_cost_page_shows_spend_and_models(qapp, tmp_path):
    from datetime import datetime

    from dailywallpaper.cost.report import CostService
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.cost_page import CostPage

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into api_usage(ts,provider,model,purpose,cost_cny,status_code)"
        " values('2026-10-02T09:00:00','zhipu','glm-x','screen',0.5,200)"
    )
    conn.commit()

    class _Clock:
        def now(self):
            return datetime(2026, 10, 18, 12, 0)

    page = CostPage(CostService(conn, _Clock()), 10.0)
    page.refresh()

    assert "0.50" in page.spent_label.text()
    assert page.table.rowCount() == 1


def test_cost_page_handles_an_empty_ledger(qapp, tmp_path):
    from datetime import datetime

    from dailywallpaper.cost.report import CostService
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.cost_page import CostPage

    conn = connect(tmp_path / "app.db")
    migrate(conn)

    class _Clock:
        def now(self):
            return datetime(2026, 10, 18, 12, 0)

    page = CostPage(CostService(conn, _Clock()), 10.0)
    page.refresh()

    assert "0.00" in page.spent_label.text()
    assert page.table.rowCount() == 0


def _config_file(tmp_path):
    from dailywallpaper.config import (
        AppSection, BudgetSection, Config, RetentionSection, SourcesSection,
        ToolsSection, VisionSection, WallpaperEngineSection, WallpaperSection,
        WeatherSection, save_config,
    )

    cfg = Config(
        AppSection(), SourcesSection(), VisionSection(), BudgetSection(),
        WeatherSection(), WallpaperSection(), WallpaperEngineSection(),
        ToolsSection(), RetentionSection(),
    )
    path = tmp_path / "config.toml"
    save_config(path, cfg)
    return cfg, path


class _RecordingAutostart:
    """Keeps the settings tests off the real HKCU Run key."""

    def __init__(self):
        self.calls = []

    def sync(self, wanted):
        self.calls.append(wanted)


def test_settings_page_saves_a_valid_change(qapp, tmp_path):
    from dailywallpaper.config import load_config
    from dailywallpaper.ui.settings_page import SettingsPage

    cfg, path = _config_file(tmp_path)
    page = SettingsPage(cfg, path, autostart=_RecordingAutostart())
    page.daily_time_edit.setText("07:15")

    assert page.save() is True
    assert load_config(path).app.daily_time == "07:15"


def test_settings_page_rejects_an_invalid_time(qapp, tmp_path):
    from dailywallpaper.config import load_config
    from dailywallpaper.ui.settings_page import SettingsPage

    cfg, path = _config_file(tmp_path)
    page = SettingsPage(cfg, path, autostart=_RecordingAutostart())
    page.daily_time_edit.setText("25:99")

    assert page.save() is False
    assert load_config(path).app.daily_time == "08:30"


def test_a_new_weather_city_brings_its_coordinates(qapp, tmp_path, monkeypatch):
    """Only the name used to be saved; the forecast kept asking for Beijing."""
    from dailywallpaper.config import load_config
    from dailywallpaper.recommend import weather
    from dailywallpaper.ui.settings_page import SettingsPage

    asked = []

    def fake_geocode(session, name):
        asked.append(name)
        return {"上海": ("上海", 31.22222, 121.45806)}.get(name)

    monkeypatch.setattr(weather, "geocode", fake_geocode)
    cfg, path = _config_file(tmp_path)
    page = SettingsPage(cfg, path, autostart=_RecordingAutostart())

    page.city_edit.setText("上海")
    assert page.save() is True
    saved = load_config(path).weather
    assert (saved.city, saved.latitude, saved.longitude) == ("上海", 31.22222, 121.45806)

    page.city_edit.setText("不存在市")
    assert page.save() is True
    assert load_config(path).weather.city == "上海"  # unchanged, and said so
    assert "不存在市" in page.status.text()

    page.daily_time_edit.setText("07:00")
    page.save()
    assert asked == ["上海", "不存在市"]  # an unchanged city is not looked up


def test_settings_page_toggles_a_source(qapp, tmp_path):
    from dailywallpaper.config import load_config
    from dailywallpaper.ui.settings_page import SettingsPage

    cfg, path = _config_file(tmp_path)
    page = SettingsPage(cfg, path, autostart=_RecordingAutostart())
    page.wallhaven_check.setChecked(False)

    assert page.save() is True
    assert load_config(path).sources.wallhaven_enabled is False


def test_settings_steam_check_fills_an_empty_install_dir(qapp, tmp_path, monkeypatch):
    from dailywallpaper import steam_env
    from dailywallpaper.config import load_config
    from dailywallpaper.ui.settings_page import SettingsPage

    install = tmp_path / "steamapps" / "common" / "wallpaper_engine"
    install.mkdir(parents=True)
    (install / "wallpaper64.exe").write_bytes(b"")
    monkeypatch.setattr(
        steam_env,
        "detect",
        lambda: steam_env.SteamEnv(
            steam_root=tmp_path,
            library_folders=(tmp_path,),
            we_install_dir=install,
            workshop_dir=None,
            we_owned=True,
        ),
    )
    monkeypatch.setattr(
        steam_env,
        "check_sites",
        lambda **kwargs: {"Steam 商店": True, "Steam 社区 / 创意工坊": True},
    )

    cfg, path = _config_file(tmp_path)
    page = SettingsPage(cfg, path, autostart=_RecordingAutostart())
    page.check_steam()

    assert "已找到" in page.steam_status.text()
    assert page.save() is True
    assert load_config(path).wallpaper_engine.install_dir == str(install)


def test_settings_steam_check_never_guesses_when_auto_detect_is_off(qapp, tmp_path):
    from dataclasses import replace

    from dailywallpaper.ui.settings_page import SettingsPage

    cfg, path = _config_file(tmp_path)
    cfg = replace(
        cfg,
        wallpaper_engine=replace(cfg.wallpaper_engine, auto_detect=False),
    )
    page = SettingsPage(cfg, path, autostart=_RecordingAutostart())
    page.check_steam()

    assert "自动探测已关闭" in page.steam_status.text()


def test_today_tab_marks_a_reviewed_wallpaper(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.main_window import MainWindow

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,title,created_at)"
                 " values('bing','1','复核图','x')")
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    conn.execute(
        "insert into decisions(decision_date,wallpaper_id,explore_score,"
        "personalize_score,final_score,reason,status,created_at)"
        " values('2026-10-18',?,'70','80','74.5','r','applied','x')", (wid,))
    conn.execute(
        "insert into analyses(model,prompt_version,image_hash,scores_json,quality,"
        "creativity,novelty,formulaic,created_at)"
        " values('review-model','v1','h','{}',90,70,60,10,'x')")
    aid = conn.execute("select id from analyses").fetchone()[0]
    conn.execute("insert into wallpaper_analyses(wallpaper_id,analysis_id,created_at)"
                 " values(?,?,'x')", (wid, aid))
    conn.commit()

    window = MainWindow(_Service(), conn, review_model="review-model")
    window.refresh()

    assert "已复核" in window.reviewed_label.text()


def test_today_tab_marks_an_unreviewed_wallpaper(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.main_window import MainWindow

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,title,created_at)"
                 " values('bing','1','普通图','x')")
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    conn.execute(
        "insert into decisions(decision_date,wallpaper_id,explore_score,"
        "personalize_score,final_score,reason,status,created_at)"
        " values('2026-10-18',?,'70','80','74.5','r','applied','x')", (wid,))
    conn.commit()

    window = MainWindow(_Service(), conn, review_model="review-model")
    window.refresh()

    assert "已复核" not in window.reviewed_label.text()


def test_today_tab_shows_the_four_sub_scores(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.main_window import MainWindow

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,title,created_at)"
                 " values('bing','1','分数图','x')")
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    conn.execute(
        "insert into decisions(decision_date,wallpaper_id,explore_score,"
        "personalize_score,final_score,reason,status,created_at)"
        " values('2026-10-18',?,'70','80','74.5','r','applied','x')", (wid,))
    conn.execute(
        "insert into analyses(model,prompt_version,image_hash,scores_json,quality,"
        "creativity,novelty,formulaic,created_at)"
        " values('m','v1','h','{}',93,71,64,18,'x')")
    aid = conn.execute("select id from analyses").fetchone()[0]
    conn.execute("insert into wallpaper_analyses(wallpaper_id,analysis_id,created_at)"
                 " values(?,?,'x')", (wid, aid))
    conn.commit()

    window = MainWindow(_Service(), conn)
    window.refresh()

    assert "93" in window.subscore_label.text()
    assert "18" in window.subscore_label.text()


def test_settings_page_toggles_the_manual_override(qapp, tmp_path):
    from dailywallpaper.config import load_config
    from dailywallpaper.ui.settings_page import SettingsPage

    cfg, path = _config_file(tmp_path)
    page = SettingsPage(cfg, path, autostart=_RecordingAutostart())
    page.manual_override_check.setChecked(True)

    assert page.save() is True
    assert load_config(path).app.allow_manual_override_after_daily_change is True


def test_settings_page_syncs_autostart_with_the_checkbox(qapp, tmp_path):
    from dailywallpaper.ui.settings_page import SettingsPage

    cfg, path = _config_file(tmp_path)
    autostart = _RecordingAutostart()
    page = SettingsPage(cfg, path, autostart=autostart)

    page.autostart_check.setChecked(True)
    page.save()

    assert autostart.calls == [True]


def test_worker_runs_a_manual_request_without_waiting_for_the_interval():
    import time as _time

    from dailywallpaper.ui.worker import Worker

    calls = []

    class _M:
        def tick(self, dry_run=False, manual=False, startup=False):
            calls.append(manual)

    worker = Worker(lambda: _M(), interval=60)
    worker.start()
    try:
        deadline = _time.time() + 2
        while not calls and _time.time() < deadline:
            _time.sleep(0.01)
        assert calls == [False]
        assert worker.change_now() is True
        deadline = _time.time() + 2
        while len(calls) < 2 and _time.time() < deadline:
            _time.sleep(0.01)
        assert calls == [False, True]
    finally:
        worker.stop()


def test_settings_page_reports_a_write_failure(qapp, tmp_path, monkeypatch):
    from dailywallpaper.ui import settings_page as module

    cfg, path = _config_file(tmp_path)

    def boom(_path, _cfg):
        raise OSError("disk full")

    monkeypatch.setattr(module, "save_config", boom)
    page = module.SettingsPage(cfg, path, autostart=_RecordingAutostart())

    assert page.save() is False
    assert "保存失败" in page.status.text()


def test_change_action_tells_the_user_when_it_is_ignored(qapp):
    class _Busy(_Service):
        def change_now(self):
            return False

    tray = TrayIcon(_Busy(), on_open=lambda: None, on_quit=lambda: None)
    notes = []
    tray.notify = lambda title, message: notes.append(message)

    tray.change_action.trigger()

    assert notes and "忽略" in notes[0]


def test_undo_action_tells_the_user_when_there_is_nothing_to_undo(qapp):
    class _NoUndo(_Service):
        def undo(self):
            return False

    tray = TrayIcon(_NoUndo(), on_open=lambda: None, on_quit=lambda: None)
    notes = []
    tray.notify = lambda title, message: notes.append(message)

    tray.undo_action.trigger()

    assert notes and "没有可撤销" in notes[0]


def test_the_desktop_guard_does_nothing_while_paused(tmp_path):
    from datetime import datetime, timedelta

    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.worker import Worker

    conn = connect(tmp_path / "app.db")
    migrate(conn)

    class _Clock:
        def now(self):
            return datetime.now().astimezone()

    worker = Worker(lambda: object())
    until = (datetime.now().astimezone() + timedelta(days=1)).isoformat(
        timespec="seconds"
    )
    conn.execute("insert into state(key,value) values('paused_until',?)", (until,))
    conn.commit()

    assert worker._paused_state(conn, _Clock()) is True

    conn.execute("delete from state where key='paused_until'")
    conn.commit()
    assert worker._paused_state(conn, _Clock()) is False


def test_today_lists_active_intents(qapp, tmp_path):
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.recommend import intents
    from dailywallpaper.ui.main_window import MainWindow

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    intents.store(
        conn,
        {"kind": "search", "polarity": 1, "tags": [],
         "query_zh": "足球", "query_en": "football", "confidence": 0.9},
        None, "想看足球",
    )
    service = _Service()
    service.intents = lambda: intents.list_intents(conn)
    service.remove_intent = lambda intent_id: None

    window = MainWindow(service, conn)
    window.refresh()

    assert window.intents_box.count() == 1


def test_revoking_an_intent_calls_the_service(qapp, tmp_path):
    from PySide6.QtWidgets import QPushButton

    from dailywallpaper.db import connect, migrate
    from dailywallpaper.recommend import intents
    from dailywallpaper.ui.main_window import MainWindow

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    intent_id = intents.store(
        conn,
        {"kind": "search", "polarity": 1, "tags": [],
         "query_zh": "足球", "query_en": "football", "confidence": 0.9},
        None, "想看足球",
    )
    calls = []
    service = _Service()
    service.intents = lambda: intents.list_intents(conn)
    service.remove_intent = lambda value: calls.append(value)

    window = MainWindow(service, conn)
    window.refresh()
    row = window.intents_box.itemAt(0).widget()
    row.findChildren(QPushButton)[0].click()

    assert calls == [intent_id]


def test_settings_page_saves_the_proxy(qapp, tmp_path):
    from dailywallpaper.config import load_config
    from dailywallpaper.ui.settings_page import SettingsPage

    cfg, path = _config_file(tmp_path)
    page = SettingsPage(cfg, path, autostart=_RecordingAutostart())
    page.proxy_edit.setText("http://127.0.0.1:7892")

    assert page.save() is True
    assert load_config(path).sources.proxy == "http://127.0.0.1:7892"


def test_settings_proxy_test_reports_a_dead_port(qapp, tmp_path):
    from dailywallpaper.ui.settings_page import SettingsPage

    cfg, path = _config_file(tmp_path)
    page = SettingsPage(cfg, path, autostart=_RecordingAutostart())
    page.proxy_edit.setText("http://127.0.0.1:9")

    page.test_proxy()

    assert "连不上" in page.status.text()


def test_the_history_tab_is_built_when_first_opened(qapp, tmp_path):
    """Ninety thumbnails cost ~0.65 s at launch, before the tray icon showed."""
    from dailywallpaper.db import connect, migrate
    from dailywallpaper.ui.main_window import MainWindow

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,title,created_at) values('t','1','x','x')")
    conn.execute(
        "insert into decisions(decision_date,wallpaper_id,explore_score,"
        "personalize_score,final_score,reason,status,created_at)"
        " values(date('now'),1,0,0,0,'r','applied','x')"
    )
    conn.commit()
    window = MainWindow(_Service(), conn)
    assert window.history.row_count == 0

    window.tabs.setCurrentWidget(window.history)

    assert window.history.row_count == 1


def test_the_tick_thread_sleeps_on_the_click_not_on_a_poll():
    """It polled every 0.1 s for the whole session; a click (or stop) now
    wakes it directly, and nothing wakes it otherwise until the guard is due."""
    import threading
    import time

    from dailywallpaper.ui.worker import Worker

    worker = Worker(lambda: None, interval=3600)
    worker._preflight_next = lambda: None
    got = []
    thread = threading.Thread(target=lambda: got.append(worker._wait_for_work()))
    thread.start()
    time.sleep(0.2)
    started = time.monotonic()
    worker._manual.set()
    thread.join(2)
    assert got == [True] and time.monotonic() - started < 0.5

    got.clear()
    thread = threading.Thread(target=lambda: got.append(worker._wait_for_work()))
    thread.start()
    time.sleep(0.2)
    started = time.monotonic()
    worker.stop()
    thread.join(2)
    assert got == [None] and time.monotonic() - started < 0.5
