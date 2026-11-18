# tests/test_steam_link.py
"""The installer's "关联 Steam" page and the hidden flag that stores its key.

The page is Pascal inside installer.iss and cannot run here, so the tests pin
the contract between the two halves: the flag the installer calls exists, the
key check agrees on both sides, and the key never travels on a command line.
"""
import re
from pathlib import Path

import pytest

from dailywallpaper import steam_key
from dailywallpaper.__main__ import main

ROOT = Path(__file__).resolve().parents[1]
GOOD_KEY = "0123456789ABCDEF0123456789abcdef"


@pytest.fixture
def stored(monkeypatch):
    saved = []
    monkeypatch.setattr(steam_key, "store", lambda key: saved.append(key))
    return saved


@pytest.mark.parametrize(
    "key, ok",
    [
        (GOOD_KEY, True),
        (GOOD_KEY[:-1], False),  # half a paste
        (GOOD_KEY + "0", False),
        ("G" * 32, False),  # not hexadecimal
        ("https://steamcommunity.com/dev/apikey", False),
        ("", False),
    ],
)
def test_key_shape(key, ok):
    assert steam_key.looks_valid(key) is ok


def test_import_stores_the_key_and_leaves_the_file_alone(tmp_path, stored):
    path = tmp_path / "steam_key.txt"
    path.write_text(f"  {GOOD_KEY}\r\n", encoding="utf-8")

    assert main(["--import-steam-key", str(path)]) == steam_key.IMPORTED

    assert stored == [GOOD_KEY]
    # The installer deletes it; the hidden flag must never delete files.
    assert path.is_file()


def test_import_refuses_a_malformed_key(tmp_path, stored):
    path = tmp_path / "steam_key.txt"
    path.write_text("not-a-key", encoding="utf-8")

    assert main(["--import-steam-key", str(path)]) == steam_key.MALFORMED
    assert stored == []


def test_import_reports_a_missing_file(tmp_path, stored):
    code = main(["--import-steam-key", str(tmp_path / "missing.txt")])

    assert code == steam_key.UNREADABLE
    assert stored == []


def test_import_reports_a_refused_store(tmp_path, monkeypatch):
    def refuse(key):
        raise RuntimeError("credential store locked")

    monkeypatch.setattr(steam_key, "store", refuse)
    path = tmp_path / "steam_key.txt"
    path.write_text(GOOD_KEY, encoding="utf-8")

    assert main(["--import-steam-key", str(path)]) == steam_key.STORE_REFUSED


def test_import_runs_without_config_or_instance_lock(tmp_path, stored):
    # Setup runs it while the payload is still being finished: building the
    # app, the logger or the mutex there would fail or block the install.
    path = tmp_path / "steam_key.txt"
    path.write_text(GOOD_KEY, encoding="utf-8")

    def boom(*args, **kwargs):
        raise AssertionError("the app must not be built for a key import")

    assert main(
        ["--import-steam-key", str(path)], app_factory=boom, run_gui=boom
    ) == steam_key.IMPORTED


def _code():
    iss = (ROOT / "installer.iss").read_text(encoding="utf-8")
    return iss.split("[Code]", 1)[1]


def test_installer_hands_the_key_over_through_a_file():
    code = _code()

    assert "--import-steam-key" in code
    assert "{tmp}\\steam_key.txt" in code
    # Removed whatever happened, not only on success.
    assert re.search(r"finally\s+DeleteFile\(Path\);", code)
    # The key itself is never part of the arguments.
    exec_call = re.search(r"Exec\(ExpandConstant\('\{app\}[^;]*;", code, re.S)
    assert exec_call and "Key" not in exec_call.group(0)


def test_installer_and_app_agree_on_the_key_shape():
    code = _code()

    assert f"Length(Key) = {steam_key.KEY_LENGTH}" in code
    assert "'0123456789abcdefABCDEF'" in code


def test_installer_steam_page_sits_before_the_engine_autostart_page():
    code = _code()

    assert "CreateSteamPage(SeedPage.ID);" in code
    assert "WePage := CreateInputOptionPage(SteamPage.ID," in code
    # Silent installs have no page to type a key into.
    assert re.search(r"SteamKeyEdit = nil\) or WizardSilent", code)


def test_installer_store_button_follows_what_was_found():
    code = _code()

    # Missing WE -> buy it in the client; WE present -> its workshop; no
    # Steam at all -> the web store page.
    assert "'steam://store/' + WeAppId" in code
    assert "'steam://url/SteamWorkshopPage/' + WeAppId" in code
    assert "'https://store.steampowered.com/app/' + WeAppId" in code
    assert code.count("SteamStoreButton.Caption :=") == 3
