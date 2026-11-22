# tests/test_retention.py
import os
import time

from dailywallpaper.config import (
    AppSection,
    BudgetSection,
    Config,
    RetentionSection,
    SourcesSection,
    SteamWorkshopSection,
    ToolsSection,
    VisionSection,
    WallpaperEngineSection,
    WallpaperSection,
    WeatherSection,
)
from dailywallpaper.db import connect, migrate
from dailywallpaper.retention import cleanup, maybe_cleanup


def _config(tmp_path, **over):
    retention = RetentionSection(**over)
    return Config(
        AppSection(data_dir=str(tmp_path)), SourcesSection(), VisionSection(),
        BudgetSection(), WeatherSection(), WallpaperSection(),
        WallpaperEngineSection(), ToolsSection(), retention,
        SteamWorkshopSection(),
    )


def _aged(path, days):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    stamp = time.time() - days * 86400
    os.utime(path, (stamp, stamp))
    return path


def test_old_cache_files_are_removed(tmp_path):
    old = _aged(tmp_path / "cache" / "preview" / "old.jpg", 200)
    new = _aged(tmp_path / "cache" / "preview" / "new.jpg", 1)

    removed = cleanup(tmp_path, _config(tmp_path))

    assert not old.exists()
    assert new.exists()
    assert removed["cache"] == 1


def test_the_applied_wallpaper_survives_the_count_cap(tmp_path):
    """Protection, not age, is what keeps the picture on the desktop.

    ``wallpapers_max=1`` would drop everything but the newest file; the one the
    desktop is wearing has to be exempt or the wallpaper disappears from disk
    while it is still on screen.
    """
    applied = _aged(tmp_path / "wallpapers" / "1.jpg", 200)
    newest = _aged(tmp_path / "wallpapers" / "2.jpg", 1)
    stale = _aged(tmp_path / "wallpapers" / "3.jpg", 300)
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert or replace into state(key,value) values('last_applied_path',?)",
        (str(applied),),
    )
    conn.commit()

    removed = cleanup(tmp_path, _config(tmp_path, wallpapers_max=1), conn)

    assert applied.exists()
    assert newest.exists()
    assert not stale.exists()
    assert removed["wallpapers"] == 1


def test_only_the_newest_wallpapers_are_kept(tmp_path):
    """A count is the promise: "keep the last N" can be checked, 90 days cannot."""
    for index in range(5):
        _aged(tmp_path / "wallpapers" / f"{index}.jpg", index)

    removed = cleanup(tmp_path, _config(tmp_path, wallpapers_max=2))

    kept = sorted(p.name for p in (tmp_path / "wallpapers").iterdir())
    assert kept == ["0.jpg", "1.jpg"]
    assert removed["wallpapers"] == 3


def test_the_workshop_cache_is_left_to_its_owner(tmp_path):
    """Trimming it by age here while the prefetcher refilled it by rank
    re-downloaded the same 38 folders every day for 25 days; the prefetcher
    holds ``workshop_max`` items itself (tests/test_steam_prefetch.py)."""
    root = tmp_path / "steam_workshop"
    for index in range(4):
        folder = root / str(index)
        folder.mkdir(parents=True)
        (folder / "project.json").write_bytes(b"x")
        stamp = time.time() - index * 86400
        os.utime(folder, (stamp, stamp))

    removed = cleanup(tmp_path, _config(tmp_path, workshop_max=2))

    assert sorted(p.name for p in root.iterdir()) == ["0", "1", "2", "3"]
    assert "workshop" not in removed


def test_cleanup_runs_once_a_day(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    old = _aged(tmp_path / "cache" / "preview" / "old.jpg", 200)
    cfg = _config(tmp_path)

    assert maybe_cleanup(tmp_path, cfg, conn, "2026-10-18") is not None
    _aged(old, 200)
    assert maybe_cleanup(tmp_path, cfg, conn, "2026-10-18") is None


def _wallpaper(conn, wallpaper_id):
    conn.execute(
        "insert or ignore into wallpapers(id,source,source_id,created_at)"
        " values(?,'wallhaven',?,'x')",
        (wallpaper_id, str(wallpaper_id)),
    )


def _applied(conn, wallpaper_id):
    _wallpaper(conn, wallpaper_id)
    conn.execute(
        "insert into decisions(decision_date,wallpaper_id,explore_score,"
        "personalize_score,final_score,reason,status,created_at)"
        " values('2026-11-01',?,0,0,0,'r','applied','x')",
        (wallpaper_id,),
    )


def test_already_shown_originals_go_before_unshown_ones(tmp_path):
    """2026-11-18: 67 of 75 kept originals were already shown, and of 47
    never-shown candidates one still had its file. Without the image host the
    day had nothing to offer but Bing. Shown pictures are never picked again;
    they are what the cap should spend."""
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    shown_new = _aged(tmp_path / "wallpapers" / "1.jpg", 1)
    shown_copy = _aged(tmp_path / "wallpapers" / "1.apply.jpg", 1)
    unshown_old = _aged(tmp_path / "wallpapers" / "2.jpg", 20)
    unshown_older = _aged(tmp_path / "wallpapers" / "3.jpg", 30)
    _applied(conn, 1)
    conn.commit()

    removed = cleanup(tmp_path, _config(tmp_path, wallpapers_max=2), conn)

    assert unshown_old.exists() and unshown_older.exists()
    assert not shown_new.exists() and not shown_copy.exists()
    assert removed["wallpapers"] == 2


def test_a_shown_favourite_is_still_protected(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    favourite = _aged(tmp_path / "wallpapers" / "1.jpg", 5)
    unshown = _aged(tmp_path / "wallpapers" / "2.jpg", 1)
    _applied(conn, 1)
    conn.execute(
        "insert into ratings(wallpaper_id,rating,created_at) values(1,9,'x')"
    )
    conn.commit()

    cleanup(tmp_path, _config(tmp_path, wallpapers_max=1), conn)

    assert favourite.exists() and unshown.exists()


def test_a_four_out_of_ten_is_not_a_favourite(tmp_path):
    """">= 4" was the top of the old five-point scale; on ten points it is
    below this user's average, and it pinned mediocre pictures on disk."""
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    meh = _aged(tmp_path / "wallpapers" / "1.jpg", 5)
    liked = _aged(tmp_path / "wallpapers" / "2.jpg", 6)
    newest = _aged(tmp_path / "wallpapers" / "3.jpg", 1)
    for wid, rating in ((1, 4), (2, 8)):
        _applied(conn, wid)
        conn.execute(
            "insert into ratings(wallpaper_id,rating,created_at) values(?,?,'x')",
            (wid, rating),
        )
    _wallpaper(conn, 3)
    conn.commit()

    cleanup(tmp_path, _config(tmp_path, wallpapers_max=1), conn)

    assert liked.exists() and newest.exists()
    assert not meh.exists()


def test_the_file_on_the_desktop_is_never_trimmed(tmp_path, monkeypatch):
    """Under a live wallpaper the desktop shows its still, which is an
    applied wallpaper's file -- the first the cap deletes -- and not the
    path last_applied_path names (the project)."""
    import dailywallpaper.retention as retention

    conn = connect(tmp_path / "app.db")
    migrate(conn)
    still = _aged(tmp_path / "wallpapers" / "7.apply.jpg", 9)
    newer = _aged(tmp_path / "wallpapers" / "8.jpg", 1)
    _applied(conn, 7)
    conn.commit()
    monkeypatch.setattr(retention, "_desktop_wallpaper", lambda: str(still))

    cleanup(tmp_path, _config(tmp_path, wallpapers_max=1), conn)

    assert still.exists() and newer.exists()
