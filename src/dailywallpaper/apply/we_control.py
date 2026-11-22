from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)


def _norm(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


# Both builds ship side by side in the same folder and either one can be the
# engine that is actually running; WE records its own choice in
# ``general.user.autostartx64``.
WE_EXE_NAMES = ("wallpaper64.exe", "wallpaper32.exe")


class _ProcessEntry32(ctypes.Structure):
    """PROCESSENTRY32; ``th32DefaultHeapID`` is a ULONG_PTR on 64-bit."""

    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_char * 260),
    ]


def process_running(image_name: str) -> bool:
    """Is a process with this image name running?

    Done with a toolhelp snapshot rather than ``tasklist``: the app runs from
    ``pythonw`` (no console of its own), so every ``tasklist`` child flashes a
    black console window on screen -- and this is polled once a second while a
    cold engine boots.
    """
    try:
        kernel32 = ctypes.windll.kernel32
    except AttributeError:  # non-Windows
        return False
    TH32CS_SNAPPROCESS = 0x00000002
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32)]
    kernel32.Process32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return False
    entry = _ProcessEntry32()
    entry.dwSize = ctypes.sizeof(_ProcessEntry32)
    target = image_name.lower().encode("ascii", "ignore")
    try:
        more = kernel32.Process32First(snapshot, ctypes.byref(entry))
        while more:
            name = bytes(entry.szExeFile).split(b"\0", 1)[0].lower()
            if name == target:
                return True
            more = kernel32.Process32Next(snapshot, ctypes.byref(entry))
        return False
    except OSError:
        return False
    finally:
        kernel32.CloseHandle(snapshot)

class WeConfigError(RuntimeError):
    pass


def _find_key(node: Any, key: str) -> Any:
    """First value stored under ``key`` at any depth in WE's config."""
    if isinstance(node, dict):
        if key in node:
            return node[key]
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_key(child, key)
        if found is not None:
            return found
    return None


def engine_exe_name(config_path: Path | None = None) -> str:
    """Which engine build this installation starts.

    WE ships ``wallpaper32.exe`` and ``wallpaper64.exe`` together and keeps the
    user's pick in ``general.user.autostartx64`` (its "用 64 位版本" switch).
    Driving a hardcoded 64-bit name was the bug: on a machine set to the 32-bit
    build, ``running()`` said "not running" while the engine was on the
    desktop, so every apply tried to boot a second engine, waited a minute for
    it, and left the blackout picture on screen the whole time.
    """
    if config_path is None:
        return WE_EXE_NAMES[0]
    try:
        raw = json.loads(
            Path(config_path).read_text(encoding="utf-8", errors="replace")
        )
    except (OSError, ValueError):
        return WE_EXE_NAMES[0]
    if _find_key(raw, "autostartx64") is False:
        return WE_EXE_NAMES[1]
    return WE_EXE_NAMES[0]


_user32_api = None
_rect_error_logged = False


def _user32():
    """user32 as a library instance of this module's own.

    ``ctypes.windll.user32`` is one object for the whole process, so an
    ``argtypes`` declared here is seen everywhere (and vice versa).
    ``apply.foreground`` declares ``GetWindowRect`` as
    ``[HWND, POINTER(its own RECT)]``; with the shared singleton, every call
    made from this module then raised ``ArgumentError`` *inside* the
    EnumChildWindows callback, where ctypes swallows it. The probe answered
    "WE is not drawing" for the rest of the session, so the desktop guard
    never closed Wallpaper Engine over our image and the desktop kept showing
    WE's live wallpaper while the app believed ours was up (2026-10-28).
    """
    global _user32_api
    if _user32_api is None:
        _user32_api = ctypes.WinDLL("user32")
    return _user32_api


def desktop_window_visible() -> bool:
    """True when Wallpaper Engine is actually drawing on the desktop.

    Its config keeps naming a wallpaper while stopped, and it renders into a
    child window of the desktop rather than a normal top-level one; that
    window is the only reliable "is it on screen" signal.
    """
    try:
        user32 = _user32()
    except AttributeError:  # non-Windows
        return False
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    found = []

    def inspect(hwnd, _lparam):
        # ctypes prints a callback's exception and carries on with the window
        # MISSING from the enumeration, which reads as "nothing is drawing".
        # One warning turns that silent wrong answer into something findable.
        global _rect_error_logged
        try:
            name = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, name, 128)
            # Scene wallpapers draw in WPEDesktopDX11Window; videos in
            # WPEVideoWallpaper, which is *not* WS_VISIBLE. Both exist only
            # while something is playing, so class plus size is the honest
            # signal.
            if not name.value.startswith("WPE"):
                return True
            if name.value in ("WPEEventWindow", "WPETrayWindow", "WPEFilePickerWindow"):
                return True
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            if rect.right - rect.left >= 1000 and rect.bottom - rect.top >= 500:
                found.append(name.value)
        except Exception as exc:
            if not _rect_error_logged:
                _rect_error_logged = True
                logger.warning(f"WE desktop window probe failed to read a window: {exc}")
        return True

    callback = enum_proc(inspect)
    tops = []

    def collect(hwnd, _lparam):
        tops.append(hwnd)
        return True

    user32.EnumWindows(enum_proc(collect), 0)
    # EnumChildWindows walks descendants, and WE attaches its canvas deep
    # enough that walking only Progman misses it.
    for host in tops:
        user32.EnumChildWindows(host, callback, 0)
        if found:
            break
    return bool(found)

def _find_wallpaperconfig(node: Any) -> dict[str, Any] | None:
    """Return the first dict holding a ``wallpaperconfig`` dict, at any depth."""
    if isinstance(node, dict):
        wallpaperconfig = node.get("wallpaperconfig")
        if isinstance(wallpaperconfig, dict):
            return wallpaperconfig
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_wallpaperconfig(child)
        if found is not None:
            return found
    return None

@dataclass(frozen=True)
class WeConfig:
    raw: dict[str, Any]
    monitor_key: str
    selected: dict[str, dict[str, Any]]

    @classmethod
    def from_file(cls, path: Path) -> "WeConfig":
        # replace, not strict: a mangled wallpaper path (U+FFFD) in this file
        # must not stop the read -- telling "nothing is playing" from "playing
        # something we cannot load" is exactly what the guard needs.
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        wallpaperconfig = _find_wallpaperconfig(raw)
        if wallpaperconfig is None:
            raise WeConfigError("wallpaperconfig not found")
        selected = wallpaperconfig.get("selectedwallpapers", {})
        if not selected:
            raise WeConfigError("selectedwallpapers is empty")
        key = next(iter(selected))
        return cls(raw=raw, monitor_key=key, selected=selected)

    def current_file(self) -> str:
        return self.selected[self.monitor_key].get("file", "")

def same_project(current: str, target: Path) -> bool:
    """True when WE's current file belongs to ``target``'s project folder.

    Wallpaper Engine resolves a ``project.json`` target to a sibling
    ``scene.pkg`` or video file, so comparing file names is not reliable.
    The stored path must also exist: a name WE mangled on the way in (GBK
    bytes read as UTF-8, see ``we_paths``) keeps the same folder, so a
    parent-only comparison called a wallpaper that paints nothing a success --
    and the blackout picture stayed on the desktop.
    """
    if not current:
        return False
    stored = Path(current)
    if not stored.is_file():
        return False
    return stored.parent.resolve() == target.parent.resolve()

class WeControl:
    def __init__(
        self,
        install_dir: Path,
        config_path: Path,
        runner: Callable[..., Any] = subprocess.run,
        processes: Callable[[], bool] | None = None,
        alias_root: Path | None = None,
    ):
        self.install_dir = Path(install_dir)
        self.config_path = config_path
        self.runner = runner
        self.processes = processes
        # Where ASCII aliases of non-ASCII wallpaper paths are kept. None
        # means "pass the path through", which is what test fakes and older
        # callers expect.
        self.alias_root = Path(alias_root) if alias_root else None

    def prepare(self, file: Path) -> Path | None:
        """An ASCII path WE can open for ``file``; None when it cannot.

        Every path this class hands to WE must go through here: ``open``, the
        config pre-point, and the guard's "is this ours" comparison.
        """
        from dailywallpaper.apply.we_paths import ascii_path

        if self.alias_root is None:
            return Path(file)
        return ascii_path(Path(file), self.alias_root)

    def current(self) -> str:
        return WeConfig.from_file(self.config_path).current_file()

    @property
    def exe(self) -> Path:
        """The engine binary ``start`` and ``-control`` must address.

        Both builds live in the same folder and only one of them matches the
        engine that is actually on this machine. Order of trust: a build that
        is running right now (``-control`` only reaches the live instance),
        then WE's own recorded choice, then whichever file exists, and finally
        the 64-bit name so a mocked install path still resolves to something
        predictable.
        """
        if self.processes is None:
            # An injected probe answers "is WE up", not "which build": only a
            # real process table can name the binary.
            for name in WE_EXE_NAMES:
                if process_running(name) and (self.install_dir / name).is_file():
                    return self.install_dir / name
        preferred = engine_exe_name(self.config_path)
        if (self.install_dir / preferred).is_file():
            return self.install_dir / preferred
        for name in WE_EXE_NAMES:
            if (self.install_dir / name).is_file():
                return self.install_dir / name
        return self.install_dir / WE_EXE_NAMES[0]

    def running(self) -> bool:
        """True when a Wallpaper Engine process is up, whichever build it is.

        ``-control`` only talks to a live instance; on a stopped engine the
        same command boots the whole app instead, which takes tens of seconds
        and owns a visible window. Callers need to tell the two apart.
        """
        probe = self.processes
        if probe is None:
            # Either build counts: probing only the 64-bit image reported a
            # running 32-bit engine as stopped, and the applier then spent a
            # full minute booting an engine that was already on the desktop.
            return any(process_running(name) for name in WE_EXE_NAMES)
        try:
            return bool(probe())
        except Exception as exc:  # a missing tasklist is "cannot tell"
            logger.warning(f"wallpaper engine process probe failed: {exc}")
            return False

    def rendering(self) -> bool:
        """WE's desktop window is up: a live wallpaper is on screen."""
        return desktop_window_visible()

    def start(self) -> bool:
        """Boot the engine detached, without a control command.

        ``-control`` against a stopped engine boots it too, but that child *is*
        the app: the command's own timeout kills it halfway through start-up.
        Starting it detached lets the caller wait for it and then talk to a
        live instance.
        """
        try:
            subprocess.Popen(
                [str(self.exe)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True
        except OSError as exc:
            logger.warning(f"wallpaper engine could not be started: {exc}")
            return False

    def _run(self, *args: str) -> bool:
        try:
            result = self.runner(
                [str(self.exe), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                creationflags=getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            # A control command can still outlive its timeout; the switch may
            # be about to land, so let the caller verify instead of treating it
            # as a refusal (which rolled back into a second WE window).
            logger.info(f"wallpaper engine control did not return in time: {exc}")
            return True
        return getattr(result, "returncode", 1) == 0

    def open(self, file: Path, monitor: int = 0) -> bool:
        return self._run("-control", "openWallpaper", "-file", str(file), "-monitor", str(monitor))

    def close(self) -> bool:
        return self._run("-control", "closeWallpaper")

    def quit(self, wait_seconds: float = 5.0) -> bool:
        """End the engine itself; True once no engine process is left.

        WE has no command-line quit, and ``closeWallpaper`` leaves the process
        resident with the wallpaper still loaded, which it draws again on a
        monitor wake or the next ``openWallpaper``. ``/T`` takes the render
        helpers (``webwallpaper64``) with it. A killed engine does not write
        its config on the way out, so a selection written for the next cold
        start stays written.
        """
        for name in WE_EXE_NAMES:
            if self.processes is None and not process_running(name):
                continue
            try:
                self.runner(
                    ["taskkill", "/IM", name, "/F", "/T"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as exc:  # a missing taskkill is "still running"
                logger.warning(f"wallpaper engine could not be ended: {exc}")
        deadline = time.monotonic() + wait_seconds
        while self.running():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
        return True

    def mute(self) -> bool:
        """Silence every live wallpaper in WE (scene sound, video audio)."""
        return self._run("-control", "mute")

    def unmute(self) -> bool:
        return self._run("-control", "unmute")

    def _selected_key(self, config: "WeConfig", monitor: int | None) -> str:
        """Which `selectedwallpapers` entry belongs to the monitor we drive.

        WE stores one entry per screen under keys like ``Monitor0``; the first
        key in the file is not necessarily the one ``-monitor`` addresses, and
        on a second screen rewriting the wrong entry leaves WE pointing at the
        file we are trying to get rid of.
        """
        if monitor is not None:
            key = f"Monitor{monitor}"
            if key in config.selected:
                return key
        return config.monitor_key

    def replace_selection(self, file: Path, monitor: int | None = None) -> bool:
        """Rewrite the wallpaper WE restores when it starts.

        Closing WE stops the picture, not its memory: every start reloads
        ``selectedwallpapers`` from config.json, which is why a wallpaper the
        user rated 1 (or that we deleted) keeps coming back. Pointing that
        entry at the file we actually want on the desktop ends the cycle.
        Best effort: if WE rewrites the config at the same moment, the guard
        retries on its next pass.
        """
        try:
            config = WeConfig.from_file(self.config_path)
        except (OSError, ValueError, WeConfigError) as exc:
            raise WeConfigError(f"cannot read WE config: {exc}") from exc
        target = _norm(file)
        # Only the monitor this app drives. Rewriting every selected entry
        # made a second display lose whatever the user chose for it.
        entry = config.selected.get(self._selected_key(config, monitor))
        if not isinstance(entry, dict) or _norm(entry.get("file", "")) == target:
            return False
        entry["file"] = str(file)
        self._write_config(config)
        # WE rewrites config.json while it shuts down and can undo the write
        # we just made. Read it back once and rewrite if it reverted, rather
        # than entering a silent close/write/overwrite loop.
        time.sleep(0.2)
        try:
            after = WeConfig.from_file(self.config_path)
            entry = after.selected.get(self._selected_key(after, monitor))
            if isinstance(entry, dict) and _norm(entry.get("file", "")) != target:
                entry["file"] = str(file)
                self._write_config(after)
        except (OSError, ValueError, WeConfigError) as exc:
            logger.warning(f"WE config read-back failed: {exc}")
        return True

    def _write_config(self, config: "WeConfig") -> None:
        text = json.dumps(config.raw, ensure_ascii=False, indent="\t")
        # A crash halfway through a direct write would leave WE without a
        # readable config. Keep the old file, write a temp one, swap it in.
        backup = self.config_path.with_name(self.config_path.name + ".bak")
        try:
            backup.write_text(
                self.config_path.read_text(encoding="utf-8"), encoding="utf-8"
            )
        except OSError:  # a missing/unreadable old file is not fatal
            pass
        tmp = self.config_path.with_name(self.config_path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.config_path)
