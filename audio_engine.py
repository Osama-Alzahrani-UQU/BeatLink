"""Audio pipeline: Spotify process loopback (or desktop fallback) mixed with mic into VB-Cable.

Two capture paths:

* ``spotify`` — WASAPI per-process loopback through ProcTap. Only the Spotify
  process is captured, so Discord voices and system sounds never reach the
  cable. This is the default whenever ``proc-tap`` imports.
* ``system`` — classic desktop loopback through ``soundcard``. Used only when
  ProcTap is unavailable. It captures everything playing on the chosen output,
  including Discord, which is why it is a fallback and not a mode.

Threading model:

* ProcTap callbacks (or the desktop-loopback capture thread) push raw blocks
  into a bounded queue. They never touch the ring or the output device.
* The worker thread owns the music ring, the microphone reader and the cable
  player. It drains the capture queue into the ring, keeps about 130 ms queued
  in the 500 ms WASAPI buffer, and renders fixed 20 ms chunks only when the
  device has room. Writes are exact-frame writes; nothing is padded, trimmed
  or dropped on partial availability.
* A fractional resampler with +/-500 ppm trim absorbs the clock difference
  between the capture stream and the endpoint, so the ring stays near 350 ms
  and never needs a skip.

The tap is supervised and self-healing. A ProcTap stream can keep delivering
zero blocks after its native loopback stream dies, so liveness is measured from
non-zero audio, never from block count. A silent tap is replaced with a fresh
one built before the old is closed (make-before-break), which keeps the ring and
the render side running. Failed builds retry with backoff while the music gate
stays open; only sustained Spotify absence closes the gate.

The music gain is constant while ON AIR unless the optional
``duck_when_speaking`` setting is enabled. That duck is driven only by the
local microphone (never Discord peer audio) and lowers the music to
``DUCK_DEPTH``, never to silence.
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
from soundcard.mediafoundation import _ffi

try:
    from proctap import ProcessAudioCapture
except Exception:  # missing wheel or unsupported platform
    ProcessAudioCapture = None

# -- world values ---------------------------------------------------------
RATE_CANDIDATES = (48000, 44100)
TAP_RATE = 48000
CHUNK_MS = 20
MIC_TRIM = 0.85
MIC_DEAD_PEAK = 0.0015      # digital silence, not room noise
MIC_DEAD_HOLD_S = 3.0       # sustained silence before the UI calls it
FADE_PER_CHUNK = 0.50       # only the ON AIR gate uses this; never mid-song
SNAP_EPS = 0.002
MAX_GAIN = 2.0              # 0..200 % for music and mic
LIMITER_KNEE = 0.80         # linear below this, tanh soft knee up to 1.0
CABLE_HINTS = ("cable input", "voicemeeter input", "voicemeeter aux input")
STOP_TIMEOUT_S = 5.0

# -- music ring (all values in native capture frames / seconds) -----------
MUSIC_RING_S = 3.0          # ring capacity; drift correction keeps it near target
MUSIC_PREFILL_S = 0.30      # lead before the music gate opens
MUSIC_TARGET_S = 0.35       # PLL set point
MUSIC_BAND_S = 0.08         # level error that produces full trim
MUSIC_TRIM = 0.0005         # max ratio trim, 500 ppm = 0.05 % pitch
PREFILL_TIMEOUT_S = 2.0     # start with a partial lead if some audio is flowing
HOLD_CHUNKS = 10            # bridge a stopped capture instead of a hard hole
HOLD_DECAY = 0.80
CAP_QUEUE_MAX = 400         # blocks queued by the capture producer

# -- output device buffer -------------------------------------------------
DEVICE_BUFFER_MS = 500      # requested WASAPI shared buffer; headroom for stalls
DEVICE_LOW_RATIO = 0.10     # top up when padding falls to 10 % of the buffer
DEVICE_TARGET_RATIO = 0.26  # keep ~130 ms queued: 150 ms scheduling margin, low mic latency
CONTROL_TICK_S = 0.004      # idle poll while the device has plenty queued
MAX_FILL_CHUNKS = 32        # per-wakeup cap; 32 x 20 ms covers the whole buffer
MIC_QUEUE_MAX = 32          # 640 ms of 20 ms blocks; absorbs render bursts
BUFFER_MIN_UNSET = 1 << 30

# -- tap liveness and recovery -------------------------------------------
TAP_SIGNAL_FLOOR = 1e-4     # block peak that proves the capture stream carries audio
TAP_SILENT_UI_S = 1.2       # status reports the tap as silent after this
TAP_STALL_MIN_S = 3.0       # zero capture this long rebuilds the tap
TAP_STALL_MAX_S = 24.0      # cap for repeated rebuilds during a genuine pause
TAP_RETRY_MIN_S = 0.5       # first retry delay after a failed build
TAP_RETRY_MAX_S = 15.0      # cap for repeated build failures
TAP_RETRY_GROWTH = 2.0
SPOTIFY_GONE_S = 6.0        # PID 0 this long closes the gate (transients hold it)

# -- optional local-mic duck ---------------------------------------------
DUCK_DEPTH = 0.78           # music multiplier while the local mic speaks
DUCK_THRESHOLD = 0.018       # mic RMS that counts as speech
DUCK_ATTACK_S = 0.08
DUCK_RELEASE_S = 0.35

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
    music_gain: float = 1.0
    mic_gain: float = 0.8
    mic_passthrough: bool = False
    duck_when_speaking: bool = False


def clamp_gain(value: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    return max(0.0, min(MAX_GAIN, number))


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


def set_cable_endpoint_volume() -> bool:
    """Force the cable render endpoint to 100 % and unmuted, so nothing upstream lowers the mix."""
    comtypes = None
    initialized = False
    try:
        import comtypes
        from pycaw.constants import DEVICE_STATE, EDataFlow
        from pycaw.utils import AudioUtilities

        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            initialized = True
        except OSError:
            # The thread already owns an apartment (for example STA from the
            # comtypes import hook); COM is usable, just do not uninitialize it.
            initialized = False

        def _apply() -> bool:
            devices = AudioUtilities.GetAllDevices(
                data_flow=EDataFlow.eRender.value,
                device_state=DEVICE_STATE.ACTIVE.value,
            )
            for device in devices:
                name = (device.FriendlyName or "").lower()
                if not any(hint in name for hint in CABLE_HINTS):
                    continue
                volume = device.EndpointVolume
                volume.SetMasterVolumeLevelScalar(1.0, None)
                volume.SetMute(0, None)
                logging.info("Cable endpoint volume set to 100%%: %s", device.FriendlyName)
                return True
            logging.info("Cable endpoint not found for volume adjustment")
            return False

        # Release every COM wrapper inside _apply before CoUninitialize runs.
        return _apply()
    except Exception as exc:
        logging.info("Cable endpoint volume adjustment unavailable: %s", exc)
        return False
    finally:
        if initialized and comtypes is not None:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


def _boost_current_thread() -> None:
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), 1)  # ABOVE_NORMAL
    except Exception:
        pass


def _begin_timer() -> None:
    """1 ms scheduler resolution so control sleeps stay short."""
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


def _soft_limit(signal: np.ndarray) -> np.ndarray:
    """Transparent below the knee, smoothly bounded below 1.0 above it."""
    magnitude = np.abs(signal)
    mask = magnitude > LIMITER_KNEE
    if not bool(np.any(mask)):
        return signal
    out = np.array(signal, dtype=np.float64, copy=True)
    span = 1.0 - LIMITER_KNEE
    out[mask] = np.sign(signal[mask]) * (
        LIMITER_KNEE + span * np.tanh((magnitude[mask] - LIMITER_KNEE) / span)
    )
    return out


def _write_exact(player, data: np.ndarray) -> None:
    """Write exactly ``len(data)`` frames into the WASAPI render buffer.

    ``soundcard`` 0.4.3's ``_Player.play`` releases every currently available
    frame even when fewer samples were handed in, which injects uninitialized
    samples on a partially filled buffer. Writing the render buffer directly
    keeps every frame accounted for. The dependency is pinned to 0.4.3.
    """
    frames = int(data.shape[0])
    if frames <= 0:
        return
    block = np.ascontiguousarray(data, dtype=np.float32)
    if not block.flags.c_contiguous:
        block = block.copy()
    buffer = player._render_buffer(frames)
    ctypes.memmove(int(_ffi.cast("uintptr_t", buffer[0])), block.ctypes.data, block.nbytes)
    player._render_release(frames)


class _FrameRing:
    """Float32 stereo ring with a fractional read head; worker thread only."""

    def __init__(self, capacity: int, channels: int = 2) -> None:
        self._capacity = max(1, int(capacity))
        self._data = np.zeros((self._capacity, channels), dtype=np.float32)
        self._written = 0
        self._read = 0.0
        self._overflows = 0

    @property
    def level(self) -> float:
        return self._written - self._read

    @property
    def overflows(self) -> int:
        return self._overflows

    def clear(self) -> None:
        self._written = 0
        self._read = 0.0

    def push(self, block: np.ndarray) -> None:
        data = np.asarray(block, dtype=np.float32)
        if data.ndim == 1:
            data = data[:, None]
        if data.shape[1] == 1:
            data = np.repeat(data, 2, axis=1)
        elif data.shape[1] > 2:
            data = data[:, :2]
        if not np.all(np.isfinite(data)):
            data = np.nan_to_num(data, nan=0.0, posinf=0.0, neginf=0.0)
        frames = int(data.shape[0])
        if frames <= 0:
            return
        if frames > self._capacity:
            data = data[-self._capacity:]
            frames = self._capacity
        if self._written - self._read + frames > self._capacity:
            # The render side stalled long enough to fill the ring; skip the
            # oldest frames rather than overwrite unread audio.
            self._read = max(self._read, float(self._written + frames - self._capacity))
            self._overflows += 1
        start = self._written % self._capacity
        end = start + frames
        if end <= self._capacity:
            self._data[start:end] = data
        else:
            first = self._capacity - start
            self._data[start:] = data[:first]
            self._data[: end - self._capacity] = data[first:]
        self._written += frames

    def read(self, frames: int, ratio: float) -> np.ndarray | None:
        """Return ``frames`` resampled frames, or None when the ring is short."""
        if frames <= 0:
            return np.zeros((0, 2), dtype=np.float32)
        last_pos = self._read + (frames - 1) * ratio
        required = int(math.floor(last_pos)) + 2
        if required > self._written:
            return None
        positions = self._read + np.arange(frames, dtype=np.float64) * ratio
        base = np.floor(positions).astype(np.int64)
        frac = (positions - base).astype(np.float32)[:, None]
        a = self._data[base % self._capacity]
        b = self._data[(base + 1) % self._capacity]
        out = a + (b - a) * frac
        self._read += frames * ratio
        return out.astype(np.float32, copy=False)


class AudioEngine:
    """One worker thread owns the ring, the mix and the cable render stream."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._params = EngineParams()
        self._running = False
        self._music_on = False
        self._music_gain = 1.0
        self._mic_gain = 0.8
        self._mic_passthrough = False
        self._duck_enabled = False
        self._duck_level = 0.0
        self._level = 0.0
        self._peak_music = 0.0
        self._peak_mic = 0.0
        self._mic_quiet_since: float | None = None
        self._mic_dead = False
        self._xruns = 0
        self._starved = 0
        self._buffer_ms = 0
        self._buffer_min_ms = 0
        self._device_ms = 0
        self._device_min_ms = 0
        self._run_started = 0.0
        self._rate = 0
        self._out_rate = 0
        self._error = ""
        self._error_detail = ""
        self._spotify_pid = 0
        self._cable_volume_ok = False
        # capture side
        self._tap_lock = threading.Lock()
        self._tap_cond = threading.Condition(self._tap_lock)
        self._tap_supervisor: threading.Thread | None = None
        self._tap_stop_flag = False
        self._tap_want_token = 0
        self._tap_want_pid = 0
        self._tap_events: list[tuple] = []
        self._tap_requested_pid = 0
        self._tap_token = 0
        self._tap_active = False
        self._tap_last_audio_at = 0.0
        self._tap_retrying = False
        self._tap_rebuild_at = 0.0
        self._tap_stall_backoff = TAP_STALL_MIN_S
        self._tap_stall_announced = False
        self._tap_silent = False
        self._spotify_gone_since: float | None = None
        self._cap_queue: queue.Queue[np.ndarray] | None = None
        self._cap_stop = threading.Event()
        self._cap_thread: threading.Thread | None = None
        self._system_recorder = None
        # music flow state
        self._ring: _FrameRing | None = None
        self._native_rate = TAP_RATE
        self._flow_active = False
        self._waiting_music = False
        self._music_flow = False
        self._wait_started = 0.0
        self._music_last: np.ndarray | None = None
        self._music_hold = 0
        # mic side
        self._mic_queue: queue.Queue[np.ndarray] | None = None
        self._mic_stop = threading.Event()
        self._mic_thread: threading.Thread | None = None
        # output side
        self._pending_out = _empty_block()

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
        self._music_gain = clamp_gain(value)

    @property
    def mic_gain(self) -> float:
        return self._mic_gain

    @mic_gain.setter
    def mic_gain(self, value: float) -> None:
        self._mic_gain = clamp_gain(value)

    @property
    def mic_passthrough(self) -> bool:
        return self._mic_passthrough

    @mic_passthrough.setter
    def mic_passthrough(self, value: bool) -> None:
        self._mic_passthrough = bool(value)

    @property
    def duck_when_speaking(self) -> bool:
        return self._duck_enabled

    @duck_when_speaking.setter
    def duck_when_speaking(self, value: bool) -> None:
        enabled = bool(value)
        if not enabled:
            self._duck_level = 0.0
        self._duck_enabled = enabled

    def set_spotify_pid(self, pid: int) -> None:
        try:
            value = int(pid)
        except (TypeError, ValueError):
            value = 0
        self._spotify_pid = max(0, value)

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
            self._music_gain = clamp_gain(params.music_gain)
            self._mic_gain = clamp_gain(params.mic_gain)
            self._mic_passthrough = bool(params.mic_passthrough)
            self._duck_enabled = bool(params.duck_when_speaking)
            self._duck_level = 0.0
            self._tap_last_audio_at = 0.0
            self._tap_retrying = False
            self._tap_rebuild_at = 0.0
            self._tap_stall_backoff = TAP_STALL_MIN_S
            self._tap_stall_announced = False
            self._tap_silent = False
            self._spotify_gone_since = None
            if self._thread is not None and self._thread.is_alive():
                return self.status()
            self._stop.clear()
            self._error = ""
            self._error_detail = ""
            self._level = 0.0
            self._peak_music = 0.0
            self._peak_mic = 0.0
            self._xruns = 0
            self._starved = 0
            self._buffer_ms = 0
            self._buffer_min_ms = 0
            self._device_ms = 0
            self._device_min_ms = 0
            self._pending_out = _empty_block()
            self._thread = threading.Thread(
                target=self._run, name="BeatLinkAudio", daemon=True
            )
            self._thread.start()
        return self.status()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            self._mic_stop.set()
            self._cap_stop.set()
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
            self._tap_last_audio_at = time.perf_counter()
            self._tap_rebuild_at = 0.0
            self._tap_stall_backoff = TAP_STALL_MIN_S
            self._tap_stall_announced = False
            self._spotify_gone_since = None
        self._music_on = value

    def toggle_music(self) -> bool:
        self.set_music_on(not self._music_on)
        return self._music_on

    def status(self) -> dict:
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
            "tap": self._tap_active,
            "tap_silent": self._tap_silent,
            "tap_retrying": self._tap_retrying,
            "tap_silent_s": round(self._tap_silent_s(), 1),
            "duck_when_speaking": self._duck_enabled,
            "ducking": self._duck_enabled and self._duck_level > 0.5,
            "mic_dead": self._mic_dead,
            "mic_passthrough": self._mic_passthrough,
            "xruns": self._xruns,
            "starved": self._starved,
            "buffer_ms": self._buffer_ms,
            "buffer_min_ms": (
                0 if self._buffer_min_ms == BUFFER_MIN_UNSET else self._buffer_min_ms
            ),
            "device_ms": self._device_ms,
            "device_min_ms": self._device_min_ms,
            "cable_volume": self._cable_volume_ok,
        }

    # -- error and health -------------------------------------------------
    def _fail(self, code: str, detail: str = "") -> None:
        self._error = code
        self._error_detail = detail
        self._running = False
        self._peak_music = 0.0
        self._peak_mic = 0.0
        self._mic_quiet_since = None
        self._mic_dead = False
        self._tap_active = False
        self._tap_retrying = False
        self._tap_silent = False
        self._tap_last_audio_at = 0.0
        self._spotify_gone_since = None
        self._duck_level = 0.0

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

    # -- capture ----------------------------------------------------------
    @staticmethod
    def _enqueue(queue_obj: queue.Queue[np.ndarray], block: np.ndarray) -> None:
        try:
            queue_obj.put_nowait(block)
        except queue.Full:
            try:
                queue_obj.get_nowait()
            except queue.Empty:
                pass
            try:
                queue_obj.put_nowait(block)
            except queue.Full:
                pass

    def _tap_supervisor_loop(self) -> None:
        """Own the ProcTap lifecycle off the render thread.

        Constructing ``ProcessAudioCapture`` takes roughly 0.7 s on Windows.
        Doing that on the worker thread drains the cable buffer and freezes
        microphone passthrough, so a dedicated supervisor creates, rotates and
        closes the tap while the render loop keeps mixing.

        Rotation is make-before-break: the replacement is started and accepted
        before the previous stream is closed, so a rebuild never leaves the
        engine without a queue. A failed build keeps the previous tap and is
        retried with exponential backoff; the music gate is never touched.
        """
        _boost_current_thread()
        current_tap = None
        current_blocks: queue.Queue[np.ndarray] | None = None
        current_token = -1
        current_pid = 0
        retry_at = 0.0
        retry_delay = TAP_RETRY_MIN_S
        retry_key: tuple[int, int] | None = None

        def close_current() -> None:
            nonlocal current_tap, current_blocks
            if current_tap is not None:
                try:
                    current_tap.close()
                except Exception:
                    pass
            current_tap = None
            current_blocks = None

        try:
            while True:
                with self._tap_cond:
                    if self._tap_stop_flag:
                        break
                    want_token = self._tap_want_token
                    want_pid = self._tap_want_pid

                if want_pid <= 0 or ProcessAudioCapture is None:
                    if current_tap is not None:
                        close_current()
                        current_token = -1
                        current_pid = 0
                        logging.info("Spotify tap closed")
                    retry_at = 0.0
                    retry_delay = TAP_RETRY_MIN_S
                    retry_key = None
                    with self._tap_cond:
                        self._tap_cond.wait(0.2)
                    continue

                need_build = (
                    current_tap is None
                    or want_token != current_token
                    or want_pid != current_pid
                )
                if not need_build:
                    with self._tap_cond:
                        self._tap_cond.wait(0.25)
                    continue

                key = (want_token, want_pid)
                if key != retry_key:
                    retry_key = key
                    retry_at = 0.0
                now = time.perf_counter()
                if now < retry_at:
                    with self._tap_cond:
                        self._tap_cond.wait(min(0.2, retry_at - now))
                    continue

                build_started = now
                blocks: queue.Queue[np.ndarray] = queue.Queue(maxsize=CAP_QUEUE_MAX)
                channel_count = {"value": 2}

                def on_data(
                    pcm: bytes,
                    _frames: int,
                    _blocks: queue.Queue[np.ndarray] = blocks,
                    _channels: dict[str, int] = channel_count,
                ) -> None:
                    try:
                        samples = np.frombuffer(pcm, dtype=np.float32)
                        channels = _channels["value"]
                        if samples.size < channels:
                            return
                        usable = samples[: samples.size - (samples.size % channels)]
                        block = np.array(
                            usable.reshape(-1, channels), dtype=np.float32, copy=True
                        )
                        if channels == 1:
                            block = np.repeat(block, 2, axis=1)
                        elif channels > 2:
                            block = block[:, :2]
                        np.nan_to_num(block, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
                    except Exception:
                        return
                    self._enqueue(_blocks, block)

                tap = None
                try:
                    tap = ProcessAudioCapture(want_pid, on_data=on_data)
                    try:
                        channel_count["value"] = max(
                            1, int(tap.format.get("channels", 2) or 2)
                        )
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
                                detail
                                or "process loopback unavailable; system fallback refused"
                            )
                    tap.start()
                except Exception as exc:
                    if tap is not None:
                        try:
                            tap.close()
                        except Exception:
                            pass
                    logging.warning(
                        "Spotify tap build failed (pid=%d, %.2f s): %s",
                        want_pid,
                        time.perf_counter() - build_started,
                        exc,
                    )
                    retry_at = time.perf_counter() + retry_delay
                    retry_delay = min(
                        TAP_RETRY_MAX_S,
                        max(TAP_RETRY_MIN_S, retry_delay * TAP_RETRY_GROWTH),
                    )
                    with self._tap_cond:
                        still_current = (
                            not self._tap_stop_flag
                            and self._tap_want_token == want_token
                            and self._tap_want_pid == want_pid
                        )
                        if still_current:
                            self._tap_events.append(
                                (
                                    "failed",
                                    want_token,
                                    want_pid,
                                    str(exc),
                                    current_tap is not None,
                                )
                            )
                            self._tap_cond.notify_all()
                    continue

                with self._tap_cond:
                    still_current = (
                        not self._tap_stop_flag
                        and self._tap_want_token == want_token
                        and self._tap_want_pid == want_pid
                    )
                if not still_current:
                    try:
                        tap.close()
                    except Exception:
                        pass
                    continue

                previous = current_tap
                current_tap = tap
                current_blocks = blocks
                current_token = want_token
                current_pid = want_pid
                retry_at = 0.0
                retry_delay = TAP_RETRY_MIN_S
                if previous is not None:
                    try:
                        previous.close()
                    except Exception:
                        pass
                with self._tap_cond:
                    if not self._tap_stop_flag:
                        self._tap_events.append(
                            (
                                "started",
                                want_token,
                                want_pid,
                                blocks,
                                previous is not None,
                            )
                        )
                        self._tap_cond.notify_all()
                logging.info(
                    "Spotify tap %s pid=%d in %.2f s",
                    "rebuilt" if previous is not None else "started",
                    want_pid,
                    time.perf_counter() - build_started,
                )
        finally:
            close_current()

    def _reset_tap_supervisor(self) -> None:
        with self._tap_cond:
            self._tap_want_token = 0
            self._tap_want_pid = 0
            self._tap_stop_flag = False
            self._tap_events.clear()
        self._tap_requested_pid = 0
        self._tap_token = 0
        self._tap_active = False
        self._tap_retrying = False
        self._tap_silent = False
        self._tap_last_audio_at = 0.0
        self._tap_rebuild_at = 0.0
        self._tap_stall_backoff = TAP_STALL_MIN_S
        self._tap_stall_announced = False
        self._tap_supervisor = threading.Thread(
            target=self._tap_supervisor_loop, name="BeatLinkTap", daemon=True
        )
        self._tap_supervisor.start()

    def _shutdown_tap_supervisor(self) -> None:
        with self._tap_cond:
            self._tap_stop_flag = True
            self._tap_want_pid = 0
            self._tap_cond.notify_all()
        thread = self._tap_supervisor
        self._tap_supervisor = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=STOP_TIMEOUT_S)
        with self._tap_cond:
            self._tap_events.clear()
        self._tap_active = False
        self._tap_retrying = False
        self._tap_silent = False
        self._tap_stall_announced = False
        self._tap_last_audio_at = 0.0

    def _set_tap_desired(self, pid: int) -> int:
        with self._tap_cond:
            self._tap_want_token += 1
            self._tap_want_pid = int(pid)
            token = self._tap_want_token
            self._tap_cond.notify_all()
        return token

    def _poll_tap_events(self) -> None:
        """Apply supervisor results on the worker thread; worker thread only."""
        with self._tap_cond:
            events = self._tap_events
            self._tap_events = []
        for event in events:
            kind = event[0]
            token = event[1]
            if token != self._tap_token:
                # A stop, restart or shutdown was requested after this result.
                continue
            if kind == "started":
                pid = int(event[2])
                blocks = event[3]
                rebuilt = bool(event[4]) if len(event) > 4 else False
                if not (self._music_on and pid == self._spotify_pid):
                    # Music was switched off or Spotify restarted while the tap
                    # was being constructed; release it instead of leaving an
                    # orphaned capture stream that no render path reads.
                    self._arm_flow(None, TAP_RATE, active=False)
                    self._tap_requested_pid = 0
                    self._tap_token = self._set_tap_desired(0)
                    self._tap_active = False
                    self._tap_retrying = False
                    continue
                if self._flow_active:
                    # Make-before-break rotation: keep the ring and the prefill
                    # state, swap only the source queue.
                    self._cap_queue = blocks
                else:
                    self._arm_flow(blocks, TAP_RATE, active=True)
                self._tap_active = True
                self._tap_retrying = False
                if not rebuilt:
                    self._tap_last_audio_at = time.perf_counter()
                    self._tap_rebuild_at = 0.0
                    self._tap_stall_backoff = TAP_STALL_MIN_S
                    self._tap_stall_announced = False
                if self._error in ("spotify_capture_failed", "spotify_missing"):
                    self._error = ""
                    self._error_detail = ""
            elif kind == "failed":
                pid = int(event[2])
                detail = event[3]
                had_current = bool(event[4]) if len(event) > 4 else False
                self._tap_retrying = True
                if had_current:
                    logging.warning(
                        "Spotify tap rotation failed; keeping the current stream: %s",
                        detail,
                    )
                else:
                    self._tap_active = False
                    if self._music_on:
                        self._error = "spotify_capture_failed"
                        self._error_detail = f"PID {pid}: {detail}"
                        logging.warning(
                            "Spotify capture unavailable (pid=%d); retrying: %s",
                            pid,
                            detail,
                        )

    def _system_loop(self, recorder, chunk: int) -> None:
        """Desktop-loopback fallback capture thread."""
        _boost_current_thread()
        while not self._cap_stop.is_set():
            try:
                block = recorder.record(chunk)
            except Exception as exc:
                if not self._cap_stop.is_set():
                    logging.warning("Desktop capture stopped: %s", exc)
                    self._error = "engine_failed"
                    self._error_detail = f"Capture error: {exc}"
                    self._music_on = False
                return
            data = _as_stereo(block, chunk).astype(np.float32)
            buffer = self._cap_queue
            if buffer is not None:
                self._enqueue(buffer, data)

    # -- music flow state -------------------------------------------------
    def _arm_flow(
        self,
        queue_obj: queue.Queue[np.ndarray] | None,
        native_rate: int,
        active: bool,
    ) -> None:
        self._cap_queue = queue_obj
        self._native_rate = int(native_rate) if native_rate else TAP_RATE
        self._flow_active = bool(active)
        self._waiting_music = bool(active)
        self._music_flow = False
        self._music_last = None
        self._music_hold = 0
        self._level = 0.0
        self._buffer_ms = 0
        self._buffer_min_ms = BUFFER_MIN_UNSET
        if active:
            self._ring = _FrameRing(int(self._native_rate * MUSIC_RING_S))
            self._wait_started = time.perf_counter()
        else:
            self._ring = None

    def _service_capture(self) -> None:
        """Advance the capture/prefill state machine once per control tick."""
        if CAPTURE_MODE == CAPTURE_SPOTIFY:
            self._poll_tap_events()
            if self._music_on:
                now = time.perf_counter()
                pid = self._spotify_pid
                if pid <= 0:
                    # A failed process snapshot or a restarting Spotify looks
                    # like pid 0 for a moment. Hold the gate through short
                    # absences; only sustained absence closes it.
                    if self._spotify_gone_since is None:
                        self._spotify_gone_since = now
                    gone_for = now - self._spotify_gone_since
                    if gone_for >= SPOTIFY_GONE_S:
                        if self._flow_active:
                            self._arm_flow(None, TAP_RATE, active=False)
                        if self._tap_requested_pid != 0:
                            self._tap_requested_pid = 0
                            self._tap_token = self._set_tap_desired(0)
                        self._tap_active = False
                        self._tap_retrying = False
                        self._tap_silent = False
                        self._music_on = False
                        self._error = "spotify_missing"
                        self._error_detail = "Spotify.exe is not running"
                        logging.warning(
                            "Spotify absent for %.1f s; music gate closed", gone_for
                        )
                        return
                else:
                    if self._spotify_gone_since is not None:
                        logging.info("Spotify is back (pid=%d)", pid)
                        self._spotify_gone_since = None
                    if self._tap_requested_pid != pid:
                        # Keep the ring and the current queue attached while the
                        # supervisor builds the replacement (make-before-break).
                        logging.info("Spotify capture requested for pid %d", pid)
                        self._tap_requested_pid = pid
                        self._tap_token = self._set_tap_desired(pid)
                    if self._flow_active and self._tap_active:
                        silent = now - self._tap_last_audio_at
                        self._tap_silent = silent >= TAP_SILENT_UI_S
                        if silent >= TAP_STALL_MIN_S:
                            if now >= self._tap_rebuild_at:
                                if not self._tap_stall_announced:
                                    self._tap_stall_announced = True
                                    logging.warning(
                                        "Spotify tap silent for %.1f s; rebuilding",
                                        silent,
                                    )
                                self._tap_token = self._set_tap_desired(
                                    self._tap_requested_pid or pid
                                )
                                self._tap_rebuild_at = now + self._tap_stall_backoff
                                self._tap_stall_backoff = min(
                                    TAP_STALL_MAX_S,
                                    self._tap_stall_backoff * TAP_RETRY_GROWTH,
                                )
                    else:
                        self._tap_silent = False
            elif self._flow_active and self._level < 0.01:
                self._arm_flow(None, TAP_RATE, active=False)
                self._tap_requested_pid = 0
                self._tap_token = self._set_tap_desired(0)
                self._tap_active = False
                self._tap_silent = False
        else:
            # System fallback: the capture thread runs for the engine lifetime.
            # A fresh queue on every arm discards whatever accumulated while off.
            if self._music_on:
                if not self._flow_active:
                    fresh: queue.Queue[np.ndarray] = queue.Queue(maxsize=CAP_QUEUE_MAX)
                    self._arm_flow(fresh, self._out_rate, active=True)
            elif self._flow_active and self._level < 0.01:
                self._arm_flow(self._cap_queue, self._out_rate, active=False)

        self._drain_capture()
        self._check_prefill()

    def _tap_silent_s(self) -> float:
        """Seconds since the tap last delivered non-zero audio."""
        if self._tap_last_audio_at <= 0.0 or not self._tap_active:
            return 0.0
        return max(0.0, time.perf_counter() - self._tap_last_audio_at)

    def _drain_capture(self) -> None:
        buffer = self._cap_queue
        ring = self._ring
        if buffer is None or ring is None or not self._flow_active:
            return
        for _ in range(128):
            try:
                block = buffer.get_nowait()
            except queue.Empty:
                break
            if block.size and float(np.max(np.abs(block))) > TAP_SIGNAL_FLOOR:
                if self._tap_stall_announced:
                    logging.info("Spotify capture audio is back")
                self._tap_last_audio_at = time.perf_counter()
                self._tap_stall_announced = False
                self._tap_rebuild_at = 0.0
                self._tap_stall_backoff = TAP_STALL_MIN_S
            ring.push(block)

    def _check_prefill(self) -> None:
        if not self._flow_active or not self._waiting_music or self._ring is None:
            return
        level = self._ring.level
        prefill = self._native_rate * MUSIC_PREFILL_S
        elapsed = time.perf_counter() - self._wait_started
        if level >= prefill or (level > 0 and elapsed >= PREFILL_TIMEOUT_S):
            self._waiting_music = False
            self._music_flow = True

    # -- mixing -----------------------------------------------------------
    def _hold_music(self, frames: int) -> np.ndarray:
        """Bridge a capture stall instead of dropping a hole into the song."""
        last = self._music_last
        if last is None or last.shape[0] == 0:
            return np.zeros((frames, 2), dtype=np.float32)
        self._music_hold += 1
        if self._music_hold > HOLD_CHUNKS:
            return np.zeros((frames, 2), dtype=np.float32)
        reps = max(1, int(math.ceil(frames / float(last.shape[0]))))
        tiled = np.tile(last, (reps, 1))[:frames]
        return (tiled * (HOLD_DECAY ** self._music_hold)).astype(np.float32)

    def _read_music(self, frames: int, base_ratio: float) -> np.ndarray:
        ring = self._ring
        if ring is None:
            return np.zeros((frames, 2), dtype=np.float32)
        level = ring.level
        target = self._native_rate * MUSIC_TARGET_S
        band = max(1.0, self._native_rate * MUSIC_BAND_S)
        error = (level - target) / band
        trim = max(-MUSIC_TRIM, min(MUSIC_TRIM, error * MUSIC_TRIM))
        ratio = base_ratio * (1.0 + trim)

        millis = int(level * 1000.0 / max(1, self._native_rate))
        self._buffer_ms = millis
        if millis < self._buffer_min_ms:
            self._buffer_min_ms = millis

        data = ring.read(frames, ratio)
        if data is None:
            self._starved += 1
            return self._hold_music(frames)
        self._music_last = np.array(data, dtype=np.float32, copy=True)
        self._music_hold = 0
        return data

    def _update_duck(self, rms: float, frames: int, rate: int) -> float:
        """Return the music multiplier for the optional local-mic duck.

        Only the local microphone drives this envelope. Discord peer audio
        never reaches this path. The depth is fixed and shallow, so the song
        stays audible while the user speaks.
        """
        if not self._duck_enabled:
            self._duck_level = 0.0
            return 1.0
        target = 1.0 if rms >= DUCK_THRESHOLD else 0.0
        tau = DUCK_ATTACK_S if target > self._duck_level else DUCK_RELEASE_S
        chunk_s = frames / float(rate) if rate > 0 else CHUNK_MS / 1000.0
        coeff = 1.0 - math.exp(-chunk_s / max(tau, 1e-3))
        self._duck_level += (target - self._duck_level) * coeff
        if self._duck_level < 1e-3:
            self._duck_level = 0.0
        elif self._duck_level > 0.999:
            self._duck_level = 1.0
        return 1.0 - (1.0 - DUCK_DEPTH) * self._duck_level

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

    def _render_chunk(self, frames: int, rate: int) -> np.ndarray:
        music = np.zeros((frames, 2), dtype=np.float32)
        music_peak = 0.0
        if self._music_flow and self._ring is not None:
            base_ratio = (
                self._native_rate / float(rate) if self._native_rate else 1.0
            )
            music = self._read_music(frames, base_ratio)
            if music.size:
                music_peak = float(np.max(np.abs(music)))

        target = 1.0 if (self._music_on and self._music_flow) else 0.0
        self._level += (target - self._level) * FADE_PER_CHUNK
        if abs(target - self._level) <= SNAP_EPS:
            self._level = target

        mic_peak = 0.0
        mic_rms = 0.0
        mic_block = None
        mic_raw = self._pop_mic(frames)
        if mic_raw is not None and mic_raw.size:
            mic_peak = float(np.max(np.abs(mic_raw)))
            mic_rms = float(
                np.sqrt(np.mean(np.square(mic_raw.astype(np.float64))))
            )
            mic_block = _as_stereo(mic_raw, frames)
        self._track_mic_health(mic_block is not None, mic_peak)
        duck_gain = self._update_duck(mic_rms, frames, rate)

        mixed = music.astype(np.float64) * (
            self._level * self._music_gain * duck_gain
        )
        if self._mic_passthrough and mic_block is not None:
            mixed = mixed + mic_block * (self._mic_gain * MIC_TRIM)
        mixed = _soft_limit(mixed)
        self._peak_music = music_peak
        self._peak_mic = mic_peak
        return mixed.astype(np.float32)

    # -- worker -----------------------------------------------------------
    def _open_streams(self, stack: ExitStack, loopback, mic, cable, rate: int):
        recorder = None
        if loopback is not None:
            recorder = stack.enter_context(loopback.recorder(samplerate=rate, channels=2))
        mic_recorder = None
        if mic is not None:
            mic_recorder = stack.enter_context(mic.recorder(samplerate=rate, channels=1))
        device_frames = max(1, rate * DEVICE_BUFFER_MS // 1000)
        player = stack.enter_context(
            cable.player(samplerate=rate, channels=2, blocksize=device_frames)
        )
        return recorder, mic_recorder, player

    def _mic_loop(self, recorder, chunk: int) -> None:
        """Capture the microphone off the render thread."""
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
            self._enqueue(buffer, np.array(block, dtype=np.float32, copy=True))

    def _run(self) -> None:
        _boost_current_thread()
        params = self._params
        cable = find_cable()
        if cable is None:
            self._fail("cable_missing", "VB-Cable render endpoint not found")
            return

        self._cable_volume_ok = set_cable_endpoint_volume()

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
        self._rate = rate
        self._out_rate = rate
        self._running = True
        self._error = ""
        self._error_detail = ""
        self._level = 0.0
        self._pending_out = _empty_block()
        self._ring = None
        self._flow_active = False
        self._waiting_music = False
        self._music_flow = False
        self._cap_queue = None
        self._native_rate = TAP_RATE if CAPTURE_MODE == CAPTURE_SPOTIFY else rate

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

        if CAPTURE_MODE == CAPTURE_SYSTEM and recorder is not None:
            self._cap_queue = queue.Queue(maxsize=CAP_QUEUE_MAX)
            self._cap_stop.clear()
            self._system_recorder = recorder
            self._cap_thread = threading.Thread(
                target=self._system_loop,
                args=(recorder, chunk),
                name="BeatLinkCapture",
                daemon=True,
            )
            self._cap_thread.start()

        capacity = int(player.buffersize)
        low_water = int(capacity * DEVICE_LOW_RATIO)
        target_water = int(capacity * DEVICE_TARGET_RATIO)
        self._device_min_ms = capacity * 1000 // rate
        self._run_started = time.perf_counter()

        # Prime the device with silence so playback starts with a full cushion
        # before the first real mix chunk arrives.
        prime = np.zeros((chunk, 2), dtype=np.float32)
        padding = int(player.currentpadding)
        guard = 0
        while padding < target_water and guard < MAX_FILL_CHUNKS:
            room = capacity - padding
            take = min(chunk, room)
            if take <= 0:
                break
            _write_exact(player, prime[:take])
            padding += take
            guard += 1

        if CAPTURE_MODE == CAPTURE_SPOTIFY:
            self._reset_tap_supervisor()

        prev_padding = padding
        try:
            while not self._stop.is_set():
                self._service_capture()
                padding = int(player.currentpadding)
                self._device_ms = padding * 1000 // rate
                if self._device_ms < self._device_min_ms:
                    self._device_min_ms = self._device_ms
                if padding <= 0 and prev_padding > 0:
                    self._xruns += 1
                    logging.warning(
                        "Cable buffer underrun: padding 0 after %d frames, %.2f s into the run",
                        prev_padding,
                        time.perf_counter() - self._run_started,
                    )
                prev_padding = padding

                filled = 0
                while padding < target_water and filled < MAX_FILL_CHUNKS:
                    if self._pending_out.shape[0]:
                        block = self._pending_out
                    else:
                        block = self._render_chunk(chunk, rate)
                        if block.shape[0] < chunk:
                            pad = np.zeros((chunk - block.shape[0], 2), dtype=np.float32)
                            block = np.vstack((block, pad))
                    room = capacity - padding
                    if room <= 0:
                        break
                    take = min(int(block.shape[0]), room)
                    _write_exact(player, block[:take])
                    padding += take
                    filled += 1
                    if take < block.shape[0]:
                        self._pending_out = np.array(block[take:], dtype=np.float32)
                    else:
                        self._pending_out = _empty_block()

                # The inner loop filled back to the target (or the device is
                # full); wait briefly so the device drains before the next poll.
                time.sleep(CONTROL_TICK_S)
        except Exception as exc:
            self._fail("engine_failed", f"Stream error: {exc}")
        finally:
            self._shutdown_tap_supervisor()
            self._cap_stop.set()
            cap_thread = self._cap_thread
            self._cap_thread = None
            if cap_thread is not None and cap_thread.is_alive():
                cap_thread.join(timeout=STOP_TIMEOUT_S)
            self._system_recorder = None
            self._cap_queue = None
            self._mic_stop.set()
            mic_thread = self._mic_thread
            self._mic_thread = None
            if mic_thread is not None and mic_thread.is_alive():
                mic_thread.join(timeout=STOP_TIMEOUT_S)
            self._mic_queue = None
            try:
                stack.close()
            except Exception:
                pass
            self._running = False
            self._peak_music = 0.0
            self._peak_mic = 0.0
            self._mic_quiet_since = None
            self._mic_dead = False
            self._spotify_gone_since = None
            self._duck_level = 0.0
            self._ring = None
            _end_timer()
