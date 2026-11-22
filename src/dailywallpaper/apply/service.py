# src/dailywallpaper/apply/service.py
"""Apply a chosen wallpaper and keep an undo record in change_log."""
from __future__ import annotations

import functools
import json
import logging
import os
import threading
import time
from pathlib import Path

from dailywallpaper.apply import foreground
from dailywallpaper.apply.we_control import desktop_window_visible

# A failed live-wallpaper reopen must not spawn WE every guard cycle.
DYNAMIC_RETRY_SECONDS = 60.0
# Reopening the same project that WE will not paint is how a single bad
# wallpaper turned into an all-day black desktop: the guard retried forever and
# the blackout picture stayed. After this many attempts in a row the guard
# stops driving WE, takes it off the desktop so the still picture shows, and
# waits DYNAMIC_GIVE_UP_SECONDS before trying again.
DYNAMIC_REOPEN_LIMIT = 3
DYNAMIC_GIVE_UP_SECONDS = 30 * 60.0
# How long the black desktop stays after a live swap before the old picture is
# put back. WE is drawing over it by then, so this is only about not flashing
# the still picture at the moment the new wallpaper appears.
BLACKOUT_RESTORE_SECONDS = 2.0
# Switching config.json is not the same as having pixels on screen: a live
# project can take seconds to load, so the blackout waits for WE's desktop
# window before it counts down. Restoring before that shows the still picture.
BLACKOUT_RENDER_WAIT_SECONDS = 5.0
BLACKOUT_POLL_SECONDS = 0.25
from dailywallpaper.constants import (
    BANNED_MAX_RATING,
    IMAGE_SUFFIXES,
    SOUND_KEY,
    SOUND_REASSERT_SECONDS,
)
from dailywallpaper.apply.windows_static import WallpaperState
from dailywallpaper.db import now_iso, parse_ts, today_iso

logger = logging.getLogger(__name__)

# The tray shows ``last_error`` next to the failed change, and the applier's
# own wording is English -- the user reads Chinese.
_APPLY_ERROR_HINTS = (
    ("did not start", "Wallpaper Engine 没有启动起来，动态壁纸没换成"),
    ("did not switch", "Wallpaper Engine 没能在时限内切过去，动态壁纸没换成"),
    ("refused the switch", "Wallpaper Engine 拒绝了这次切换"),
)


def _apply_error_hint(error: str) -> str:
    for needle, hint in _APPLY_ERROR_HINTS:
        if needle in (error or ""):
            return hint
    return error or ""


def _spawn_daemon(target):
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


# The tick thread changes the wallpaper while the guard thread re-checks it
# every ten seconds, and the tray's undo/sound actions run on the UI thread.
# Each owns a different ApplyService, so the lock has to be process-wide:
# without it a guard pass that started a moment earlier can put the old
# wallpaper back over a fresh one and leave the desktop disagreeing with
# change_log.
_APPLY_LOCK = threading.RLock()


def _serialised(method):
    """Run a desktop-changing entry point under the shared apply lock."""

    @functools.wraps(method)
    def wrapper(*args, **kwargs):
        with _APPLY_LOCK:
            return method(*args, **kwargs)

    return wrapper


def _norm(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def screening_copy(path) -> bool:
    """True for a ``cache/normalized`` preview -- never worth putting up."""
    parts = Path(path).parts
    return "cache" in parts and "normalized" in parts


def _still_copy(path) -> bool:
    """True when ``path`` is the ``.apply.jpg`` this app puts on the desktop.

    Wallpaper Engine can be left holding one of these (see ``_we_show_still``),
    and that is our own picture, not a live wallpaper the user picked in WE.
    """
    return Path(str(path)).name.endswith(".apply.jpg")


class ApplyService:
    """Switches the desktop to one wallpaper, releasing WE first if needed.

    Every successful apply writes a change_log row holding the snapshot it
    replaced, which is what ``undo_last`` restores.
    """

    def __init__(self, conn, applier, we=None, clock=None, dynamic_applier=None,
                 sleep=None, spawn=None, style="fill",
                 min_resolution=None, we_rendering=None, monitor=0):
        self.conn = conn
        self.applier = applier
        self.dynamic_applier = dynamic_applier
        self.we = we
        # Which display WE opens on; 0 was hard-coded before, so the config
        # setting had no effect on a multi-monitor machine.
        self.monitor = int(monitor or 0)
        self.clock = clock
        self.sleep = sleep or time.sleep
        self.spawn = spawn or _spawn_daemon
        self.style = style
        # The last line of defence: never put a screening thumbnail on the
        # desktop. None keeps tests (tiny fixture images) unaffected.
        self.min_resolution = min_resolution
        self.last_error = ""
        # A declined-for-now apply is not a failed one. Callers must be able to
        # tell them apart: the scheduler throws away a finished download and
        # marks the decision failed on a *failed* apply, and doing that to a
        # mere "a game owns the screen" destroys the parked wallpaper.
        self.last_deferred = False
        # "Is WE drawing right now" -- its config keeps a selection while
        # stopped, so only the desktop window answers this (or a fake's
        # rendering() in tests).
        self.we_rendering = we_rendering or self._default_we_rendering
        self._last_dynamic_attempt = 0.0
        # Consecutive reopens that did not end with WE drawing.
        self._dynamic_failures = 0
        self._dynamic_hold_until = 0.0
        self._sound_sent_at = 0.0
        # A blackout's delayed restore must not fire into a newer swap's
        # blackout -- clicking twice in a row did exactly that and flashed the
        # still picture back. Each blackout takes a ticket; only the newest
        # one's restore is allowed to run.
        self._blackout_seq = 0
        # The picture the desktop had before the first blackout in a burst.
        # A second swap in a row snapshots the black picture otherwise, and
        # then "restoring" leaves the desktop black for good.
        self._blackout_state = None
        # (kind, current path, table stamp) -> wallpaper id, for the 2 s poll
        self._match_cache: dict[tuple, int | None] = {}
        # Decoding a 4K image costs ~0.1 s and never changes for one file;
        # the next pick is pre-warmed so a click stays instant.
        self._inspections: dict[tuple[str, float], bool] = {}
        # Where the blackout picture lives next to the database.
        self._db_path = self._database_path()
    def _default_we_rendering(self) -> bool:
        probe = getattr(self.we, "rendering", None)
        if probe is not None:
            return bool(probe())
        return desktop_window_visible()

    def _we_engine_running(self) -> bool:
        """Whether Wallpaper Engine is up at all, drawing or not.

        ``running`` (a process check) is preferred; the rendering probe is the
        fallback for controls and test fakes that only have that.
        """
        probe = getattr(self.we, "running", None)
        if probe is None:
            return self.we_rendering()
        try:
            return bool(probe())
        except Exception:
            return self.we_rendering()

    def _change_date(self) -> str:
        # Follow the state machine's clock when one is supplied, so a
        # simulated day and the row it writes agree on the date.
        if self.clock is None:
            return today_iso()
        return self.clock.now().date().isoformat()

    def _we_current(self) -> str:
        if self.we is None:
            return ""
        try:
            return self.we.current() or ""
        except Exception as exc:
            # A missing or unreadable WE config must not stop a static apply.
            logger.warning(f"WE state unavailable: {exc}")
            return ""

    def _we_selection(self) -> str:
        """The live wallpaper WE holds right now, or '' when there is none.

        WE's config outlives the engine: once WE exits it keeps naming the
        last thing it played, weeks ago if need be, and after
        ``_we_show_still`` it names our own picture. Neither is a wallpaper
        the desktop is showing. Recording that stale name as "what this change
        replaced" made every undo reopen it -- on this machine a scene from
        2026-11-10, booting Wallpaper Engine from the UI thread (two 15 s
        timeouts on 2026-11-19) instead of putting the previous picture back.
        """
        current = self._we_current()
        if not current or _still_copy(current) or not self._we_engine_running():
            return ""
        return current

    def _we_stopped(self) -> bool:
        """True when there is a Wallpaper Engine install but no running engine.

        ``-control`` against a stopped engine does not fail: it boots the whole
        app as the command's child, which the 15 s timeout then kills halfway,
        on whatever thread asked -- the UI thread for the tray's sound switch.
        Closing or muting an engine that is not running has already happened,
        so those commands report success without being sent.
        """
        return self.we is not None and not self._we_engine_running()

    def _we_close(self) -> bool:
        if self._we_stopped():
            return True
        try:
            return bool(self.we and self.we.close())
        except Exception as exc:
            logger.warning(f"WE close failed: {exc}")
            return False

    def _we_open(self, path: Path) -> bool:
        try:
            return bool(self.we and self.we.open(path, monitor=self.monitor))
        except Exception as exc:
            logger.warning(f"WE open failed: {exc}")
            return False

    def _we_prepared(self, path: Path) -> Path | None:
        """The path WE is actually given for ``path`` (an ASCII alias if needed).

        WE reads the ``-file`` argument as ANSI, so a Chinese name arrives as
        mojibake and nothing is painted. ``None`` means no such path exists and
        the wallpaper cannot be shown.
        """
        prepare = getattr(self.we, "prepare", None)
        if prepare is None:  # test fakes and controls without aliasing
            return Path(path)
        try:
            return prepare(Path(path))
        except Exception as exc:
            logger.warning(f"WE path preparation failed: {exc}")
            return None

    def _we_show_still(self, picture: Path) -> bool:
        """Hand our still picture to WE before taking it off the desktop.

        ``closeWallpaper`` stops the picture, not the engine's memory: WE keeps
        the live wallpaper loaded and starts drawing it again on its own. A
        monitor wake does exactly that, which is the old dynamic wallpaper
        showing for a few seconds after the screen comes back -- until the
        guard closes WE again ten seconds later. Loading the picture we just
        put up makes whatever WE resumes *this* image; WE records it in
        ``selectedwallpapers`` as it opens, so a restart paints the right one
        too. Best effort: an engine that refuses the image is simply closed,
        which is what the app did before.
        """
        if self.we is None:
            return False
        target = Path(picture)
        applied = target.with_suffix(".apply.jpg")
        if applied.is_file():
            target = applied
        prepared = self._we_prepared(target)
        if prepared is not None:
            self._we_open(prepared)
        return self._we_close()

    def _we_mute(self) -> bool:
        if self._we_stopped():
            return True
        try:
            return bool(self.we and self.we.mute())
        except Exception as exc:
            logger.warning(f"WE mute failed: {exc}")
            return False

    def _we_unmute(self) -> bool:
        if self._we_stopped():
            return True
        try:
            return bool(self.we and self.we.unmute())
        except Exception as exc:
            logger.warning(f"WE unmute failed: {exc}")
            return False

    def sound_enabled(self) -> bool:
        # No row means the app has not started a session yet: silent by
        # default, matching the "no sound after a reboot" expectation.
        row = self.conn.execute(
            "select value from state where key=?", (SOUND_KEY,)
        ).fetchone()
        return row is not None and str(row[0]) != "0"

    @_serialised
    def set_sound(self, enabled: bool) -> bool:
        """Turn live-wallpaper audio on or off (the tray switch)."""
        self.conn.execute(
            "insert or replace into state(key,value) values(?,?)",
            (SOUND_KEY, "1" if enabled else "0"),
        )
        self.conn.commit()
        self._sound_sent_at = time.time()
        return self._we_unmute() if enabled else self._we_mute()

    def _ensure_sound_policy(self, force: bool = False) -> None:
        """Keep WE silent while the switch is off.

        WE does not persist its mute state across restarts, so a one-off
        command is lost the next time it starts; the guard re-asserts it.
        """
        if self.sound_enabled() or self.we is None:
            return
        if not force and time.time() - self._sound_sent_at < SOUND_REASSERT_SECONDS:
            return
        if self._we_mute():
            self._sound_sent_at = time.time()

    def current_wallpaper_id(self) -> int | None:
        """Resolve what is on the desktop right now back to a wallpapers row.

        A rating must target the wallpaper the user can actually see. The
        last decision is not enough: the user may switch wallpapers inside
        Wallpaper Engine, and an apply can be followed by WE taking over.

        WE's config records what we last fed the engine, not what is on the
        desktop, so it tells the truth only while the engine is up *and*
        holding a live wallpaper. It says nothing after the engine exits, and
        a still copy is our own event record: ``_we_show_still`` writes it
        after the desktop was already set, so it names the picture before the
        current one. In both cases the desktop itself is the evidence.
        """
        current = self._we_selection()
        if current:
            untouched = self._we_untouched_by_the_latest_apply(current)
            if untouched is not None:
                return untouched
            return self._match_we(current)
        try:
            static = getattr(self.applier, "current_wallpaper", lambda: "")()
        except Exception as exc:
            logger.warning(f"desktop wallpaper unavailable: {exc}")
            return None
        return self._match_static(static)

    def _we_untouched_by_the_latest_apply(self, current: str) -> int | None:
        """Resolve a desktop WE is not showing any more.

        Closing WE before a static apply stops it rendering but leaves its
        config naming the old live wallpaper. If that file is still what the
        config says, the user has not picked anything inside WE since, so the
        desktop shows the image we applied -- rating it as the old WE item is
        exactly the "换一张之后评不了分" bug.
        """
        row = self.conn.execute(
            "select wallpaper_id, previous_we_config_json, applied_at from"
            " change_log where success=1 order by id desc limit 1"
        ).fetchone()
        if row is None:
            return None
        if self._undone_since(row):
            # "撤销上一张" reopened the wallpaper that row replaced; the row is
            # no longer what the desktop shows.
            return None
        try:
            previous = json.loads(row["previous_we_config_json"] or "{}").get("file", "")
        except ValueError:
            return None
        if not previous or _norm(previous) != _norm(current):
            return None
        return int(row["wallpaper_id"])

    def _undone_since(self, row) -> bool:
        undo = self.conn.execute(
            "select value from state where key='last_undo_at'"
        ).fetchone()
        if undo is None:
            return False
        try:
            return parse_ts(undo[0]) >= parse_ts(row["applied_at"])
        except (ValueError, TypeError):
            return False

    def _table_stamp(self) -> tuple[int, int]:
        """Cheap fingerprint of the wallpapers table for the match cache."""
        row = self.conn.execute(
            "select count(*), coalesce(max(id), 0) from wallpapers"
        ).fetchone()
        return (int(row[0]), int(row[1]))

    def _match_we(self, current: str) -> int | None:
        """Match WE's live file by project folder.

        A project.json target resolves to a sibling scene.pkg or video, so
        the file names differ; the folder is the stable identity. The scan
        runs Path.resolve() per row, so the answer is memoised until the
        table changes; the visible window polls this every two seconds.
        """
        try:
            parent = Path(current).parent.resolve()
        except (OSError, ValueError):
            return None
        stamp = self._table_stamp()
        key = ("we", current, stamp)
        if key in self._match_cache:
            return self._match_cache[key]
        found = self._scan_we(parent)
        self._match_cache = {key: found}
        return found

    def _scan_we(self, parent: Path) -> int | None:
        rows = self.conn.execute(
            "select id, file_url, local_path from wallpapers"
        ).fetchall()
        matches = []
        for row in rows:
            for path in (row["file_url"], row["local_path"]):
                if not path:
                    continue
                try:
                    if Path(path).parent.resolve() == parent:
                        matches.append(int(row["id"]))
                        break
                except (OSError, ValueError):
                    continue
        return self._prefer_recent(matches)

    def _match_static(self, current: str) -> int | None:
        if not current:
            return None
        path = Path(current)
        # Static applies write <data_dir>/wallpapers/<wallpaper id>.apply.jpg.
        name = path.name
        if path.parent.name == "wallpapers" and name.endswith(".apply.jpg"):
            stem = name[: -len(".apply.jpg")]
            if stem.isdigit():
                row = self.conn.execute(
                    "select 1 from wallpapers where id=?", (int(stem),)
                ).fetchone()
                if row is not None:
                    return int(stem)
        target = _norm(path)
        rows = self.conn.execute(
            "select id, local_path from wallpapers where local_path<>''"
        ).fetchall()
        for row in rows:
            candidate = Path(row["local_path"]).with_suffix(".apply.jpg")
            if _norm(candidate) == target:
                return int(row["id"])
        return None

    def _prefer_recent(self, ids) -> int | None:
        """Pick the row with the newest decision when a folder has several."""
        if not ids:
            return None
        marks = ",".join("?" for _ in ids)
        row = self.conn.execute(
            f"select wallpaper_id from decisions where wallpaper_id in ({marks})"
            " order by id desc limit 1",
            ids,
        ).fetchone()
        return int(row[0]) if row is not None else max(ids)

    def _database_path(self) -> str:
        try:
            row = self.conn.execute("PRAGMA database_list").fetchone()
            return str(row[2]) if row is not None and row[2] else ""
        except Exception:
            return ""

    def _applier_for(self, wallpaper_id: int):
        if self.dynamic_applier is None:
            return self.applier, "static"
        row = self.conn.execute(
            "select media_type from wallpapers where id=?", (wallpaper_id,)
        ).fetchone()
        if row is not None and row[0] in ("scene", "video"):
            return self.dynamic_applier, "we"
        return self.applier, "static"

    @_serialised
    def apply(self, wallpaper_id: int, image_path: Path, trigger: str = "auto") -> bool:
        self.last_error = ""
        self.last_deferred = False
        started = time.monotonic()
        # A game in exclusive or borderless fullscreen owns the display; the
        # apply re-broadcasts WM_SETTINGCHANGE to every window and can cost the
        # player a frame -- or the whole session. Defer instead.
        if foreground.user_is_busy():
            self.last_deferred = True
            self.last_error = "全屏应用正在运行，稍后再换"
            logger.info(
                "apply deferred: a fullscreen app owns the screen"
                f" ({foreground.busy_reason() or 'gone again'})"
            )
            return False
        if not self._inspection_passes(Path(image_path)):
            return False
        chosen, method = self._applier_for(wallpaper_id)
        # What undo puts back: the Windows picture, whatever kind of change
        # this is, plus the live wallpaper only if WE was really holding one.
        # The live applier's snapshot is WE's config file, which after a
        # cold start is a project nobody was looking at.
        state = self.applier.snapshot()
        we_before = self._we_selection()
        # A WE apply switches the project itself; a static one has to release
        # the live wallpaper -- but only *after* the new picture is in place.
        # Closing first showed the old Windows wallpaper in the gap between
        # the two, which is the flash on the way to a still picture.
        # Whether WE is *drawing* is the wrong question here: its desktop
        # window can go unrecognised while the app still owns the screen, and
        # then the close is skipped and the still picture only appears when
        # the guard gets to it ten seconds later.
        close_we = bool(
            self.we and method == "static" and self._we_engine_running()
        )
        if method == "static":
            # A blackout from an earlier live change may still be waiting to
            # put the old desktop picture back; that restore would overwrite
            # the picture this apply is about to set. Retire it first.
            self._blackout_seq += 1

        # Between two live wallpapers WE unloads one before the other is ready,
        # so the desktop shows through for a moment. Painting the desktop black
        # first makes that gap a black beat instead of a flash of the old still.
        # Only between two live ones: a cold start has no engine to hide, and a
        # blackout there is pure downside -- when the boot fails (a 32-bit
        # engine that went unrecognised, a slow disk) the black picture is all
        # the user sees, for a full minute.
        blackout = None
        if method == "we" and self._we_engine_running():
            blackout = self._start_blackout()
            if blackout is not None and self.we is not None and self.we_rendering():
                self._we_close()
        ok = False
        try:
            if method == "static":
                result = chosen.apply(image_path, style=self.style)
            else:
                result = chosen.apply(image_path)
            ok = bool(result.ok)
        except Exception as exc:
            # WE is only closed after a successful static apply, so there is
            # nothing to reopen here -- doing it anyway re-asserted the old
            # live wallpaper over a desktop that never lost it.
            logger.warning(f"apply {wallpaper_id} [{method}] raised: {exc}")
            self.last_error = _apply_error_hint(str(exc))
            return False
        finally:
            self._finish_blackout(blackout, ok)
        if ok and close_we:
            # Now that the desktop picture is the new one, take WE off it. A
            # failed close is not a failed change: the guard retries within
            # ten seconds and the picture is already in place underneath.
            # Hand it the new picture on the way out, or a monitor wake
            # repaints the live wallpaper it still holds.
            if not self._we_show_still(image_path):
                logger.warning(
                    f"apply {wallpaper_id}: Wallpaper Engine stayed over the"
                    " new picture; the guard will retry"
                )
        if not result.ok:
            # A failed apply used to be silent in the log, so "换一张 did
            # nothing" left no trace to debug from.
            logger.warning(
                f"apply {wallpaper_id} [{method}] failed after "
                f"{time.monotonic() - started:.1f} s: {result.error}"
            )
            self.last_error = _apply_error_hint(getattr(result, "error", "")) or self.last_error
            if method == "we" and self.we is not None and self._we_engine_running():
                # The failed swap left the blackout picture on the desktop with
                # an engine that has nothing to draw. Putting the still picture
                # back underneath changes nothing while WE owns the screen, so
                # take the engine off it -- otherwise the desktop stays black
                # until the guard gives up minutes later.
                self._we_close()
            # WE was never closed on this path (the close happens after a
            # successful static apply), so there is nothing to put back.
            return False
        if method == "we":
            # Every scene/video can carry sound; honour the tray switch.
            self._ensure_sound_policy(force=True)

        self.conn.execute(
            """
            INSERT INTO change_log(change_date,wallpaper_id,previous_wallpaper,
                                   previous_we_config_json,method,applied_at,success,
                                   previous_style,previous_tile,
                                   previous_background_type)
            VALUES(?,?,?,?,?,?,1,?,?,?)
            """,
            (
                self._change_date(),
                wallpaper_id,
                getattr(state, "wallpaper", "") or "",
                json.dumps({"file": we_before}, ensure_ascii=False),
                "manual" if trigger == "manual" else method,
                now_iso(),
                getattr(state, "style", "") or "",
                getattr(state, "tile", "") or "",
                getattr(state, "background_type", None),
            ),
        )
        # The startup re-apply must use the file that was actually applied,
        # not the smaller screening copy.
        self.conn.execute(
            "insert or replace into state(key,value) values('last_applied_path',?)",
            (str(image_path),),
        )
        self.conn.commit()
        # A click that felt slow needs to say where the seconds went.
        logger.info(
            f"apply {wallpaper_id} [{method}] took "
            f"{time.monotonic() - started:.1f} s"
        )
        return True

    def _blackout_image(self) -> Path | None:
        """A full-black picture used as the desktop during a live swap."""
        cache = Path(self._db_path).parent / "cache"
        target = cache / "blackout.png"
        if target.is_file():
            return target
        try:
            from PIL import Image

            cache.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (64, 36), (0, 0, 0)).save(target)
            return target
        except Exception as exc:  # no Pillow, no black beat -- not fatal
            logger.warning(f"blackout image unavailable: {exc}")
            return None

    def _start_blackout(self):
        """Paint the desktop black and return what it looked like before."""
        image = self._blackout_image()
        if image is None:
            return None
        try:
            probe = getattr(self.applier, "current_wallpaper", None)
            current = probe() if probe is not None else ""
        except Exception:
            current = ""
        state = self._blackout_state
        # WindowsStaticApplier applies the ".apply.jpg" sibling, so that -- not
        # the .png handed to it -- is what the desktop reports back. Comparing
        # against the .png alone never matched, so a second live swap re-took
        # the black picture as the thing to restore and left the desktop black.
        applied = Path(image).with_suffix(".apply.jpg")
        if state is None or _norm(current) not in {
            _norm(image), _norm(applied)
        }:
            # Either the first blackout of a burst, or something else put a
            # picture back -- take a fresh snapshot of what to restore.
            try:
                state = self.applier.snapshot()
            except Exception as exc:
                logger.warning(f"blackout failed: {exc}")
                return None
            self._blackout_state = state
        try:
            result = self.applier.apply(image, style=self.style)
        except Exception as exc:
            logger.warning(f"blackout failed: {exc}")
            return None
        if not getattr(result, "ok", False):
            logger.warning(
                "blackout: the desktop refused the black picture: "
                f"{getattr(result, 'error', '')}"
            )
            return None
        logger.info("blackout: desktop painted black")
        self._blackout_seq += 1
        return (state, self._blackout_seq)

    def _finish_blackout(self, token, ok: bool) -> None:
        """Put the desktop picture back once WE owns the screen again."""
        if token is None:
            return
        state, seq = token
        if not ok:
            # Nothing is drawing over the desktop, so a delayed restore would
            # leave the user looking at a black screen.
            try:
                self.applier.restore(state)
            except Exception as exc:
                logger.warning(f"blackout restore failed: {exc}")
            else:
                self._blackout_state = None
            return

        def restore():
            # Wait for the new wallpaper to actually paint, not just for
            # config.json to change; restoring earlier flashes the old still.
            waited = 0.0
            while waited < BLACKOUT_RENDER_WAIT_SECONDS:
                try:
                    if self.we_rendering():
                        break
                except Exception:
                    break
                self.sleep(BLACKOUT_POLL_SECONDS)
                waited += BLACKOUT_POLL_SECONDS
            else:
                logger.info(
                    "blackout: WE never painted; restoring the desktop anyway"
                )
            self.sleep(BLACKOUT_RESTORE_SECONDS)
            if seq != self._blackout_seq:
                # A newer change owns the desktop (and its own blackout); this
                # restore would replace that black beat with the old picture.
                return
            try:
                self.applier.restore(state)
            except Exception as exc:
                logger.warning(f"blackout restore failed: {exc}")
            else:
                self._blackout_state = None

        self.spawn(restore)

    def _inspection_passes(self, image_path: Path) -> bool:
        """Refuse a static image that cannot look right on this screen.

        Videos and scene packages are not images; they are left to the
        applier. Unreadable files are not a quality decision either.
        """
        if self.min_resolution is None or not image_path.is_file():
            return True
        if image_path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
            return True
        try:
            key = (str(image_path), image_path.stat().st_mtime)
        except OSError:
            return True
        if key in self._inspections:
            return self._inspections[key]
        from dailywallpaper.analysis.quality import inspect_image

        report = inspect_image(image_path, self.min_resolution)
        self._inspections[key] = report.ok
        if report.ok:
            return True
        if "resolution" in report.reasons:
            self.last_error = (
                f"这张图只有 {report.width}x{report.height}，低于屏幕可用的"
                f" {self.min_resolution[0]}x{self.min_resolution[1]}，已跳过"
            )
        else:
            self.last_error = "这张图太模糊，已跳过"
        logger.warning(
            f"inspection refused {image_path.name}: {report.reasons}"
            f" ({report.width}x{report.height}, sharpness {report.sharpness:.0f})"
        )
        return False

    def _last_change(self):
        """The newest successful change, unless the user undid it."""
        row = self.conn.execute(
            """
            select c.wallpaper_id, w.local_path, w.file_url, w.media_type,
                   c.applied_at
            from change_log c join wallpapers w on w.id = c.wallpaper_id
            where c.success = 1
            order by c.id desc limit 1
            """
        ).fetchone()
        if row is None:
            return None
        undo = self.conn.execute(
            "select value from state where key='last_undo_at'"
        ).fetchone()
        if undo is not None and undo[0] >= (row["applied_at"] or ""):
            # The user undid that change; bringing it back would be a
            # regression, not a rescue.
            return None
        return row

    def _static_target(self) -> Path | None:
        """The full-resolution file the last successful static change put up.

        None for a live wallpaper, an undone change, or when only a
        screening copy is left.
        """
        row = self._last_change()
        if row is None or not row["local_path"]:
            return None
        if row["media_type"] in ("scene", "video"):
            return None
        recorded = self.conn.execute(
            "select value from state where key='last_applied_path'"
        ).fetchone()
        if recorded is not None and recorded[0] and Path(recorded[0]).is_file():
            return Path(recorded[0])
        path = Path(row["local_path"])
        # Never re-apply the <=1024px screening copy: a sharper file may not
        # exist, but a blurry desktop is worse than none.
        if screening_copy(path):
            logger.warning("no full-resolution file recorded; skipping")
            return None
        return path

    def _is_banned(self, wallpaper_id: int) -> bool:
        row = self.conn.execute(
            "select 1 from ratings where wallpaper_id=? and rating<=?",
            (wallpaper_id, BANNED_MAX_RATING),
        ).fetchone()
        return row is not None

    def forget_banned_selection(self) -> bool:
        """Move WE's saved selection off a wallpaper rated 1-2.

        Closing WE only stops the picture; its config still names the project
        and every restart puts it back (the "rated 1 but it keeps coming
        back" report). Rewriting the saved selection is what actually ends
        it -- and it also covers a project whose files were deleted.
        """
        current = self._we_current()
        if not current or _still_copy(current):
            # Our own still picture is what a static apply leaves WE holding;
            # there is no live wallpaper here to move the selection off.
            return False
        wallpaper_id = self._match_we(current)
        if wallpaper_id is None or not self._is_banned(wallpaper_id):
            return False
        target = self._static_target()
        if target is None:
            # A live wallpaper is on the desktop: _keep_dynamic reopens our
            # project, which updates WE's own selection.
            return False
        applied = target.with_suffix(".apply.jpg")
        if applied.is_file():
            target = applied
        if not self._we_close():
            return False
        # WE writes its config on the way out; give it a moment first.
        self.sleep(0.3)
        try:
            if self.we is None or not self.we.replace_selection(
                    target, monitor=self.monitor):
                return False
        except Exception as exc:
            logger.warning(f"WE selection reset failed: {exc}")
            return False
        logger.info(
            f"WE selection moved away from banned wallpaper {wallpaper_id}"
        )
        return True

    def _keep_dynamic(self, row) -> bool:
        """Keep a live wallpaper the app chose from being replaced by WE.

        On a dynamic day WE owns the desktop, so the guard cannot simply
        close it; it checks which project is playing and reopens ours when
        something else (a wallpaper the user rated 1, say) took over.
        """
        project = row["file_url"] or row["local_path"]
        if not project or self.we is None:
            return False
        prepared = self._we_prepared(Path(project))
        if prepared is None:
            logger.warning(
                f"keep_visible: {project} has a non-ASCII path Wallpaper Engine"
                " cannot load; leaving the desktop alone"
            )
            return False
        try:
            target_folder = prepared.parent.resolve()
        except OSError:
            return False
        now = time.time()
        if now < self._dynamic_hold_until:
            return False
        current = self._we_current()
        if current:
            try:
                ours = Path(current).parent.resolve() == target_folder
            except OSError:
                ours = False
            if ours:
                # WE's config is its memory of what to play. Once it names our
                # project, the engine either has it on screen or is still
                # loading it; a second openWallpaper restarts that load and
                # flashes the desktop -- which is what the guard did ten
                # seconds after every dynamic apply. Waiting for the engine to
                # finish is the whole point of the pre-point in WeApplier.
                if self.we_rendering():
                    self._dynamic_failures = 0
                    self._ensure_sound_policy()
                    return False
                if self._we_engine_running():
                    return False
        if now - self._last_dynamic_attempt < DYNAMIC_RETRY_SECONDS:
            return False
        if self._dynamic_failures >= DYNAMIC_REOPEN_LIMIT:
            # WE accepted this project several times and never painted it.
            # Reopening it again only keeps the blackout picture on screen, so
            # close the engine -- the still picture underneath becomes what the
            # user sees -- and stay away for a while.
            self._dynamic_hold_until = now + DYNAMIC_GIVE_UP_SECONDS
            self._dynamic_failures = 0
            self._we_close()
            logger.warning(
                f"keep_visible: gave up on WE project {target_folder.name}"
                " after repeated failed reopens; the still picture stays"
            )
            return True
        self._last_dynamic_attempt = now
        if not self._we_engine_running():
            # A stopped engine is started, never commanded. ``-control``
            # against it makes the command's own process the engine, and the
            # 15 s timeout kills that process with our wallpaper on screen:
            # 2026-11-22 at boot the desktop went new, old, new, old three
            # times before this guard gave up and left yesterday's picture.
            # Started on its own, WE loads its saved selection -- pointed at
            # our project first -- and stays up.
            started = self._we_start(prepared)
            if started:
                self._dynamic_failures += 1
                logger.info(
                    f"keep_visible: started Wallpaper Engine for {target_folder.name}"
                )
            return started
        opened = self._we_open(prepared)
        if opened:
            self._dynamic_failures += 1
            logger.info(f"keep_visible: reopened WE project {target_folder.name}")
        return opened

    def _we_start(self, project: Path) -> bool:
        """Point WE's saved selection at ``project`` and boot it detached."""
        from dailywallpaper.apply.we_applier import entry_file

        starter = getattr(self.we, "start", None)
        if starter is None:
            return False
        repoint = getattr(self.we, "replace_selection", None)
        try:
            if repoint is not None:
                repoint(entry_file(project), self.monitor)
            return bool(starter())
        except Exception as exc:
            logger.warning(f"keep_visible: Wallpaper Engine not started: {exc}")
            return False

    @_serialised
    def preflight(self, image_path) -> bool:
        """Warm the next pick: inspect it and pre-encode the applied copy."""
        path = Path(image_path)
        ok = self._inspection_passes(path)
        if ok and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
            try:
                from dailywallpaper.apply.windows_static import convert_to_jpeg

                convert_to_jpeg(path, path.with_suffix(".apply.jpg"))
            except Exception as exc:  # warming is best effort
                logger.warning(f"preflight conversion failed: {exc}")
        return ok

    @_serialised
    def keep_visible(self) -> bool:
        """Undo a Wallpaper Engine takeover of the desktop while the app runs.

        Wallpaper Engine restores its own live wallpaper whenever it likes
        (service restart, monitor wake). The worker's guard thread calls this
        every ten seconds, including while a long prepare is running; that is
        the only thing watching the desktop, so a wallpaper the user rated 1
        cannot come back unnoticed.

        It defends against *Wallpaper Engine*, not against the user. Someone
        who opens the wallpaper folder from the tray and picks a picture by
        hand is expressing a preference, and this guard used to overwrite it
        within ten seconds -- the desktop snapped back to yesterday's pick
        with no explanation. A desktop that now shows a different ordinary
        image is therefore left alone; only these are undone:

        - a live wallpaper WE restored over our still image, and
        - a picture this app itself rated 1-2 (``forget_banned_selection``
          points WE away from it, and the guard pulls it back off the
          desktop).
        """
        # The guard is the biggest source of traffic during a game: it spawns
        # ``wallpaper32.exe -control`` to close or reopen a live wallpaper, and
        # a full-screen app takes that as a device reset. Leave the screen
        # alone until the game is over.
        if foreground.user_is_busy():
            return False
        self.forget_banned_selection()
        row = self._last_change()
        if row is None:
            return False
        if row["media_type"] in ("scene", "video"):
            return self._keep_dynamic(row)
        target = self._static_target()
        if target is None or not self._inspection_passes(target):
            return False
        try:
            getter = getattr(self.applier, "current_wallpaper", None)
            if getter is not None:
                current = getter() or ""
            else:  # fakes and appliers that only expose a snapshot
                current = getattr(self.applier.snapshot(), "wallpaper", "") or ""
        except Exception as exc:
            logger.warning(f"keep_visible: desktop unreadable: {exc}")
            current = ""
        ours = bool(current) and _norm(current) == _norm(
            target.with_suffix(".apply.jpg")
        )
        if not ours and current and self._user_picked(current):
            logger.info(
                f"keep_visible: leaving {Path(current).name} alone"
                " (chosen outside the app)"
            )
            return False
        # Only a visible desktop window means WE is drawing again; its saved
        # selection survives a close and would otherwise trigger a control
        # command every ten seconds.
        we_active = bool(self.we) and self.we_rendering()
        if ours and not we_active:
            return False
        if we_active:
            if not self._we_show_still(target):
                logger.warning("keep_visible: WE did not close")
            else:
                logger.info("keep_visible: closed Wallpaper Engine over our image")
        if ours:
            return True
        try:
            result = self.applier.apply(target, style=self.style)
        except Exception as exc:
            logger.warning(f"keep_visible: re-apply failed: {exc}")
            return False
        if not result.ok:
            logger.warning(f"keep_visible: re-apply failed: {result.error}")
        return bool(result.ok)

    def _user_picked(self, current: str) -> bool:
        """True when the desktop is showing a picture the user chose themselves.

        A hand-picked wallpaper is an ordinary image file. Wallpaper Engine's
        takeover is not: its desktop window reports its own rendering path, a
        scene/video asset, or nothing at all. So the shape of the path is the
        signal -- deliberately not "is it inside our data folder", because a
        user may well pick a picture out of ``data/wallpapers`` by hand after
        opening that folder from the tray, and that is still their choice.
        """
        path = Path(current)
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            return False
        # The half-size JPEG this app derives for Windows is ours to manage.
        return not path.stem.endswith((".apply", "_apply"))


    @_serialised
    def ensure_visible(self) -> bool:
        """Take Wallpaper Engine off the desktop after a login (spec 9.1).

        WE starts with Windows and may restore its own live wallpaper over a
        static one. Closing the engine is all that is needed: WE draws over
        the Windows wallpaper rather than replacing it, so the picture
        underneath is still the one applied last time. It used to re-apply
        that picture too, which repainted the desktop at every login -- one
        of the flashes after boot.

        A picture the user chose by hand is left alone, for the same reason
        ``keep_visible`` leaves it alone: rebooting must not undo a decision
        the user made in Explorer.
        """
        path = self._static_target()
        if path is None:
            return False
        if not self._inspection_passes(path):
            logger.warning("startup: recorded wallpaper failed inspection; skipping")
            return False
        try:
            getter = getattr(self.applier, "current_wallpaper", None)
            if getter is not None:
                current = getter() or ""
            else:
                current = getattr(self.applier.snapshot(), "wallpaper", "") or ""
        except Exception:  # an unreadable desktop is not a reason to give up
            current = ""
        if current and self._user_picked(current):
            logger.info(
                f"startup: leaving {Path(current).name} alone"
                " (chosen outside the app)"
            )
            return False
        try:
            if self.we is not None and self.we_rendering():
                return self._we_show_still(path)
            return False
        except Exception as exc:
            logger.warning(f"startup: {exc}")
            return False

    @_serialised
    def undo_last(self) -> bool:
        row = self.conn.execute(
            "SELECT * FROM change_log WHERE success=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            return False

        previous_we = ""
        try:
            previous_we = json.loads(row["previous_we_config_json"] or "{}").get("file", "")
        except (ValueError, TypeError, AttributeError):
            previous_we = ""

        # Only a running engine gets the live wallpaper back. ``-control``
        # against a stopped one boots the whole app from the UI thread, and
        # rows written before 2026-11-21 name whatever WE's config held even
        # when the engine was not running -- the picture is the right answer.
        if previous_we and self.we is not None and self._we_engine_running():
            prepared = self._we_prepared(Path(previous_we))
            if prepared is None or not self._we_open(prepared):
                return False
            self._mark_undo()
            return True

        if not row["previous_wallpaper"] or not Path(row["previous_wallpaper"]).exists():
            return False

        current = self.applier.snapshot()
        # Put the user's own style/tile back when the row recorded them; an
        # old row has '' and keeps whatever the app set.
        self.applier.restore(
            WallpaperState(
                wallpaper=row["previous_wallpaper"],
                style=row["previous_style"] or current.style,
                tile=row["previous_tile"] or current.tile,
            )
        )
        # Undo means "as it was": a slideshow/Spotlight user gets the mode
        # back, which setting the picture above just switched off.
        previous_mode = row["previous_background_type"]
        background = getattr(self.applier, "background_type", None)
        if previous_mode not in (None, 0) and background is not None:
            background.set(int(previous_mode))
        if self.we is not None and self.we_rendering():
            # Undoing a live wallpaper: WE draws over the picture just put
            # back, so take it off the desktop the way a static apply does.
            self._we_show_still(Path(row["previous_wallpaper"]))
        self._mark_undo()
        return True

    def _mark_undo(self) -> None:
        self.conn.execute(
            "insert or replace into state(key,value) values('last_undo_at',?)",
            (now_iso(),),
        )
        self.conn.commit()
