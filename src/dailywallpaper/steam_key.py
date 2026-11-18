# src/dailywallpaper/steam_key.py
"""The optional Steam Web API key, and the one credential slot it lives in.

The key is not required: the online workshop source falls back to reading the
community page without it. What it buys is Steam's own API instead of HTML,
so the listing does not break when the page markup changes.

It sits in the same Windows credential store as the vision key, under its own
account name. That name predates ``identity.py`` and has to stay spelled the
same way -- renaming it orphans every key already pasted, and the uninstall
path deletes the slot by this exact name.
"""
from __future__ import annotations

import string
from pathlib import Path

ACCOUNT = "steam_api_key"
# What steamcommunity.com/dev/apikey hands out: 32 hexadecimal characters.
KEY_LENGTH = 32

# Exit codes of ``import_from_file``; the installer only tells 0 from the rest.
IMPORTED = 0
STORE_REFUSED = 1
UNREADABLE = 2
MALFORMED = 3


def stored() -> str:
    """The saved key, or "" when none is stored (or the store is locked)."""
    try:
        import keyring

        from dailywallpaper.analysis.vision import KEYRING_SERVICE

        return keyring.get_password(KEYRING_SERVICE, ACCOUNT) or ""
    except Exception:
        return ""


def store(key: str) -> None:
    """Write ``key`` to the slot. Raises when the store refuses the write."""
    import keyring

    from dailywallpaper.analysis.vision import KEYRING_SERVICE

    keyring.set_password(KEYRING_SERVICE, ACCOUNT, key)


def looks_valid(key: str) -> bool:
    """True for the shape Steam issues; catches a pasted URL or half a key."""
    return len(key) == KEY_LENGTH and all(c in string.hexdigits for c in key)


def import_from_file(path) -> int:
    """Store the key the installer's "关联 Steam" page collected.

    The installer passes a file in its own temp folder rather than the key
    itself: a command line is readable by every process on the machine. The
    installer deletes that file afterwards; this side only reads it, so the
    hidden flag can never be pointed at a file and remove it.
    """
    try:
        key = Path(path).read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        return UNREADABLE
    if not looks_valid(key):
        return MALFORMED
    try:
        store(key)
    except Exception:
        return STORE_REFUSED
    return IMPORTED
