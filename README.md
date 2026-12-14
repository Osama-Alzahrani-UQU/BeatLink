# BeatLink

Share the Spotify song you are playing with friends in a Discord call, mixed with your own microphone, through the free VB-Cable virtual audio device. One button starts and stops the music. Your friends hear the song and your voice, and they do not hear themselves.

BeatLink captures the Spotify desktop process directly with WASAPI process loopback, so Discord voice, game audio, notifications and other apps never leak into the share. There is no Spotify login, no Web API key and no browser extension.

## Screenshots

<p align="center">
  <img src="docs/screenshots/01-main.png" width="330" alt="BeatLink ready to share">
  <img src="docs/screenshots/02-live.png" width="330" alt="BeatLink ON AIR">
</p>

<p align="center"><em>Left: ready, VB-Cable found. Right: ON AIR with Mic passthrough off (music-only).</em></p>

<p align="center">
  <img src="docs/screenshots/03-setup.png" width="330" alt="VB-Cable setup guide">
</p>

<p align="center"><em>The built-in setup guide covers the five steps from driver install to Discord input.</em></p>

## How it works

```text
Spotify ─┐
         ├─ BeatLink (mix + soft limiter) ──► CABLE Input ──► Discord ──► friends
Mic ─────┘
```

1. BeatLink finds the Spotify process tree and opens a WASAPI process loopback on it through [ProcTap](https://github.com/m96-chan/ProcTap). Only Spotify audio enters the pipeline.
2. The microphone is captured separately and mixed in. Mic passthrough can be turned off when you only want to share the song.
3. The mix is written to `CABLE Input`, the playback side of VB-Cable.
4. Discord reads `CABLE Output`, the recording side of the same cable. Your friends hear the song and your voice. Discord never hears its own output, so there is no echo.

The music runs through a gate controlled by the big button. The microphone path stays open while BeatLink is running if Mic passthrough is enabled; pressing Stop closes the music only.

The music level never changes on its own unless **Duck music while I speak** is enabled. That switch uses the local microphone only: Discord voices, call audio and system sounds never lower the song, and the duck is shallow (about -2 dB), so the music stays audible. Capture runs through a 3 s ring buffer with an adaptive resampler, and the cable stream is written in exact blocks from a 500 ms WASAPI buffer, so the song stays continuous even when Windows schedules the app late. BeatLink also forces the `CABLE Input` endpoint to 100% and unmuted at start, so nothing upstream attenuates the mix.

Discord pauses Spotify after roughly 30 seconds of continuous voice transmission while Spotify is playing. BeatLink transmits continuously by design, so that timer always trips. BeatLink never controls playback: it does not press play, pause, skip or stop. It captures the song whenever Spotify is playing and goes silent when Spotify is paused. The pause itself comes from Discord; the fixes are Push-to-Talk, a higher voice-activity threshold, or disconnecting Spotify under Discord **User Settings > Connections**.

The process loopback is supervised. A ProcTap stream can keep returning zero blocks after its native stream dies, so liveness is measured from non-zero audio rather than block count. A silent tap is rebuilt with exponential backoff while the music gate stays open, and the replacement is started before the old stream is closed. A failed build retries; it does not switch the app off. Only six seconds of genuine Spotify absence closes the gate.

If `proc-tap` cannot be imported, BeatLink falls back to desktop loopback through `soundcard`. That path captures everything playing on the selected output device, including Discord, so it is a compatibility fallback rather than the normal mode.

## Features

- **One-button sharing** — Start sharing / Stop sharing, with a clear ON AIR state.
- **Isolated Spotify capture** — process loopback, not desktop loopback. No Discord echo and no game audio in the cable.
- **Microphone passthrough** — add your voice to the same cable, with an independent level.
- **Hot levels, no hard clipping** — music and mic run from 0% to 200%; anything above 100% passes through a soft limiter instead of clipping.
- **Constant music level by default** — no ducking, no sidechain and no level pumping while you or your friends speak. An optional switch lowers the song slightly for your own microphone only; the music never goes silent.
- **Self-healing Spotify capture** — a silent or dead process loopback is rebuilt with backoff while the music gate stays open.
- **Playback-safe** — BeatLink never presses play, pause, skip or stop. It only carries the audio while Spotify is playing; Discord's own auto-pause is left to Discord settings.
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
pycaw==20260927
comtypes==1.5.0
psutil==7.2.2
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

- **Music** — Spotify gain inside the mix. Default 100%, range 0–200%.
- **Mic** — microphone gain inside the mix. Default 80%, range 0–200%.
- **Mic passthrough** - off shares music only. On adds your voice. The switch is independent of the music gate.
- **Duck music while I speak** — off by default. On lowers the song to 78% while your own microphone is above the speech threshold, with an 80 ms attack and a 350 ms release. It never reaches silence, and Discord peer audio cannot trigger it.

Levels above 100% are boosted and then softly limited, so a quiet track can be raised without hard clipping the cable. Below the limiter knee the signal is untouched. The `CABLE Input` endpoint volume is set to 100% and unmuted when the engine starts; Discord input volume should also stay at 100%.

## Discord checklist

- Input device is `CABLE Output`, not the physical microphone.
- Output device is your headphones.
- Noise Suppression, Echo Cancellation and Automatic Gain Control are off, otherwise Discord will process the song.
- Input Volume is 100%.
- Use headphones when Mic passthrough is on; otherwise open speakers can feed back into the microphone.
- If friends hear an echo of their own voices, check that BeatLink is in Spotify capture mode, not the desktop fallback.
- Discord may pause Spotify after about 30 s of continuous mic transmission. BeatLink never presses play or pause; enable Push-to-Talk or disconnect Spotify under Discord **User Settings > Connections** if the song should keep playing through long calls.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `VB-Cable is not installed` | Install VB-Cable as administrator, reboot, press Refresh. |
| Friends hear nothing | Discord input must be `CABLE Output`; Spotify must be playing; the button must be ON AIR; check the Windows volume mixer for BeatLink and Spotify. |
| Friends hear themselves | Discord input is probably the physical mic or the desktop fallback is active. Set input to `CABLE Output` and disable Discord processing. |
| `The microphone is sending no audio` | Check the mic mute switch, Windows microphone privacy, and the selected device. Try another microphone. The warning only appears while ON AIR. |
| `Spotify is not open` | Start the Spotify desktop app (not the web player) and press the button again. |
| Spotify is open but no track appears | Start playback once. BeatLink reads the track from the Spotify window title. |
| Song goes quiet or stops by itself | Discord pauses Spotify during long voice transmission, and BeatLink does not control playback. Remove Spotify in Discord **User Settings > Connections** or use Push-to-Talk. Check `beatlink.log` for `Spotify tap` or `music gate closed` lines to rule out capture failure. |
| Song is quiet for friends | Set the Windows volume mixer for BeatLink and Spotify to 100%, `CABLE Input` to 100%, and Discord Input Volume to 100%. BeatLink also sets the cable endpoint to 100% on start. |
| Crackling or dropouts | Set Spotify, Discord and the cable to 48 kHz in Windows Sound settings. Close applications that hold the endpoint exclusively. Check `beatlink.log` for the reported rate. |
| App does not open | Confirm Python 3.12 and WebView2 are installed, run `run.bat` from the project folder, then read `beatlink.log`. |
| Settings look wrong | Close BeatLink and delete `config.json`; the next start uses defaults. |
| Duplicate BeatLink windows | Close all `pythonw.exe` processes running `app.py`, then start `run.bat` again. |

The log is written to `beatlink.log` in the project folder. It contains process IDs and device names from your machine, so it is excluded from git.

## Project layout

```text
BeatLink/
├─ app.py               pywebview API, config, lifecycle, engine start/stop
├─ audio_engine.py      process/desktop capture, ring buffer, mix, limiter, render loop
├─ spotify.py           Spotify process discovery and track title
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
| `music_gain` | `1.0` | Spotify gain, 0–2 (0–200%). |
| `mic_gain` | `0.8` | Microphone gain, 0–2 (0–200%). |
| `mic_passthrough` | `true` | Mix the microphone into the cable. |
| `duck_when_speaking` | `false` | Lower the music slightly while the local microphone speaks. |
| `on_top` | `false` | Always-on-top window. |

Device names are intentionally empty by default, so a fresh clone stays portable and no hardware identity is stored in the repository.

## Development notes

- Run from a terminal with the virtual environment: `.venv\Scripts\python.exe app.py`.
- Set `BEATLINK_DEBUG=1` to start pywebview with developer tools enabled.
- `python list_devices.py` prints every speaker, capture endpoint and the detected cable.
- `audio_engine.py` keeps the ProcTap callback non-blocking: it only pushes 10 ms blocks into a bounded queue; the worker thread drains them into a 3 s ring buffer. Tap creation, rotation and teardown run on a dedicated supervisor thread because constructing a process loopback takes about 0.7 s on Windows and must never stall the render loop.
- A fractional resampler trims at most ±500 ppm from the ring read rate to absorb the small clock difference between the capture stream and the cable endpoint; the ring stays near 350 ms.
- The cable player is opened with a 500 ms WASAPI buffer. The worker writes exact-frame 20 ms chunks whenever padding falls below the watermark; `soundcard`'s own `play()` is bypassed because 0.4.3 releases more frames than it fills when a partial block is available.
- The mix passes through a soft limiter above 0.8 so 200% levels cannot hard-clip.
- The tap is rebuilt on a stall detected from non-zero RMS, not block count: a dead ProcTap stream still returns 100 zero blocks per second. Replacement is make-before-break, retries back off from 0.5 s to 15 s, and the music gate survives the whole cycle.
- The UI polls status through the pywebview bridge; the engine snapshots per block and validates each device before opening a stream.

## Privacy

- No Spotify account, OAuth flow, API key or client secret.
- No analytics or telemetry. BeatLink makes no network requests of its own.
- Audio stays on the machine and is routed to the local VB-Cable device.
- `config.json` and `beatlink.log` stay in the project folder and are gitignored.

## License

MIT. See [LICENSE](LICENSE).

VB-Cable is a product of VB-Audio. Spotify and Discord are trademarks of their respective owners. BeatLink is not affiliated with any of them.
