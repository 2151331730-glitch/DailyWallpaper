"""Guards against a dead network turning one click into a long freeze."""
import time
from datetime import datetime
from pathlib import Path

from dailywallpaper.app import (
    HOST_COOLDOWN_SECONDS,
    MATERIALIZE_ATTEMPTS,
    RealPipeline,
)
from dailywallpaper.db import connect, migrate
from dailywallpaper.models import Decision


def _decision(wid):
    return Decision(
        wallpaper_id=wid,
        image_path=Path("x.jpg"),
        scores=None,
        explore=0.0,
        personalize=0.0,
        final=0.0,
        reason="",
        source="wallhaven",
        apply_path=None,
    )


def test_a_failed_host_is_retried_after_the_cooldown():
    pipeline = RealPipeline.__new__(RealPipeline)
    pipeline._failed_hosts = {"w.wallhaven.cc": time.time()}

    assert pipeline._host_failed("w.wallhaven.cc") is True

    pipeline._failed_hosts["w.wallhaven.cc"] = (
        time.time() - HOST_COOLDOWN_SECONDS - 1
    )
    assert pipeline._host_failed("w.wallhaven.cc") is False


def _ready(wid):
    return Decision(
        wallpaper_id=wid,
        image_path=Path("x.jpg"),
        scores=None,
        explore=0.0,
        personalize=0.0,
        final=0.0,
        reason="",
        source="wallhaven",
        apply_path=Path("x.apply.jpg"),
        ready=True,
    )


def test_pick_never_hands_back_a_wallpaper_that_is_already_on_the_desktop(tmp_path):
    """The shortlist is a snapshot; an apply that lands after it is a change.

    ``prepare_local`` rebuilds the list from disk and only skips rows with an
    ``applied`` decision -- the wallpaper parked in ``state.next_wallpaper`` is
    still ``shortlisted`` at that moment, so it comes back at the head of the
    rebuilt list. On 2026-10-28 the click that spent the parked one was
    answered by the same picture again, and the desktop did not change.
    """
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute(
        "insert into wallpapers(id,source,source_id,local_path,media_type,"
        " created_at) values(42,'t','42','x.jpg','image','2026-10-27')"
    )
    conn.execute(
        "insert into wallpapers(id,source,source_id,local_path,media_type,"
        " created_at) values(43,'t','43','x.jpg','image','2026-10-27')"
    )
    conn.execute(
        "insert into decisions(decision_date,wallpaper_id,explore_score,"
        "personalize_score,final_score,reason,status,created_at)"
        " values('2026-10-28',42,0,0,0,'','applied','2026-10-28T21:44:30')"
    )
    conn.commit()
    pipeline = RealPipeline.__new__(RealPipeline)
    pipeline.conn = conn
    pipeline.shortlist = [_ready(42), _ready(43)]
    pipeline.last_pick_reason = ""

    picked = pipeline.pick(datetime(2026, 10, 28, 21, 50))

    assert picked is not None
    assert picked.wallpaper_id == 43


def test_pick_gives_up_after_repeated_download_failures(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    pipeline = RealPipeline.__new__(RealPipeline)
    pipeline.conn = conn
    pipeline.shortlist = [_decision(wid) for wid in range(1, 6)]
    pipeline._materialize_one = lambda decision: None

    assert pipeline.pick(datetime(2026, 10, 22, 9, 0)) is None
    assert len(pipeline.shortlist) == 5 - MATERIALIZE_ATTEMPTS
