(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const bridge = () => (window.pywebview && window.pywebview.api) || null;

  const ERRORS = {
    cable_missing: "VB-Cable is not installed — open the setup guide",
    device_missing: "The selected audio device is no longer available",
    engine_failed: "The audio engine could not start — check beatlink.log",
    spotify_missing: "Open Spotify, then press the share button",
    spotify_capture_failed: "Spotify capture was interrupted — BeatLink is reconnecting",
  };

  const state = {
    booted: false,
    booting: false,
    pollTimer: null,
    cableFound: false,
    captureMode: "spotify",
    spotifyFound: true,
    onTop: false,
    lastError: "",
    peaks: { music: 0, mic: 0 },
    passthrough: true,
    duck: false,
    micDead: false,
    saveTimer: null,
  };

  function toast(text, kind = "info", ttl = 3400) {
    const wrap = $("toasts");
    if (!wrap) return;
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = text;
    wrap.appendChild(el);
    while (wrap.children.length > 3) wrap.removeChild(wrap.firstChild);
    window.setTimeout(() => {
      el.classList.add("out");
      window.setTimeout(() => el.remove(), 320);
    }, ttl);
  }

  function paintSlider(input) {
    const min = Number(input.min) || 0;
    const max = Number(input.max) || 100;
    const pct = ((Number(input.value) - min) / (max - min)) * 100;
    input.style.setProperty("--fill", `${pct}%`);
  }

  function fillSelect(id, values, current) {
    const select = $(id);
    select.innerHTML = "";
    const auto = document.createElement("option");
    auto.value = "";
    auto.textContent = "Automatic (System)";
    select.appendChild(auto);
    for (const name of values) {
      const option = document.createElement("option");
      option.value = name;
      option.textContent = name;
      select.appendChild(option);
    }
    if (current && !values.includes(current)) {
      const missing = document.createElement("option");
      missing.value = current;
      missing.textContent = `${current} (unavailable)`;
      select.appendChild(missing);
    }
    select.value = current || "";
  }

  function renderCable() {
    const row = $("cable-row");
    const title = $("cable-title");
    const sub = $("cable-sub");
    row.classList.remove("ok", "warn");
    if (state.cableFound) {
      row.classList.add("ok");
      title.textContent = "VB-Cable ready";
      sub.textContent = state.captureMode === "spotify"
        ? "Route ready — only Spotify goes into the cable"
        : "Route complete: Spotify → Cable → Discord";
    } else {
      row.classList.add("warn");
      title.textContent = "VB-Cable not installed";
      sub.textContent = "Install the cable, then press Refresh";
    }
  }

  function applyCaptureMode(mode) {
    state.captureMode = mode === "system" ? "system" : "spotify";
    const spotify = state.captureMode === "spotify";
    const outputField = $("field-output");
    const note = $("capture-note");
    if (outputField) outputField.hidden = spotify;
    if (note) {
      note.hidden = spotify;
      note.classList.toggle("warn", !spotify);
      const noteTitle = note.querySelector("b");
      const noteText = note.querySelector("span");
      if (noteTitle) {
        noteTitle.textContent = spotify ? "Isolated capture" : "System capture";
      }
      if (noteText) {
        noteText.textContent = spotify
          ? "Shares Spotify audio only — no Discord voice or other apps."
          : "Captures everything on the output device, including Discord. Use headphones and mute other Discord sounds.";
      }
    }
    const modalNote = $("modal-capture-note");
    if (modalNote) modalNote.hidden = !spotify;
    const route = $("foot-route");
    if (route) {
      route.textContent = spotify
        ? "Spotify → BeatLink → Discord"
        : "Spotify → Speakers → BeatLink → Discord";
    }
    renderCable();
  }

  function chip(mode, text) {
    const el = $("chip");
    el.className = `chip ${mode}`;
    $("chip-text").textContent = text;
  }

  function applyStatus(status) {
    if (!status) return;
    const live = !!status.music_on && !!status.running;
    const running = !!status.running;
    if (status.spotify_found !== undefined) {
      state.spotifyFound = !!status.spotify_found;
    }
    const waitingSpotify = state.captureMode === "spotify" && !state.spotifyFound;

    document.body.classList.toggle("live", live);
    $("orb").setAttribute("aria-pressed", live ? "true" : "false");
    $("orb-label").textContent = live ? "Stop sharing" : "Start sharing";
    $("orb-caption").textContent = live ? "ON AIR" : running ? "STANDBY" : "OFFLINE";

    if (status.error) {
      chip("err", "Error");
    } else if (live) {
      chip("live", "Live now");
    } else if (waitingSpotify) {
      chip("off", "Spotify closed");
    } else if (running) {
      chip("ready", "Ready");
    } else {
      chip("off", "Stopped");
    }

    if (status.cable_found !== undefined) {
      const next = !!status.cable_found;
      if (next !== state.cableFound) {
        state.cableFound = next;
        renderCable();
      }
    }

    const track = status.track || {};
    const title = (track.title || "").trim();
    const titleEl = $("track-title");
    if (title) {
      titleEl.textContent = title;
      titleEl.classList.remove("idle");
      $("track-sub").textContent = "Spotify • Now playing";
    } else if (waitingSpotify) {
      titleEl.textContent = "Spotify is not open";
      titleEl.classList.add("idle");
      $("track-sub").textContent = "Open Spotify, then press the button";
    } else if (live) {
      titleEl.textContent = "Spotify • Playing";
      titleEl.classList.remove("idle");
      $("track-sub").textContent = "The song is being shared";
    } else {
      titleEl.textContent = "Nothing playing right now";
      titleEl.classList.add("idle");
      $("track-sub").textContent = "Play a song in Spotify";
    }

    const targetMusic = Math.max(0, Math.min(1, Number(status.peak_music) || 0));
    const targetMic = Math.max(0, Math.min(1, Number(status.peak_mic) || 0));
    state.peaks.music = Math.max(targetMusic, state.peaks.music * 0.86);
    state.peaks.mic = Math.max(targetMic, state.peaks.mic * 0.86);
    $("meter-music").style.width = `${Math.min(100, state.peaks.music * 130)}%`;
    $("meter-mic").style.width = `${Math.min(100, state.peaks.mic * 130)}%`;

    const micDead = !!status.mic_dead && !!status.mic_passthrough && live;
    $("level-mic").classList.toggle("dead", micDead);
    $("mic-name").textContent = micDead ? "No audio" : "Mic";
    if (micDead !== state.micDead) {
      state.micDead = micDead;
      if (micDead) {
        toast("The microphone is sending no audio — check the mute switch or try another device", "error", 6500);
      }
    }

    if (status.error && status.error !== state.lastError) {
      state.lastError = status.error;
      toast(ERRORS[status.error] || "The audio engine reported an error", "error", 4200);
      if (status.error === "cable_missing") openModal(true);
    } else if (!status.error) {
      state.lastError = "";
    }
  }

  function openModal(force) {
    const modal = $("modal");
    if (!state.cableFound || force) modal.classList.add("open");
    modal.setAttribute("aria-hidden", "false");
  }

  function closeModal() {
    const modal = $("modal");
    modal.classList.remove("open");
    modal.setAttribute("aria-hidden", "true");
  }

  function ripple(event) {
    const orb = $("orb");
    const host = $("ripples");
    const rect = orb.getBoundingClientRect();
    const size = Math.max(rect.width, rect.height);
    const x = event.clientX - rect.left - size / 2;
    const y = event.clientY - rect.top - size / 2;
    const span = document.createElement("span");
    span.className = "ripple";
    span.style.width = `${size}px`;
    span.style.height = `${size}px`;
    span.style.left = `${x}px`;
    span.style.top = `${y}px`;
    host.appendChild(span);
    window.setTimeout(() => span.remove(), 780);
  }

  async function poll() {
    if (!state.booted) return;
    const api = bridge();
    if (!api) return;
    try {
      const status = await api.get_status();
      applyStatus(status);
    } catch (err) {
      /* window closing */
    }
  }

  async function onOrb(event) {
    const api = bridge();
    if (!api) return;
    if (!state.cableFound) {
      openModal(true);
      return;
    }
    ripple(event);
    const orb = $("orb");
    orb.classList.add("pressed");
    try {
      const status = await api.toggle();
      applyStatus(status);
      if (status.running && status.music_on) {
        toast("The song is now reaching the call", "ok", 2200);
      }
    } catch (err) {
      toast("Could not change the state", "error");
    } finally {
      window.setTimeout(() => orb.classList.remove("pressed"), 220);
    }
  }

  function bind() {
    $("orb").addEventListener("click", onOrb);

    $("btn-min").addEventListener("click", () => bridge() && bridge().minimize());
    $("btn-close").addEventListener("click", () => bridge() && bridge().close());

    $("btn-pin").addEventListener("click", async () => {
      const api = bridge();
      if (!api) return;
      state.onTop = !state.onTop;
      $("btn-pin").classList.toggle("active", state.onTop);
      try {
        await api.set_on_top(state.onTop);
      } catch (err) {
        toast("Could not pin the window", "error");
      }
    });

    $("sel-output").addEventListener("change", async (event) => {
      const api = bridge();
      if (!api) return;
      try {
        await api.set_output(event.target.value);
        toast("Output device changed", "ok", 1800);
      } catch (err) {
        toast("Could not change the output device", "error");
      }
    });

    $("sel-mic").addEventListener("change", async (event) => {
      const api = bridge();
      if (!api) return;
      try {
        await api.set_mic(event.target.value);
        toast("Microphone changed", "ok", 1800);
      } catch (err) {
        toast("Could not change the microphone", "error");
      }
    });

    const musicRange = $("rng-music");
    const micRange = $("rng-mic");
    musicRange.addEventListener("input", () => {
      paintSlider(musicRange);
      $("music-val").textContent = `${musicRange.value}%`;
    });
    micRange.addEventListener("input", () => {
      paintSlider(micRange);
      $("mic-val").textContent = `${micRange.value}%`;
    });
    const saveGains = () => {
      const api = bridge();
      if (!api) return;
      window.clearTimeout(state.saveTimer);
      state.saveTimer = window.setTimeout(() => {
        api.set_gains(Number(musicRange.value) / 100, Number(micRange.value) / 100).catch(() => {});
      }, 220);
    };
    musicRange.addEventListener("change", saveGains);
    micRange.addEventListener("change", saveGains);

    const duckSwitch = $("sw-duck");
    duckSwitch.addEventListener("click", async () => {
      const api = bridge();
      if (!api) return;
      const next = !duckSwitch.classList.contains("on");
      state.duck = next;
      duckSwitch.classList.toggle("on", next);
      duckSwitch.setAttribute("aria-checked", next ? "true" : "false");
      try {
        await api.set_duck_when_speaking(next);
        toast(next ? "Music lowers slightly while you speak" : "Music level stays constant", "ok", 2200);
      } catch (err) {
        toast("Could not change the duck setting", "error");
      }
    });

    const micSwitch = $("sw-mic");
    micSwitch.addEventListener("click", async () => {
      const api = bridge();
      if (!api) return;
      const next = !micSwitch.classList.contains("on");
      state.passthrough = next;
      micSwitch.classList.toggle("on", next);
      micSwitch.setAttribute("aria-checked", next ? "true" : "false");
      try {
        await api.set_mic_passthrough(next);
        toast(next ? "Your voice is in the call with the song" : "Mic passthrough off", "ok", 1800);
      } catch (err) {
        toast("Could not change the mic setting", "error");
      }
    });

    const refreshButton = $("btn-refresh");
    refreshButton.addEventListener("click", async () => {
      const api = bridge();
      if (!api) return;
      refreshButton.classList.add("spinning");
      try {
        const data = await api.refresh();
        state.cableFound = !!(data.cable && data.cable.found);
        applyCaptureMode(data.capture || state.captureMode);
        fillSelect("sel-output", data.outputs || [], data.config.output);
        fillSelect("sel-mic", data.mics || [], data.config.mic);
        applyStatus(data.status);
        toast(state.cableFound ? "Devices refreshed, cable ready" : "Cable not found yet", state.cableFound ? "ok" : "error", 2600);
      } catch (err) {
        toast("Could not refresh devices", "error");
      } finally {
        window.setTimeout(() => refreshButton.classList.remove("spinning"), 700);
      }
    });

    $("btn-help").addEventListener("click", () => openModal(true));
    $("btn-cable-help").addEventListener("click", () => openModal(true));
    $("btn-modal-close").addEventListener("click", closeModal);
    $("modal").addEventListener("click", (event) => {
      if (event.target === $("modal")) closeModal();
    });
    $("btn-modal-done").addEventListener("click", async () => {
      closeModal();
      $("btn-refresh").click();
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeModal();
      const tag = (event.target && event.target.tagName) || "";
      if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") return;
      if (event.code === "Space") {
        event.preventDefault();
        $("orb").click();
      }
    });
  }

  function hideSplash() {
    const splash = $("splash");
    if (!splash) return;
    document.body.classList.remove("booting");
    splash.classList.add("gone");
    window.setTimeout(() => splash.remove(), 650);
  }

  async function boot() {
    if (state.booted || state.booting) return;
    const api = bridge();
    if (!api) {
      window.setTimeout(() => {
        if (!bridge()) {
          hideSplash();
          toast("Run BeatLink from run.bat to start audio", "error", 5000);
        } else {
          boot();
        }
      }, 2500);
      return;
    }
    state.booting = true;
    try {
      const data = await api.get_bootstrap();
      state.cableFound = !!(data.cable && data.cable.found);
      state.onTop = !!(data.config && data.config.on_top);
      $("btn-pin").classList.toggle("active", state.onTop);

      fillSelect("sel-output", data.outputs || [], (data.config || {}).output || "");
      fillSelect("sel-mic", data.mics || [], (data.config || {}).mic || "");

      const cfg = data.config || {};
      const music = Math.max(0, Math.min(200, Math.round((cfg.music_gain ?? 1.0) * 100)));
      const mic = Math.max(0, Math.min(200, Math.round((cfg.mic_gain ?? 0.8) * 100)));
      $("rng-music").value = music;
      $("rng-mic").value = mic;
      $("music-val").textContent = `${music}%`;
      $("mic-val").textContent = `${mic}%`;
      paintSlider($("rng-music"));
      paintSlider($("rng-mic"));

      state.passthrough = !!cfg.mic_passthrough;
      $("sw-mic").classList.toggle("on", state.passthrough);
      $("sw-mic").setAttribute("aria-checked", state.passthrough ? "true" : "false");

      state.duck = !!cfg.duck_when_speaking;
      $("sw-duck").classList.toggle("on", state.duck);
      $("sw-duck").setAttribute("aria-checked", state.duck ? "true" : "false");

      applyCaptureMode(data.capture || "spotify");
      applyStatus(data.status);
      state.booted = true;
      state.booting = false;
      hideSplash();

      if (!state.cableFound) openModal(false);
      if (!state.pollTimer) state.pollTimer = window.setInterval(poll, 260);
    } catch (err) {
      state.booting = false;
      hideSplash();
      toast("Could not load settings — check beatlink.log", "error", 5000);
      console.error(err);
    }
  }

  window.addEventListener("pywebviewready", () => {
    boot();
  }, { once: true });
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => {
      bind();
      boot();
    });
  } else {
    bind();
    boot();
  }
})();
