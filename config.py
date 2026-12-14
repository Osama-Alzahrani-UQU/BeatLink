"""JSON-backed settings store for BeatLink."""
from __future__ import annotations

import json
import math
import os
import tempfile
from typing import Any

MAX_GAIN = 2.0
GAIN_KEYS = frozenset({"music_gain", "mic_gain"})

DEFAULTS: dict[str, Any] = {
    "output": "",
    "mic": "",
    "music_gain": 1.0,
    "mic_gain": 0.8,
    "mic_passthrough": True,
    "duck_when_speaking": False,
    "on_top": False,
}


class ConfigStore:
    """Small atomic JSON store; invalid or missing files fall back to defaults."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._data = dict(DEFAULTS)
        self.load()

    def load(self) -> None:
        try:
            # utf-8-sig accepts a BOM added by Windows editors and PowerShell.
            with open(self.path, "r", encoding="utf-8-sig") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for key, default in DEFAULTS.items():
            value = raw.get(key, default)
            if isinstance(default, bool):
                self._data[key] = bool(value)
            elif isinstance(default, float):
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    self._data[key] = default
                    continue
                if not math.isfinite(number):
                    self._data[key] = default
                    continue
                upper = MAX_GAIN if key in GAIN_KEYS else 1.0
                self._data[key] = max(0.0, min(upper, number))
            else:
                self._data[key] = value if isinstance(value, str) else default

    def save(self) -> None:
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".beatlink-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value
        self.save()

    def update(self, values: dict[str, Any]) -> None:
        self._data.update(values)
        self.save()

    def snapshot(self) -> dict[str, Any]:
        return dict(self._data)
