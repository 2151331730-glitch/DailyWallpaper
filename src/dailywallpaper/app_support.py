# src/dailywallpaper/app_support.py
"""Small helpers shared by the pipeline and the composition root.

Kept out of app.py so that file can stay about orchestration instead of
accumulating every one-off utility next to the pipeline.
"""
from __future__ import annotations

import logging
from pathlib import Path

import requests

logger = logging.getLogger(__name__)


def interleave(batches) -> list:
    """Round-robin several lists so no single source owns the head."""
    if not batches:
        return []
    out = []
    longest = max(len(batch) for batch in batches)
    for index in range(longest):
        for batch in batches:
            if index < len(batch):
                out.append(batch[index])
    return out


def merge_tags(base, extra) -> tuple[str, ...]:
    """Ordered union, so a repeated tag is only matched once."""
    seen: list[str] = []
    for tag in tuple(base) + tuple(extra):
        if tag and tag not in seen:
            seen.append(tag)
    return tuple(seen)


def install_allows_seed() -> bool:
    """Did the installer checkbox say "use the author's default curation"?

    The choice is written once by the installer and lives next to the user's
    data, not in config.toml (the installer cannot safely edit TOML). Missing
    file means yes: source runs and older installs keep the seed.
    """
    from dailywallpaper.config import install_prefs

    return bool(install_prefs().get("use_seed", True))


def install_allows_like_seed() -> bool:
    """Did the installer tick "mark my subscribed wallpapers as liked"?

    Off unless the installer said yes: writing ratings into someone's profile
    is the user's decision, and a source run never saw that page.
    """
    from dailywallpaper.config import install_prefs

    return bool(install_prefs().get("seed_subscribed_likes", False))


def rate_limited(exc: Exception) -> bool:
    """True when the provider refused the call for being overloaded."""
    text = str(exc)
    return "429" in text or "1305" in text or "访问量过大" in text


def network_unreachable(exc: BaseException) -> bool:
    """True when the request never reached the host at all.

    A refused proxy, a connect/read timeout, DNS or TLS trouble: the network
    is the problem, not this one picture. A 404 or an oversized file says
    nothing about the network and does not count.
    """
    return isinstance(
        exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)
    )


def apply_path_for(candidate, canonical: Path) -> Path | None:
    """Where the applier should read the image from.

    A file already on disk (workshop project) is used directly; a remote
    original is marked None so the materializer downloads it full size. A
    local path that does not exist has nothing better than the screening copy.
    """
    source = str(candidate.file_url or "")
    if source and Path(source).is_file():
        return Path(source)
    if source.startswith(("http://", "https://")):
        return None
    if candidate.source in ("we_workshop", "steam_workshop"):
        # The asset vanished after the scan; the screening copy is not a
        # wallpaper and the project itself is gone.
        return None
    return canonical


def workshop_root(install_dir) -> Path | None:
    """<steamapps>/common/wallpaper_engine -> <steamapps>/workshop/content/431960."""
    path = Path(install_dir)
    parents = path.parents
    if len(parents) > 1 and parents[1].name.lower() == "steamapps":
        return parents[1] / "workshop" / "content" / "431960"
    return None


def refresh_session_proxy(session, cfg) -> None:
    """Re-probe the configured proxy and point the session at it, or not.

    Probing once at launch is not enough: the app starts at login, often
    before Pigeon/Clash has opened its port, and a proxy that comes up (or
    goes down) later must be picked up without a restart. The probe is a
    single localhost connect, so calling it before every prepare is cheap.
    """
    proxies = getattr(session, "proxies", None)
    if proxies is None:  # a test double with no proxy table
        return
    session.trust_env = False
    proxy = str(getattr(cfg.sources, "proxy", "") or "").strip()
    proxies.clear()
    if not proxy:
        return
    from dailywallpaper.net import proxy_alive

    if proxy_alive(proxy):
        # A live proxy is used for every source, domestic ones included.
        session.proxies.update({"http": proxy, "https": proxy})
    else:
        logger.warning(
            f"configured proxy {proxy} is not listening; using direct connections"
        )


def configure_session(cfg, session=None) -> requests.Session:
    """A session whose proxy is the one in the config, and nothing else.

    ``trust_env`` must be off: with it on, requests falls back to the system
    or environment proxy, which is exactly the dead 127.0.0.1:7892 that made
    Bing fail even though the app had already decided to go direct.
    """
    session = session or requests.Session()
    refresh_session_proxy(session, cfg)
    return session
