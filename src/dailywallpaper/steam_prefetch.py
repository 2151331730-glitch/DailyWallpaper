# src/dailywallpaper/steam_prefetch.py
"""Download the best Steam workshop items ahead of time.

The daily tick must never wait for a download, so remote candidates only enter
the shortlist once their ``project.json`` exists locally. This job runs on its
own daemon thread and is the only owner of that cache: it holds the best
``[retention] workshop_max`` items and nothing else.
"""
from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from pathlib import Path

from dailywallpaper.steamcmd import SteamCmd

logger = logging.getLogger(__name__)

from dailywallpaper.constants import BANNED_MAX_RATING

APP_ID = 431960
INTERVAL_SECONDS = 900
# Retry spacing for one broken item: 30 min, 1 h, 2 h, 4 h, 8 h, then weekly.
# A fixed 30-minute retry meant the same dead item re-ran -- and stalled the
# pass behind a 30-minute steamcmd timeout -- every half hour, forever.
FAILURE_RETRY_SECONDS = 30 * 60
FAILURE_MAX_COOLDOWN_SECONDS = 24 * 60 * 60
FAILURE_GIVE_UP_AFTER = 6
FAILURE_ABANDONED_RETRY_SECONDS = 7 * 24 * 60 * 60


class Prefetcher:
    def __init__(self, conn_factory, download_root: Path, steamcmd, account: str,
                 top_n: int = 2, max_cache_gb: float = 3.0, staging: Path | None = None,
                 sleep=time.sleep, interval: int = INTERVAL_SECONDS, keep: int = 12):
        self.conn_factory = conn_factory
        self.download_root = Path(download_root)
        self.steamcmd = steamcmd
        self.account = account
        # Downloads per pass, and how many items the cache holds at all.
        self.top_n = top_n
        self.keep = max(0, int(keep))
        self.max_cache_gb = max_cache_gb
        self.staging = Path(staging) if staging else self.download_root / "_steamcmd"
        self.sleep = sleep
        self.interval = interval

    # -- one pass ------------------------------------------------------
    def run_once(self) -> list[str]:
        from dailywallpaper.analysis.prompts import PROMPT_VERSION
        from dailywallpaper.pipeline.materialize import GATE_PREFIX, rejection_cutoff

        conn = self.conn_factory()
        try:
            # Nor anything a gate has turned down or that was already shown:
            # neither can be picked again, and each is a scene of up to
            # hundreds of MB holding a place (2026-11-21: six of the first nine
            # Ronaldo items fetched had already failed on quality or text).
            # Same tests as the disk rebuild.
            rows = conn.execute(
                """
                select w.source_id, w.file_url, w.title, w.tags_json,
                       max(a.quality) as quality,
                       max(case when json_valid(a.scores_json)
                           then json_extract(a.scores_json, '$.subject') end) as subject
                from wallpapers w
                join wallpaper_analyses wa on wa.wallpaper_id = w.id
                join analyses a on a.id = wa.analysis_id
                where w.source = 'steam_workshop'
                  and not exists (
                    select 1 from ratings r
                    where r.wallpaper_id = w.id and r.rating <= ?
                  )
                  and not exists (
                    select 1 from rejections j
                    where j.wallpaper_id = w.id and j.created_at > ?
                      and (j.reason not like ? or j.reason like ?)
                  )
                  and not exists (
                    select 1 from decisions d
                    where d.wallpaper_id = w.id and d.status = 'applied'
                  )
                group by w.id
                order by quality desc
                """,
                (
                    BANNED_MAX_RATING,
                    rejection_cutoff(),
                    f"{GATE_PREFIX}%",
                    f"{GATE_PREFIX}{PROMPT_VERSION}:%",
                ),
            ).fetchall()
            # A workshop item only becomes a candidate once it is downloaded,
            # so what the user searched for goes first (same test as the
            # ranking: title, search tag, the model's subject); by quality
            # alone a fan-made Ronaldo clip waits behind every polished
            # anime scene.
            from dailywallpaper.recommend.intents import matches_search, search_terms

            terms = search_terms(conn)
            rows = sorted(
                rows,
                key=lambda row: not matches_search(
                    terms, row["title"], row["tags_json"], row["subject"]
                ),
            )
            # The cache is the best ``keep`` items, no more. It used to fill
            # up to a size limit here and be cut back to a count once a day by
            # retention: two owners, two rules, so every morning retention
            # deleted 38 folders and this thread fetched the same 38 again --
            # each of the top six items 25 times in 25 days, 4-5 GB a day
            # through the proxy. Now a download happens only when an item
            # enters the top, and the one it displaces is the one that goes.
            keep = []
            for row in rows:
                if len(keep) >= self.keep:
                    break
                file_id = str(row["source_id"])
                if not Path(row["file_url"]).is_file() and self._recently_failed(
                    conn, file_id
                ):
                    continue  # a broken item must not hold a place
                keep.append(row)
            downloaded = []
            # Downloading into a full cache only makes the next eviction
            # delete the same item again.
            room = self._cache_bytes() < self._limit_bytes()
            for row in keep:
                if len(downloaded) >= self.top_n or not room:
                    break
                file_id = str(row["source_id"])
                if Path(row["file_url"]).is_file():
                    continue
                try:
                    project = self.steamcmd.download_item(
                        self.account, file_id, self.staging
                    )
                    self._install(Path(project).parent, file_id)
                    self._clear_failure(conn, file_id)
                    downloaded.append(file_id)
                    logger.info(f"steam workshop prefetch: {file_id} ready")
                except Exception as exc:
                    # One bad item (timeout, missing exe, disk error) must not
                    # cost the rest of the pass.
                    self._mark_failure(conn, file_id)
                    logger.warning(f"steam workshop prefetch {file_id} failed: {exc}")
            self._evict(conn, {str(row["source_id"]) for row in keep})
            return downloaded
        finally:
            conn.close()

    def _install(self, item_dir: Path, file_id: str) -> None:
        dest = self.download_root / file_id
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        self.download_root.mkdir(parents=True, exist_ok=True)
        shutil.move(str(item_dir), str(dest))

    def _limit_bytes(self) -> float:
        return max(0.0, self.max_cache_gb) * 1024 ** 3

    def _cache_bytes(self) -> float:
        if not self.download_root.is_dir():
            return 0.0
        return sum(
            sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
            for folder in self.download_root.iterdir()
            if folder.is_dir() and folder != self.staging
        )

    def _cooldown_seconds(self, count: int) -> float:
        """How long to wait after the ``count``-th consecutive failure."""
        if count >= FAILURE_GIVE_UP_AFTER:
            # Still not abandoned: the usual cause is the workshop being
            # unreachable for a while, so try again once a week instead of
            # never. A permanent skip would hide an item that was only unlucky.
            return FAILURE_ABANDONED_RETRY_SECONDS
        return min(
            FAILURE_RETRY_SECONDS * 2 ** max(0, count - 1),
            FAILURE_MAX_COOLDOWN_SECONDS,
        )

    def _failure(self, conn, file_id: str) -> tuple[float, int] | None:
        """(timestamp, consecutive failures) for an item, or None if it never failed."""
        row = conn.execute(
            "select value from state where key=?", (f"steam_failed_{file_id}",)
        ).fetchone()
        if row is None:
            return None
        raw = row[0]
        if isinstance(raw, str) and raw.lstrip().startswith("{"):
            try:
                data = json.loads(raw)
            except ValueError:
                return None
            if not isinstance(data, dict):
                return None
            try:
                ts = float(data.get("ts"))
            except (TypeError, ValueError):
                return None
            try:
                count = max(1, int(data.get("count") or 1))
            except (TypeError, ValueError):
                count = 1
            return ts, count
        # Rows written before the counter existed hold a bare timestamp.
        try:
            return float(raw), 1
        except (TypeError, ValueError):
            return None

    def _recently_failed(self, conn, file_id: str) -> bool:
        failure = self._failure(conn, file_id)
        if failure is None:
            return False
        ts, count = failure
        return time.time() - ts < self._cooldown_seconds(count)

    def _mark_failure(self, conn, file_id: str) -> None:
        failure = self._failure(conn, file_id)
        count = failure[1] + 1 if failure else 1
        conn.execute(
            "insert or replace into state(key,value) values(?,?)",
            (
                f"steam_failed_{file_id}",
                json.dumps({"ts": time.time(), "count": count}),
            ),
        )
        conn.commit()

    def _clear_failure(self, conn, file_id: str) -> None:
        conn.execute("delete from state where key=?", (f"steam_failed_{file_id}",))
        conn.commit()

    def _evict(self, conn, wanted) -> None:
        """Delete every downloaded item outside ``wanted``.

        The wallpaper on the desktop and the one parked for the next change
        stay whatever their rank: deleting either breaks what the user sees
        or the next click. ``_``-folders (staging, the user's ``_banned``) are
        not items.
        """
        if not self.download_root.is_dir():
            return
        keep = set(wanted) | self._in_use(conn)
        for folder in self.download_root.iterdir():
            if not folder.is_dir() or folder.name.startswith("_") or folder == self.staging:
                continue
            if folder.name in keep:
                continue
            shutil.rmtree(folder, ignore_errors=True)
            logger.info(f"steam workshop cache evicted: {folder.name}")

    def _in_use(self, conn) -> set[str]:
        names = set()
        applied = self._applied_folder(conn)
        if applied is not None:
            names.add(applied.name)
        row = conn.execute(
            "select value from state where key='next_wallpaper'"
        ).fetchone()
        if row and row[0]:
            try:
                parked = json.loads(row[0]).get("apply_path") or ""
            except (TypeError, ValueError, AttributeError):
                parked = ""
            if parked:
                names.add(Path(parked).parent.name)
        return names

    def _applied_folder(self, conn) -> Path | None:
        row = conn.execute(
            """
            select w.file_url from change_log c
            join wallpapers w on w.id = c.wallpaper_id
            where c.success = 1
            order by c.id desc limit 1
            """
        ).fetchone()
        return Path(row[0]).parent if row and row[0] else None

    # -- daemon thread -------------------------------------------------
    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self._loop, name="steam-prefetch", daemon=True)
        thread.start()
        return thread

    def _loop(self) -> None:
        while True:
            try:
                self.run_once()
            except Exception as exc:  # a bad pass must not kill the thread
                logger.warning(f"steam workshop prefetch failed: {exc}")
            self.sleep(self.interval)


def steamcmd_path(cfg) -> Path | None:
    """Where SteamCMD lives: config, then the project, then PATH."""
    configured = str(cfg.steam_workshop.steamcmd_path or "").strip()
    if configured:
        path = Path(configured)
        return path if path.is_file() else None
    candidate = Path(cfg.app.data_dir) / "tools" / "steamcmd" / "steamcmd.exe"
    if candidate.is_file():
        return candidate
    found = shutil.which("steamcmd")
    return Path(found) if found else None


def setup_ready(cfg) -> bool:
    """True when an online candidate could actually be downloaded today."""
    return (
        bool(str(cfg.steam_workshop.steam_account or "").strip())
        and steamcmd_path(cfg) is not None
    )


def build_prefetcher(cfg, conn_factory):
    """Return a ready Prefetcher, or None when it cannot run yet."""
    section = cfg.steam_workshop
    if not section.enabled:
        return None
    if not section.steam_account:
        logger.warning("steam workshop is on but steam_account is not set")
        return None
    exe = steamcmd_path(cfg)
    if exe is None:
        logger.warning(
            "steamcmd not found; run scripts/install_steamcmd.py or set "
            "[steam_workshop] steamcmd_path"
        )
        return None
    root = Path(cfg.app.data_dir) / "steam_workshop"
    proxy = str(getattr(cfg.sources, "proxy", "") or "").strip()
    if proxy:
        from dailywallpaper.net import proxy_alive

        if not proxy_alive(proxy):
            proxy = ""
    return Prefetcher(
        conn_factory=conn_factory,
        download_root=root,
        steamcmd=SteamCmd(
            exe,
            timeout=section.download_timeout,
            proxy=proxy,
        ),
        account=section.steam_account,
        top_n=section.prefetch_top_n,
        max_cache_gb=section.max_cache_gb,
        keep=cfg.retention.workshop_max,
    )


def start_prefetcher(cfg):
    """Build and start the prefetch thread; errors are logged, never raised."""
    from dailywallpaper.db import connect

    prefetcher = build_prefetcher(
        cfg, lambda: connect(Path(cfg.app.data_dir) / "app.db")
    )
    if prefetcher is not None:
        prefetcher.start()
    return prefetcher
