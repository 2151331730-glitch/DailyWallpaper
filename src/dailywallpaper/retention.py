# src/dailywallpaper/retention.py
"""Keep ``data/`` inside the size the user asked for.

The old rule deleted a wallpaper only once it was 90 days old. The project is
a month old, so 182 files and 333 MB had never lost a single file: an age limit
nobody can reach is the same as no limit. Counts are what actually bound the
disk and what the user can predict ("keep the last N"), so the caps are counts
now, and what must survive is listed explicitly instead of being derived from
a date.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from dailywallpaper.constants import LIKED_MIN_RATING

logger = logging.getLogger(__name__)

DAY = 86400
# A liked wallpaper is the user's own statement of taste. Losing the file
# would also break ``repeat_pick`` on a day when the pool runs dry.
FAVOURITE_MIN_RATING = LIKED_MIN_RATING
# What the oldest-first trim deletes first. On 2026-11-18 the folder held 75
# originals, 67 of them already shown; of 47 scored, never-shown candidates
# exactly one still had its file, so a day without the image host could only
# offer the one Bing picture that arrives daily. A shown picture is the one
# the rotation will not pick again -- it goes before one that is still owed a
# turn. (Favourites and the current / parked files stay protected regardless.)
SPENT_FIRST = True


def cleanup(data_dir: Path, cfg, conn=None, now: float | None = None) -> dict[str, int]:
    data_dir = Path(data_dir)
    now = time.time() if now is None else now
    section = cfg.retention
    removed = {"wallpapers": 0, "cache": 0}

    protected = _protected(conn, data_dir / "wallpapers")
    removed["wallpapers"] = _trim_files(
        data_dir / "wallpapers", max(0, int(section.wallpapers_max)), protected,
        spent=_spent(conn, data_dir / "wallpapers") if SPENT_FIRST else frozenset(),
    )
    # The previews and screening copies are re-derivable, so age is the right
    # rule there; the defaults are short enough to be felt.
    removed["cache"] = _trim_older_than(
        data_dir / "cache", now - max(0, int(section.cache_days)) * DAY
    )
    # ``steam_workshop`` is not trimmed here: the prefetcher owns it and holds
    # ``workshop_max`` items continuously. Cutting it back once a day by age
    # while the prefetcher refilled it by rank re-downloaded the same 38
    # folders every day for 25 days.
    return removed


def _protected(conn, wallpapers: Path) -> set[str]:
    """Files that must survive regardless of the caps.

    The wallpaper on the desktop and the one parked for the next change are
    both beyond the caps' reach: deleting either turns a click or a boot into
    a rebuild for no reason.
    """
    files: set[str] = set()
    if conn is None:
        return files

    row = conn.execute(
        "select value from state where key='last_applied_path'"
    ).fetchone()
    if row and row[0]:
        _protect_path(files, Path(row[0]))
    # And whatever file the desktop shows right now, by Windows' own record:
    # under a live wallpaper that is its still (wallpapers/<id>.apply.jpg),
    # which last_applied_path -- the project file -- does not name, and an
    # applied wallpaper's file is the first the count cap deletes.
    desktop = _desktop_wallpaper()
    if desktop:
        _protect_path(files, Path(desktop))
    row = conn.execute(
        "select value from state where key=?",
        ("next_wallpaper",),
    ).fetchone()
    if row and row[0]:
        try:
            payload = json.loads(row[0])
        except (TypeError, ValueError):
            payload = {}
        for field in ("apply_path", "image_path"):
            if payload.get(field):
                _protect_path(files, Path(str(payload[field])))

    try:
        rows = conn.execute(
            "select wallpaper_id from ratings where rating >= ?",
            (FAVOURITE_MIN_RATING,),
        ).fetchall()
    except Exception:  # an old database without the table loses only this
        return files
    for (wallpaper_id,) in rows:
        favourite = wallpapers / f"{int(wallpaper_id)}.jpg"
        files.add(str(favourite.resolve()))
    return files


def _desktop_wallpaper() -> str:
    """The desktop picture Windows has on record, or '' off Windows."""
    try:
        from dailywallpaper.apply.windows_static import Win32Registry

        return Win32Registry().get("WallPaper") or ""
    except Exception:
        return ""


def _protect_path(files: set[str], path: Path) -> None:
    files.add(str(path.resolve()))
    files.add(str(path.with_suffix(".apply.jpg").resolve()))


def _spent(conn, wallpapers: Path) -> frozenset[str]:
    """Files of wallpapers that were already applied (and their apply copies).

    The rotation never picks these again, so they are the cheapest to lose.
    """
    if conn is None:
        return frozenset()
    try:
        rows = conn.execute(
            "select distinct wallpaper_id from decisions where status='applied'"
        ).fetchall()
    except Exception:  # an old database: fall back to plain age order
        return frozenset()
    spent = set()
    for (wallpaper_id,) in rows:
        for name in (f"{int(wallpaper_id)}.jpg", f"{int(wallpaper_id)}.apply.jpg"):
            spent.add(str((wallpapers / name).resolve()))
    return frozenset(spent)


def _trim_files(folder: Path, limit: int, protected: set[str],
                spent=frozenset()) -> int:
    """Delete beyond ``limit``; protected ones always stay.

    Kept first: what has not been shown yet, newest first; then what has,
    newest first. Within each group that is the old oldest-first order.
    """
    if not folder.is_dir():
        return 0
    files = [p for p in folder.iterdir() if p.is_file()]
    files.sort(key=lambda p: (str(p.resolve()) in spent, -_mtime(p)))
    removed = 0
    for index, path in enumerate(files):
        if index < limit or str(path.resolve()) in protected:
            continue
        path.unlink(missing_ok=True)
        removed += 1
    return removed


def _trim_older_than(folder: Path, cutoff: float) -> int:
    if not folder.is_dir():
        return 0
    removed = 0
    for path in folder.rglob("*"):
        if path.is_file() and _mtime(path) < cutoff:
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def maybe_cleanup(data_dir: Path, cfg, conn, today: str) -> dict[str, int] | None:
    """Run once per day; the caller supplies the local date string."""
    key = f"cleaned_{today}"
    if conn.execute("select 1 from state where key=?", (key,)).fetchone():
        return None
    removed = cleanup(data_dir, cfg, conn)
    conn.execute(
        "insert or replace into state(key,value) values(?,?)", (key, "1")
    )
    conn.commit()
    logger.info(f"retention cleanup: {removed}")
    return removed
