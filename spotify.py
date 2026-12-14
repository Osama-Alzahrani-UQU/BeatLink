"""Now-playing title read from the Spotify desktop window, no extra deps."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import time

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TH32CS_SNAPPROCESS = 0x00000002
MAX_PATH = 260
CACHE_MS = 1200
TITLE_SUFFIXES = (
    " - Spotify",
    " | Spotify",
    " – Spotify",
    " - Spotify Free",
    " - Spotify Premium",
)
PLACEHOLDER_TITLES = ("Spotify", "Spotify Free", "Spotify Premium", "Spotify - Web Player")

user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowTextW.restype = ctypes.c_int
user32.IsWindowVisible.argtypes = (wintypes.HWND,)
user32.IsWindowVisible.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = (
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
)
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
kernel32.CloseHandle.restype = wintypes.BOOL

EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = (EnumWindowsProc, wintypes.LPARAM)
user32.EnumWindows.restype = wintypes.BOOL


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * MAX_PATH),
    ]


kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = (
    wintypes.HANDLE,
    ctypes.POINTER(PROCESSENTRY32W),
)
kernel32.Process32FirstW.restype = wintypes.BOOL
kernel32.Process32NextW.argtypes = (
    wintypes.HANDLE,
    ctypes.POINTER(PROCESSENTRY32W),
)
kernel32.Process32NextW.restype = wintypes.BOOL

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
MAX_PROCESS_ENTRIES = 8192


def _window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value.strip()


def _window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _process_name(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buffer))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return os.path.basename(buffer.value)
    finally:
        kernel32.CloseHandle(handle)
    return ""


def _clean_title(title: str) -> str:
    cleaned = title.strip()
    changed = True
    while changed:
        changed = False
        for suffix in TITLE_SUFFIXES:
            if cleaned.lower().endswith(suffix.lower()):
                cleaned = cleaned[: -len(suffix)].strip()
                changed = True
    cleaned = cleaned.strip(" -–—•|")
    if cleaned in PLACEHOLDER_TITLES:
        return ""
    return cleaned


def _spotify_window_pid() -> int:
    """PID of a visible top-level window owned by Spotify.exe, else 0."""
    found = {"pid": 0}
    names: dict[int, str] = {}

    def callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if not _window_title(hwnd):
            return True
        pid = _window_pid(hwnd)
        if not pid:
            return True
        name = names.get(pid)
        if name is None:
            name = _process_name(pid)
            names[pid] = name
        if name.lower() == "spotify.exe":
            found["pid"] = pid
            return False
        return True

    user32.EnumWindows(EnumWindowsProc(callback), 0)
    return int(found["pid"])


def _process_map(names: frozenset[str]) -> dict[int, int]:
    """Map every PID whose exe name is in ``names`` to its parent PID."""
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return {}
        result: dict[int, int] = {}
        for _ in range(MAX_PROCESS_ENTRIES):
            if entry.szExeFile.lower() in names:
                result[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
        return result
    finally:
        kernel32.CloseHandle(snapshot)


def find_process_root(names: tuple[str, ...]) -> int:
    """Root PID of the first matching process tree, or 0 when none is running.

    Discord renders call audio inside a child ``--type=utility
    --utility-sub-type=audio.mojom.AudioService`` process, but ProcTap's
    process loopback includes the whole tree of the PID it is given, so the
    root works and survives renderer restarts.
    """
    processes = _process_map(frozenset(name.lower() for name in names))
    if not processes:
        return 0
    roots = [pid for pid, parent in processes.items() if parent not in processes]
    return min(roots) if roots else min(processes)


def find_discord_pid() -> int:
    return find_process_root(
        ("discord.exe", "discordptb.exe", "discordcanary.exe")
    )


def _spotify_processes() -> dict[int, int]:
    return _process_map(frozenset({"spotify.exe"}))


def find_spotify_pid() -> int:
    """Root PID of the Spotify process tree, or 0 when Spotify is not running.

    ProcTap captures exactly one PID, not its children. Spotify desktop
    1.3.13.2972 renders playback in the root process: a live probe measured
    peak 0.18 on the root while the renderer and GPU children stayed silent.
    The root is also the stable identity across updates. Climb from the window
    PID when possible; if a future build moves audio into a child, probe each
    Spotify PID with ProcTap during playback and use the one with a non-zero
    peak.
    """
    processes = _spotify_processes()
    if not processes:
        return 0
    window_pid = _spotify_window_pid()
    if window_pid in processes:
        current = window_pid
        for _ in range(32):
            parent = processes.get(current, 0)
            if parent not in processes:
                break
            current = parent
        return current
    roots = [
        pid
        for pid, parent in processes.items()
        if parent not in processes
    ]
    if roots:
        return min(roots)
    return min(processes)


class TrackWatcher:
    """Caches the Spotify desktop window title; EnumerateWindows at most every CACHE_MS."""

    def __init__(self, cache_ms: int = CACHE_MS) -> None:
        self._cache_ms = cache_ms
        self._fetched_at = 0.0
        self._title = ""

    def current(self) -> dict[str, str]:
        now = time.monotonic() * 1000.0
        if now - self._fetched_at >= self._cache_ms:
            self._fetched_at = now
            try:
                self._title = self._scan()
            except OSError:
                self._title = ""
        return {"title": self._title}

    def _scan(self) -> str:
        found: list[str] = []
        names: dict[int, str] = {}

        def callback(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            title = _window_title(hwnd)
            if not title:
                return True
            pid = _window_pid(hwnd)
            if not pid:
                return True
            name = names.get(pid)
            if name is None:
                name = _process_name(pid)
                names[pid] = name
            if name.lower() == "spotify.exe":
                found.append(title)
            return True

        user32.EnumWindows(EnumWindowsProc(callback), 0)
        for raw in found:
            cleaned = _clean_title(raw)
            if cleaned:
                return cleaned
        return ""
