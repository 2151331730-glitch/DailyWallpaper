# src/dailywallpaper/pipeline/materialize.py
"""Full-size downloads and the "never apply a screening copy" guard."""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

from datetime import datetime, timedelta

from dailywallpaper.analysis.images import download
from dailywallpaper.analysis.prompts import PROMPT_VERSION
from dailywallpaper.analysis.quality import inspect_image, required_resolution
from dailywallpaper.app_support import network_unreachable
from dailywallpaper.apply.windows_static import convert_to_jpeg
from dailywallpaper.constants import MATERIALIZE_TOP_N

logger = logging.getLogger(__name__)

# An inspection failure is remembered, not permanent: a later release may
# judge the same file differently, and a wrong verdict should not hide a
# wallpaper forever.
REJECTION_DAYS = 30
# A rejection written by a screening gate carries the rubric that wrote it
# ("gate@v3: formulaic"). A prompt bump changes what that verdict meant, so
# those lapse with the version as well as with time. "inspect: ..." and
# "analysis: ..." are about the file or the answer, not the rubric: they only
# age out.
GATE_PREFIX = "gate@"


def rejection_cutoff() -> str:
    """The ISO timestamp a rejection must be newer than to still count.

    Local time with no zone, the same shape as ``db.now_iso``, so a string
    comparison in SQL agrees with ``rejection_is_live``. SQLite's own
    ``datetime('now')`` is UTC and would be eight hours off here.
    """
    return (datetime.now() - timedelta(days=REJECTION_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )


def rejection_is_live(reason: str, created_at: str) -> bool:
    """True when a stored rejection still applies to today's pool."""
    reason = reason or ""
    if reason.startswith(GATE_PREFIX) and not reason.startswith(
        f"{GATE_PREFIX}{PROMPT_VERSION}:"
    ):
        return False
    try:
        when = datetime.fromisoformat(created_at)
    except (TypeError, ValueError):
        return False
    return datetime.now() - when.replace(tzinfo=None) < timedelta(
        days=REJECTION_DAYS
    )


class MaterializeMixin:
    def _rejected_recently(self, wallpaper_id: int) -> bool:
        row = self.conn.execute(
            "select reason, created_at from rejections where wallpaper_id=?",
            (wallpaper_id,),
        ).fetchone()
        if row is None:
            return False
        return rejection_is_live(row["reason"], row["created_at"])

    def _record_rejection(
        self, wallpaper_id: int, reasons, graded: bool = False
    ) -> None:
        """Remember a verdict so the same candidate is not judged twice.

        ``graded`` marks a rejection written by a screening gate: it is
        stamped with the rubric version, so a prompt bump retries the picture
        instead of hiding it until the 30 days run out.
        """
        from dailywallpaper.db import now_iso

        reason = ", ".join(reasons)
        if graded:
            reason = f"{GATE_PREFIX}{PROMPT_VERSION}: {reason}"
        self.conn.execute(
            "insert or replace into rejections(wallpaper_id,reason,created_at)"
            " values(?,?,?)",
            (wallpaper_id, reason, now_iso()),
        )
        self.conn.commit()

    def _forget_taste_rejections(self) -> None:
        """Drop the "formulaic"-only verdicts when the user's intents change.

        "Template" is a judgement of taste, and a search overrides it for its
        subject; a verdict written before the intent existed would otherwise
        keep exactly those pictures out for thirty days (two of 2026-10-29's
        Ronaldo images). Re-judging costs nothing -- the analyses are cached --
        and a picture that is not a hit is simply turned down again.
        """
        self.conn.execute(
            "delete from rejections where reason=?",
            (f"{GATE_PREFIX}{PROMPT_VERSION}: formulaic",),
        )

    def _note_unreachable(self, host: str, exc: BaseException) -> bool:
        """Cool a host down when the network, not the picture, failed.

        The proxy often answers the probe at login and drops out seconds
        later while Clash restarts. Every candidate on that host then failed
        one by one (~2 s each), and the day was marked prepared on a pool
        that had lost all of them. The host is skipped for the rest of the
        pass and ``prepare`` schedules a rebuild instead.
        """
        if not host or not network_unreachable(exc):
            return False
        self._failed_hosts[host] = time.time()
        unreachable = getattr(self, "_unreachable_hosts", None)
        if unreachable is not None:
            unreachable.add(host)
        return True

    def _materialize(self, data_dir: Path, counters: dict) -> None:
        """Download the full image for the candidates that could be applied.

        Screening works on a <=1024px copy; applying that would upscale a
        thumbnail onto a 4K desktop. Anything without a real file is dropped
        rather than applied, so a failed download costs the day's wallpaper,
        not its quality.
        """
        kept = []
        made = 0
        before = len(self.shortlist)
        for index, decision in enumerate(self.shortlist):
            # A click waiting behind this pass should not sit through three
            # 40 MB downloads; whatever is left stays for pick() to fetch if a
            # click ever gets there.
            if self.should_stop():
                kept.extend(self.shortlist[index:])
                break
            if decision.apply_path is not None:
                # Already a file on disk, or a local path with nothing better.
                kept.append(decision)
                continue
            # Beyond the head, leave the candidate in the shortlist without a
            # full-size file: pick() downloads it only if a click gets there.
            if made >= MATERIALIZE_TOP_N:
                kept.append(decision)
                continue
            if self._rejected_recently(decision.wallpaper_id):
                # Already known bad: do not pay 40 MB to learn it again.
                logger.info(f"materialize: {decision.wallpaper_id} rejected recently")
                continue
            row = self.conn.execute(
                "select file_url from wallpapers where id=?", (decision.wallpaper_id,)
            ).fetchone()
            url = str(row[0]) if row else ""
            if not url.startswith(("http://", "https://")):
                # Only a local project reaches here with a non-URL asset, and
                # that one is applicable as-is: the workshop source names its
                # project.json. Anything else has no file to put on screen.
                logger.info(
                    f"materialize: {decision.wallpaper_id} dropped:"
                    f" no local asset and no http url ({url!r})"
                )
                continue
            host = urlparse(url).netloc
            if self._host_failed(host):
                logger.info(f"materialize: {decision.wallpaper_id} host failed: {host}")
                continue
            try:
                raw = data_dir / "downloads" / f"{decision.wallpaper_id}.img"
                download(
                    self.session,
                    url,
                    raw,
                    max_bytes=self.cfg.sources.max_image_mb * 1024 * 1024,
                )
                dest = data_dir / "wallpapers" / f"{decision.wallpaper_id}.jpg"
                convert_to_jpeg(raw, dest)
                raw.unlink(missing_ok=True)
                counters["downloads"] += 1
                report = inspect_image(dest, required_resolution())
                if not report.ok:
                    dest.unlink(missing_ok=True)
                    self._record_rejection(
                        decision.wallpaper_id, report.reasons
                    )
                    logger.warning(
                        f"full image for {decision.wallpaper_id} rejected by"
                        f" inspection: {report.width}x{report.height}"
                        f" sharpness {report.sharpness:.0f} {report.reasons}"
                    )
                    continue
                made += 1
                kept.append(replace(decision, apply_path=dest))
            except Exception as exc:
                if host:
                    self._failed_hosts[host] = time.time()
                    self._note_unreachable(host, exc)
                logger.warning(
                    f"full image for {decision.wallpaper_id} failed: {exc}"
                )
        self.shortlist = kept
        logger.info(f"materialize: kept {len(kept)} of {before}")

    def _materialize_one(self, decision):
        """Fetch the full image for the candidate a click is about to apply.

        Preparing ten full-size downloads per refill made every click wait on
        ten; the screening copy is not a wallpaper, so the file has to be
        fetched either way -- but only the one that actually goes on screen.
        """
        if decision.apply_path is not None:
            return decision
        if self._rejected_recently(decision.wallpaper_id):
            return None
        row = self.conn.execute(
            "select file_url from wallpapers where id=?", (decision.wallpaper_id,)
        ).fetchone()
        url = str(row[0]) if row else ""
        if not url.startswith(("http://", "https://")):
            return None
        host = urlparse(url).netloc
        if self._host_failed(host):
            return None
        data_dir = Path(self.cfg.app.data_dir)
        try:
            raw = data_dir / "downloads" / f"{decision.wallpaper_id}.img"
            download(
                self.session,
                url,
                raw,
                max_bytes=self.cfg.sources.max_image_mb * 1024 * 1024,
            )
            dest = data_dir / "wallpapers" / f"{decision.wallpaper_id}.jpg"
            convert_to_jpeg(raw, dest)
            raw.unlink(missing_ok=True)
            report = inspect_image(dest, required_resolution())
            if not report.ok:
                dest.unlink(missing_ok=True)
                self._record_rejection(decision.wallpaper_id, report.reasons)
                logger.warning(
                    f"full image for {decision.wallpaper_id} rejected by"
                    f" inspection: {report.width}x{report.height}"
                )
                return None
            return replace(decision, apply_path=dest)
        except Exception as exc:
            if host:
                self._failed_hosts[host] = time.time()
            logger.warning(
                f"full image for {decision.wallpaper_id} failed: {exc}"
            )
            return None

    def _ready(self, decisions):
        """Drop items that cannot be applied yet (a remote Steam download).

        A remote Steam item that has not been downloaded yet must not be
        picked: applying it would either use the preview thumbnail or block
        the tick on a download. It must not count as a qualified candidate
        either, or the media plan would choose a type it cannot deliver.
        """
        return [decision for decision in decisions if decision.ready]

    def _ffmpeg_available(self) -> bool:
        """A missing ffmpeg must not silently drop every video candidate."""
        if self._ffmpeg_ok is None:
            import shutil

            self._ffmpeg_ok = shutil.which(self.cfg.tools.ffmpeg_path) is not None
            if not self._ffmpeg_ok:
                logger.warning(
                    f"ffmpeg not found ({self.cfg.tools.ffmpeg_path}); "
                    "video candidates will be scored from their poster image"
                )
        return self._ffmpeg_ok
