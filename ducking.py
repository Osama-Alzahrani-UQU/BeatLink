"""Voice-activated music ducking for BeatLink.

The microphone is the sidechain: while the speaker talks, the music is
attenuated by a configurable amount, then brought back after a short hold and
a slow release. The gain is smoothed per block and ramped per sample, so there
is no zipper noise and no pumping between words.

World values live here, not in the render loop.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

import numpy as np

ATTACK_S = 0.022          # music falls this fast once voice is detected
HOLD_S = 0.350            # voice gaps shorter than this keep the duck engaged
RELEASE_MIN_S = 0.220     # slowest return
RELEASE_MAX_S = 0.900     # fastest return
THRESHOLD_FLOOR_DB = -50.0
THRESHOLD_CEIL_DB = -22.0
KNEE_DB = 6.0             # voice range above threshold for a full duck
DEPTH_MAX_DB = 12.0       # music never drops out; it sits in the background
DEPTH_FLOOR_GAIN = 0.25   # hard floor, -12 dB, even at depth 1.0
LEVEL_FLOOR_DB = -70.0
LEVEL_ATTACK_S = 0.010    # detector follows onsets instantly
LEVEL_RELEASE_S = 0.120   # detector decays slowly so syllables read as one phrase
DETECT_HP_HZ = 120.0      # sidechain high-pass: rumble and bass do not duck
NOISE_MARGIN_DB = 6.0     # voice must clear the room floor by this much
NOISE_HISTORY = 300       # 6 s of block levels for the minimum-statistics floor
NOISE_PERCENTILE = 5      # the quietest 5% is the room, speech is the rest
NOISE_CAP_DB = 6.0        # floor never rises above threshold + this
NOISE_TICK = 10           # refresh the estimate every 200 ms
SNAP_EPS = 5e-4


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


@dataclass
class DuckSettings:
    """Normalised 0..1 controls; the DSP maps them to real units."""

    enabled: bool = True
    depth: float = 0.8        # 0..1  ->  0..12 dB of attenuation
    threshold: float = 0.4    # 0..1  ->  -50..-22 dBFS voice threshold
    release: float = 0.4      # 0..1  ->  0.90..0.22 s return time (higher = faster)


class VoiceDuck:
    """Stateful sidechain ducker; one instance per render rate."""

    def __init__(self, rate: int, settings: DuckSettings | None = None) -> None:
        self._rate = max(8000, int(rate))
        self._settings = settings or DuckSettings()
        self._gain = 1.0
        self._hold = 0
        self._voice = False
        self._level_db = LEVEL_FLOOR_DB
        self._env_db = LEVEL_FLOOR_DB
        self._noise_db = LEVEL_FLOOR_DB
        self._levels: deque[float] = deque(maxlen=NOISE_HISTORY)
        self._noise_tick = 0
        rc = 1.0 / (2.0 * math.pi * DETECT_HP_HZ)
        dt = 1.0 / self._rate
        self._hp_a = rc / (rc + dt)
        self._hp_x1 = 0.0
        self._hp_y1 = 0.0
        self._apply_settings()

    # -- state ------------------------------------------------------------
    @property
    def gain(self) -> float:
        return self._gain

    @property
    def gain_db(self) -> float:
        return max(-80.0, 20.0 * math.log10(max(self._gain, 1e-4)))

    @property
    def voice(self) -> bool:
        return self._voice

    @property
    def level_db(self) -> float:
        return self._level_db

    @property
    def noise_db(self) -> float:
        return self._noise_db

    @property
    def settings(self) -> DuckSettings:
        return self._settings

    def configure(self, settings: DuckSettings) -> None:
        self._settings = settings
        self._apply_settings()

    def reset(self) -> None:
        self._gain = 1.0
        self._hold = 0
        self._voice = False
        self._env_db = LEVEL_FLOOR_DB
        self._noise_db = LEVEL_FLOOR_DB
        self._levels.clear()
        self._noise_tick = 0
        self._hp_x1 = 0.0
        self._hp_y1 = 0.0

    def _apply_settings(self) -> None:
        s = self._settings
        self._threshold_db = (
            THRESHOLD_FLOOR_DB
            + (THRESHOLD_CEIL_DB - THRESHOLD_FLOOR_DB) * _clamp(s.threshold)
        )
        depth_db = DEPTH_MAX_DB * _clamp(s.depth)
        self._depth_gain = math.pow(10.0, -depth_db / 20.0)
        self._release_s = RELEASE_MAX_S - (
            RELEASE_MAX_S - RELEASE_MIN_S
        ) * _clamp(s.release)

    # -- DSP --------------------------------------------------------------
    def process(self, music: np.ndarray, mic: np.ndarray | None) -> np.ndarray:
        """Return ``music`` attenuated by the current voice envelope."""
        frames = int(music.shape[0]) if music.ndim else 0
        if frames <= 0:
            return music

        block_s = frames / float(self._rate)
        previous = self._gain

        if self._settings.enabled and mic is not None and mic.size:
            mono = np.asarray(mic, dtype=np.float64)
            if mono.ndim > 1:
                mono = mono.mean(axis=1)
            mono = np.nan_to_num(mono, nan=0.0, posinf=0.0, neginf=0.0)
            if mono.size:
                y = self._hp_a * (self._hp_y1 + mono - self._hp_x1)
                self._hp_x1 = float(mono[-1])
                self._hp_y1 = float(y[-1])
                mono = y
            rms = float(np.sqrt(np.mean(np.square(mono)))) if mono.size else 0.0
            level_db = 20.0 * math.log10(max(rms, 1e-7))
            self._level_db = max(LEVEL_FLOOR_DB, level_db)

            # Minimum statistics over the last six seconds: the quiet fifth of
            # the blocks is the room, the rest is voice. A fan, hum or open
            # speaker never holds the music down, and a long monologue cannot
            # raise the estimate because the cap sits just above the threshold.
            cap_db = self._threshold_db + NOISE_CAP_DB
            if self._noise_db <= LEVEL_FLOOR_DB + 0.5:
                self._noise_db = min(level_db, cap_db)
            self._levels.append(level_db)
            self._noise_tick += 1
            if self._noise_tick >= NOISE_TICK and len(self._levels) >= NOISE_TICK:
                self._noise_tick = 0
                hist = np.fromiter(self._levels, dtype=np.float64, count=len(self._levels))
                self._noise_db = min(
                    float(np.percentile(hist, NOISE_PERCENTILE)), cap_db
                )
            gate_db = max(self._threshold_db, self._noise_db + NOISE_MARGIN_DB)
            gated_db = level_db if level_db >= gate_db else LEVEL_FLOOR_DB

            # Follow onsets fast and decay slowly: a sentence is one envelope,
            # not twenty separate ducks that make the music wobble.
            if gated_db > self._env_db:
                k = 1.0 - math.exp(-block_s / LEVEL_ATTACK_S)
            else:
                k = 1.0 - math.exp(-block_s / LEVEL_RELEASE_S)
            self._env_db += (gated_db - self._env_db) * k

            x = _clamp((self._env_db - self._threshold_db) / KNEE_DB)
            duck = x * x * (3.0 - 2.0 * x)  # smoothstep, soft knee
            target = 1.0 - (1.0 - self._depth_gain) * duck
            self._voice = duck > 0.04

            hold_blocks = max(1, int(round(HOLD_S / block_s)))

            if self._voice:
                self._hold = hold_blocks

            # Linear travel over the full duck range: the music returns in the
            # time the release slider promises, not an exponential tail that
            # leaves it slightly buried for seconds.
            span = max(1e-6, 1.0 - self._depth_gain)
            fall_step = span * block_s / max(ATTACK_S, 1e-4)
            rise_step = span * block_s / max(self._release_s, 1e-4)

            if target < previous:
                self._gain = max(target, previous - fall_step)
            elif self._hold > 0:
                self._hold -= 1
                self._gain = previous
            else:
                self._gain = min(target, previous + rise_step)
        else:
            span = max(1e-6, 1.0 - self._depth_gain)
            self._gain = min(1.0, previous + span * block_s / max(self._release_s, 1e-4))
            self._voice = False

        self._gain = _clamp(self._gain, DEPTH_FLOOR_GAIN, 1.0)
        if self._gain > 1.0 - SNAP_EPS:
            self._gain = 1.0
        gain = self._gain
        if frames == 1:
            return music * gain
        ramp = np.linspace(previous, gain, frames, dtype=np.float64)
        return music * ramp[:, None]
