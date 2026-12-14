# BeatLink

Share the Spotify song you are playing with friends in a Discord call, mixed with your own microphone, through the free VB-Cable virtual audio device. One button starts and stops the music. Your friends hear the song and your voice, and they do not hear themselves.

BeatLink captures the Spotify desktop process directly with WASAPI process loopback, so Discord voice, game audio, notifications and other apps never leak into the share. There is no Spotify login, no Web API key and no browser extension.

## Screenshots

<p align="center">
  <img src="docs/screenshots/01-main.png" width="330" alt="BeatLink ready to share">
  <img src="docs/screenshots/02-live.png" width="330" alt="BeatLink ON AIR">
</p>

<p align="center"><em>Left: ready, Spotify detected, VB-Cable found. Right: ON AIR in music-only mode (Mic passthrough off).</em></p>

<p align="center">
  <img src="docs/screenshots/03-setup.png" width="330" alt="VB-Cable setup guide">
</p>

<p align="center"><em>The built-in setup guide covers the five steps from driver install to Discord input.</em></p>

## How it works

```text
Spotify ─┐
         ├─ BeatLink (mix + smart ducking) ──► CABLE Input ──► Discord ──► friends
Mic ─────┘
```

1. BeatLink finds the Spotify process tree and opens a WASAPI process loopback on it through [ProcTap](https://github.com/m96-chan/ProcTap). Only Spotify audio enters the pipeline.
2. The microphone is captured separately and mixed in. Mic passthrough can be turned off when you only want to share the song.
3. The mix is written to `CABLE Input`, the playback side of VB-Cable.
4. Discord reads `CABLE Output`, the recording side of the same cable. Your friends hear the song and your voice. Discord never hears its own output, so there is no echo.

The music runs through a gate controlled by the big button. The microphone path stays open while BeatLink is running if Mic passthrough is enabled; pressing Stop closes the music only.

If `proc-tap` cannot be imported, BeatLink falls back to desktop loopback through `soundcard`. That path captures everything playing on the selected output device, including Discord, so it is a compatibility fallback rather than the normal mode.

## Features

- **One-button sharing** — Start sharing / Stop sharing, with a clear ON AIR state.
- **Isolated Spotify capture** — process loopback, not desktop loopback. No Discord echo and no game audio in the cable.
- **Microphone passthrough** — add your voice to the same cable, with an independent level.
- **Smart ducking under your voice** — the song drops while you speak and returns smoothly. Depth 0–12 dB, 350 ms hold, 120 Hz detector high-pass, automatic room-noise floor.
- **Smart ducking under friends' voices** — an independent Discord sidechain lowers the song by about half of the configured depth while friends speak or share their screen.
- **Device pickers** — choose any output and microphone, or leave both on `Automatic (System)`.
- **Cable detection** — reports whether VB-Cable is installed and offers a setup guide.
- **Always on top** — pin the compact frameless window over the game or Discord.
- **Local settings** — JSON config, no account, no telemetry, no network calls of its own.

## Requirements

| Component | Requirement |
|---|---|
| OS | Windows 10 20H1 or newer, or Windows 11 (x64) |
| Python | 3.12, with `py` available on `PATH` |
| WebView2 | Microsoft Edge WebView2 Runtime (preinstalled on Windows 11; free download for Windows 10) |
| Virtual cable | [VB-Cable](https://vb-audio.com/Cable/) by VB-Audio, free |
| Music app | Spotify desktop app (the web player is not supported) |
| Voice app | Discord desktop app |
| Audio | Headphones recommended when Mic passthrough is on |

Python packages are pinned in `requirements.txt` and installed automatically by `run.bat`:

```text
pywebview==5.3.2
soundcard==0.4.3
numpy==2.1.3
proc-tap==1.1.1
scipy==1.18.1
```

## Install VB-Cable

1. Download the cable from [vb-audio.com/Cable](https://vb-audio.com/Cable/).
2. Extract the archive.
3. Right-click `VBCABLE_Setup_x64.exe` and choose **Run as administrator**.
4. Install the driver and reboot if the installer asks.
5. Leave your normal speakers as the Windows default playback device. BeatLink writes to `CABLE Input` by name.

## Quick start

1. Install VB-Cable as described above.
2. Clone or download this repository.
3. Double-click `run.bat`. On the first run it creates `.venv`, installs the pinned packages and opens BeatLink.
4. In Discord, open **User Settings → Voice & Video**:
   - **Input Device:** `CABLE Output (VB-Audio Virtual Cable)`
   - **Output Device:** your headphones or speakers
   - **Noise Suppression (Krisp):** off
   - **Echo Cancellation:** off
   - **Automatic Gain Control:** off
   - **Input Volume:** 100%
5. In BeatLink, choose your microphone or keep `Automatic (System)`. Set Music and Mic levels.
6. Open Spotify and play a song. BeatLink shows the current track.
7. Press the big button. It turns to **ON AIR** and the song reaches Discord. Press it again to stop the music.

Do not select your physical microphone as the Discord input. Discord must listen to `CABLE Output`; otherwise the song never reaches the call.

## Using BeatLink

### Devices

- **Microphone** — the mic mixed into the cable. `Automatic (System)` follows the current Windows default and does not save a machine-specific device name.
- **Output device to capture** — only shown in the desktop-loopback fallback. Process capture does not depend on Spotify's output device.
- **VB-Cable row** — green when `CABLE Input` exists. **Setup** opens the built-in guide.
- **Refresh** — re-enumerates endpoints after plugging in a device.

### Audio levels

- **Music** — Spotify gain inside the mix. Default 90%.
- **Mic** — microphone gain inside the mix. Default 80%.
- **Mic passthrough** — off shares music only. On adds your voice. The switch is independent of the music gate.

### Smart ducking

| Control | Default | Range | Behaviour |
|---|---|---|---|
| Duck music when speaking | on | on/off | Master switch for both sidechains |
| Duck depth | 10 dB displayed (9.6 dB actual) | 0–12 dB | Maximum attenuation; the song stays audible |
| Mic sensitivity | 60% | 0–100% | Higher detects quieter speech |
| Return speed | 40% (0.63 s) | 0.22–0.90 s | Higher brings the music back faster |
| Duck under friends' voices | on | on/off | Discord sidechain, about half of the configured depth (max 6 dB) |

The self sidechain needs **Mic passthrough** on, because it uses the same microphone signal. Friends ducking works on its own while the music is live.

The detector ignores bass and rumble below 120 Hz, holds for 350 ms between words, and estimates the room noise floor from the quietest 5% of the last six seconds. A fan, hum or open speaker does not hold the music down. Speech over a loud room still ducks correctly.

## Discord checklist

- Input device is `CABLE Output`, not the physical microphone.
- Output device is your headphones.
- Noise Suppression, Echo Cancellation and Automatic Gain Control are off, otherwise Discord will process the song.
- Use headphones when Mic passthrough is on; otherwise the microphone can hear the speakers and duck the song against itself.
- If friends hear an echo of their own voices, check that BeatLink is in Spotify capture mode, not the desktop fallback.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `VB-Cable is not installed` | Install VB-Cable as administrator, reboot, press Refresh. |
| Friends hear nothing | Discord input must be `CABLE Output`; Spotify must be playing; the button must be ON AIR; check the Windows volume mixer for BeatLink and Spotify. |
| Friends hear themselves | Discord input is probably the physical mic or the desktop fallback is active. Set input to `CABLE Output` and disable Discord processing. |
| `The microphone is sending no audio` | Check the mic mute switch, Windows microphone privacy, and the selected device. Try another microphone. The warning only appears while ON AIR. |
| `Spotify is not open` | Start the Spotify desktop app (not the web player) and press the button again. |
| Spotify is open but no track appears | Start playback once. BeatLink reads the track from the Spotify window title. |
| Crackling or dropouts | Set Spotify, Discord and the cable to 48 kHz in Windows Sound settings. Close applications that hold the endpoint exclusively. |
| App does not open | Confirm Python 3.12 and WebView2 are installed, run `run.bat` from the project folder, then read `beatlink.log`. |
| Settings look wrong | Close BeatLink and delete `config.json`; the next start uses defaults. |
| Duplicate BeatLink windows | Close all `pythonw.exe` processes running `app.py`, then start `run.bat` again. |

The log is written to `beatlink.log` in the project folder. It contains process IDs and device names from your machine, so it is excluded from git.

## Project layout

```text
BeatLink/
├─ app.py               pywebview API, config, lifecycle, engine start/stop
├─ audio_engine.py      process/desktop capture, mic mix, render loop, status
├─ ducking.py           voice detector and ducking DSP
├─ spotify.py           Spotify/Discord process discovery and track title
├─ config.py            JSON settings store with defaults
├─ list_devices.py      endpoint diagnostic (speakers, mics, cable)
├─ run.bat              venv bootstrap and launcher
├─ requirements.txt     pinned Python dependencies
├─ ui/
│  ├─ index.html        window markup
│  ├─ style.css         dark frameless theme
│  └─ app.js            UI state and pywebview bridge
├─ docs/screenshots/    README screenshots
├─ config.example.json  default settings, no device names
└─ README.md
```

## Configuration

BeatLink writes `config.json` next to `app.py` when a setting changes. The file is optional and excluded from git; `config.example.json` documents the defaults.

| Key | Default | Meaning |
|---|---|---|
| `output` | `""` | Output device; empty means system default. Used by the desktop fallback. |
| `mic` | `""` | Microphone; empty means system default. |
| `music_gain` | `0.9` | Spotify gain, 0–1. |
| `mic_gain` | `0.8` | Microphone gain, 0–1. |
| `mic_passthrough` | `true` | Mix the microphone into the cable. |
| `duck_enabled` | `true` | Master ducking switch. |
| `duck_depth` | `0.8` | 0–1, mapped to 0–12 dB. |
| `duck_threshold` | `0.4` | 0–1, mapped to −50…−22 dBFS voice threshold. |
| `duck_release` | `0.4` | 0–1, mapped to 0.90…0.22 s return time. |
| `duck_friends` | `true` | Discord sidechain. |
| `on_top` | `false` | Always-on-top window. |

Device names are intentionally empty by default, so a fresh clone stays portable and no hardware identity is stored in the repository.

## Development notes

- Run from a terminal with the virtual environment: `.venv\Scripts\python.exe app.py`.
- Set `BEATLINK_DEBUG=1` to start pywebview with developer tools enabled.
- `python list_devices.py` prints every speaker, capture endpoint and the detected cable.
- `audio_engine.py` keeps the ProcTap callback non-blocking: it only pushes 10 ms blocks into a bounded queue; the worker thread mixes and renders.
- The UI polls status through the pywebview bridge; the engine snapshots per block and validates each device before opening a stream.

## Privacy

- No Spotify account, OAuth flow, API key or client secret.
- No analytics or telemetry. BeatLink makes no network requests of its own.
- Audio stays on the machine and is routed to the local VB-Cable device.
- `config.json` and `beatlink.log` stay in the project folder and are gitignored.

## License

MIT. See [LICENSE](LICENSE).

VB-Cable is a product of VB-Audio. Spotify and Discord are trademarks of their respective owners. BeatLink is not affiliated with any of them.
