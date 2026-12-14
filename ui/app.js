(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const bridge = () => (window.pywebview && window.pywebview.api) || null;

  const ERRORS = {
    cable_missing: "VB-Cable is not installed — open the setup guide",
    device_missing: "The selected audio device is no longer available",
    engine_failed: "The audio engine could not start — check beatlink.log",
    spotify_missing: "Open Spotify, then press the share button",
    spotify_capture_failed: "Could not capture Spotify audio — check beatlink.log",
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
    duckEnabled: true,
    duckFriends: true,
    micDead: false,
    saveTimer: null,
    duckTimer: null,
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

  function duckLabels() {
    const depth = Number($("rng-duck-depth").value);
    const sens = Number($("rng-duck-sens").value);
    const rel = Number($("rng-duck-rel").value);
    $("duck-depth-val").textContent = `${Math.round(depth * 0.12)} dB`;
    $("duck-sens-val").textContent = `${sens}%`;
    $("duck-rel-val").textContent = `${rel}%`;
  }

  function applyDuckCard() {
    const card = $("duck-card");
    const active = state.passthrough || state.duckFriends;
    card.classList.toggle("muted", !active);
    card.classList.toggle("off", active && !state.duckEnabled);
    $("sw-duck").classList.toggle("on", state.duckEnabled);
    $("sw-duck").setAttribute("aria-checked", state.duckEnabled ? "true" : "false");
    const friends = $("sw-duck-friends");
    if (friends) {
      friends.classList.toggle("on", state.duckFriends);
      friends.setAttribute("aria-checked", state.duckFriends ? "true" : "false");
    }
    const locked = !active || !state.duckEnabled;
    $("rng-duck-depth").disabled = locked;
    $("rng-duck-sens").disabled = locked;
    $("rng-duck-rel").disabled = locked;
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

    if (status.duck_enabled !== undefined && !!status.duck_enabled !== state.duckEnabled) {
      state.duckEnabled = !!status.duck_enabled;
      applyDuckCard();
    }
    if (status.duck_friends !== undefined && !!status.duck_friends !== state.duckFriends) {
      state.duckFriends = !!status.duck_friends;
      applyDuckCard();
    }
    const sourceReady = state.passthrough || state.duckFriends;
    const duckActive = state.duckEnabled && running && live && sourceReady;
    const duckGain = Math.max(0, Math.min(1, Number(status.duck_gain ?? 1)));
    const reduction = duckActive ? (1 - duckGain) * 100 : 0;
    const ducking = duckActive && !!status.voice && reduction > 1;
    $("duck-card").classList.toggle("ducking", ducking);
    $("duck-bar").style.width = `${Math.max(0, Math.min(100, reduction))}%`;
    $("duck-state").textContent = !state.duckEnabled
      ? "Ducking is off"
      : !sourceReady
        ? "Enable mic passthrough or friends ducking"
        : ducking
          ? status.duck_self_voice
            ? "Ducking under your voice"
            : "Ducking under your friends"
          : running && live
            ? "Music at full level"
            : "Ready when you go live";
    const duckDb = Number(status.duck_db) || 0;
    $("duck-gain").textContent = ducking && duckDb < -0.2 ? `${duckDb.toFixed(1)} dB` : "0.0 dB";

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

    const micSwitch = $("sw-mic");
    micSwitch.addEventListener("click", async () => {
      const api = bridge();
      if (!api) return;
      const next = !micSwitch.classList.contains("on");
      state.passthrough = next;
      micSwitch.classList.toggle("on", next);
      micSwitch.setAttribute("aria-checked", next ? "true" : "false");
      applyDuckCard();
      try {
        await api.set_mic_passthrough(next);
        toast(next ? "Your voice is in the call with the song" : "Mic passthrough off", "ok", 1800);
      } catch (err) {
        toast("Could not change the mic setting", "error");
      }
    });

    const duckSwitch = $("sw-duck");
    duckSwitch.addEventListener("click", async () => {
      const api = bridge();
      if (!api) return;
      state.duckEnabled = !state.duckEnabled;
      applyDuckCard();
      try {
        await api.set_duck_enabled(state.duckEnabled);
        toast(state.duckEnabled ? "Music ducking is on" : "Automatic ducking off", "ok", 1800);
      } catch (err) {
        toast("Could not change automatic ducking", "error");
      }
    });

    const friendsSwitch = $("sw-duck-friends");
    if (friendsSwitch) {
      friendsSwitch.addEventListener("click", async () => {
        const api = bridge();
        if (!api) return;
        state.duckFriends = !state.duckFriends;
        applyDuckCard();
        try {
          await api.set_duck_friends(state.duckFriends);
          toast(
            state.duckFriends
              ? "Music now ducks under your friends' voices"
              : "Friends ducking off",
            "ok",
            1800
          );
        } catch (err) {
          toast("Could not change friends ducking", "error");
        }
      });
    }

    const depthRange = $("rng-duck-depth");
    const sensRange = $("rng-duck-sens");
    const relRange = $("rng-duck-rel");
    for (const input of [depthRange, sensRange, relRange]) {
      input.addEventListener("input", () => {
        paintSlider(input);
        duckLabels();
      });
    }
    const saveDuck = () => {
      const api = bridge();
      if (!api) return;
      window.clearTimeout(state.duckTimer);
      state.duckTimer = window.setTimeout(() => {
        api.set_duck_depth(Number(depthRange.value) / 100).catch(() => {});
        api.set_duck_sensitivity(Number(sensRange.value) / 100).catch(() => {});
        api.set_duck_release(Number(relRange.value) / 100).catch(() => {});
      }, 220);
    };
    depthRange.addEventListener("change", saveDuck);
    sensRange.addEventListener("change", saveDuck);
    relRange.addEventListener("change", saveDuck);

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

      const music = Math.round(((data.config || {}).music_gain ?? 0.9) * 100);
      const mic = Math.round(((data.config || {}).mic_gain ?? 0.8) * 100);
      $("rng-music").value = music;
      $("rng-mic").value = mic;
      $("music-val").textContent = `${music}%`;
      $("mic-val").textContent = `${mic}%`;
      paintSlider($("rng-music"));
      paintSlider($("rng-mic"));

      const cfg = data.config || {};
      state.passthrough = !!cfg.mic_passthrough;
      state.duckEnabled = !!cfg.duck_enabled;
      state.duckFriends = cfg.duck_friends !== false;
      $("sw-mic").classList.toggle("on", state.passthrough);
      $("sw-mic").setAttribute("aria-checked", state.passthrough ? "true" : "false");

      const depth = Math.round((cfg.duck_depth ?? 0.8) * 100);
      const sens = Math.round((1 - (cfg.duck_threshold ?? 0.4)) * 100);
      const rel = Math.round((cfg.duck_release ?? 0.4) * 100);
      for (const [input, value] of [
        [$("rng-duck-depth"), depth],
        [$("rng-duck-sens"), sens],
        [$("rng-duck-rel"), rel],
      ]) {
        input.value = String(value);
        paintSlider(input);
      }
      duckLabels();
      applyDuckCard();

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
