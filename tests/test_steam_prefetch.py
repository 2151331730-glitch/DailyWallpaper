# tests/test_steam_prefetch.py
from pathlib import Path

from dailywallpaper.db import connect, migrate
from dailywallpaper.steam_prefetch import Prefetcher


def _conn(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    return conn


def _remote(conn, file_id, quality, root):
    conn.execute(
        "insert into wallpapers(source,source_id,file_url,media_type,created_at)"
        " values('steam_workshop',?,?,'scene','x')",
        (file_id, str(root / file_id / "project.json")),
    )
    wid = conn.execute("select id from wallpapers where source_id=?", (file_id,)).fetchone()[0]
    cursor = conn.execute(
        "insert into analyses(model,prompt_version,image_hash,scores_json,quality,"
        "creativity,novelty,formulaic,nsfw,style_tags_json,mood_tags_json,palette_json,"
        "tokens_in,tokens_out,cost_cny,created_at)"
        " values('m','v1',?, '{}', ?, 0, 0, 0, 0, '[]', '[]', '[]', 0, 0, 0, 'x')",
        (f"hash-{file_id}", quality),
    )
    conn.execute(
        "insert into wallpaper_analyses(wallpaper_id,analysis_id,created_at) values(?,?, 'x')",
        (wid, cursor.lastrowid),
    )
    conn.commit()


class FakeSteamCmd:
    def __init__(self, install_root: Path, fail=()):
        self.install_root = install_root
        self.fail = set(fail)
        self.calls = []

    def download_item(self, account, file_id, install_dir):
        self.calls.append(file_id)
        if file_id in self.fail:
            from dailywallpaper.steamcmd import SteamCmdError

            raise SteamCmdError(f"{file_id} failed")
        folder = Path(install_dir) / "steamapps" / "workshop" / "content" / "431960" / file_id
        folder.mkdir(parents=True)
        project = folder / "project.json"
        project.write_text("{}", encoding="utf-8")
        return project


def _prefetcher(tmp_path, fake, top_n=2, max_cache_gb=3.0, keep=12):
    root = tmp_path / "steam_workshop"
    return Prefetcher(
        conn_factory=lambda: connect(tmp_path / "app.db"),
        download_root=root,
        steamcmd=fake,
        account="me",
        top_n=top_n,
        max_cache_gb=max_cache_gb,
        staging=root / "_steamcmd",
        keep=keep,
    )


def test_what_the_user_searched_for_is_downloaded_first(tmp_path):
    # Not ready means not a candidate: by quality alone a Ronaldo clip waits
    # behind every polished anime scene in the window.
    from dailywallpaper.recommend import intents

    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    _remote(conn, "222", 61, root)
    _remote(conn, "333", 62, root)
    # One spells the name; the other only carries the tag its search left.
    conn.execute("update wallpapers set title='C罗 皇马时期' where source_id='222'")
    conn.execute(
        "update wallpapers set title='CR7 RONALDO 4K',"
        " tags_json='[\"Scene\", \"search:cristiano ronaldo\"]' where source_id='333'"
    )
    intents.store(
        conn,
        {"kind": "search", "polarity": 1, "tags": [], "query_zh": "c罗",
         "query_en": "Cristiano Ronaldo", "confidence": 0.9},
        None, "想看c罗",
    )
    fake = FakeSteamCmd(root)

    downloaded = _prefetcher(tmp_path, fake, top_n=2).run_once()

    assert downloaded == ["333", "222"]


def test_an_item_a_gate_turned_down_is_not_downloaded(tmp_path):
    from datetime import datetime

    from dailywallpaper.analysis.prompts import PROMPT_VERSION

    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    _remote(conn, "222", 70, root)
    wid = conn.execute("select id from wallpapers where source_id='111'").fetchone()[0]
    conn.execute(
        "insert into rejections(wallpaper_id,reason,created_at) values(?,?,?)",
        (wid, f"gate@{PROMPT_VERSION}: text_overlay",
         datetime.now().strftime("%Y-%m-%dT%H:%M:%S")),
    )
    conn.commit()
    fake = FakeSteamCmd(root)

    assert _prefetcher(tmp_path, fake, top_n=2).run_once() == ["222"]


def test_the_best_missing_item_is_downloaded(tmp_path):
    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    _remote(conn, "222", 70, root)
    fake = FakeSteamCmd(root)
    prefetcher = _prefetcher(tmp_path, fake, top_n=1)

    downloaded = prefetcher.run_once()

    assert downloaded == ["111"]
    assert (root / "111" / "project.json").is_file()
    assert not (root / "222").exists()


def test_a_ready_item_is_not_downloaded_again(tmp_path):
    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    (root / "111").mkdir(parents=True)
    (root / "111" / "project.json").write_text("{}", encoding="utf-8")
    fake = FakeSteamCmd(root)
    prefetcher = _prefetcher(tmp_path, fake)

    assert prefetcher.run_once() == []
    assert fake.calls == []


def test_one_failed_download_does_not_stop_the_next(tmp_path):
    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    _remote(conn, "222", 70, root)
    fake = FakeSteamCmd(root, fail={"111"})
    prefetcher = _prefetcher(tmp_path, fake)

    downloaded = prefetcher.run_once()

    assert downloaded == ["222"]
    assert (root / "222" / "project.json").is_file()


def test_old_downloads_are_evicted(tmp_path):
    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    _remote(conn, "222", 70, root)
    # An old item with no analysis row: it is only cache, not a candidate.
    old = root / "999"
    old.mkdir(parents=True)
    (old / "project.json").write_text("{}", encoding="utf-8")
    (old / "blob.bin").write_bytes(b"x" * 2048)
    fake = FakeSteamCmd(root)
    prefetcher = _prefetcher(tmp_path, fake, top_n=0, max_cache_gb=0.000001)

    prefetcher.run_once()

    assert not old.exists()


def test_the_last_applied_item_is_never_evicted(tmp_path):
    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    current = root / "111"
    current.mkdir(parents=True)
    (current / "project.json").write_text("{}", encoding="utf-8")
    (current / "blob.bin").write_bytes(b"x" * 2048)
    conn.execute(
        "insert into change_log(change_date,wallpaper_id,previous_wallpaper,"
        "previous_we_config_json,method,applied_at,success)"
        " values('2026-10-18',1,'','{}','we','x',1)"
    )
    conn.commit()
    prefetcher = _prefetcher(tmp_path, FakeSteamCmd(root), top_n=0, max_cache_gb=0.000001)

    prefetcher.run_once()

    assert current.exists()


def test_build_prefetcher_needs_an_account_and_steamcmd(tmp_path):
    from dataclasses import replace

    from dailywallpaper.config import (
        AppSection, BudgetSection, Config, RetentionSection, SourcesSection,
        SteamWorkshopSection, ToolsSection, VisionSection, WallpaperEngineSection,
        WallpaperSection, WeatherSection,
    )
    from dailywallpaper.steam_prefetch import build_prefetcher

    cfg = Config(
        AppSection(data_dir=str(tmp_path)), SourcesSection(), VisionSection(),
        BudgetSection(), WeatherSection(), WallpaperSection(),
        WallpaperEngineSection(), ToolsSection(), RetentionSection(),
        SteamWorkshopSection(enabled=True),
    )
    assert build_prefetcher(cfg, lambda: connect(tmp_path / "app.db")) is None

    cmd = tmp_path / "steamcmd.exe"
    cmd.write_bytes(b"x")
    ready = replace(
        cfg,
        steam_workshop=replace(
            cfg.steam_workshop, steam_account="me", steamcmd_path=str(cmd)
        ),
    )
    assert build_prefetcher(ready, lambda: connect(tmp_path / "app.db")) is not None


def test_a_missing_cache_directory_is_not_an_error(tmp_path):
    _conn(tmp_path)
    root = tmp_path / "steam_workshop"

    prefetcher = _prefetcher(tmp_path, FakeSteamCmd(root))

    assert prefetcher.run_once() == []


def test_the_cache_holds_the_best_keep_items_and_nothing_else(tmp_path):
    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    _remote(conn, "222", 70, root)
    for file_id in ("111", "222"):
        folder = root / file_id
        folder.mkdir(parents=True)
        (folder / "project.json").write_text("{}", encoding="utf-8")
    (root / "_banned").mkdir()
    prefetcher = _prefetcher(tmp_path, FakeSteamCmd(root), top_n=1, keep=1)

    prefetcher.run_once()

    assert (root / "111" / "project.json").is_file()
    assert not (root / "222").exists()
    assert (root / "_banned").exists()


def test_a_full_cache_is_not_refilled_every_day(tmp_path):
    """2026-10-28..11-21: retention cut the folder to 12 each morning and the
    prefetcher fetched the same 38 items again -- the top six 25 times each.
    With one owner, a pass over a cache that already holds the top ``keep``
    downloads nothing, however many times it runs."""
    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    for index, quality in enumerate((95, 90, 85, 80)):
        _remote(conn, f"{index}00", quality, root)
    fake = FakeSteamCmd(root)

    first = _prefetcher(tmp_path, fake, top_n=6, keep=2).run_once()
    calls = list(fake.calls)
    for _ in range(3):
        assert _prefetcher(tmp_path, fake, top_n=6, keep=2).run_once() == []

    assert first == ["000", "100"]
    assert fake.calls == calls
    assert sorted(p.name for p in root.iterdir() if not p.name.startswith("_")) == [
        "000", "100",
    ]


def test_the_parked_and_the_applied_item_outlive_their_rank(tmp_path):
    import json

    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    for file_id, quality in (("111", 95), ("222", 70), ("333", 60)):
        _remote(conn, file_id, quality, root)
        (root / file_id).mkdir(parents=True)
        (root / file_id / "project.json").write_text("{}", encoding="utf-8")
    conn.execute(
        "insert into state(key,value) values('next_wallpaper',?)",
        (json.dumps({"apply_path": str(root / "333" / "project.json")}),),
    )
    applied = conn.execute("select id from wallpapers where source_id='222'").fetchone()[0]
    conn.execute(
        "insert into change_log(change_date,wallpaper_id,previous_wallpaper,"
        "previous_we_config_json,method,applied_at,success)"
        " values('2026-11-21',?,'','{}','we','x',1)",
        (applied,),
    )
    conn.commit()

    _prefetcher(tmp_path, FakeSteamCmd(root), top_n=1, keep=1).run_once()

    assert sorted(p.name for p in root.iterdir()) == ["111", "222", "333"]


def test_setup_ready_needs_both_account_and_steamcmd(tmp_path):
    from dataclasses import replace

    from dailywallpaper.steam_prefetch import setup_ready

    cfg = _config_for(tmp_path)
    assert setup_ready(cfg) is False

    cmd = tmp_path / "steamcmd.exe"
    cmd.write_bytes(b"x")
    with_cmd = replace(
        cfg,
        steam_workshop=replace(cfg.steam_workshop, steamcmd_path=str(cmd)),
    )
    assert setup_ready(with_cmd) is False

    with_account = replace(
        cfg, steam_workshop=replace(cfg.steam_workshop, steam_account="me")
    )
    assert setup_ready(with_account) is False

    both = replace(
        with_account,
        steam_workshop=replace(with_account.steam_workshop, steamcmd_path=str(cmd)),
    )
    assert setup_ready(both) is True


def _config_for(tmp_path):
    from dailywallpaper.config import (
        AppSection, BudgetSection, Config, RetentionSection, SourcesSection,
        SteamWorkshopSection, ToolsSection, VisionSection,
        WallpaperEngineSection, WallpaperSection, WeatherSection,
    )

    return Config(
        AppSection(data_dir=str(tmp_path)), SourcesSection(), VisionSection(),
        BudgetSection(), WeatherSection(), WallpaperSection(),
        WallpaperEngineSection(), ToolsSection(), RetentionSection(),
        SteamWorkshopSection(enabled=True),
    )


def test_a_timeout_does_not_abort_the_pass(tmp_path):
    import subprocess

    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    _remote(conn, "222", 70, root)

    class _Timeout(FakeSteamCmd):
        def download_item(self, account, file_id, install_dir):
            if file_id == "111":
                raise subprocess.TimeoutExpired("steamcmd", 1800)
            return super().download_item(account, file_id, install_dir)

    prefetcher = _prefetcher(tmp_path, _Timeout(root))

    assert prefetcher.run_once() == ["222"]


def test_a_failed_item_is_not_retried_immediately(tmp_path):
    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    _remote(conn, "222", 70, root)
    fake = FakeSteamCmd(root, fail={"111"})

    assert _prefetcher(tmp_path, fake, top_n=1).run_once() == ["222"]
    fake.calls.clear()

    assert _prefetcher(tmp_path, fake, top_n=1).run_once() == []
    assert "111" not in fake.calls


def test_no_download_into_a_full_cache(tmp_path):
    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    cached = root / "999"
    cached.mkdir(parents=True)
    (cached / "blob.bin").write_bytes(b"x" * 4096)
    fake = FakeSteamCmd(root)
    prefetcher = _prefetcher(tmp_path, fake, max_cache_gb=0.000001)

    assert prefetcher.run_once() == []
    assert fake.calls == []


def test_a_failure_counts_up_and_the_wait_grows(tmp_path):
    import time

    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    prefetcher = _prefetcher(tmp_path, FakeSteamCmd(root, fail={"111"}), top_n=1)

    prefetcher.run_once()
    ts, count = prefetcher._failure(conn, "111")
    assert count == 1
    assert time.time() - ts < 60

    prefetcher._mark_failure(conn, "111")
    assert prefetcher._failure(conn, "111")[1] == 2


def test_the_retry_wait_doubles_then_falls_back_to_weekly():
    prefetcher = Prefetcher(
        conn_factory=lambda: None, download_root=Path("."),
        steamcmd=None, account="me",
    )

    assert prefetcher._cooldown_seconds(1) == 30 * 60
    assert prefetcher._cooldown_seconds(2) == 60 * 60
    assert prefetcher._cooldown_seconds(3) == 2 * 60 * 60
    assert prefetcher._cooldown_seconds(5) == 8 * 60 * 60
    # Never a permanent skip: a long-broken item is retried once a week.
    assert prefetcher._cooldown_seconds(6) == 7 * 24 * 60 * 60
    assert prefetcher._cooldown_seconds(20) == 7 * 24 * 60 * 60


def test_a_legacy_failure_timestamp_is_still_respected(tmp_path):
    import time

    conn = _conn(tmp_path)
    prefetcher = _prefetcher(tmp_path, FakeSteamCmd(tmp_path / "steam_workshop"))
    conn.execute(
        "insert or replace into state(key,value) values('steam_failed_111',?)",
        (str(time.time() - 60),),
    )
    conn.commit()

    assert prefetcher._recently_failed(conn, "111") is True


def test_a_success_clears_the_failure_record(tmp_path):
    import json
    import time

    conn = _conn(tmp_path)
    root = tmp_path / "steam_workshop"
    _remote(conn, "111", 95, root)
    fake = FakeSteamCmd(root, fail={"111"})
    prefetcher = _prefetcher(tmp_path, fake)

    prefetcher.run_once()
    assert prefetcher._failure(conn, "111") is not None

    # Let the cooldown expire and let the next attempt succeed.
    fake.fail.clear()
    conn.execute(
        "update state set value=? where key='steam_failed_111'",
        (json.dumps({"ts": time.time() - 3600, "count": 1}),),
    )
    conn.commit()
    prefetcher.run_once()

    assert prefetcher._failure(conn, "111") is None
    assert (root / "111" / "project.json").is_file()
