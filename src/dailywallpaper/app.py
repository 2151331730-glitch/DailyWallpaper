# src/dailywallpaper/app.py
"""Application shell, pipeline and the single-instance guard."""
from __future__ import annotations

import ctypes
import logging
import time
from pathlib import Path

import keyring

from dailywallpaper import identity, steam_key
from dailywallpaper.analysis.scoring import rank
from dailywallpaper.analysis.vision import (
    KEYRING_ACCOUNT,
    KEYRING_SERVICE,
    OpenAIVision,
    VisionClient,
    resolve_base_url,
)
from dailywallpaper.pipeline.evaluate import EvaluateMixin
from dailywallpaper.pipeline.fetch import FetchMixin
from dailywallpaper.pipeline.materialize import MaterializeMixin
from dailywallpaper.pipeline.select import SelectMixin
# configure_session / RATE_LIMIT_ABORT_AFTER are re-exported: this module was
# once the whole application, and callers (and tests) still import them from
# here. Keep the names importable rather than chasing every call site.
from dailywallpaper.app_support import (
    configure_session,  # noqa: F401  (re-export)
    interleave,
    refresh_session_proxy,
    workshop_root,
)
from dailywallpaper.apply.factory import build_apply_service
from dailywallpaper.cost.budget import BudgetGuard
from dailywallpaper.db import connect, migrate
from dailywallpaper.power import PowerStatus
from dailywallpaper.recommend.media_plan import DYNAMIC_TYPES
from dailywallpaper.recommend.weather import weather_label
from dailywallpaper.sources.bing import BingSource
from dailywallpaper.recommend.weather import cached_weather
from dailywallpaper.sources.repository import (
    mark_source_down,
    source_is_down,
)
from dailywallpaper.sources.steam_workshop import (
    SteamWorkshopClient,
    SteamWorkshopSource,
)
from dailywallpaper.constants import (
    BANNED_MAX_RATING,
    RATE_LIMIT_ABORT_AFTER,  # noqa: F401  (re-export)
)
from dailywallpaper.sources.wallhaven import WallhavenSource
from dailywallpaper.sources.workshop import WorkshopSource
from dailywallpaper.state.machine import PREPARED_KEY, DailyStateMachine, SystemClock

ERROR_ALREADY_EXISTS = 183
DEFAULT_INTERVAL_SECONDS = 60
# A dead CDN should not cost 30 s per candidate, but one timeout must not ban
# a host for the whole session either: Wallhaven serves every image from a
# single host, so a permanent ban empties the pool. Cool down, then retry.
HOST_COOLDOWN_SECONDS = 300
# How many download failures a single "换一张" click may walk past before it
# gives up; without a cap a dead network turned one click into a 20-minute
# freeze over the whole shortlist.
MATERIALIZE_ATTEMPTS = 3
# How many candidates a disk-only rebuild of the pool reads. Measured at
# ~1.9 s and no paid call for 60; the click never waits for this because the
# pool it feeds normally holds dozens.
LOCAL_POOL_LIMIT = 60
# A source can fail because the proxy or Wi-Fi was not up yet at login. The
# pool is then rebuilt a couple of times instead of being fixed for the day.
MAX_PREPARE_RETRIES = 2
PREPARE_RETRY_SECONDS = 1800

logger = logging.getLogger(__name__)




class AlreadyRunning(RuntimeError):
    """Another process owns the single-instance mutex."""


class SingleInstance:
    """Windows named-mutex guard so two schedulers cannot run at once."""

    def __init__(self, name: str):
        self.name = name
        self.handle = None

    def __enter__(self):
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        self.handle = kernel32.CreateMutexW(None, False, self.name)
        if not self.handle:
            raise RuntimeError("could not create the single-instance mutex")
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(self.handle)
            self.handle = None
            raise AlreadyRunning(
                f"another {identity.name()} instance is running"
            )
        return self

    def __exit__(self, *exc):
        if self.handle:
            ctypes.windll.kernel32.CloseHandle(self.handle)
            self.handle = None
        return False


class Application:
    """Drives the state machine once, or on a fixed interval."""

    def __init__(self, machine, sleep=time.sleep, interval_seconds: int = DEFAULT_INTERVAL_SECONDS):
        self.machine = machine
        self.sleep = sleep
        self.interval_seconds = interval_seconds

    def run_once(self, dry_run: bool = False) -> int:
        result = self.machine.tick(dry_run=dry_run)
        detail = f" — {result.reason}" if result.reason else ""
        print(f"{result.action}{detail}")
        logger.info(f"tick: {result.action}{detail}")
        return 1 if result.action == "apply_failed" else 0

    def run_forever(self) -> int:
        service = getattr(self.machine, "apply_service", None)
        if service is not None:
            try:
                service.ensure_visible()
            except Exception as exc:  # a bad startup check must not end the run
                logger.warning(f"startup wallpaper check failed: {exc}")
        config = getattr(self.machine, "config", None)
        if config is not None:
            try:
                from pathlib import Path as _Path

                from dailywallpaper.retention import maybe_cleanup

                maybe_cleanup(
                    _Path(config.app.data_dir), config, self.machine.conn,
                    self.machine.clock.now().date().isoformat(),
                )
            except Exception as exc:
                logger.warning(f"retention cleanup failed: {exc}")
        if config is not None and config.steam_workshop.enabled:
            try:
                from dailywallpaper.steam_prefetch import start_prefetcher

                start_prefetcher(config)
            except Exception as exc:
                logger.warning(f"prefetcher not started: {exc}")
        first = True
        while True:
            action = ""
            try:
                # The first tick may apply a wallpaper parked by the previous
                # session, which is what makes a boot change instantly.
                result = self.machine.tick(startup=first)
                action = getattr(result, "action", "")
            except Exception as exc:
                # A resident scheduler must outlive one bad tick.
                logger.warning(f"tick failed: {exc}")
            if first or action == "applied":
                self._park_next()
            first = False
            self.sleep(self.interval_seconds)

    def _park_next(self) -> None:
        """Pre-pick and download the next wallpaper before anyone waits."""
        pipeline = getattr(self.machine, "pipeline", None)
        clock = getattr(self.machine, "clock", None)
        prepare_next = getattr(pipeline, "prepare_next", None)
        if prepare_next is None or clock is None:
            return
        try:
            prepare_next(clock.now())
        except Exception as exc:  # housekeeping must never end the run
            logger.warning(f"next wallpaper not prepared: {exc}")


class RealPipeline(FetchMixin, EvaluateMixin, MaterializeMixin, SelectMixin):
    """Fetch, screen, analyze and rank one day's candidates."""

    def __init__(self, cfg, conn, session, sources, vision, budget, power=None,
                 sugar=None):
        self.cfg = cfg
        self.conn = conn
        self.session = session
        self.sources = sources
        self.vision = vision
        self.budget = budget
        self.power = power
        # Optional: learned from the user's own sugar-water labels. Without it
        # the formulaic nudge stays in charge, so a fresh install is unchanged.
        self.sugar = sugar
        self.shortlist = []
        self._ffmpeg_ok = None
        # The worker sets this so a manual click can cut a long prepare short.
        self.should_stop = lambda: False
        # In-memory only: the prepared shortlist does not survive a restart,
        # so persisting this would strand the day exactly like the dry-run bug.
        self._prepared_on = None
        self._rate_limited_streak = 0
        # A host that just timed out will time out again; without this one
        # dead CDN cost 30 s per candidate and the click looked broken.
        # Value is the failure time: the ban lapses after HOST_COOLDOWN_SECONDS.
        self._failed_hosts: dict[str, float] = {}
        # Hosts this prepare could not reach at all (proxy gone, timeout).
        # The pool is missing their candidates, so the day is rebuilt later
        # instead of being marked prepared on what was left.
        self._unreachable_hosts: set[str] = set()
        # Wallpapers the user rated 1-2; they never enter a pool again.
        self._banned: set[int] = set()
        # Why the last pick() came back empty; the tray shows this instead of
        # the old catch-all "no candidate passed".
        self.last_pick_reason = ""

    def prepare_local(self, now) -> bool:
        """Rebuild the shortlist out of wallpapers already on disk.

        This is the pool a click draws on. It never touches the network: the
        rows were downloaded and scored on earlier days, so the only work is
        re-deciding which of them still qualifies (a rating or a wallpaper
        applied since can rule one out). Measured on this machine: 60
        candidates in 1.9 s and zero paid calls -- against the 34-65 s
        fetch-and-score run that used to answer an empty queue, which is what
        "点换一张没反应" actually was.

        Returns True when the rebuild produced something to click through.
        """
        # Anything not already in the cache is not worth buying here: the
        # click came first, the network pass can score it tomorrow.
        self._reanalyze_budget = 0
        self._failed_hosts.clear()
        self._banned = {
            int(row[0])
            for row in self.conn.execute(
                "select wallpaper_id from ratings where rating <= ?",
                (BANNED_MAX_RATING,),
            ).fetchall()
        }
        seen: set[tuple[str, str]] = set()
        pool = []
        on_battery = False
        if self.cfg.wallpaper.dynamic_requires_ac:
            try:
                on_battery = (self.power or PowerStatus()).on_battery()
            except Exception:
                on_battery = False
        if not (on_battery and self.cfg.wallpaper.dynamic_requires_ac):
            for cached in self._cached_steam_candidates(
                max(10, self.cfg.steam_workshop.per_page)
            ):
                key = (cached.source, cached.source_id)
                if key not in seen:
                    pool.append(cached)
                    seen.add(key)
        pool.extend(self._cached_local_candidates({"image"}, LOCAL_POOL_LIMIT))
        counters = {"downloads": 0, "analyses": 0}
        self._rank_pool(pool, now, counters, allow_review=False, network=False)
        if not self.shortlist:
            # Nothing left that the current model scored. An older model's
            # verdict on the current rubric is a worse ranking but a much
            # better answer than repeating a wallpaper, and it is free.
            stale = self._cached_local_candidates(
                {"image"}, LOCAL_POOL_LIMIT, any_model=True
            )
            if stale:
                self._rank_pool(
                    stale, now, counters, allow_review=False, network=False
                )
        self.conn.commit()
        logger.info(
            f"local pool: {len(pool)} candidate(s), {len(self.shortlist)}"
            f" usable"
        )
        return bool(self.shortlist)

    def apply_config(self, cfg) -> None:
        """Pick up settings saved while the app is running.

        The time window and the weather read ``self.cfg`` directly. What was
        built from the config is rebuilt from it: filtering the old source
        list could switch a source off but never back on, and the model
        client kept the key it started with -- the very key the first-run
        hint sends a user to the settings page to replace.
        """
        self.cfg = cfg
        if self.budget is not None:
            self.budget.monthly_cny = cfg.budget.monthly_cny
            self.budget.warn_ratio = cfg.budget.warn_ratio
        self.sources = build_sources(cfg, self.session)
        try:
            self.vision.provider = vision_provider(cfg)
        except Exception as exc:  # no key stored: keep the client there is
            logger.warning(f"model key not reloaded: {exc}")

    def invalidate(self, now) -> None:
        """Forget today's pool: the user's intents changed.

        The shortlist was ranked, today's fetch was run and the next
        wallpaper was parked, all under the old intents. Clearing only the
        in-memory list left the other two standing: the next click applied
        the parked pick, the rebuild came from disk, and ``prepared_<day>``
        kept the fetch from running. "想看c罗" (2026-10-28 17:41) was answered
        with six clicks of local stock and first searched at midnight.
        """
        day = now.date().isoformat()
        self.shortlist = []
        self._prepared_on = None
        for key in (
            f"prepared_{day}",
            f"prepare_retry_at_{day}",
            f"prepare_retry_count_{day}",
            "empty_prepare_at",
        ):
            self._state_clear(key)
        self._supersede_prepared()
        self._state_clear(PREPARED_KEY)
        self._forget_taste_rejections()
        self.conn.commit()

    def _host_failed(self, host: str) -> bool:
        failed_at = self._failed_hosts.get(host)
        return (
            failed_at is not None
            and time.time() - failed_at < HOST_COOLDOWN_SECONDS
        )

    def _state_number(self, key: str) -> float | None:
        row = self.conn.execute(
            "select value from state where key=?", (key,)
        ).fetchone()
        if row is None:
            return None
        try:
            return float(row[0])
        except (TypeError, ValueError):
            return None

    def _state_set(self, key: str, value: str) -> None:
        self.conn.execute(
            "insert or replace into state(key,value) values(?,?)", (key, value)
        )

    def _state_clear(self, key: str) -> None:
        self.conn.execute("delete from state where key=?", (key,))

    def _fill_from_cache(self, pool, seen, media_types) -> None:
        """Add wallpapers already on disk to a pool built from the network.

        The early return that stood here (``if len(pool) >= 5: return``) is
        why the desktop repeated itself: the network offered two or three
        candidates a day, so the check always passed and hundreds of scored
        wallpapers sitting in ``data/wallpapers`` never entered the pool at
        all. They cost nothing to include -- their analysis is a cache hit.
        """
        for cached in self._cached_local_candidates(media_types, LOCAL_POOL_LIMIT):
            key = (cached.source, cached.source_id)
            if key not in seen:
                pool.append(cached)
                seen.add(key)
        logger.info(f"{len(pool)} candidate(s) including the local stock")

    def _weather(self, network: bool) -> tuple[int, str]:
        """Today's conditions for the scoring bonus, or a neutral 0.

        Without ``network`` only a cached reading counts. The disk-only
        rebuild used to ask Open-Meteo too, and with the host unreachable a
        click on a drained queue waited the full timeout (2026-11-18 16:58:
        "warm-up took 37.2 s", 30 of them the weather).
        """
        if not self.cfg.weather.enabled:
            return 0, ""
        try:
            weather = cached_weather(
                self.session,
                self.conn,
                self.cfg.weather.latitude,
                self.cfg.weather.longitude,
                self.cfg.weather.cache_minutes,
                fetch=network,
            )
            if weather is None:
                return 0, ""
            return weather.code, weather_label(weather.code)
        except Exception as exc:
            logger.warning(f"weather unavailable, scoring neutral: {exc}")
            return 0, ""

    def _rank_pool(self, pool, now, counters, *, allow_review: bool,
                   network: bool) -> None:
        """Score one pool and make it today's shortlist.

        Both ways in land here: the daily network pass and the disk-only
        rebuild a click triggers. They differ in where the candidates come
        from, not in how they are judged -- and in whether this step may go
        online at all (``network``).
        """
        data_dir = Path(self.cfg.app.data_dir)
        recent = self._recent_styles()
        profile = self._profile(now)
        # Only wallpapers that were actually applied: comparing against every
        # fetched candidate would reject the whole pool after a restart.
        recent_hashes = [
            row["phash"]
            for row in self.conn.execute(
                """
                select w.phash from wallpapers w
                where w.phash <> '' and exists (
                    select 1 from decisions d
                    where d.wallpaper_id = w.id and d.status = 'applied'
                )
                order by w.id desc limit 200
                """
            ).fetchall()
        ]
        self.budget.warn_if_needed()
        weather_code, weather_text = self._weather(network)
        decisions = self._evaluate(
            pool, data_dir, profile, recent, weather_code,
            weather_text, recent_hashes, counters, hour=now.hour,
        )
        ready = self._ready(decisions)
        floor = float(getattr(self.cfg.wallpaper, "min_score", 0.0) or 0.0)
        # What the user asked to see is not held to the taste floor: against
        # the taste model a search hit loses by construction -- the Ronaldo
        # pictures found on 2026-10-29 scored 44.2-44.7 under a 45 floor and
        # never reached the desktop in three weeks of "想看c罗".
        hits = [decision for decision in ready if decision.search_hit]
        rest = [decision for decision in ready if not decision.search_hit]
        qualified = [decision for decision in rest if decision.final >= floor]
        if not qualified and not hits and rest:
            # Nothing cleared the bar. An empty desktop is worse than a
            # mediocre wallpaper, so the best of them still goes on -- but say
            # so, because it means the floor is set above this pool.
            best = max(decision.final for decision in rest)
            logger.info(
                "media plan: nothing at or above %.0f; best is %.1f, using it",
                floor,
                best,
            )
            qualified = rest
        self.shortlist = self._order(hits + qualified, now)
        logger.info(
            "media plan: %d candidate(s) at or above %.0f, %d of them searched for",
            len(self.shortlist),
            floor,
            len(hits),
        )
        # The review pass only adds information when it uses a different
        # model: with the same one every call is a cache hit on the screening
        # verdict, so the "second opinion" was the first opinion re-read.
        if (
            allow_review
            and self.cfg.vision.review_top_n > 0
            and self.shortlist
            and self.cfg.vision.review_model != self.cfg.vision.screen_model
        ):
            self._review_top(profile, recent, weather_code, hour=now.hour)
            self.shortlist = self._order(self.shortlist, now)

    @staticmethod
    def _order(decisions, now) -> list:
        """Rank, then give searched-for pictures every other place.

        A single search was meant to be half of what the user sees ("one
        search takes half the pool"), so the queue alternates: the best hit,
        the best of the rest, the next hit... Once the hits run out the rest
        follows in plain score order.
        """
        day = now.date().isoformat()
        return interleave([
            rank([d for d in decisions if d.search_hit], day),
            rank([d for d in decisions if not d.search_hit], day),
        ])

    def prepare(self, now, force: bool = False, dry_run: bool = False) -> None:
        # A dry run must not consume the day's one prepare: its shortlist
        # only lives in memory, so a later real run would find nothing.
        day = now.date().isoformat()
        prepared_key = f"prepared_{day}"
        retry_at_key = f"prepare_retry_at_{day}"
        if self._prepared_on == prepared_key and not force:
            # One pass per day: the resident loop ticks every 60 s.
            logger.info("prepare skipped: this process already prepared today")
            return
        if not force:
            # The pool can already be complete after a restart: rebuilding it
            # would re-pay for new candidates and only duplicates work.
            row = self.conn.execute(
                "select 1 from state where key=?", (prepared_key,)
            ).fetchone()
            if row is not None:
                self._prepared_on = prepared_key
                logger.info("prepare skipped: the database says today is prepared")
                return
            retry_at = self._state_number(retry_at_key)
            if retry_at is not None and time.time() < retry_at:
                return
        throttle = self.conn.execute(
            "select value from state where key='empty_prepare_at'"
        ).fetchone()
        if throttle is not None and not force:
            try:
                if time.time() - float(throttle[0]) < 1800:
                    return
            except (TypeError, ValueError):
                pass

        # The proxy may have come up (or gone down) since the last pass.
        logger.info("prepare running: rebuilding the pool")
        refresh_session_proxy(self.session, self.cfg)
        failed_sources: list[str] = []
        self._rate_limited_streak = 0
        # This pass may buy fresh analyses; only the disk-only rebuild
        # (``prepare_local``) is barred from spending.
        self._reanalyze_budget = None
        self._failed_hosts.clear()
        self._unreachable_hosts.clear()
        self._banned = {
            int(row[0])
            for row in self.conn.execute(
                "select wallpaper_id from ratings where rating <= ?",
                (BANNED_MAX_RATING,),
            ).fetchall()
        }
        raw = []
        today = now.date().isoformat()
        # Search intents ("want Ronaldo") change what we fetch, not just how
        # we rank. Their candidates go first so they take up to 80% of the
        # analysis budget; when a query returns less, the regular fetch fills
        # the rest instead of padding with duplicates.
        raw.extend(self._fetch_search_candidates(now, today))
        for source in self.sources:
            # A click that arrives mid-fetch must not wait out every source:
            # the fetch takes tens of seconds and the user is staring at an
            # unchanged desktop. The click is answered from whatever arrived,
            # and the pass is left unfinished for the next tick (see below).
            if self.should_stop():
                logger.info("prepare stopped early: a manual change is waiting")
                break
            name = type(source).__name__
            # A manual refill is the user asking us to try again: yesterday's
            # or this morning's "source down" marker must not silence it.
            if not force and source_is_down(self.conn, name, today):
                continue
            try:
                raw.extend(source.fetch(self.cfg.app.max_analyses_per_day))
            except Exception as exc:
                # Remember it for a while: no proxy, no repeated waits.
                logger.warning(f"source {name} unavailable: {exc}")
                mark_source_down(self.conn, name, today)
                failed_sources.append(name)
                continue

        on_battery = False
        if self.cfg.wallpaper.dynamic_requires_ac:
            on_battery = (self.power or PowerStatus()).on_battery()
        # Already-downloaded Steam items are usable even when the workshop API
        # is unavailable; without this the pool shrinks to the local workshop.
        seen = {(candidate.source, candidate.source_id) for candidate in raw}
        for cached in self._cached_steam_candidates(
            max(10, self.cfg.steam_workshop.per_page)
        ):
            key = (cached.source, cached.source_id)
            if key not in seen:
                raw.append(cached)
                seen.add(key)
        # Battery (when the user asked for it) is the only veto left on live
        # wallpapers: a scene/video drains a laptop. Everything else competes
        # in one pool on score alone -- there is no "static day" or "dynamic
        # day" any more, and no comparing one pool's best against the other's.
        allow_dynamic = not (
            on_battery and self.cfg.wallpaper.dynamic_requires_ac
        )
        dynamic_pool = [c for c in raw if c.media_type in DYNAMIC_TYPES]
        static_pool = [c for c in raw if c.media_type not in DYNAMIC_TYPES]
        if allow_dynamic and dynamic_pool:
            # Only when a live source actually offered a dynamic candidate:
            # with Wallpaper Engine gone, reusing old scene/video rows from
            # the database would pick a wallpaper nothing can apply.
            self._fill_from_cache(dynamic_pool, seen, set(DYNAMIC_TYPES))
        self._fill_from_cache(static_pool, seen, {"image"})
        # Round-robin, not concatenation: the dynamic pool is rebuilt from old
        # workshop rows, so it is longer every day, and a plain head-first pool
        # let those stale items take the whole download budget before a single
        # fresh image was scored. Same reasoning as the search-intent interleave.
        pool = (
            interleave([dynamic_pool, static_pool])
            if allow_dynamic
            else static_pool
        )

        counters = {"downloads": 0, "analyses": 0}
        self._rank_pool(pool, now, counters, allow_review=not force, network=True)
        data_dir = Path(self.cfg.app.data_dir)
        self._materialize(data_dir, counters)
        if self.should_stop():
            # A click cut this pass short. The shortlist holds what arrived so
            # far, which is what the click draws on, but it is not the day's
            # pool: recording the day as done here is how a click three
            # seconds into the boot pass (2026-11-10 09:27) left "media plan:
            # 0" and a day that never fetched again. The next tick reruns it;
            # previews and analyses are cached, so the repeat is cheap.
            self.conn.commit()
            logger.info("prepare interrupted; the next tick runs it again")
            return
        if dry_run:
            # A dry run reports what it would pick; it must not mark the day
            # or leave a retry throttle behind for the real run.
            self.conn.commit()
            return
        if self.shortlist:
            self._state_clear("empty_prepare_at")
            retries = int(self._state_number(f"prepare_retry_count_{day}") or 0)
            # A source that fetched fine can still lose every candidate when
            # its image host drops out mid-pass (the proxy answering the probe
            # at login, then restarting): 2026-11-17 and 11-18 both lost all
            # twenty search results that way and never tried again that day.
            missing = failed_sources + [
                f"host {host}" for host in sorted(self._unreachable_hosts)
            ]
            if missing and retries < MAX_PREPARE_RETRIES:
                # The pool is missing at least one source (probably the proxy
                # was not up yet). Keep this pass but rebuild later instead of
                # fixing the whole day on a snapshot taken before Wi-Fi.
                self._state_set(
                    retry_at_key, str(time.time() + PREPARE_RETRY_SECONDS)
                )
                self._state_set(f"prepare_retry_count_{day}", str(retries + 1))
                logger.info(
                    "pool incomplete ("
                    + ", ".join(missing)
                    + f"); retrying in {PREPARE_RETRY_SECONDS // 60} min"
                )
            else:
                self._state_set(prepared_key, "1")
                self._state_clear(retry_at_key)
                self._state_clear(f"prepare_retry_count_{day}")
                self._prepared_on = prepared_key
            self.conn.commit()
        else:
            # Nothing qualified. The day is not marked as prepared in the DB:
            # a fresh process (or a later retry) may still find a usable
            # candidate, e.g. once a Steam item has finished downloading.
            # Only an entirely empty fetch needs the cross-process backoff.
            self._state_clear(retry_at_key)
            if not raw:
                # No source returned anything: probably a transient network
                # failure at login. Retry in half an hour rather than skip.
                self._state_set("empty_prepare_at", str(time.time()))
            self._prepared_on = prepared_key
            self.conn.commit()

def build_sources(cfg, session) -> list:
    """The sources ``cfg`` turns on, built from scratch.

    Also what a saved settings page is applied with (``apply_config``), so a
    source switched back on -- or a Steam key pasted in -- is live at once.
    """
    sources = []
    if cfg.sources.wallhaven_enabled:
        sources.append(WallhavenSource(session))
    if cfg.sources.bing_enabled:
        sources.append(BingSource(session, cfg.sources))
    root = None
    if cfg.sources.we_workshop_enabled and cfg.wallpaper_engine.install_dir:
        root = workshop_root(cfg.wallpaper_engine.install_dir)
    if root is not None and root.exists():
        sources.append(WorkshopSource(root, allow_mature=cfg.sources.allow_mature))
    if cfg.steam_workshop.enabled:
        from dailywallpaper.steam_prefetch import setup_ready

        steam_key_stored = steam_key.stored()
        if not setup_ready(cfg):
            # Without an account and SteamCMD every online candidate would be
            # scored and then dropped as not-ready; do not spend the quota.
            logger.warning(
                "steam workshop needs steam_account and steamcmd; source disabled"
            )
        elif not steam_key_stored:
            logger.warning(
                "steam workshop is on but has no API key;"
                " 设置页 → Steam Web API key（源码版也可 scripts/set_steam_key.py）"
            )
        else:
            sources.append(SteamWorkshopSource(
                SteamWorkshopClient(steam_key_stored, session),
                Path(cfg.app.data_dir) / "steam_workshop",
                allow_mature=cfg.sources.allow_mature,
                query_type=cfg.steam_workshop.query_type,
                days=cfg.steam_workshop.days,
                per_page=cfg.steam_workshop.per_page,
            ))
    return sources


def vision_provider(cfg):
    """The model client, with the key the credential manager holds *now*."""
    api_key = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    if not api_key:
        raise RuntimeError(
            f"{cfg.vision.provider} key missing; run scripts/set_key.py"
        )
    return OpenAIVision(
        api_key,
        max_output_tokens=cfg.vision.max_output_tokens,
        temperature=cfg.vision.temperature,
        base_url=resolve_base_url(cfg.vision.provider, cfg.vision.base_url),
        thinking=cfg.vision.thinking,
        provider_name=cfg.vision.provider,
    )


def build_pipeline(cfg, conn):
    for name in (cfg.vision.screen_model, cfg.vision.review_model):
        if name not in cfg.vision.pricing:
            raise ValueError(f"[vision.pricing.{name!r}] is missing from the config")
    session = configure_session(cfg)
    sources = build_sources(cfg, session)
    budget = BudgetGuard(
        conn, cfg.budget.monthly_cny, cfg.budget.warn_ratio, SystemClock()
    )
    vision = VisionClient(
        provider=vision_provider(cfg),
        conn=conn,
        pricing=cfg.vision.pricing,
        budget=budget,
        max_output_tokens=cfg.vision.max_output_tokens,
    )
    return RealPipeline(cfg, conn, session, sources, vision, budget,
                        sugar=_load_sugar_model(cfg))


def _load_sugar_model(cfg):
    """The tag-based sugar-water model, if one has been trained."""
    from dailywallpaper.recommend.sugar import SugarModel

    path = Path(cfg.app.data_dir) / "sugar_model.json"
    if not path.exists():
        return None
    try:
        return SugarModel.load(path)
    except Exception as exc:  # a broken model must not stop the scheduler
        logger.warning(f"sugar model not loaded: {exc}")
        return None


def build_application(cfg):
    conn = connect(Path(cfg.app.data_dir) / "app.db")
    migrate(conn)
    # Live wallpapers start silent on every launch; the tray switch turns the
    # audio on for this session only, so a reboot never surprises the user.
    # Only the first construction of the session should default the sound
    # switch: worker and guard build their own Application, and a retry must
    # not revert a switch the user just flipped in the tray.
    conn.execute(
        "insert or ignore into state(key,value) values('sound_enabled','0')"
    )
    conn.commit()
    # The installer's "mark my subscribed wallpapers as liked" checkbox. It
    # runs before the pipeline: the first launch of a fresh install has no key
    # yet, and the ratings are still worth having when the key arrives. A
    # locked or half-downloaded workshop folder must not block the launch.
    try:
        from dailywallpaper.curation.like_seed import maybe_seed_subscribed_likes

        maybe_seed_subscribed_likes(cfg, conn)
    except Exception as exc:
        logger.warning(f"like seed skipped: {exc}")
    pipeline = build_pipeline(cfg, conn)
    # The service is assembled in its own module so the boot-time pass in
    # ``dailywallpaper.startup`` can build it without importing this file.
    machine = DailyStateMachine(
        conn=conn,
        config=cfg,
        clock=SystemClock(),
        pipeline=pipeline,
        apply_service=build_apply_service(cfg, conn),
    )
    return Application(machine)
