# tests/test_apply.py
from pathlib import Path

from dailywallpaper.apply.service import ApplyService
from dailywallpaper.apply.windows_static import ApplyResult, WallpaperState
from dailywallpaper.db import connect, migrate


class _FakeApplier:
    def __init__(self, ok=True, wallpaper="C:/old.jpg"):
        self.ok = ok
        self.current = WallpaperState(wallpaper=wallpaper, style="22", tile="0")
        self.restored = []
        self.applied = []

    def snapshot(self):
        return self.current

    def apply(self, image, style="fill"):
        self.applied.append(image)
        if self.ok:
            # WindowsStaticApplier applies the ".apply.jpg" sibling, and that
            # is what the desktop reports back -- a fake that kept the original
            # path made the "already black" check look correct when it never
            # matched in production.
            applied = Path(image).with_suffix(".apply.jpg")
            self.current = WallpaperState(wallpaper=str(applied), style="22", tile="0")
            return ApplyResult(ok=True)
        return ApplyResult(ok=False, error="boom")

    def restore(self, state):
        self.restored.append(state)
        self.current = state

    def current_wallpaper(self):
        return self.current.wallpaper


class _FakeWe:
    def __init__(self, current="D:/we/scene.pkg", close_ok=True):
        self._current = current
        self.rendering_now = bool(current)
        self.close_ok = close_ok
        self.closed = 0
        self.opened = []
        self.replaced = []
        self.replaced_monitors = []
        self.sound_calls = []
        self.started = 0
        self.quits = 0

    def current(self):
        return self._current

    def start(self):
        self.started += 1
        return True

    def quit(self):
        self.quits += 1
        self.rendering_now = False
        return self.close_ok

    def rendering(self):
        return self.rendering_now

    def close(self):
        self.closed += 1
        self.rendering_now = False
        return self.close_ok

    def open(self, file, monitor=0):
        self.opened.append(str(file).replace("\\", "/"))
        return True

    def replace_selection(self, file, monitor=None):
        self.replaced.append(str(file).replace("\\", "/"))
        self.replaced_monitors.append(monitor)
        return True

    def mute(self):
        self.sound_calls.append("mute")
        return True

    def unmute(self):
        self.sound_calls.append("unmute")
        return True


def _resolve_package(file):
    """What WE does with a manifest target: it stores the sibling ``scene.pkg``.

    The file has to exist: a stored path WE cannot open is exactly the
    mangled-path failure the applier now treats as "nothing is painting".
    """
    resolved = Path(file).parent / "scene.pkg"
    try:
        if not resolved.exists():
            resolved.write_bytes(b"pkg")
    except OSError:  # a fake path outside the test tree: nothing to create
        pass
    return str(resolved)


def _wallpaper(conn):
    conn.execute("insert into wallpapers(source,source_id,created_at) values('t','1','x')")
    conn.commit()
    return conn.execute("select id from wallpapers").fetchone()[0]


def _service(tmp_path, ok=True, we=None):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    old = tmp_path / "old.jpg"
    old.write_bytes(b"x")
    return conn, _wallpaper(conn), ApplyService(
        conn, _FakeApplier(ok=ok, wallpaper=str(old)), we=we
    )


def test_successful_apply_logs_a_static_change(tmp_path):
    conn, wid, service = _service(tmp_path)

    assert service.apply(wid, tmp_path / "new.jpg") is True

    row = conn.execute("select * from change_log").fetchone()
    assert row["success"] == 1
    assert row["method"] == "static"
    assert row["previous_wallpaper"].endswith("old.jpg")


def test_failed_apply_writes_no_success_row(tmp_path):
    conn, wid, service = _service(tmp_path, ok=False)

    assert service.apply(wid, tmp_path / "new.jpg") is False

    assert conn.execute("select count(*) from change_log").fetchone()[0] == 0


def test_manual_trigger_is_recorded_as_manual(tmp_path):
    conn, wid, service = _service(tmp_path)

    assert service.apply(wid, tmp_path / "new.jpg", trigger="manual") is True

    assert conn.execute("select method from change_log").fetchone()[0] == "manual"


def test_we_is_closed_after_the_static_picture_is_in_place(tmp_path):
    # Closing first left the old Windows wallpaper showing in the gap before
    # the new picture landed -- that gap is the flash on the way to a still.
    we = _FakeWe()
    conn, wid, service = _service(tmp_path, we=we)

    assert service.apply(wid, tmp_path / "new.jpg") is True
    assert we.quits == 1


def test_a_failed_static_apply_never_closes_we(tmp_path):
    we = _FakeWe()
    conn, wid, service = _service(tmp_path, ok=False, we=we)

    assert service.apply(wid, tmp_path / "new.jpg") is False
    assert we.quits == 0
    assert we.opened == []


def test_a_failed_we_close_does_not_undo_the_new_picture(tmp_path):
    # The picture is already on the desktop underneath; a WE that refuses to
    # close is the guard's problem, not a failed change.
    we = _FakeWe(close_ok=False)
    conn, wid, service = _service(tmp_path, we=we)

    assert service.apply(wid, tmp_path / "new.jpg") is True
    assert conn.execute("select count(*) from change_log").fetchone()[0] == 1


def test_a_still_picture_ends_the_engine_instead_of_feeding_it(tmp_path):
    """``closeWallpaper`` kept WE resident with a wallpaper loaded, which it
    drew again on a monitor wake; the workaround handed it our still and
    closed it on every change, so a closed engine popped back up showing what
    it remembered -- "点换一张会先切到上一张再换". A still picture now ends WE,
    and nothing is opened in it at all."""
    we = _FakeWe()
    conn, wid, service = _service(tmp_path, we=we)
    image = tmp_path / "new.jpg"
    image.with_suffix(".apply.jpg").write_bytes(b"x")

    assert service.apply(wid, image) is True

    assert we.opened == []
    assert we.quits == 1


def test_the_guard_ends_we_when_it_takes_the_desktop(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = _big_image(tmp_path / "wall.jpg")
    _logged_wallpaper(conn, image)
    still = image.with_suffix(".apply.jpg")
    still.write_bytes(b"x")
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(image),),
    )
    conn.commit()
    we = _FakeWe(current="D:/we/scene.pkg")
    applier = _FakeApplier(wallpaper=str(still))
    service = ApplyService(conn, applier, we=we)

    assert service.keep_visible() is True

    assert we.opened == []
    assert we.quits == 1


def test_a_we_that_is_up_but_not_drawing_is_still_closed(tmp_path):
    # Its desktop window can go unrecognised while it still owns the screen;
    # asking "is it rendering" then skips the close, and the still picture
    # only appears when the guard gets to it ten seconds later.
    we = _FakeWe()
    we.rendering_now = False
    we.running = lambda: True
    conn, wid, service = _service(tmp_path, we=we)

    assert service.apply(wid, tmp_path / "new.jpg") is True
    assert we.quits == 1


def test_undo_restores_the_previous_wallpaper(tmp_path):
    conn, wid, service = _service(tmp_path)
    service.apply(wid, tmp_path / "new.jpg")

    assert service.undo_last() is True

    assert service.applier.restored[-1].wallpaper.endswith("old.jpg")


def test_change_date_follows_an_injected_clock(tmp_path):
    from datetime import datetime

    class _Clock:
        def now(self):
            return datetime(2026, 10, 20, 9, 0)

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,created_at) values('t','1','x')")
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    service = ApplyService(conn, _FakeApplier(), clock=_Clock())

    service.apply(wid, tmp_path / "new.jpg")

    assert conn.execute("select change_date from change_log").fetchone()[0] == "2026-10-20"


def test_undo_without_history_returns_false(tmp_path):
    conn, wid, service = _service(tmp_path)

    assert service.undo_last() is False


def test_undo_reopens_the_previous_we_project(tmp_path):
    we = _FakeWe()
    # closeWallpaper stops the picture, not the process.
    we.running = lambda: True
    conn, wid, service = _service(tmp_path, we=we)
    service.apply(wid, tmp_path / "new.jpg")

    assert service.undo_last() is True
    assert we.opened[-1] == "D:/we/scene.pkg"


def test_a_stopped_engine_s_stale_selection_is_not_what_a_change_replaced(tmp_path):
    """2026-11-19: every change since 11-10 recorded the same old scene.

    WE was not running, but its config still named the last live wallpaper
    it played. Undo then reopened that scene -- booting Wallpaper Engine from
    the UI thread -- instead of putting the previous picture back.
    """
    we = _FakeWe(current="D:/we/old-scene/scene.pkg")
    we.rendering_now = False
    we.running = lambda: False
    conn, wid, service = _service(tmp_path, we=we)

    assert service.apply(wid, tmp_path / "new.jpg") is True
    row = conn.execute("select previous_we_config_json from change_log").fetchone()
    assert row[0] == '{"file": ""}'

    assert service.undo_last() is True
    assert we.opened == []
    assert service.applier.restored[-1].wallpaper.endswith("old.jpg")


def test_undo_never_boots_a_stopped_engine_for_an_old_row(tmp_path):
    # Rows written before the fix name a WE project regardless; with the
    # engine down the picture underneath is what the user was looking at.
    we = _FakeWe(current="")
    we.running = lambda: False
    conn, wid, service = _service(tmp_path, we=we)
    old = tmp_path / "old.jpg"
    conn.execute(
        "insert into change_log(change_date,wallpaper_id,previous_wallpaper,"
        "previous_we_config_json,method,applied_at,success)"
        " values('2026-11-19',?,?,?,'manual','2026-11-19T11:23:01',1)",
        (wid, str(old), '{"file": "D:/we/old-scene/scene.pkg"}'),
    )
    conn.commit()

    assert service.undo_last() is True
    assert we.opened == []
    assert service.applier.restored[-1].wallpaper == str(old)


def test_undoing_a_live_wallpaper_takes_wallpaper_engine_off_the_picture(tmp_path):
    from dailywallpaper.apply.we_applier import WeApplier

    project = tmp_path / "333" / "project.json"
    project.parent.mkdir()
    project.write_bytes(b"x")
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,created_at)"
        " values('we_workshop','333','scene','x')"
    )
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    # Engine stopped: the cold start draws the new scene over our picture.
    control = _FakeWe(current="D:/we/old-scene/scene.pkg")
    control.rendering_now = False
    up = {"value": False}
    control.running = lambda: up["value"]

    def open_and_draw(file, monitor=0):
        control.opened.append(str(file).replace("\\", "/"))
        control._current = _resolve_package(file)
        control.rendering_now = True
        up["value"] = True
        return True

    control.open = open_and_draw
    control.start = lambda: up.update(value=True)
    picture = tmp_path / "before.jpg"
    picture.write_bytes(b"x")
    applier = _FakeApplier(wallpaper=str(picture))
    service = ApplyService(
        conn, applier, we=control,
        dynamic_applier=WeApplier(control, sleep=lambda s: None),
        sleep=lambda s: None,
    )
    assert service.apply(wid, project) is True
    assert control.rendering_now is True

    assert service.undo_last() is True

    assert applier.restored[-1].wallpaper == str(picture)
    assert control.rendering_now is False  # the scene is off the desktop


def test_undo_refuses_a_missing_previous_wallpaper(tmp_path):
    conn, wid, service = _service(tmp_path)
    conn.execute(
        "insert into change_log(change_date,wallpaper_id,previous_wallpaper,method,applied_at,success)"
        " values('2026-10-18',1,'C:/does/not/exist.jpg','static','x',1)"
    )
    conn.commit()

    assert service.undo_last() is False


def test_applier_exception_is_treated_as_failure(tmp_path):
    class _Boom(_FakeApplier):
        def apply(self, image, style="fill"):
            raise RuntimeError("boom")

    we = _FakeWe()
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,created_at) values('t','1','x')")
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    service = ApplyService(conn, _Boom(), we=we)

    assert service.apply(wid, tmp_path / "new.jpg") is False
    # WE is closed only after a successful static apply, so a raised applier
    # never took it off the screen -- reopening it here would be a no-op at
    # best and a bogus openWallpaper(".") when we_before is empty.
    assert we.opened == []
    assert conn.execute("select count(*) from change_log").fetchone()[0] == 0


def test_a_dynamic_wallpaper_uses_the_we_applier(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,media_type,created_at)"
                 " values('we_workshop','1','video','x')")
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    static, dynamic = _FakeApplier(), _FakeApplier()
    service = ApplyService(conn, static, dynamic_applier=dynamic)

    assert service.apply(wid, tmp_path / "clip.mp4") is True
    assert static.restored == [] and dynamic.restored == []
    row = conn.execute("select method from change_log").fetchone()
    assert row[0] == "we"


def test_a_real_we_applier_works_through_the_service(tmp_path):
    from dailywallpaper.apply.we_applier import WeApplier

    project = tmp_path / "111" / "project.json"
    project.parent.mkdir()
    project.write_bytes(b"x")

    class Control:
        def __init__(self):
            self.current_value = "D:/we/old/project.json"
            self.opened = []

        def current(self):
            return self.current_value

        def open(self, file, monitor=0):
            self.opened.append(Path(file))
            self.current_value = _resolve_package(file)
            return True

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,media_type,created_at)"
                 " values('we_workshop','111','scene','x')")
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    service = ApplyService(
        conn, _FakeApplier(), dynamic_applier=WeApplier(Control(), sleep=lambda s: None)
    )

    assert service.apply(wid, project) is True

    row = conn.execute("select method, previous_wallpaper, success from change_log").fetchone()
    assert row["method"] == "we"
    assert row["success"] == 1
    # The desktop picture, not WE's config file: undo restores it with the
    # static applier, and a project.json is not a Windows wallpaper.
    assert row["previous_wallpaper"] == "C:/old.jpg"


def test_a_static_apply_releases_wallpaper_engine(tmp_path):
    we = _FakeWe()
    conn, wid, service = _service(tmp_path, we=we)

    assert service.apply(wid, tmp_path / "new.jpg") is True
    assert we.quits == 1


def test_a_dynamic_apply_does_not_close_wallpaper_engine_first(tmp_path):
    from dailywallpaper.apply.we_applier import WeApplier

    class Control:
        def __init__(self):
            self.current_value = "D:/we/old/project.json"

        def current(self):
            return self.current_value

        def open(self, file, monitor=0):
            self.current_value = _resolve_package(file)
            return True

        def close(self):
            raise AssertionError("must not close WE before opening a WE project")

    project = tmp_path / "111" / "project.json"
    project.parent.mkdir()
    project.write_bytes(b"x")
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,media_type,created_at)"
                 " values('we_workshop','1','scene','x')")
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    service = ApplyService(
        conn, _FakeApplier(), we=Control(), dynamic_applier=WeApplier(Control(), sleep=lambda s: None)
    )

    assert service.apply(wid, project) is True


def test_a_live_swap_paints_the_desktop_black_first(tmp_path):
    # Between two live wallpapers WE unloads one before the other is ready.
    # The desktop is painted black first so that gap is a black beat instead
    # of a flash of the old still picture.
    from dailywallpaper.apply.we_applier import WeApplier

    project = tmp_path / "222" / "project.json"
    project.parent.mkdir()
    project.write_bytes(b"x")
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,created_at)"
        " values('we_workshop','222','scene','x')"
    )
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    control = _FakeWe(current="D:/we/old/scene.pkg")

    def open_and_resolve(file, monitor=0):
        control.opened.append(str(file).replace("\\", "/"))
        control._current = _resolve_package(file)
        return True

    control.open = open_and_resolve
    applier = _FakeApplier()
    service = ApplyService(
        conn,
        applier,
        we=control,
        dynamic_applier=WeApplier(control, sleep=lambda s: None),
        sleep=lambda s: None,
        spawn=lambda target: target(),
    )

    assert service.apply(wid, project) is True

    assert applier.applied[0].name == "blackout.png"
    assert applier.restored, "the desktop picture has to come back"
    # Swapped on the drawing engine, never closed first: a closed engine
    # reopens by drawing what it last had, i.e. the previous wallpaper.
    assert control.closed == 0 and control.quits == 0
    assert control.opened[-1].endswith("222/project.json")


def test_a_failed_live_swap_restores_the_desktop_immediately(tmp_path):
    from dailywallpaper.apply.we_applier import WeApplier

    project = tmp_path / "333" / "project.json"
    project.parent.mkdir()
    project.write_bytes(b"x")
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,created_at)"
        " values('we_workshop','333','scene','x')"
    )
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    control = _FakeWe(current="D:/we/old/scene.pkg")
    control.open = lambda file, monitor=0: False
    applier = _FakeApplier()
    waits = []
    service = ApplyService(
        conn,
        applier,
        we=control,
        dynamic_applier=WeApplier(control, sleep=lambda s: None,
                                  attempts=1, interval=0.01),
        sleep=waits.append,
        spawn=lambda target: target(),
    )

    assert service.apply(wid, project) is False

    assert applier.restored, "a failed swap must not leave a black desktop"
    assert not waits, "the restore is not deferred when nothing is drawing"


def test_back_to_back_swaps_keep_the_first_picture_and_drop_stale_restores(tmp_path):
    # Clicking twice in a row: the first restore must not fire into the second
    # blackout, and the second blackout must not snapshot the black picture as
    # the thing to restore -- that would leave the desktop black for good.
    from dailywallpaper.apply.we_applier import WeApplier

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,created_at)"
        " values('we_workshop','444','scene','x')"
    )
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,created_at)"
        " values('we_workshop','555','scene','x')"
    )
    conn.commit()
    ids = [row[0] for row in conn.execute("select id from wallpapers order by id")]
    wid, wid2 = ids[0], ids[1]
    control = _FakeWe(current="D:/we/old/scene.pkg")

    def open_and_resolve(file, monitor=0):
        control._current = _resolve_package(file)
        return True

    control.open = open_and_resolve
    applier = _FakeApplier(wallpaper=str(tmp_path / "original.jpg"))
    pending = []
    service = ApplyService(
        conn,
        applier,
        we=control,
        dynamic_applier=WeApplier(control, sleep=lambda s: None),
        sleep=lambda s: None,
        spawn=pending.append,
    )

    def project(name):
        path = tmp_path / name / "project.json"
        path.parent.mkdir()
        path.write_bytes(b"x")
        return path

    assert service.apply(wid, project("a"), trigger="manual") is True
    assert service.apply(wid2, project("b"), trigger="manual") is True

    for job in pending:
        job()

    # Only the newest swap restores, and it restores the original picture --
    # not the black one the second blackout snapshotted.
    assert len(applier.restored) == 1
    assert applier.restored[0].wallpaper.endswith("original.jpg")


def test_a_pending_blackout_restore_cannot_overwrite_a_still_picture(tmp_path):
    # live change, then a still one: the blackout's delayed restore would put
    # the old desktop picture back on top of the still picture just set.
    from dailywallpaper.apply.we_applier import WeApplier

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,created_at)"
        " values('we_workshop','666','scene','x')"
    )
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,created_at)"
        " values('bing','777','image','x')"
    )
    conn.commit()
    ids = [row[0] for row in conn.execute("select id from wallpapers order by id")]
    live_id, still_id = ids[0], ids[1]
    control = _FakeWe(current="D:/we/old/scene.pkg")

    def open_and_resolve(file, monitor=0):
        control._current = _resolve_package(file)
        return True

    control.open = open_and_resolve
    applier = _FakeApplier(wallpaper=str(tmp_path / "original.jpg"))
    pending = []
    service = ApplyService(
        conn,
        applier,
        we=control,
        dynamic_applier=WeApplier(control, sleep=lambda s: None),
        sleep=lambda s: None,
        spawn=pending.append,
    )
    live = tmp_path / "live" / "project.json"
    live.parent.mkdir()
    live.write_bytes(b"x")

    assert service.apply(live_id, live, trigger="manual") is True
    assert service.apply(still_id, tmp_path / "new.jpg", trigger="manual") is True

    for job in pending:
        job()

    # The blackout's restore must have been retired by the still change.
    assert applier.restored == []


def _logged_wallpaper(conn, image_path, media_type="image"):
    conn.execute(
        "insert into wallpapers(source,source_id,local_path,media_type,created_at)"
        " values('t','1',?,'?','x')".replace("'?'", "?"),
        (str(image_path), media_type),
    )
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    conn.execute(
        "insert into change_log(change_date,wallpaper_id,previous_wallpaper,"
        "previous_we_config_json,method,applied_at,success) values('2026-10-18',?,?,?,?,?,1)",
        (wid, "", "{}", "static", "2026-10-18T18:50:38"),
    )
    conn.commit()
    return wid


def test_startup_takes_wallpaper_engine_off_our_static_picture(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = tmp_path / "wall.jpg"
    image.write_bytes(b"x")
    _logged_wallpaper(conn, image)
    we = _FakeWe()
    # At login the desktop is not showing a picture the user picked by hand.
    service = ApplyService(conn, _FakeApplier(wallpaper=""), we=we)

    assert service.ensure_visible() is True
    assert we.quits == 1
    # The Windows wallpaper underneath is already ours; re-applying it would
    # repaint the desktop, which is the flash at every boot.
    assert service.applier.applied == []


def test_startup_leaves_a_dynamic_wallpaper_alone(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = tmp_path / "scene.pkg"
    image.write_bytes(b"x")
    _logged_wallpaper(conn, image, media_type="scene")
    we = _FakeWe()
    service = ApplyService(conn, _FakeApplier(), we=we)

    assert service.ensure_visible() is False
    assert we.quits == 0
    assert service.applier.applied == []


def test_startup_leaves_a_picture_the_user_picked_by_hand(tmp_path):
    """A reboot must not undo a wallpaper the user set themselves."""
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = tmp_path / "wall.jpg"
    image.write_bytes(b"x")
    _logged_wallpaper(conn, image)
    chosen = tmp_path / "mine.png"
    _big_image(chosen)
    service = ApplyService(conn, _FakeApplier(wallpaper=str(chosen)))

    assert service.ensure_visible() is False

    assert service.applier.applied == []


def test_startup_without_history_does_nothing(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    we = _FakeWe()
    service = ApplyService(conn, _FakeApplier(), we=we)

    assert service.ensure_visible() is False
    assert we.quits == 0


def test_startup_failure_is_reported_not_raised(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = tmp_path / "wall.jpg"
    image.write_bytes(b"x")
    _logged_wallpaper(conn, image)
    service = ApplyService(conn, _FakeApplier(ok=False), we=_FakeWe())

    assert service.ensure_visible() is False


def test_startup_does_not_restore_an_undone_wallpaper(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = tmp_path / "wall.jpg"
    image.write_bytes(b"x")
    previous = tmp_path / "previous.jpg"
    previous.write_bytes(b"x")
    conn.execute(
        "insert into wallpapers(source,source_id,local_path,media_type,created_at)"
        " values('t','1',?,'image','x')",
        (str(image),),
    )
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    conn.execute(
        "insert into change_log(change_date,wallpaper_id,previous_wallpaper,"
        "previous_we_config_json,method,applied_at,success)"
        " values('2026-10-18',?,?,'{}','static','2020-01-01T00:00:00',1)",
        (wid, str(previous)),
    )
    conn.commit()
    service = ApplyService(conn, _FakeApplier(wallpaper=str(previous)))

    assert service.undo_last() is True
    assert service.ensure_visible() is False


def test_startup_leaves_it_to_the_guard_when_we_cannot_be_closed(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = tmp_path / "wall.jpg"
    image.write_bytes(b"x")
    _logged_wallpaper(conn, image)
    service = ApplyService(
        conn, _FakeApplier(wallpaper=""), we=_FakeWe(close_ok=False)
    )

    # A close that fails is retried by keep_visible; setting the picture again
    # would only repaint it under a live wallpaper that still covers it.
    assert service.ensure_visible() is False
    assert service.applier.applied == []


def test_a_successful_apply_records_the_applied_path(tmp_path):
    conn, wid, service = _service(tmp_path)
    target = tmp_path / "new.jpg"

    assert service.apply(wid, target) is True

    row = conn.execute("select value from state where key='last_applied_path'").fetchone()
    assert row[0] == str(target)


def test_the_static_target_prefers_the_recorded_applied_path(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    preview = tmp_path / "preview.jpg"
    preview.write_bytes(b"x")
    full = tmp_path / "full.jpg"
    full.write_bytes(b"x")
    _logged_wallpaper(conn, preview)
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(full),),
    )
    conn.commit()
    service = ApplyService(conn, _FakeApplier(wallpaper=""))

    assert service._static_target() == full


class _BrokenWe:
    def current(self):
        raise FileNotFoundError("config.json")

    def close(self):
        raise FileNotFoundError("config.json")

    def open(self, file, monitor=0):
        raise FileNotFoundError("config.json")


def test_a_broken_we_config_does_not_block_a_static_apply(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("insert into wallpapers(source,source_id,created_at) values('t','1','x')")
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    # A broken config must not block the apply; whether WE happens to be
    # drawing is a machine state, not part of this scenario.
    service = ApplyService(
        conn, _FakeApplier(), we=_BrokenWe(), we_rendering=lambda: False
    )

    assert service.apply(wid, tmp_path / "new.jpg") is True
    assert conn.execute("select count(*) from change_log where success=1").fetchone()[0] == 1


def test_apply_refuses_an_image_below_the_screen_resolution(tmp_path):
    import numpy as np
    from PIL import Image

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    wid = _wallpaper(conn)
    applier = _FakeApplier()
    service = ApplyService(conn, applier, min_resolution=(1920, 1080))
    tiny = tmp_path / "tiny.jpg"
    bands = (np.indices((243, 432)).sum(axis=0) % 2) * 255
    Image.fromarray(np.stack([bands] * 3, axis=-1).astype(np.uint8)).save(tiny, "JPEG")

    assert service.apply(wid, tiny) is False

    assert applier.applied == []
    assert "432x243" in service.last_error
    assert conn.execute("select count(*) from change_log").fetchone()[0] == 0


def test_apply_accepts_a_full_size_image(tmp_path):
    import numpy as np
    from PIL import Image

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    wid = _wallpaper(conn)
    applier = _FakeApplier()
    service = ApplyService(conn, applier, min_resolution=(1920, 1080))
    big = tmp_path / "big.jpg"
    bands = (np.indices((1440, 2560)).sum(axis=0) % 2) * 255
    Image.fromarray(np.stack([bands] * 3, axis=-1).astype(np.uint8)).save(big, "JPEG", quality=95)

    assert service.apply(wid, big) is True

    assert len(applier.applied) == 1


def test_startup_skips_a_recorded_wallpaper_that_fails_inspection(tmp_path):
    import numpy as np
    from PIL import Image

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    tiny = tmp_path / "tiny.jpg"
    bands = (np.indices((243, 432)).sum(axis=0) % 2) * 255
    Image.fromarray(np.stack([bands] * 3, axis=-1).astype(np.uint8)).save(tiny, "JPEG")
    _logged_wallpaper(conn, tiny)
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(tiny),),
    )
    conn.commit()
    service = ApplyService(conn, _FakeApplier(), min_resolution=(1920, 1080))

    assert service.ensure_visible() is False
    assert service.applier.applied == []


def _big_image(path):
    import numpy as np
    from PIL import Image

    bands = (np.indices((1440, 2560)).sum(axis=0) % 2) * 255
    Image.fromarray(np.stack([bands] * 3, axis=-1).astype(np.uint8)).save(
        path, "JPEG", quality=95
    )
    return path


def test_keep_visible_closes_wallpaper_engine_over_our_image(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = _big_image(tmp_path / "wall.jpg")
    _logged_wallpaper(conn, image)
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(image),),
    )
    conn.commit()
    we = _FakeWe()
    applier = _FakeApplier(wallpaper=str(image.with_suffix(".apply.jpg")))
    service = ApplyService(conn, applier, we=we)

    assert service.keep_visible() is True

    assert we.quits == 1
    assert applier.applied == []


def test_keep_visible_does_nothing_when_nothing_took_over(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = _big_image(tmp_path / "wall.jpg")
    _logged_wallpaper(conn, image)
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(image),),
    )
    conn.commit()
    we = _FakeWe(current="")
    applier = _FakeApplier(wallpaper=str(image.with_suffix(".apply.jpg")))
    service = ApplyService(conn, applier, we=we)

    assert service.keep_visible() is False

    assert we.quits == 0
    assert applier.applied == []


def test_keep_visible_leaves_a_picture_the_user_picked_by_hand(tmp_path):
    """Picking a wallpaper from the folder in the tray must stick.

    This used to snap back within ten seconds: the guard saw "the desktop is
    not our image" and re-applied yesterday's pick. A path outside the app's
    data directory is the user speaking, not Wallpaper Engine.
    """
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = _big_image(tmp_path / "wall.jpg")
    _logged_wallpaper(conn, image)
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(image),),
    )
    conn.commit()
    chosen = tmp_path / "picked-by-hand.png"
    _big_image(chosen)
    applier = _FakeApplier(wallpaper=str(chosen))
    service = ApplyService(conn, applier)

    assert service.keep_visible() is False

    assert applier.applied == []


def test_keep_visible_still_takes_back_a_non_image_takeover(tmp_path):
    """Wallpaper Engine puts up something that is not one of our pictures.

    WE's own desktop window reports a path that is not an image file the user
    set, so the guard must still act on it.
    """
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = _big_image(tmp_path / "wall.jpg")
    _logged_wallpaper(conn, image)
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(image),),
    )
    conn.commit()
    we = _FakeWe(current="")
    # Not an image and not under data/: WE drawing over our static picture.
    applier = _FakeApplier(wallpaper="")
    service = ApplyService(conn, applier, we=we)

    assert service.keep_visible() is True

    assert applier.applied[-1] == image


def test_a_closed_engine_is_not_closed_again_while_it_stays_closed(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = _big_image(tmp_path / "wall.jpg")
    _logged_wallpaper(conn, image)
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(image),),
    )
    conn.commit()
    we = _FakeWe()
    applier = _FakeApplier(wallpaper=str(image.with_suffix(".apply.jpg")))
    service = ApplyService(conn, applier, we=we)

    assert service.keep_visible() is True
    assert we.quits == 1

    # WE stays stopped: every check must not spawn another control command.
    we.rendering_now = False
    assert service.keep_visible() is False
    assert we.quits == 1

    # WE started drawing again.
    we.rendering_now = True
    assert service.keep_visible() is True
    assert we.quits == 2

def test_inspection_is_cached_after_preflight(tmp_path, monkeypatch):
    import dailywallpaper.analysis.quality as quality

    calls = []
    real = quality.inspect_image

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(quality, "inspect_image", counting)
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = _big_image(tmp_path / "wall.jpg")
    service = ApplyService(conn, _FakeApplier(), min_resolution=(1920, 1080))

    assert service.preflight(image) is True
    assert service.preflight(image) is True

    assert len(calls) == 1


def test_keep_visible_reopens_our_scene_when_we_shows_another(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    scene = tmp_path / "ours" / "scene.pkg"
    scene.parent.mkdir()
    scene.write_bytes(b"x")
    wid = _logged_wallpaper(conn, scene, media_type="scene")
    conn.execute("update wallpapers set file_url=? where id=?", (str(scene), wid))
    conn.commit()
    other = tmp_path / "other" / "scene.pkg"
    we = _FakeWe(current=str(other))
    service = ApplyService(conn, _FakeApplier(), we=we)

    assert service.keep_visible() is True

    assert len(we.opened) == 1
    assert Path(we.opened[0]).parent.name == "ours"


def test_keep_visible_leaves_our_playing_scene_alone(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    scene = tmp_path / "ours" / "scene.pkg"
    scene.parent.mkdir()
    scene.write_bytes(b"x")
    wid = _logged_wallpaper(conn, scene, media_type="scene")
    conn.execute("update wallpapers set file_url=? where id=?", (str(scene), wid))
    conn.commit()
    we = _FakeWe(current=str(scene))
    service = ApplyService(conn, _FakeApplier(), we=we)

    assert service.keep_visible() is False
    assert we.opened == []


def test_keep_visible_does_not_reopen_a_project_the_engine_is_still_loading(tmp_path):
    # WE's config already names our project while it loads it. A second
    # openWallpaper restarts that load, which the user sees as another flash
    # a few seconds after the wallpaper appeared. The engine is up; let it
    # finish.
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    scene = tmp_path / "ours" / "scene.pkg"
    scene.parent.mkdir()
    scene.write_bytes(b"x")
    wid = _logged_wallpaper(conn, scene, media_type="scene")
    conn.execute("update wallpapers set file_url=? where id=?", (str(scene), wid))
    conn.commit()
    we = _FakeWe(current=str(scene))
    we.rendering_now = False  # the project is still coming up
    we.running = lambda: True
    service = ApplyService(conn, _FakeApplier(), we=we)

    assert service.keep_visible() is False
    assert we.opened == []


def test_keep_visible_starts_an_engine_that_is_not_running(tmp_path):
    """The config still names our project after WE exits, but nothing is on
    screen; that one has to be brought back -- by starting the engine, not by
    commanding it. ``-control`` against a stopped engine became the engine
    and was killed by its own 15 s timeout: 2026-11-22 the desktop went new,
    old, new, old three times at boot and ended on yesterday's picture."""
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    scene = tmp_path / "ours" / "scene.pkg"
    scene.parent.mkdir()
    scene.write_bytes(b"x")
    wid = _logged_wallpaper(conn, scene, media_type="scene")
    conn.execute("update wallpapers set file_url=? where id=?", (str(scene), wid))
    conn.commit()
    other = tmp_path / "other" / "scene.pkg"
    we = _FakeWe(current=str(other))  # whatever WE would restore on its own
    we.rendering_now = False
    we.running = lambda: False
    service = ApplyService(conn, _FakeApplier(), we=we)

    assert service.keep_visible() is True
    assert we.started == 1
    assert we.opened == []
    # Pointed at ours before the boot, so ours is what it loads.
    assert we.replaced[-1].endswith("ours/scene.pkg")


def test_a_failed_reopen_is_retried_at_most_once_a_minute(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    scene = tmp_path / "ours" / "scene.pkg"
    scene.parent.mkdir()
    scene.write_bytes(b"x")
    wid = _logged_wallpaper(conn, scene, media_type="scene")
    conn.execute("update wallpapers set file_url=? where id=?", (str(scene), wid))
    conn.commit()
    other = tmp_path / "other" / "scene.pkg"
    we = _FakeWe(current=str(other))
    service = ApplyService(conn, _FakeApplier(), we=we)

    service.keep_visible()
    service.keep_visible()

    assert len(we.opened) == 1


def test_a_failed_live_swap_takes_the_engine_off_the_desktop(tmp_path):
    # The blackout picture is what the user is looking at when the swap fails.
    # Restoring the still picture underneath is invisible while WE owns the
    # screen, so the engine has to come off it.
    from dailywallpaper.apply.we_applier import WeApplier

    class PaintsNothing(_FakeWe):
        def rendering(self):
            return False

        def running(self):
            return True

    project = tmp_path / "333" / "project.json"
    project.parent.mkdir()
    project.write_bytes(b"x")
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,created_at)"
        " values('we_workshop','333','video','x')"
    )
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    control = PaintsNothing(current="D:/we/old/scene.pkg")
    control.open = lambda file, monitor=0: False
    service = ApplyService(
        conn,
        _FakeApplier(),
        we=control,
        dynamic_applier=WeApplier(control, sleep=lambda s: None,
                                  attempts=1, interval=0.01),
        sleep=lambda s: None,
        spawn=lambda target: target(),
    )

    assert service.apply(wid, project) is False

    assert control.quits == 1


def test_the_guard_stops_reopening_a_wallpaper_we_never_paints(tmp_path):
    # One unloadable project used to be reopened every minute forever, which
    # kept the blackout picture on the desktop all day. Three attempts, then
    # stop driving WE and let the still picture show.
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    scene = tmp_path / "ours" / "scene.pkg"
    scene.parent.mkdir()
    scene.write_bytes(b"x")
    wid = _logged_wallpaper(conn, scene, media_type="scene")
    conn.execute("update wallpapers set file_url=? where id=?", (str(scene), wid))
    conn.commit()
    we = _FakeWe(current="")
    we.running = lambda: True  # up and accepting commands, just not painting
    service = ApplyService(conn, _FakeApplier(), we=we)

    for _ in range(3):
        service._last_dynamic_attempt = 0.0
        service.keep_visible()

    assert len(we.opened) == 3
    assert we.quits == 0

    service._last_dynamic_attempt = 0.0
    assert service.keep_visible() is True
    assert we.quits == 1, "the engine has to come off the black desktop"

    # And it stays away instead of starting the loop again immediately.
    service._last_dynamic_attempt = 0.0
    assert service.keep_visible() is False
    assert len(we.opened) == 3


def test_forget_banned_selection_moves_we_off_the_rated_one(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = _big_image(tmp_path / "wall.jpg")
    _logged_wallpaper(conn, image)
    image.with_suffix(".apply.jpg").write_bytes(b"x")
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(image),),
    )

    project = tmp_path / "workshop" / "999" / "project.json"
    project.parent.mkdir(parents=True)
    project.write_bytes(b"x")
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,file_url,created_at)"
        " values('we_workshop','999','scene',?,'x')",
        (str(project),),
    )
    banned = conn.execute("select max(id) from wallpapers").fetchone()[0]
    conn.execute(
        "insert into ratings(wallpaper_id,rating,created_at) values(?,1,'x')",
        (banned,),
    )
    conn.commit()

    we = _FakeWe(current=str(project.parent / "scene.pkg"))
    service = ApplyService(conn, _FakeApplier(), we=we, sleep=lambda s: None)

    assert service.forget_banned_selection() is True
    assert we.quits == 1
    assert we.replaced == [str(image.with_suffix(".apply.jpg")).replace("\\", "/")]
    # The rewrite must target the monitor this app drives, not whichever
    # entry WE happens to list first.
    assert we.replaced_monitors == [service.monitor]


def test_we_holding_our_still_picture_names_the_row_by_its_file(tmp_path):
    """Every downloaded picture lives in one folder; the file name decides.

    Matching WE's current file by project folder answers "which of these two
    hundred rows is it" with the newest decision, and a rating would land on
    the wrong wallpaper once WE holds our own still copy.
    """
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    older = _big_image(tmp_path / "a.jpg")
    wid = _logged_wallpaper(conn, older)
    # A newer row in the same folder: asking the folder would answer with this.
    conn.execute(
        "insert into wallpapers(source,source_id,local_path,media_type,created_at)"
        " values('t','2',?,'image','x')",
        (str(_big_image(tmp_path / "b.jpg")),),
    )
    conn.commit()
    still = older.with_suffix(".apply.jpg")
    still.write_bytes(b"x")
    we = _FakeWe(current=str(still))
    service = ApplyService(conn, _FakeApplier(wallpaper=str(still)), we=we)

    assert service.current_wallpaper_id() == wid


def test_forget_banned_selection_ignores_our_own_still_picture(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = _big_image(tmp_path / "wall.jpg")
    wid = _logged_wallpaper(conn, image)
    still = image.with_suffix(".apply.jpg")
    still.write_bytes(b"x")
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(image),),
    )
    conn.execute(
        "insert into ratings(wallpaper_id,rating,created_at) values(?,1,'x')", (wid,)
    )
    conn.commit()
    we = _FakeWe(current=str(still))
    service = ApplyService(conn, _FakeApplier(wallpaper=str(still)), we=we,
                           sleep=lambda s: None)

    assert service.forget_banned_selection() is False
    assert we.quits == 0
    assert we.replaced == []


def test_forget_banned_selection_leaves_a_well_rated_item_alone(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    image = _big_image(tmp_path / "wall.jpg")
    _logged_wallpaper(conn, image)
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(image),),
    )

    project = tmp_path / "workshop" / "888" / "project.json"
    project.parent.mkdir(parents=True)
    project.write_bytes(b"x")
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,file_url,created_at)"
        " values('we_workshop','888','scene',?,'x')",
        (str(project),),
    )
    good = conn.execute("select max(id) from wallpapers").fetchone()[0]
    conn.execute(
        "insert into ratings(wallpaper_id,rating,created_at) values(?,8,'x')",
        (good,),
    )
    conn.commit()

    we = _FakeWe(current=str(project.parent / "scene.pkg"))
    service = ApplyService(conn, _FakeApplier(), we=we, sleep=lambda s: None)

    assert service.forget_banned_selection() is False
    assert we.replaced == []


def test_sound_switch_is_remembered_and_sent_to_we(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    _wallpaper(conn)
    we = _FakeWe()
    service = ApplyService(conn, _FakeApplier(), we=we)

    # Silent until the switch is turned on.
    assert service.sound_enabled() is False
    assert service.set_sound(True) is True
    assert service.sound_enabled() is True
    assert we.sound_calls == ["unmute"]

    assert service.set_sound(False) is True
    assert service.sound_enabled() is False
    assert we.sound_calls == ["unmute", "mute"]


def test_a_live_wallpaper_is_muted_after_apply_when_the_switch_is_off(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,created_at)"
        " values('we_workshop','1','video','x')"
    )
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    we = _FakeWe()
    we.running = lambda: True  # the engine playing the live wallpaper
    service = ApplyService(
        conn, _FakeApplier(), we=we, dynamic_applier=_FakeApplier()
    )
    service.set_sound(False)
    we.sound_calls.clear()

    assert service.apply(wid, tmp_path / "clip.mp4") is True

    assert we.sound_calls == ["mute"]


def test_no_control_command_reaches_a_stopped_engine(tmp_path):
    """``-control`` against a stopped WE boots the app as the command's child
    and the 15 s timeout kills it halfway -- on the UI thread for the tray's
    sound switch. Muting or closing an engine that is not running is done."""
    we = _FakeWe(current="")
    we.rendering_now = False
    we.running = lambda: False
    we.close = lambda: (_ for _ in ()).throw(AssertionError("close sent"))
    we.quit = lambda: (_ for _ in ()).throw(AssertionError("quit attempted"))
    we.mute = lambda: (_ for _ in ()).throw(AssertionError("mute sent"))
    we.unmute = lambda: (_ for _ in ()).throw(AssertionError("unmute sent"))
    conn, wid, service = _service(tmp_path, we=we)

    assert service.set_sound(False) is True
    assert service.set_sound(True) is True
    assert service._we_quit() is True


class _ModeAwareApplier(_FakeApplier):
    """Remembers the desktop mode, like the real Win32 applier."""

    class _Mode:
        def __init__(self, value):
            self.value = value
            self.set_calls = []

        def get(self):
            return self.value

        def set(self, mode):
            self.set_calls.append(mode)
            self.value = mode
            return True

    def __init__(self):
        super().__init__()
        self.background_type = self._Mode(2)  # user had a slideshow running


def test_undo_restores_the_previous_mode_and_style(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    old = tmp_path / "old.jpg"
    old.write_bytes(b"x")
    applier = _ModeAwareApplier()
    applier.current = WallpaperState(
        wallpaper=str(old), style="10", tile="1", background_type=2
    )
    service = ApplyService(conn, applier)
    wid = _wallpaper(conn)

    service.apply(wid, tmp_path / "new.jpg")
    row = conn.execute("select * from change_log").fetchone()
    assert row["previous_style"] == "10"
    assert row["previous_tile"] == "1"
    assert row["previous_background_type"] == 2

    assert service.undo_last() is True

    assert applier.restored[-1].style == "10"
    assert applier.restored[-1].tile == "1"
    assert applier.background_type.set_calls == [2]


def test_a_cold_start_paints_no_blackout(tmp_path):
    # A stopped engine has nothing to hide, so the black beat is skipped; and
    # if the boot then fails, the desktop keeps the old picture instead of a
    # black one for the whole boot timeout (the 32-bit engine bug).
    from dailywallpaper.apply.we_applier import WeApplier

    class ColdEngine:
        def __init__(self):
            self.current_value = ""
            self.running_now = False
            self.opened = []
            self.closed = 0

        def current(self):
            return self.current_value

        def rendering(self):
            return False

        def running(self):
            return self.running_now

        def start(self):
            self.running_now = True
            return True

        def open(self, file, monitor=0):
            self.opened.append(str(file).replace("\\", "/"))
            self.current_value = _resolve_package(file)
            return True

        def close(self):
            self.closed += 1
            return True

    project = tmp_path / "555" / "project.json"
    project.parent.mkdir()
    project.write_bytes(b"x")
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into wallpapers(source,source_id,media_type,created_at)"
        " values('we_workshop','555','scene','x')"
    )
    conn.commit()
    wid = conn.execute("select id from wallpapers").fetchone()[0]
    control = ColdEngine()
    applier = _FakeApplier()
    service = ApplyService(
        conn,
        applier,
        we=control,
        dynamic_applier=WeApplier(control, sleep=lambda s: None, attempts=1, interval=0.01),
        sleep=lambda s: None,
        spawn=lambda target: target(),
    )

    assert service.apply(wid, project) is True

    assert applier.applied == [], "no blackout picture may reach the desktop"
    assert control.opened and Path(control.opened[0]).name == "project.json"


def test_a_just_booted_engine_gets_another_chance_at_the_command(tmp_path):
    """The process appears seconds before the control channel answers.

    2026-10-28: the engine started at :22 and the command issued two seconds
    later was rejected, which the user experienced as "点了换不了". A refusal
    from a cold engine is not final; a refusal from one that was already up is.
    """
    from dailywallpaper.apply.we_applier import WeApplier

    class SlowEngine:
        def __init__(self):
            self.current_value = ""
            self.running_now = False
            self.refusals = 2
            self.opened = []

        def current(self):
            return self.current_value

        def running(self):
            return self.running_now

        def start(self):
            self.running_now = True
            return True

        def open(self, file, monitor=0):
            if self.refusals:
                self.refusals -= 1
                self.opened.append("refused")
                return False
            self.opened.append("opened")
            self.current_value = _resolve_package(file)
            return True

    project = tmp_path / "777" / "project.json"
    project.parent.mkdir()
    project.write_bytes(b"x")
    control = SlowEngine()
    applier = WeApplier(
        control, sleep=lambda s: None, boot_seconds=0.05,
        interval=0.01, settle_seconds=0.05,
    )

    result = applier.apply(project)

    assert result.ok is True
    assert control.opened == ["refused", "refused", "opened"]


def test_a_running_engine_that_refuses_is_believed_immediately(tmp_path):
    from dailywallpaper.apply.we_applier import WeApplier

    class RefusingEngine:
        def __init__(self):
            self.current_value = ""
            self.opened = []

        def current(self):
            return self.current_value

        def running(self):
            return True

        def open(self, file, monitor=0):
            self.opened.append(str(file))
            return False

        def replace_selection(self, file, monitor=None):
            return False

    project = tmp_path / "888" / "project.json"
    project.parent.mkdir()
    project.write_bytes(b"x")
    control = RefusingEngine()
    applier = WeApplier(
        control, sleep=lambda s: None, boot_seconds=0.05,
        interval=0.01, settle_seconds=0.05,
    )

    result = applier.apply(project)

    assert result.ok is False
    assert "refused the switch" in result.error
    assert len(control.opened) == 1
