"""BeatLink — share the Spotify song you play in a Discord call."""
from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

LOG_PATH = os.path.join(BASE_DIR, "beatlink.log")

try:
    import webview
except Exception as exc:  # pywebview missing or broken
    ctypes.windll.user32.MessageBoxW(
        0,
        "pywebview is not available.\nRun run.bat to install dependencies.\n\n"
        + str(exc),
        "BeatLink",
        0x10,
    )
    raise SystemExit(1)

from audio_engine import (  # noqa: E402
    CAPTURE_MODE,
    AudioEngine,
    EngineParams,
    default_names,
    find_cable,
    list_microphones,
    list_outputs,
)
from config import ConfigStore  # noqa: E402
from spotify import TrackWatcher, find_discord_pid, find_spotify_pid  # noqa: E402


def configure_logging() -> None:
    logging.basicConfig(
        filename=LOG_PATH,
        filemode="w",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        encoding="utf-8",
    )
    logging.info("BeatLink starting, base=%s", BASE_DIR)


class Api:
    """Methods reachable from the UI through window.pywebview.api."""

    def __init__(self) -> None:
        self._window = None
        self._cfg = ConfigStore(os.path.join(BASE_DIR, "config.json"))
        self._engine = AudioEngine()
        self._track = TrackWatcher()
        self._cable_name = ""
        self._lock = threading.Lock()
        self._last_pid_check = 0.0
        self._last_peer_check = 0.0
        self._peer_pid = 0

    # -- helpers ----------------------------------------------------------
    def _detect_cable(self):
        cable = find_cable()
        self._cable_name = cable.name if cable else ""
        return cable

    def _spotify_pid(self, force: bool = False) -> int:
        """Refresh the Spotify root PID at a bounded rate, then return it."""
        now = time.monotonic()
        interval = 2.0 if self._engine.music_on else 4.0
        if force or now - self._last_pid_check >= interval:
            self._last_pid_check = now
            try:
                pid = find_spotify_pid()
            except Exception:
                logging.exception("Spotify PID lookup failed")
                pid = 0
            self._engine.set_spotify_pid(pid)
        return self._engine.spotify_pid

    def _discord_pid(self, force: bool = False) -> int:
        """Refresh the Discord root PID used as the friend-voice sidechain."""
        now = time.monotonic()
        interval = 4.0 if self._engine.music_on else 8.0
        if force or now - self._last_peer_check >= interval:
            self._last_peer_check = now
            try:
                pid = find_discord_pid()
            except Exception:
                logging.exception("Discord PID lookup failed")
                pid = 0
            self._peer_pid = pid
            self._engine.set_peer_pid(
                pid, bool(self._cfg.get("duck_friends", True))
            )
        return self._peer_pid

    def _params(self) -> EngineParams:
        return EngineParams(
            output=str(self._cfg.get("output", "")),
            mic=str(self._cfg.get("mic", "")),
            music_gain=float(self._cfg.get("music_gain", 0.9)),
            mic_gain=float(self._cfg.get("mic_gain", 0.8)),
            mic_passthrough=bool(self._cfg.get("mic_passthrough", True)),
            duck_enabled=bool(self._cfg.get("duck_enabled", True)),
            duck_depth=float(self._cfg.get("duck_depth", 0.8)),
            duck_threshold=float(self._cfg.get("duck_threshold", 0.4)),
            duck_release=float(self._cfg.get("duck_release", 0.4)),
            peer_pid=self._discord_pid(force=True),
            duck_friends=bool(self._cfg.get("duck_friends", True)),
        )

    def _start_engine(self) -> None:
        params = self._params()
        # Empty device names mean "system default". Resolve them for the engine
        # without writing machine-specific endpoint names into config.json, so
        # a fresh clone stays portable and screenshots reveal no hardware.
        if not params.output or not params.mic:
            out_name, mic_name = default_names()
            if not params.output:
                params.output = out_name
            if not params.mic:
                params.mic = mic_name
        self._engine.start(params)

    def _restart_engine(self) -> None:
        if not self._engine.is_running:
            return
        self._engine.stop()
        time.sleep(0.15)
        self._start_engine()

    @staticmethod
    def _names(devices) -> list[str]:
        return [device.name for device in devices]

    # -- UI bootstrap -----------------------------------------------------
    def get_bootstrap(self) -> dict:
        outputs = self._names(list_outputs())
        mics = self._names(list_microphones())
        cable = self._detect_cable()
        config = self._cfg.snapshot()
        # Empty means "system default"; keep it empty so the UI shows the
        # portable Automatic option. Only clear a saved device that vanished.
        if config["output"] and config["output"] not in outputs:
            config["output"] = ""
            self._cfg.set("output", "")
        if config["mic"] and config["mic"] not in mics:
            config["mic"] = ""
            self._cfg.set("mic", "")
        if config["on_top"] and self._window is not None:
            try:
                self._window.on_top = True
            except Exception:
                logging.exception("Could not apply always-on-top")
        return {
            "outputs": outputs,
            "mics": mics,
            "cable": {"found": cable is not None, "name": self._cable_name},
            "config": config,
            "capture": CAPTURE_MODE,
            "status": self.get_status(),
        }

    def refresh(self) -> dict:
        return self.get_bootstrap()

    # -- runtime ----------------------------------------------------------
    def get_status(self) -> dict:
        if CAPTURE_MODE == "spotify":
            self._spotify_pid()
        if self._engine.is_running:
            self._discord_pid()
        status = self._engine.status()
        status["spotify_found"] = (
            self._engine.spotify_pid > 0 if CAPTURE_MODE == "spotify" else True
        )
        status["capture"] = CAPTURE_MODE
        status["cable_found"] = bool(self._cable_name)
        status["cable_name"] = self._cable_name
        try:
            status["track"] = self._track.current()
        except Exception:
            logging.exception("Track lookup failed")
            status["track"] = {"title": ""}
        return status

    def toggle(self) -> dict:
        with self._lock:
            if not self._cable_name:
                self._detect_cable()
            if not self._cable_name:
                return self.get_status()

            # Turning off never needs Spotify: the tap is stopped by the worker.
            if self._engine.is_running and self._engine.music_on:
                logging.info("Toggle off: music gate closing")
                self._engine.set_music_on(False)
                return self.get_status()

            if CAPTURE_MODE == "spotify":
                if not self._spotify_pid(force=True):
                    status = self.get_status()
                    status["error"] = "spotify_missing"
                    status["error_detail"] = "Spotify.exe is not running"
                    return status

            if not self._engine.is_running:
                self._start_engine()
                deadline = time.monotonic() + 0.6
                while time.monotonic() < deadline:
                    status = self._engine.status()
                    if status["running"] or status["error"]:
                        break
                    time.sleep(0.02)
                if not self._engine.is_running:
                    return self.get_status()

            self._engine.set_music_on(True)
            logging.info("Toggle on: music gate open")
            return self.get_status()

    # -- settings ---------------------------------------------------------
    def set_output(self, name: str) -> dict:
        self._cfg.set("output", str(name))
        if CAPTURE_MODE == "system":
            self._restart_engine()
        return self.get_status()

    def set_mic(self, name: str) -> dict:
        self._cfg.set("mic", str(name))
        self._restart_engine()
        self._engine.mic_passthrough = bool(self._cfg.get("mic_passthrough", True))
        return self.get_status()

    def set_gains(self, music: float, mic: float) -> dict:
        music_value = max(0.0, min(1.0, float(music)))
        mic_value = max(0.0, min(1.0, float(mic)))
        self._engine.music_gain = music_value
        self._engine.mic_gain = mic_value
        self._cfg.update({"music_gain": music_value, "mic_gain": mic_value})
        return {"music_gain": music_value, "mic_gain": mic_value}

    def set_mic_passthrough(self, enabled: bool) -> dict:
        value = bool(enabled)
        self._cfg.set("mic_passthrough", value)
        self._engine.mic_passthrough = value
        return {"mic_passthrough": value}

    def set_duck_enabled(self, enabled: bool) -> dict:
        value = bool(enabled)
        self._cfg.set("duck_enabled", value)
        self._engine.set_duck(enabled=value)
        return {"duck_enabled": value}

    def set_duck_depth(self, value: float) -> dict:
        depth = max(0.0, min(1.0, float(value)))
        self._cfg.set("duck_depth", depth)
        self._engine.set_duck(depth=depth)
        return {"duck_depth": depth}

    def set_duck_sensitivity(self, value: float) -> dict:
        sensitivity = max(0.0, min(1.0, float(value)))
        threshold = 1.0 - sensitivity
        self._cfg.set("duck_threshold", threshold)
        self._engine.set_duck(threshold=threshold)
        return {"duck_threshold": threshold}

    def set_duck_release(self, value: float) -> dict:
        release = max(0.0, min(1.0, float(value)))
        self._cfg.set("duck_release", release)
        self._engine.set_duck(release=release)
        return {"duck_release": release}

    def set_duck_friends(self, enabled: bool) -> dict:
        value = bool(enabled)
        self._cfg.set("duck_friends", value)
        self._engine.set_peer_pid(self._peer_pid, value)
        return {"duck_friends": value}

    def set_on_top(self, enabled: bool) -> dict:
        value = bool(enabled)
        if self._window is not None:
            try:
                self._window.on_top = value
            except Exception:
                logging.exception("Could not change always-on-top")
        self._cfg.set("on_top", value)
        return {"on_top": value}

    # -- window controls --------------------------------------------------
    def minimize(self) -> bool:
        if self._window is not None:
            self._window.minimize()
        return True

    def close(self) -> bool:
        if self._window is not None:
            self._window.destroy()
        return True

    # -- lifecycle --------------------------------------------------------
    def on_ui_ready(self) -> None:
        self._detect_cable()
        if CAPTURE_MODE == "spotify":
            self._spotify_pid(force=True)
        if self._cable_name:
            self._start_engine()
        logging.info(
            "UI ready; cable=%s capture=%s spotify_pid=%s",
            self._cable_name or "missing",
            CAPTURE_MODE,
            self._engine.spotify_pid,
        )

    def shutdown(self) -> None:
        logging.info("Shutting down")
        self._engine.stop()


def main() -> None:
    configure_logging()
    api = Api()
    window = webview.create_window(
        "BeatLink",
        url=os.path.join(BASE_DIR, "ui", "index.html"),
        js_api=api,
        width=484,
        height=960,
        frameless=True,
        easy_drag=False,
        resizable=False,
        background_color="#05060b",
    )
    api._window = window

    def ready() -> None:
        try:
            api.on_ui_ready()
        except Exception:
            logging.exception("UI ready handler failed")

    try:
        webview.start(ready, debug=os.environ.get("BEATLINK_DEBUG") == "1")
    finally:
        api.shutdown()


if __name__ == "__main__":
    main()
