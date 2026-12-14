"""Audio pipeline: Spotify process loopback (or desktop fallback) mixed with mic into VB-Cable.

Two capture paths:

* ``spotify`` — WASAPI per-process loopback through ProcTap. Only the Spotify
  process is captured, so Discord voices and system sounds never reach the
  cable. This is the default whenever ``proc-tap`` imports.
* ``system`` — classic desktop loopback through ``soundcard``. Used only when
  ProcTap is unavailable. It captures everything playing on the chosen output,
  including Discord, which is why it is a fallback and not a mode.

The cable player and the microphone recorder live on one worker thread. The
ProcTap callback only pushes 10 ms blocks into a bounded queue; the worker mixes
them, so no blocking call ever runs inside the capture callback.
"""
from __future__ import annotations

import ctypes
import logging
import math
import queue
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass

import numpy as np
import soundcard as sc

from ducking import DuckSettings, VoiceDuck

try:
    from proctap import ProcessAudioCapture
except Exception:  # missing wheel or unsupported platform
    ProcessAudioCapture = None

# -- world values ---------------------------------------------------------
CHUNK_MS = 20
MIC_TRIM = 0.85
MIC_DEAD_PEAK = 0.0015     # digital silence, not room noise
MIC_DEAD_HOLD_S = 3.0      # sustained silence before the UI calls it
FADE_PER_CHUNK = 0.30
RATE_CANDIDATES = (48000, 44100)
CABLE_HINTS = ("cable input", "voicemeeter input", "voicemeeter aux input")
STOP_TIMEOUT_S = 5.0
TAP_RATE = 48000
TAP_PREFILL_BLOCKS = 24    # ~240 ms of music ready before the first mixed block
TAP_PREFILL_TIMEOUT_S = 2.0
TAP_QUEUE_MAX = 160        # ~1.6 s of 10 ms tap blocks before the producer drops
TAP_QUEUE_TARGET = 32      # keep ~320 ms of music buffered so jitter never starves
TAP_QUEUE_HIGH = 96        # trim only above ~960 ms; never chop a phrase
PEER_QUEUE_MAX = 48        # Discord blocks at ~10 ms each
PEER_DEPTH_RATIO = 0.5     # friends duck at half the self depth
PEER_DEPTH_MAX = 0.5       # never more than 6 dB for a friend's voice
PEER_THRESHOLD = 0.50      # ~-36 dBFS, friends are loud and clean
TAP_HOLD_BLOCKS = 6        # repeat-and-fade when the tap starves mid-song
TAP_HOLD_DECAY = 0.85
MIC_QUEUE_MAX = 8          # mic blocks buffered ahead of the mixer
SLEEP_SLACK_S = 0.0005     # spin this last bit instead of oversleeping
RENDER_BUFFER_BLOCKS = 3   # device buffer depth; work overlaps the drain

CAPTURE_SPOTIFY = "spotify"
CAPTURE_SYSTEM = "system"
CAPTURE_MODE = CAPTURE_SPOTIFY if ProcessAudioCapture is not None else CAPTURE_SYSTEM


@dataclass
class DeviceInfo:
    id: str
    name: str


@dataclass
class EngineParams:
    output: str = ""
    mic: str = ""
    music_gain: float = 0.9
    mic_gain: float = 0.8
    mic_passthrough: bool = False
    duck_enabled: bool = True
    duck_depth: float = 0.8
    duck_threshold: float = 0.4
    duck_release: float = 0.4
    peer_pid: int = 0
    duck_friends: bool = True


def list_outputs() -> list[DeviceInfo]:
    result: list[DeviceInfo] = []
    for speaker in sc.all_speakers():
        name = speaker.name or ""
        if name:
            result.append(DeviceInfo(id=str(speaker.id), name=name))
    return result


def list_microphones() -> list[DeviceInfo]:
    result: list[DeviceInfo] = []
    for mic in sc.all_microphones(include_loopback=False):
        name = mic.name or ""
        if name:
            result.append(DeviceInfo(id=str(mic.id), name=name))
    return result


def find_cable():
    speakers = sc.all_speakers()
    for hint in CABLE_HINTS:
        for speaker in speakers:
            if hint in (speaker.name or "").lower():
                return speaker
    return None


def find_speaker(name: str):
    speakers = sc.all_speakers()
    if name:
        for speaker in speakers:
            if speaker.name == name:
                return speaker
    return sc.default_speaker()


def find_microphone(name: str):
    microphones = sc.all_microphones(include_loopback=False)
    if name:
        for mic in microphones:
            if mic.name == name:
                return mic
    return sc.default_microphone()


def default_names() -> tuple[str, str]:
    try:
        speaker = sc.default_speaker()
    except Exception:
        speaker = None
    try:
        mic = sc.default_microphone()
    except Exception:
        mic = None
    return (speaker.name if speaker else "", mic.name if mic else "")


def _boost_current_thread() -> None:
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), 1)  # ABOVE_NORMAL
    except Exception:
        pass


def _begin_timer() -> None:
    """1 ms scheduler resolution; without it every 20 ms block oversleeps."""
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass


def _end_timer() -> None:
    try:
        ctypes.windll.winmm.timeEndPeriod(1)
    except Exception:
        pass


def _empty_block() -> np.ndarray:
    return np.zeros((0, 2), dtype=np.float32)


def _as_stereo(block, frames: int | None = None) -> np.ndarray:
    """Coerce a captured or recorded block to (frames, 2) float64."""
    data = np.asarray(block, dtype=np.float64)
    data = np.nan_to_num(data, nan=0.0, posinf=0.0, neginf=0.0)
    if data.ndim == 1:
        data = data[:, None]
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    if frames is not None:
        if data.shape[0] < frames:
            pad = np.zeros((frames - data.shape[0], data.shape[1]), dtype=data.dtype)
            data = np.vstack((data, pad))
        elif data.shape[0] > frames:
            data = data[:frames]
    return data


class AudioEngine:
    """One worker thread owns every audio context: capture, mix, render."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._params = EngineParams()
        self._running = False
        self._music_on = False
        self._music_gain = 0.9
        self._mic_gain = 0.8
        self._mic_passthrough = False
        self._duck_settings = DuckSettings()
        self._duck: VoiceDuck | None = None
        self._level = 0.0
        self._peak_music = 0.0
        self._peak_mic = 0.0
        self._mic_quiet_since: float | None = None
        self._mic_dead = False
        self._xruns = 0
        self._starved = 0
        self._partial = 0
        self._tap_low = 1 << 30
        self._rate = 0
        self._error = ""
        self._error_detail = ""
        self._spotify_pid = 0
        self._tap = None
        self._tap_queue: queue.Queue[np.ndarray] | None = None
        self._tap_carry = _empty_block()
        self._tap_last: np.ndarray | None = None
        self._tap_hold = 0
        self._mic_queue: queue.Queue[np.ndarray] | None = None
        self._mic_stop = threading.Event()
        self._mic_thread: threading.Thread | None = None
        self._peer_pid = 0
        self._peer_enabled = True
        self._peer_tap = None
        self._peer_queue: queue.Queue[np.ndarray] | None = None
        self._peer_duck: VoiceDuck | None = None

    # -- public state -----------------------------------------------------
    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def music_on(self) -> bool:
        return self._music_on

    @property
    def spotify_pid(self) -> int:
        return self._spotify_pid

    @property
    def music_gain(self) -> float:
        return self._music_gain

    @music_gain.setter
    def music_gain(self, value: float) -> None:
        self._music_gain = max(0.0, min(1.0, float(value)))

    @property
    def mic_gain(self) -> float:
        return self._mic_gain

    @mic_gain.setter
    def mic_gain(self, value: float) -> None:
        self._mic_gain = max(0.0, min(1.0, float(value)))

    @property
    def mic_passthrough(self) -> bool:
        return self._mic_passthrough

    @mic_passthrough.setter
    def mic_passthrough(self, value: bool) -> None:
        self._mic_passthrough = bool(value)

    def set_spotify_pid(self, pid: int) -> None:
        try:
            value = int(pid)
        except (TypeError, ValueError):
            value = 0
        self._spotify_pid = max(0, value)

    def set_peer_pid(self, pid: int, enabled: bool = True) -> None:
        """Discord root PID used as a second sidechain; 0 disables it."""
        try:
            value = int(pid)
        except (TypeError, ValueError):
            value = 0
        self._peer_pid = max(0, value)
        self._peer_enabled = bool(enabled)

    def set_duck_friends(self, enabled: bool) -> None:
        self._peer_enabled = bool(enabled)

    def _peer_settings(self) -> DuckSettings:
        depth = min(PEER_DEPTH_MAX, self._duck_settings.depth * PEER_DEPTH_RATIO)
        return DuckSettings(
            enabled=self._duck_settings.enabled,
            depth=depth,
            threshold=PEER_THRESHOLD,
            release=self._duck_settings.release,
        )

    def set_duck(
        self,
        enabled: bool | None = None,
        depth: float | None = None,
        threshold: float | None = None,
        release: float | None = None,
    ) -> DuckSettings:
        """Update the sidechain settings; safe while the worker is running."""
        current = self._duck_settings
        self._duck_settings = DuckSettings(
            enabled=current.enabled if enabled is None else bool(enabled),
            depth=current.depth if depth is None else max(0.0, min(1.0, float(depth))),
            threshold=(
                current.threshold
                if threshold is None
                else max(0.0, min(1.0, float(threshold)))
            ),
            release=(
                current.release
                if release is None
                else max(0.0, min(1.0, float(release)))
            ),
        )
        duck = self._duck
        if duck is not None:
            duck.configure(self._duck_settings)
        peer = self._peer_duck
        if peer is not None:
            peer.configure(self._peer_settings())
        return self._duck_settings

    # -- lifecycle --------------------------------------------------------
    def start(self, params: EngineParams) -> dict:
        previous = self._thread
        if (
            previous is not None
            and previous.is_alive()
            and (self._error or self._stop.is_set())
        ):
            # A failed or stopping worker can still own the audio endpoints
            # for a moment. Let it finish before a retry replaces it.
            previous.join(timeout=STOP_TIMEOUT_S)
        with self._lock:
            self._params = params
            self._music_gain = max(0.0, min(1.0, float(params.music_gain)))
            self._mic_gain = max(0.0, min(1.0, float(params.mic_gain)))
            self._mic_passthrough = bool(params.mic_passthrough)
            self._duck_settings = DuckSettings(
                enabled=bool(params.duck_enabled),
                depth=max(0.0, min(1.0, float(params.duck_depth))),
                threshold=max(0.0, min(1.0, float(params.duck_threshold))),
                release=max(0.0, min(1.0, float(params.duck_release))),
            )
            if self._duck is not None:
                self._duck.configure(self._duck_settings)
            if self._peer_duck is not None:
                self._peer_duck.configure(self._peer_settings())
            self._peer_pid = max(0, int(params.peer_pid))
            self._peer_enabled = bool(params.duck_friends)
            if self._thread is not None and self._thread.is_alive():
                return self.status()
            self._stop.clear()
            self._error = ""
            self._error_detail = ""
            self._level = 0.0
            self._xruns = 0
            self._starved = 0
            self._partial = 0
            self._tap_low = 1 << 30
            self._thread = threading.Thread(
                target=self._run, name="BeatLinkAudio", daemon=True
            )
            self._thread.start()
        return self.status()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            self._mic_stop.set()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=STOP_TIMEOUT_S)
        self._running = False
        self._peak_music = 0.0
        self._peak_mic = 0.0

    def set_music_on(self, enabled: bool) -> None:
        value = bool(enabled)
        if value and not self._music_on:
            self._error = ""
            self._error_detail = ""
        self._music_on = value

    def toggle_music(self) -> bool:
        self.set_music_on(not self._music_on)
        return self._music_on

    def status(self) -> dict:
        duck = self._duck
        peer = self._peer_duck
        gain = (duck.gain if duck is not None else 1.0) * (
            peer.gain if peer is not None else 1.0
        )
        voice = bool(duck.voice) if duck is not None else False
        if peer is not None and peer.voice:
            voice = True
        return {
            "running": self._running,
            "music_on": self._music_on,
            "peak_music": round(self._peak_music, 4),
            "peak_mic": round(self._peak_mic, 4),
            "rate": self._rate,
            "error": self._error,
            "error_detail": self._error_detail,
            "source": CAPTURE_MODE,
            "spotify_pid": self._spotify_pid,
            "tap": self._tap is not None,
            "peer": self._peer_tap is not None,
            "peer_pid": self._peer_pid,
            "duck_enabled": bool(self._duck_settings.enabled),
            "duck_friends": self._peer_enabled,
            "duck_gain": round(gain, 3),
            "duck_db": round(max(-80.0, 20.0 * math.log10(max(gain, 1e-4))), 1),
            "duck_self_gain": round(duck.gain if duck is not None else 1.0, 3),
            "duck_peer_gain": round(peer.gain if peer is not None else 1.0, 3),
            "duck_self_voice": bool(duck.voice) if duck is not None else False,
            "duck_peer_voice": bool(peer.voice) if peer is not None else False,
            "duck_level_db": round(duck.level_db if duck is not None else -70.0, 1),
            "duck_floor_db": round(duck.noise_db if duck is not None else -70.0, 1),
            "voice": voice,
            "mic_dead": self._mic_dead,
            "mic_passthrough": self._mic_passthrough,
            "xruns": self._xruns,
            "starved": self._starved,
            "partial": self._partial,
            "tap_low": self._tap_low,
        }

    # -- worker -----------------------------------------------------------
    def _fail(self, code: str, detail: str = "") -> None:
        self._error = code
        self._error_detail = detail
        self._running = False
        self._peak_music = 0.0
        self._peak_mic = 0.0
        self._mic_quiet_since = None
        self._mic_dead = False

    def _track_mic_health(self, has_mic: bool, peak: float) -> None:
        """Flag a selected microphone that streams digital silence.

        A muted capsule, an unplugged USB body or a stale endpoint all deliver
        exact zeros while the music path keeps working, which looks like the
        app is fine and the caller is broken. Callers get told instead.
        """
        if not has_mic or not self._mic_passthrough:
            self._mic_quiet_since = None
            self._mic_dead = False
            return
        if peak > MIC_DEAD_PEAK:
            if self._mic_dead:
                logging.info("Microphone %r is back", self._params.mic)
            self._mic_quiet_since = None
            self._mic_dead = False
            return
        now = time.perf_counter()
        if self._mic_quiet_since is None:
            self._mic_quiet_since = now
        elif not self._mic_dead and now - self._mic_quiet_since >= MIC_DEAD_HOLD_S:
            self._mic_dead = True
            logging.warning(
                "Microphone %r sends no audio (%.0f dBFS for %.0f s); passthrough is silent",
                self._params.mic,
                20.0 * np.log10(max(peak, 1e-9)),
                MIC_DEAD_HOLD_S,
            )

    def _open_streams(self, stack: ExitStack, loopback, mic, cable, rate: int):
        recorder = None
        if loopback is not None:
            recorder = stack.enter_context(loopback.recorder(samplerate=rate, channels=2))
        mic_recorder = None
        if mic is not None:
            mic_recorder = stack.enter_context(mic.recorder(samplerate=rate, channels=1))
        chunk = max(1, rate * CHUNK_MS // 1000)
        player = stack.enter_context(
            cable.player(
                samplerate=rate,
                channels=2,
                blocksize=chunk * RENDER_BUFFER_BLOCKS,
            )
        )
        return recorder, mic_recorder, player

    def _start_tap(self) -> bool:
        """Create and start the process loopback; worker thread only."""
        pid = self._spotify_pid
        if not pid or ProcessAudioCapture is None:
            return False

        blocks: queue.Queue[np.ndarray] = queue.Queue(maxsize=TAP_QUEUE_MAX)
        channel_count = {"value": 2}

        def on_data(pcm: bytes, _frames: int) -> None:
            try:
                samples = np.frombuffer(pcm, dtype=np.float32)
                channels = channel_count["value"]
                if samples.size < channels:
                    return
                usable = samples[: samples.size - (samples.size % channels)]
                block = np.array(usable.reshape(-1, channels), dtype=np.float32, copy=True)
                if channels == 1:
                    block = np.repeat(block, 2, axis=1)
                elif channels > 2:
                    block = block[:, :2]
                np.nan_to_num(block, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
            except Exception:
                return
            try:
                blocks.put_nowait(block)
            except queue.Full:
                try:
                    blocks.get_nowait()
                except queue.Empty:
                    pass
                try:
                    blocks.put_nowait(block)
                except queue.Full:
                    pass

        tap = None
        try:
            tap = ProcessAudioCapture(pid, on_data=on_data)
            try:
                channel_count["value"] = max(1, int(tap.format.get("channels", 2) or 2))
            except Exception:
                channel_count["value"] = 2
            backend = getattr(tap, "_backend", None)
            native = getattr(backend, "_native", None)
            if native is not None:
                is_specific = getattr(native, "is_process_specific", None)
                if callable(is_specific) and not is_specific():
                    detail = ""
                    get_error = getattr(native, "get_last_error", None)
                    if callable(get_error):
                        try:
                            detail = str(get_error() or "")
                        except Exception:
                            detail = ""
                    raise RuntimeError(
                        detail or "process loopback unavailable; system fallback refused"
                    )
            tap.start()
        except Exception as exc:
            if tap is not None:
                try:
                    tap.close()
                except Exception:
                    pass
            self._tap = None
            self._tap_queue = None
            self._tap_carry = _empty_block()
            self._tap_last = None
            self._tap_hold = 0
            self._music_on = False
            self._error = "spotify_capture_failed"
            self._error_detail = f"PID {pid}: {exc}"
            return False

        self._tap = tap
        self._tap_queue = blocks
        self._tap_carry = _empty_block()
        self._error = ""
        self._error_detail = ""
        return True

    def _stop_tap(self) -> None:
        """Stop the process loopback; worker thread only."""
        tap = self._tap
        self._tap = None
        self._tap_queue = None
        self._tap_carry = _empty_block()
        self._tap_last = None
        self._tap_hold = 0
        if tap is not None:
            try:
                tap.close()
            except Exception:
                pass

    def _sync_peer(self) -> None:
        """Start or stop the Discord sidechain as the call state changes."""
        want = (
            self._music_on
            and self._peer_enabled
            and self._peer_pid > 0
            and self._duck_settings.enabled
        )
        if not want:
            if self._peer_tap is not None:
                self._stop_peer_tap()
            return
        if self._peer_tap is not None and self._peer_tap.pid != self._peer_pid:
            self._stop_peer_tap()
        if self._peer_tap is None:
            self._start_peer_tap()

    def _start_peer_tap(self) -> bool:
        pid = self._peer_pid
        if not pid or ProcessAudioCapture is None:
            return False

        blocks: queue.Queue[np.ndarray] = queue.Queue(maxsize=PEER_QUEUE_MAX)
        channel_count = {"value": 2}

        def on_data(pcm: bytes, _frames: int) -> None:
            try:
                samples = np.frombuffer(pcm, dtype=np.float32)
                channels = channel_count["value"]
                if samples.size < channels:
                    return
                usable = samples[: samples.size - (samples.size % channels)]
                block = np.array(usable.reshape(-1, channels), dtype=np.float32, copy=True)
                if channels == 1:
                    block = np.repeat(block, 2, axis=1)
                elif channels > 2:
                    block = block[:, :2]
                np.nan_to_num(block, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
            except Exception:
                return
            try:
                blocks.put_nowait(block)
            except queue.Full:
                try:
                    blocks.get_nowait()
                except queue.Empty:
                    pass
                try:
                    blocks.put_nowait(block)
                except queue.Full:
                    pass

        tap = None
        try:
            tap = ProcessAudioCapture(pid, on_data=on_data)
            try:
                channel_count["value"] = max(1, int(tap.format.get("channels", 2) or 2))
            except Exception:
                channel_count["value"] = 2
            tap.start()
        except Exception as exc:
            if tap is not None:
                try:
                    tap.close()
                except Exception:
                    pass
            logging.info("Discord sidechain unavailable (pid %s): %s", pid, exc)
            self._peer_pid = 0
            return False

        self._peer_tap = tap
        self._peer_queue = blocks
        logging.info("Discord sidechain attached, pid=%s", pid)
        return True

    def _stop_peer_tap(self) -> None:
        tap = self._peer_tap
        self._peer_tap = None
        self._peer_queue = None
        if tap is not None:
            try:
                tap.close()
            except Exception:
                pass

    def _read_peer(self) -> np.ndarray | None:
        blocks = self._peer_queue
        if blocks is None:
            return None
        latest = None
        while True:
            try:
                latest = blocks.get_nowait()
            except queue.Empty:
                break
        if latest is None:
            return None
        mono = np.asarray(latest, dtype=np.float64).mean(axis=1)
        return np.nan_to_num(mono, nan=0.0, posinf=0.0, neginf=0.0)

    def _sync_tap(self) -> None:
        """Keep the process loopback aligned with the toggle and the PID."""
        if self._music_on:
            if self._spotify_pid <= 0:
                self._stop_tap()
                self._music_on = False
                self._error = "spotify_missing"
                self._error_detail = "Spotify.exe is not running"
                return
            if self._tap is not None and self._tap.pid != self._spotify_pid:
                self._stop_tap()
            if self._tap is None:
                self._start_tap()
                self._prefill_tap()
        # Off is handled after the music gate reaches silence in _run, so the
        # ProcTap close join cannot stall the render mid-fade.

    def _prefill_tap(self) -> None:
        """Wait until the music queue holds a few blocks before mixing.

        The tap delivers 10 ms blocks in real time. Starting the mix on an
        empty queue means the first scheduling hiccup repeats the last block,
        which is heard as a stutter; a quarter second of lead removes it.
        """
        blocks = self._tap_queue
        if blocks is None:
            return
        deadline = time.perf_counter() + TAP_PREFILL_TIMEOUT_S
        while (
            time.perf_counter() < deadline
            and blocks.qsize() < TAP_PREFILL_BLOCKS
            and self._music_on
            and not self._stop.is_set()
        ):
            time.sleep(0.004)

    def _read_tap(self, frames: int, rate: int) -> np.ndarray:
        blocks = self._tap_queue
        if blocks is None:
            return np.zeros((frames, 2), dtype=np.float64)
        backlog = blocks.qsize()
        if backlog < self._tap_low:
            self._tap_low = backlog
        if backlog > TAP_QUEUE_HIGH:
            # Rare clock-drift resync. Chopping at 80 ms was audible; the queue
            # now rides ~320 ms and only trims when it exceeds a full second.
            for _ in range(backlog - TAP_QUEUE_TARGET):
                try:
                    blocks.get_nowait()
                except queue.Empty:
                    break

        needed = frames if rate == TAP_RATE else int(round(frames * TAP_RATE / rate))
        needed = max(1, needed)
        parts: list[np.ndarray] = []
        have = 0
        if self._tap_carry.shape[0]:
            parts.append(self._tap_carry)
            have = int(self._tap_carry.shape[0])
            self._tap_carry = _empty_block()
        while have < needed:
            try:
                block = blocks.get_nowait()
            except queue.Empty:
                break
            parts.append(block)
            have += int(block.shape[0])

        if not parts:
            return self._hold_tap(frames)

        data = np.concatenate(parts, axis=0) if len(parts) > 1 else parts[0]
        if data.shape[0] < needed:
            self._partial += 1
            pad = np.zeros((needed - data.shape[0], 2), dtype=np.float32)
            data = np.vstack((data, pad))
        head = data[:needed]
        rest = data[needed:]
        if rest.size:
            self._tap_carry = np.asarray(rest, dtype=np.float32)
        else:
            self._tap_carry = _empty_block()

        if rate != TAP_RATE:
            from scipy import signal

            head = signal.resample_poly(head, rate, TAP_RATE, axis=0)
            if head.shape[0] < frames:
                pad = np.zeros((frames - head.shape[0], 2), dtype=head.dtype)
                head = np.vstack((head, pad))
            elif head.shape[0] > frames:
                head = head[:frames]

        result = np.asarray(head, dtype=np.float64)
        result = np.nan_to_num(result, nan=0.0, posinf=0.0, neginf=0.0)
        self._tap_last = result.copy()
        self._tap_hold = 0
        return result

    def _hold_tap(self, frames: int) -> np.ndarray:
        """Bridge a starved tap instead of dropping a hole into the song.

        A zero-filled gap is heard as a click; repeating the last block with a
        fast fade is not. Long stalls still decay to silence by design.
        """
        last = self._tap_last
        if last is None or last.shape[0] == 0:
            return np.zeros((frames, 2), dtype=np.float64)
        self._tap_hold += 1
        self._starved += 1
        if self._tap_hold > TAP_HOLD_BLOCKS:
            return np.zeros((frames, 2), dtype=np.float64)
        reps = max(1, int(np.ceil(frames / float(last.shape[0]))))
        tiled = np.tile(last, (reps, 1))[:frames]
        return tiled * (TAP_HOLD_DECAY ** self._tap_hold)

    def _mic_loop(self, recorder, chunk: int) -> None:
        """Capture the microphone off the render thread.

        ``record`` blocks for a whole block; running it inside the mix loop
        halves the achievable block rate and makes the music stutter.
        """
        _boost_current_thread()
        while not self._mic_stop.is_set():
            try:
                block = recorder.record(chunk)
            except Exception as exc:
                if not self._mic_stop.is_set():
                    logging.warning("Microphone capture stopped: %s", exc)
                return
            buffer = self._mic_queue
            if buffer is None:
                return
            try:
                buffer.put_nowait(np.asarray(block))
            except queue.Full:
                try:
                    buffer.get_nowait()
                except queue.Empty:
                    pass
                try:
                    buffer.put_nowait(np.asarray(block))
                except queue.Full:
                    pass

    def _pop_mic(self, chunk: int) -> np.ndarray | None:
        buffer = self._mic_queue
        if buffer is None:
            return None
        parts: list[np.ndarray] = []
        have = 0
        while have < chunk:
            try:
                block = buffer.get_nowait()
            except queue.Empty:
                break
            parts.append(block)
            have += int(block.shape[0])
        if not parts:
            return None
        return np.concatenate(parts, axis=0) if len(parts) > 1 else parts[0]

    def _run(self) -> None:
        _boost_current_thread()
        params = self._params
        cable = find_cable()
        if cable is None:
            self._fail("cable_missing", "VB-Cable render endpoint not found")
            return

        mic = find_microphone(params.mic) if params.mic else None
        loopback = None
        if CAPTURE_MODE == CAPTURE_SYSTEM:
            speaker = find_speaker(params.output)
            if speaker is None:
                self._fail("device_missing", "No output device available to capture")
                return
            try:
                loopback = sc.get_microphone(str(speaker.name), include_loopback=True)
            except Exception as exc:
                self._fail(
                    "device_missing", f"Loopback unavailable for {speaker.name}: {exc}"
                )
                return

        opened = None
        errors: list[str] = []
        for rate in RATE_CANDIDATES:
            stack = ExitStack()
            try:
                recorder, mic_recorder, player = self._open_streams(
                    stack, loopback, mic, cable, rate
                )
                opened = (stack, recorder, mic_recorder, player, rate)
                break
            except Exception as exc:
                errors.append(f"{rate} Hz: {exc}")
                stack.close()
        if opened is None:
            self._fail("engine_failed", " | ".join(errors))
            return

        stack, recorder, mic_recorder, player, rate = opened
        chunk = max(1, rate * CHUNK_MS // 1000)
        chunk_seconds = chunk / float(rate)
        self._rate = rate
        self._duck = VoiceDuck(rate, self._duck_settings)
        self._peer_duck = VoiceDuck(rate, self._peer_settings())
        self._running = True
        self._error = ""
        self._error_detail = ""
        deadline = time.perf_counter()
        _begin_timer()
        self._mic_queue = (
            queue.Queue(maxsize=MIC_QUEUE_MAX) if mic_recorder is not None else None
        )
        self._mic_stop.clear()
        if mic_recorder is not None:
            self._mic_thread = threading.Thread(
                target=self._mic_loop,
                args=(mic_recorder, chunk),
                name="BeatLinkMic",
                daemon=True,
            )
            self._mic_thread.start()

        try:
            while not self._stop.is_set():
                if CAPTURE_MODE == CAPTURE_SPOTIFY:
                    self._sync_tap()
                    self._sync_peer()

                music_peak = 0.0
                if CAPTURE_MODE == CAPTURE_SPOTIFY:
                    if self._music_on:
                        block = self._read_tap(chunk, rate)
                        music_peak = float(np.max(np.abs(block))) if block.size else 0.0
                    else:
                        block = np.zeros((chunk, 2), dtype=np.float64)
                else:
                    block = _as_stereo(recorder.record(chunk), chunk)
                    music_peak = float(np.max(np.abs(block)))

                target = 1.0 if self._music_on else 0.0
                self._level += (target - self._level) * FADE_PER_CHUNK

                mic_peak = 0.0
                mic_block = None
                if mic_recorder is not None:
                    mic_raw = self._pop_mic(chunk)
                    if mic_raw is not None:
                        mic_raw = np.asarray(mic_raw, dtype=np.float64)
                        mic_raw = np.nan_to_num(
                            mic_raw, nan=0.0, posinf=0.0, neginf=0.0
                        )
                        if mic_raw.size:
                            mic_peak = float(np.max(np.abs(mic_raw)))
                        mic_block = _as_stereo(mic_raw, chunk)

                if (
                    self._duck is not None
                    and self._duck_settings.enabled
                    and self._mic_passthrough
                    and mic_block is not None
                ):
                    block = self._duck.process(block, mic_block)
                elif self._duck is not None:
                    block = self._duck.process(block, None)

                if (
                    self._peer_duck is not None
                    and self._duck_settings.enabled
                    and self._peer_enabled
                    and self._peer_tap is not None
                ):
                    peer = self._read_peer()
                    if peer is None:
                        peer = np.zeros(1, dtype=np.float64)
                    block = self._peer_duck.process(block, peer)
                elif self._peer_duck is not None:
                    block = self._peer_duck.process(block, None)

                self._track_mic_health(mic_block is not None, mic_peak)

                mixed = block * (self._level * self._music_gain)
                if (
                    CAPTURE_MODE == CAPTURE_SPOTIFY
                    and not self._music_on
                    and self._tap is not None
                    and self._level < 0.01
                ):
                    self._stop_tap()

                if mic_block is not None and self._mic_passthrough:
                    mixed = mixed + mic_block * (self._mic_gain * MIC_TRIM)

                np.clip(mixed, -1.0, 1.0, out=mixed)
                player.play(mixed)
                self._peak_music = music_peak
                self._peak_mic = mic_peak

                deadline += chunk_seconds
                remaining = deadline - time.perf_counter()
                if remaining > SLEEP_SLACK_S:
                    time.sleep(remaining - SLEEP_SLACK_S)
                    while time.perf_counter() < deadline:
                        pass
                elif remaining > 0.0:
                    while time.perf_counter() < deadline:
                        pass
                else:
                    if remaining < -chunk_seconds:
                        self._xruns += 1
                        deadline = time.perf_counter()
        except Exception as exc:
            self._fail("engine_failed", f"Stream error: {exc}")
        finally:
            self._stop_tap()
            self._stop_peer_tap()
            self._mic_stop.set()
            mic_thread = self._mic_thread
            self._mic_thread = None
            if mic_thread is not None and mic_thread.is_alive():
                mic_thread.join(timeout=STOP_TIMEOUT_S)
            self._mic_queue = None
            if self._duck is not None:
                self._duck.reset()
            if self._peer_duck is not None:
                self._peer_duck.reset()
            try:
                stack.close()
            except Exception:
                pass
            self._running = False
            self._peak_music = 0.0
            self._peak_mic = 0.0
            self._mic_quiet_since = None
            self._mic_dead = False
            _end_timer()
