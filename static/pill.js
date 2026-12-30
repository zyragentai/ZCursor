(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  // Top-anchored dynamic heights matching skydive/gui.py
  const COMPACT_H = 112;
  const BUBBLE_H = 196;
  const WARN_H = 158;
  const WARN_BUBBLE_H = 236;
  const DRAWER_H = 376;
  const DRAWER_WARN_H = 420;

  const state = {
    ws: null,
    config: null,
    status: "idle",
    drawerOpen: false,
    bubbleVisible: false,
    bubbleHideTimer: 0,
    warnVisible: false,
    warnHideTimer: 0,
    confirmOpen: false,
    voiceActive: false,
    micMode: "off", // "off" | "listening" | "speaking" | "transcribing"
    escalated: false,
    queueLen: 0,
    lastEscAt: 0,
    streamText: "",
    orbHovered: false,
    hoverLeaveTimer: 0,
    logoVariant: "blue",
    regionRaf: 0,
    regionFollowTimer: 0,
  };

  function pyApi() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  function _pushShape(shapes, el, kind, r = 0) {
    if (!el || el.classList.contains("hidden")) return;
    const rc = el.getBoundingClientRect();
    if (rc.width < 2 || rc.height < 2) return;
    shapes.push({
      kind,
      x: rc.left,
      y: rc.top,
      w: rc.width,
      h: rc.height,
      r,
    });
  }

  function syncHitRegions() {
    const api = pyApi();
    if (!api || !api.set_hit_regions) return;
    const shapes = [];
    _pushShape(shapes, $("logoOrb"), "logo");
    if (state.orbHovered) {
      _pushShape(shapes, $("closeBtn"), "ellipse");
    }
    _pushShape(shapes, $("statusPill"), "roundrect", 999);
    _pushShape(shapes, $("warnPill"), "roundrect", 999);
    const bubbleRow = $("bubbleRow");
    if (bubbleRow && !bubbleRow.classList.contains("hidden")) {
      _pushShape(shapes, $("speechBubble"), "roundrect", 22);
      _pushShape(shapes, bubbleRow.querySelector(".tail-dot"), "ellipse");
    }
    _pushShape(shapes, $("confirmStrip"), "roundrect", 16);
    _pushShape(shapes, $("miniDrawer"), "roundrect", 18);
    if (!shapes.length) return;
    api.set_hit_regions({
      vw: window.innerWidth,
      vh: window.innerHeight,
      dpr: window.devicePixelRatio || 1,
      shapes,
    });
  }

  function scheduleHitRegionSync(withFollowUp = false) {
    if (state.regionRaf) cancelAnimationFrame(state.regionRaf);
    state.regionRaf = requestAnimationFrame(() => {
      state.regionRaf = 0;
      syncHitRegions();
    });
    if (withFollowUp) {
      if (state.regionFollowTimer) clearTimeout(state.regionFollowTimer);
      state.regionFollowTimer = setTimeout(() => {
        state.regionFollowTimer = 0;
        syncHitRegions();
      }, 95);
    }
  }

  function syncWindowHeight() {
    let target = COMPACT_H;
    const root = $("companionRoot");
    const measured = root ? Math.ceil(root.getBoundingClientRect().height) + 8 : 0;
    if (state.drawerOpen) {
      const floor = state.warnVisible || state.confirmOpen ? DRAWER_WARN_H : DRAWER_H;
      target = Math.max(floor, measured);
    } else if (state.confirmOpen) {
      target = Math.max(242, measured);
    } else if (state.bubbleVisible && state.warnVisible) {
      target = Math.max(WARN_BUBBLE_H, measured);
    } else if (state.bubbleVisible) {
      target = Math.max(BUBBLE_H, measured);
    } else if (state.warnVisible) {
      target = Math.max(WARN_H, measured);
    }
    target = Math.min(520, target);
    const api = pyApi();
    if (api && api.set_pill_height) {
      api.set_pill_height(target);
    }
    scheduleHitRegionSync(true);
  }

  function updateCompanionClass() {
    const root = $("companionRoot");
    root.className = "companion";
    const wantAmber = !!(state.confirmOpen || state.warnVisible || state.escalated);
    if (state.confirmOpen) root.classList.add("confirm");
    else if (state.warnVisible || state.escalated) root.classList.add("warn");
    else if (state.status === "acting") root.classList.add("acting");
    else if (state.status === "thinking") root.classList.add("thinking");
    else if (state.micMode === "speaking" || state.voiceActive) root.classList.add("listening");

    const variant = wantAmber ? "amber" : "blue";
    if (variant !== state.logoVariant) {
      state.logoVariant = variant;
      const img = $("logoImg");
      if (img) {
        img.src = wantAmber ? "/static/skydive-logo-amber.png" : "/static/skydive-logo.png";
      }
    }
  }

  function updateStatusPill() {
    const busy = state.status === "thinking" || state.status === "acting" || state.status === "confirm";
    const showStop = busy || state.voiceActive;

    let label = "Ready";
    if (state.confirmOpen) label = "Confirm";
    else if (state.status === "acting") label = "Acting";
    else if (state.status === "thinking") label = state.escalated ? "Helium Med" : "Thinking";
    else if (state.micMode === "transcribing") label = "Hearing…";
    else if (state.micMode === "speaking") label = "Listening";
    else if (state.voiceActive) label = "Listening";

    if (state.queueLen > 0) {
      label = `${label} (+${state.queueLen})`;
    }

    $("statusText").textContent = label;
    $("stopSquare").classList.toggle("hidden", !showStop);
    $("micDot").classList.toggle("hidden", showStop);
    updateCompanionClass();
  }

  function showBubble(text, autoHideMs = 6000) {
    const clean = String(text || "").trim();
    if (!clean) return;
    if (state.bubbleHideTimer) { clearTimeout(state.bubbleHideTimer); state.bubbleHideTimer = 0; }
    state.bubbleVisible = true;
    $("bubbleText").textContent = clean.slice(0, 140);
    $("bubbleRow").classList.remove("hidden");
    syncWindowHeight();
    if (autoHideMs > 0 && !state.confirmOpen) {
      state.bubbleHideTimer = setTimeout(() => {
        if (state.status === "idle" && !state.confirmOpen) {
          state.bubbleVisible = false;
          $("bubbleRow").classList.add("hidden");
          syncWindowHeight();
        }
      }, autoHideMs);
    }
  }

  function showWarning(text, autoHideMs = 7000) {
    if (state.warnHideTimer) { clearTimeout(state.warnHideTimer); state.warnHideTimer = 0; }
    state.warnVisible = true;
    state.escalated = true;
    $("warnText").textContent = text || "Using Helium Medium for this deep task — might be slower.";
    $("warnPill").classList.remove("hidden");
    updateStatusPill();
    syncWindowHeight();
    if (autoHideMs > 0) {
      state.warnHideTimer = setTimeout(() => {
        if (state.status === "idle") {
          state.warnVisible = false;
          state.escalated = false;
          $("warnPill").classList.add("hidden");
          updateStatusPill();
          syncWindowHeight();
        }
      }, autoHideMs);
    }
  }

  function hideWarningSoon(delayMs = 2600) {
    if (state.warnHideTimer) clearTimeout(state.warnHideTimer);
    state.warnHideTimer = setTimeout(() => {
      state.warnVisible = false;
      state.escalated = false;
      $("warnPill").classList.add("hidden");
      updateStatusPill();
      syncWindowHeight();
    }, delayMs);
  }

  function toggleDrawer(force) {
    const next = typeof force === "boolean" ? force : !state.drawerOpen;
    state.drawerOpen = next;
    $("miniDrawer").classList.toggle("hidden", !next);
    syncWindowHeight();
    if (next) {
      setTimeout(() => { try { $("promptInput").focus(); } catch {} }, 40);
    }
  }

  // ---- WebSocket ----
  function connect() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws?preview=0`);
    state.ws = ws;
    ws.onopen = () => updateStatusPill();
    ws.onmessage = (ev) => {
      try { handleMessage(JSON.parse(ev.data)); } catch {}
    };
    ws.onclose = () => {
      $("statusText").textContent = "Offline";
      setTimeout(connect, 900);
    };
  }

  function send(obj) {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify(obj));
    }
  }

  function patch(p) {
    send({ type: "config_patch", patch: p });
  }

  function handleMessage(msg) {
    switch (msg.type) {
      case "init":
        applyConfig(msg.config);
        state.status = msg.status || "idle";
        updateStatusPill();
        break;
      case "config":
        applyConfig(msg.config);
        break;
      case "status":
        state.status = msg.status || "idle";
        if (typeof msg.queue_len === "number") state.queueLen = msg.queue_len;
        if (state.status === "idle" && state.warnVisible) hideWarningSoon(2800);
        updateStatusPill();
        break;
      case "task_queued":
        state.queueLen = msg.queue_len || state.queueLen + 1;
        if (msg.text) showBubble(`Queued next: ${msg.text}`, 3200);
        updateStatusPill();
        break;
      case "metrics": {
        const m = msg.metrics || {};
        const tag = `${state.config?.model || "gemini-helium"}-${(state.config?.thinking_level || "LOW").toLowerCase()}`;
        if (m.ttft_ms != null) $("metaMetrics").textContent = `${tag} · ${m.ttft_ms}ms`;
        break;
      }
      case "model_warning":
        showWarning(msg.text || "Using Helium Medium for this deep task — might be slower.", 0);
        break;
      case "run_start":
        state.streamText = "";
        state.escalated = !!msg.escalated;
        if (!msg.escalated) {
          state.warnVisible = false;
          $("warnPill").classList.add("hidden");
        }
        $("confirmStrip").classList.add("hidden");
        state.confirmOpen = false;
        updateStatusPill();
        break;
      case "text_delta":
        state.streamText += msg.delta || "";
        showBubble(state.streamText, 0);
        break;
      case "voice_transcript":
        if (msg.text) showBubble(msg.text, 2400);
        break;
      case "confirm_request":
        state.confirmOpen = true;
        $("confirmTitle").textContent = msg.action_summary || "Allow sensitive action?";
        $("confirmReason").textContent = msg.risk_reason || "";
        $("confirmStrip").classList.remove("hidden");
        updateStatusPill();
        syncWindowHeight();
        break;
      case "run_done":
        state.confirmOpen = false;
        if (typeof msg.queue_len === "number") state.queueLen = msg.queue_len;
        $("confirmStrip").classList.add("hidden");
        if (msg.summary && !state.streamText.trim()) {
          showBubble(msg.summary, 6000);
        } else if (state.streamText.trim()) {
          showBubble(state.streamText.trim(), 6000);
        }
        state.status = "idle";
        hideWarningSoon(2600);
        updateStatusPill();
        break;
      case "tts":
        speakText(msg.text || "");
        break;
      case "error":
        showBubble(msg.text || "Error", 7000);
        state.status = "idle";
        updateStatusPill();
        break;
      case "system_note":
        if (msg.text) showBubble(msg.text, 3500);
        break;
      case "session_reset":
        state.streamText = "";
        state.queueLen = 0;
        state.bubbleVisible = false;
        state.warnVisible = false;
        state.escalated = false;
        $("bubbleRow").classList.add("hidden");
        $("warnPill").classList.add("hidden");
        syncWindowHeight();
        break;
    }
  }

  function applyConfig(cfg) {
    if (!cfg) return;
    state.config = cfg;

    $("modeActBtn").classList.toggle("active", cfg.mode === "act");
    $("modeGuideBtn").classList.toggle("active", cfg.mode === "guide");
    $("ttsBtn").classList.toggle("active", cfg.tts_enabled !== false);
    $("pinBtn").classList.toggle("active", cfg.always_on_top !== false);
    $("providerSelect").value = cfg.provider || "agy";
    $("effortSelect").value = cfg.thinking_level || "LOW";
    $("autoDeepToggle").checked = cfg.auto_escalate_deep !== false;
    $("ownInputToggle").checked = cfg.own_input !== false;
    $("overlayToggle").checked = !!cfg.native_overlay;

    const sel = $("modelSelect");
    if (sel.options.length === 0 && Array.isArray(cfg.models)) {
      for (const m of cfg.models) {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label;
        sel.appendChild(opt);
      }
    }
    if (!Array.from(sel.options).some((o) => o.value === cfg.model)) {
      const opt = document.createElement("option");
      opt.value = cfg.model;
      opt.textContent = cfg.model;
      sel.appendChild(opt);
    }
    sel.value = cfg.model;
    $("metaMetrics").textContent = `${cfg.model}-${(cfg.thinking_level || "LOW").toLowerCase()}`;
  }

  // ---- Instant Neural TTS (Edge Microsoft Natural Voices + Anti-Echo VAD Ducking) ----
  const tts = { speaking: false, duckUntil: 0, voice: null };

  function pickNaturalVoice(text = "") {
    if (!("speechSynthesis" in window)) return null;
    const voices = window.speechSynthesis.getVoices() || [];
    if (!voices.length) return null;
    // Detect Devanagari (Hindi) script and prefer Hindi voice if available
    if (/[\u0900-\u097F]/.test(text)) {
      const hi = voices.find((v) => /^hi/i.test(v.lang));
      if (hi) return hi;
    }
    const prefs = [
      (v) => /aria.*natural/i.test(v.name),
      (v) => /jenny.*natural/i.test(v.name),
      (v) => /guy.*natural/i.test(v.name),
      (v) => /natural/i.test(v.name) && /^en/i.test(v.lang),
      (v) => /zira|david/i.test(v.name),
      (v) => /^en/i.test(v.lang),
    ];
    for (const fn of prefs) {
      const hit = voices.find(fn);
      if (hit) return hit;
    }
    return voices[0];
  }

  if ("speechSynthesis" in window) {
    tts.voice = pickNaturalVoice();
    window.speechSynthesis.onvoiceschanged = () => { tts.voice = pickNaturalVoice(); };
  }

  function stopTTS() {
    tts.speaking = false;
    if ("speechSynthesis" in window) {
      try { window.speechSynthesis.cancel(); } catch {}
    }
  }

  function speakText(text) {
    const clean = String(text || "").replace(/\[Demo[^\]]*\]\s*/g, "").trim();
    if (!clean || state.config?.tts_enabled === false || !("speechSynthesis" in window)) return;
    stopTTS();
    const u = new SpeechSynthesisUtterance(clean.slice(0, 220));
    const v = pickNaturalVoice(clean) || tts.voice;
    if (v) u.voice = v;
    u.rate = 1.12;
    u.volume = 0.95;
    u.onstart = () => { tts.speaking = true; };
    u.onend = () => { tts.speaking = false; tts.duckUntil = performance.now() + 260; };
    u.onerror = () => { tts.speaking = false; tts.duckUntil = performance.now() + 180; };
    window.speechSynthesis.speak(u);
  }

  // ---- Mid-Speech Instant Reflex Matcher ----
  const INSTANT_INTERIM_RE = /^(?:hey\s+zcursor\s+|zcursor\s+|hey\s+skydive\s+|skydive\s+|please\s+)?(?:open\s+(?:notepad|calculator|calc|chrome|edge|paint|explorer|file explorer|terminal|powershell|cmd|settings|task manager|spotify|discord|roblox|vs code|youtube|google|gmail|github)|scroll\s+(?:up|down)|press\s+enter|hit\s+enter|copy|paste|undo|redo|new\s+tab|close\s+tab|refresh|reload|go\s+back|go\s+forward|switch\s+window|minimize|maximize|volume\s+up|volume\s+down|mute|pause|play|next\s+track|next\s+song|stop)$/i;

  // ---- Always-On Live Web Mic (targets Ingenic MIC Web Camera + 400ms pre-roll 16kHz PCM WAV + Groq Whisper Large v3) ----
  const PREFERRED_MIC_PATTERN = /ingenic/i;
  const webMic = {
    active: false,
    stream: null,
    ctx: null,
    analyser: null,
    processor: null,
    sinkGain: null,
    data: null,
    timer: 0,
    usePcm: false,
    inSpeech: false,
    speechFrames: 0,
    silenceFrames: 0,
    noiseFloor: 0.012,
    calibrated: 0,
    recorder: null,
    chunks: [],
    preRollChunks: [],
    preRollSamples: 0,
    preRollMaxSamples: 19200,
    speechChunks: [],
    startedAt: 0,
    uploadsInFlight: 0,
    selectedDeviceId: "",
    boundLabel: "",
    interimRec: null,
    lastInterimFireAt: 0,
    lastInterimText: "",
  };

  function encodeWav16k(floatChunks, srcRate) {
    let total = 0;
    for (let i = 0; i < floatChunks.length; i++) total += floatChunks[i].length;
    if (total === 0) return null;
    const mono = new Float32Array(total);
    let offset = 0;
    for (let i = 0; i < floatChunks.length; i++) {
      mono.set(floatChunks[i], offset);
      offset += floatChunks[i].length;
    }

    const dstRate = 16000;
    let outLen = total;
    let resampled = mono;
    if (srcRate > 0 && Math.abs(srcRate - dstRate) > 1) {
      const ratio = srcRate / dstRate;
      outLen = Math.max(1, Math.floor(total / ratio));
      resampled = new Float32Array(outLen);
      for (let i = 0; i < outLen; i++) {
        const start = Math.floor(i * ratio);
        const end = Math.min(total, Math.max(start + 1, Math.floor((i + 1) * ratio)));
        let acc = 0;
        for (let j = start; j < end; j++) acc += mono[j];
        resampled[i] = acc / (end - start);
      }
    }

    const buf = new ArrayBuffer(44 + outLen * 2);
    const view = new DataView(buf);
    const writeStr = (pos, s) => {
      for (let i = 0; i < s.length; i++) view.setUint8(pos + i, s.charCodeAt(i));
    };
    writeStr(0, "RIFF");
    view.setUint32(4, 36 + outLen * 2, true);
    writeStr(8, "WAVE");
    writeStr(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true); // PCM
    view.setUint16(22, 1, true); // mono
    view.setUint32(24, dstRate, true);
    view.setUint32(28, dstRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeStr(36, "data");
    view.setUint32(40, outLen * 2, true);

    let p = 44;
    for (let i = 0; i < outLen; i++) {
      const s = Math.max(-1, Math.min(1, resampled[i]));
      view.setInt16(p, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      p += 2;
    }
    return new Blob([buf], { type: "audio/wav" });
  }

  async function refreshWebMicList() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return [];
    const devs = await navigator.mediaDevices.enumerateDevices();
    const inputs = devs.filter((d) => d.kind === "audioinput");
    const sel = $("micSelect");
    if (sel) {
      const prev = webMic.selectedDeviceId || sel.value;
      sel.innerHTML = `<option value="">Auto (Ingenic)</option>`;
      for (const d of inputs) {
        const opt = document.createElement("option");
        opt.value = d.deviceId;
        opt.textContent = d.label || `Mic (${d.deviceId.slice(0, 6)})`;
        sel.appendChild(opt);
      }
      if (prev && inputs.some((d) => d.deviceId === prev)) sel.value = prev;
    }
    return inputs;
  }

  async function resolveAudioConstraints() {
    const base = { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 };
    const inputs = await refreshWebMicList();
    if (webMic.selectedDeviceId) {
      const hit = inputs.find((d) => d.deviceId === webMic.selectedDeviceId);
      if (hit) return { ...base, deviceId: { exact: hit.deviceId } };
    }
    const ingenic = inputs.find((d) => PREFERRED_MIC_PATTERN.test(d.label || ""));
    if (ingenic && ingenic.deviceId) return { ...base, deviceId: { exact: ingenic.deviceId } };
    return base;
  }

  async function startWebMic() {
    if (webMic.active) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      showBubble("Mic API unavailable", 4000);
      return;
    }
    try {
      let stream = await navigator.mediaDevices.getUserMedia({ audio: await resolveAudioConstraints() });
      const inputsAfter = await refreshWebMicList();
      const activeTrack = stream.getAudioTracks()[0];
      const activeLabel = (activeTrack && activeTrack.label) || "";
      if (!webMic.selectedDeviceId && !PREFERRED_MIC_PATTERN.test(activeLabel)) {
        const ingenic = inputsAfter.find((d) => PREFERRED_MIC_PATTERN.test(d.label || ""));
        if (ingenic && ingenic.deviceId) {
          stream.getTracks().forEach((t) => t.stop());
          stream = await navigator.mediaDevices.getUserMedia({
            audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1, deviceId: { exact: ingenic.deviceId } },
          });
        }
      }
      const finalTrack = stream.getAudioTracks()[0];
      webMic.boundLabel = (finalTrack && finalTrack.label) || "Mic";

      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      const ctx = new AudioCtx();
      const src = ctx.createMediaStreamSource(stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      src.connect(analyser);

      webMic.stream = stream;
      webMic.ctx = ctx;
      webMic.analyser = analyser;
      webMic.data = new Float32Array(analyser.fftSize);
      webMic.usePcm = false;
      webMic.preRollChunks = [];
      webMic.preRollSamples = 0;
      webMic.preRollMaxSamples = Math.round(ctx.sampleRate * 0.4); // 400ms pre-roll
      webMic.speechChunks = [];
      webMic.uploadsInFlight = 0;

      // Primary path: raw PCM capture with 400ms pre-roll ring buffer (zero clipped first syllables!)
      if (typeof ctx.createScriptProcessor === "function") {
        try {
          const proc = ctx.createScriptProcessor(2048, 1, 1);
          const gain = ctx.createGain();
          gain.gain.value = 0;
          proc.onaudioprocess = (ev) => {
            if (!webMic.active) return;
            const input = ev.inputBuffer.getChannelData(0);
            const copy = new Float32Array(input.length);
            copy.set(input);
            if (webMic.inSpeech) {
              webMic.speechChunks.push(copy);
            } else {
              webMic.preRollChunks.push(copy);
              webMic.preRollSamples += copy.length;
              while (webMic.preRollSamples > webMic.preRollMaxSamples && webMic.preRollChunks.length > 1) {
                const dropped = webMic.preRollChunks.shift();
                webMic.preRollSamples -= dropped.length;
              }
            }
          };
          src.connect(proc);
          proc.connect(gain);
          gain.connect(ctx.destination);
          webMic.processor = proc;
          webMic.sinkGain = gain;
          webMic.usePcm = true;
        } catch {
          webMic.usePcm = false;
        }
      }

      webMic.active = true;
      webMic.inSpeech = false;
      webMic.speechFrames = 0;
      webMic.silenceFrames = 0;
      webMic.noiseFloor = 0.012;
      webMic.calibrated = 0;
      state.voiceActive = true;
      state.micMode = "listening";
      updateStatusPill();

      startInterimReflexSidecar();
      webMic.timer = setInterval(pollWebMicVad, 35);
    } catch (err) {
      showBubble("No mic active — plug in Ingenic & tap pill", 5000);
      stopWebMic();
    }
  }

  function startInterimReflexSidecar() {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR || !webMic.active) return;
    try {
      const rec = new SR();
      rec.continuous = true;
      rec.interimResults = true;
      rec.lang = "en-US";
      rec.onresult = (ev) => {
        if (!webMic.active || tts.speaking || performance.now() < tts.duckUntil) return;
        for (let i = ev.resultIndex; i < ev.results.length; i++) {
          const phrase = String(ev.results[i][0].transcript || "").trim();
          const norm = phrase.toLowerCase().replace(/[.!?]+$/, "").trim();
          if (!norm || !INSTANT_INTERIM_RE.test(norm)) continue;
          const now = performance.now();
          if (norm === webMic.lastInterimText && now - webMic.lastInterimFireAt < 2200) continue;
          webMic.lastInterimText = norm;
          webMic.lastInterimFireAt = now;
          webMic.inSpeech = false;
          webMic.speechFrames = 0;
          webMic.silenceFrames = 0;
          webMic.speechChunks = [];
          webMic.preRollChunks = [];
          webMic.preRollSamples = 0;
          if (webMic.recorder && webMic.recorder.state !== "inactive") {
            try { webMic.recorder.onstop = null; webMic.recorder.stop(); } catch {}
          }
          send({ type: "prompt", text: phrase });
        }
      };
      rec.onend = () => {
        if (webMic.active) setTimeout(startInterimReflexSidecar, 260);
      };
      rec.onerror = () => {};
      webMic.interimRec = rec;
      rec.start();
    } catch {}
  }

  function stopWebMic() {
    webMic.active = false;
    state.voiceActive = false;
    state.micMode = "off";
    if (webMic.timer) { clearInterval(webMic.timer); webMic.timer = 0; }
    if (webMic.interimRec) {
      try { webMic.interimRec.onend = null; webMic.interimRec.stop(); } catch {}
      webMic.interimRec = null;
    }
    if (webMic.processor) {
      try { webMic.processor.onaudioprocess = null; webMic.processor.disconnect(); } catch {}
      webMic.processor = null;
    }
    if (webMic.sinkGain) {
      try { webMic.sinkGain.disconnect(); } catch {}
      webMic.sinkGain = null;
    }
    if (webMic.recorder && webMic.recorder.state !== "inactive") {
      try { webMic.recorder.onstop = null; webMic.recorder.stop(); } catch {}
    }
    webMic.recorder = null;
    webMic.speechChunks = [];
    webMic.preRollChunks = [];
    webMic.preRollSamples = 0;
    webMic.inSpeech = false;
    if (webMic.ctx) { try { webMic.ctx.close(); } catch {} webMic.ctx = null; }
    if (webMic.stream) { webMic.stream.getTracks().forEach((t) => t.stop()); webMic.stream = null; }
    updateStatusPill();
  }

  function beginUtteranceRecorder() {
    webMic.startedAt = performance.now();
    if (webMic.usePcm) {
      webMic.speechChunks = webMic.preRollChunks.slice();
      webMic.preRollChunks = [];
      webMic.preRollSamples = 0;
      return;
    }
    if (!webMic.stream) return;
    const mime = MediaRecorder.isTypeSupported("audio/webm;codecs=opus") ? "audio/webm;codecs=opus" : "audio/webm";
    const mr = new MediaRecorder(webMic.stream, { mimeType: mime, audioBitsPerSecond: 64000 });
    webMic.chunks = [];
    mr.ondataavailable = (e) => { if (e.data && e.data.size > 0) webMic.chunks.push(e.data); };
    mr.onstop = () => {
      const dur = performance.now() - webMic.startedAt;
      const blob = new Blob(webMic.chunks, { type: mime });
      webMic.chunks = [];
      if (dur >= 260 && blob.size > 800) {
        uploadToGroqWhisper(blob, mime);
      } else if (webMic.active && webMic.uploadsInFlight === 0) {
        state.micMode = "listening";
        updateStatusPill();
      }
    };
    webMic.recorder = mr;
    mr.start(100);
  }

  function finishUtteranceRecorder() {
    if (webMic.usePcm) {
      const dur = performance.now() - webMic.startedAt;
      const chunks = webMic.speechChunks;
      const srcRate = webMic.ctx ? webMic.ctx.sampleRate : 16000;
      webMic.speechChunks = [];
      if (dur >= 260 && chunks.length > 0) {
        const wav = encodeWav16k(chunks, srcRate);
        if (wav && wav.size > 2048) {
          uploadToGroqWhisper(wav, "audio/wav");
          return;
        }
      }
      if (webMic.active && webMic.uploadsInFlight === 0) {
        state.micMode = "listening";
        updateStatusPill();
      }
      return;
    }
    if (webMic.recorder && webMic.recorder.state !== "inactive") {
      try { webMic.recorder.stop(); } catch {}
    }
  }

  async function uploadToGroqWhisper(blob, mime) {
    webMic.uploadsInFlight++;
    if (!webMic.inSpeech) {
      state.micMode = "transcribing";
      updateStatusPill();
    }
    try {
      const res = await fetch("/api/transcribe?run=1", {
        method: "POST",
        headers: { "Content-Type": mime },
        body: blob,
      });
      const data = await res.json();
      if (!res.ok || !data.ok) {
        showBubble(data.error || "Transcription failed", 4000);
      }
    } catch (err) {
      showBubble("Mic upload error", 3500);
    } finally {
      webMic.uploadsInFlight = Math.max(0, webMic.uploadsInFlight - 1);
      if (webMic.active && !webMic.inSpeech && webMic.uploadsInFlight === 0) {
        state.micMode = "listening";
        updateStatusPill();
      }
    }
  }

  function pollWebMicVad() {
    // Keep listening continuously even while a previous upload or desktop task is running!
    // Only duck while ZCursor's own TTS is speaking to prevent self-echo.
    if (!webMic.active || !webMic.analyser) return;
    if (tts.speaking || performance.now() < tts.duckUntil) return;
    webMic.analyser.getFloatTimeDomainData(webMic.data);
    let sum = 0;
    for (let i = 0; i < webMic.data.length; i++) {
      const v = webMic.data[i];
      sum += v * v;
    }
    const rms = Math.sqrt(sum / webMic.data.length);

    if (webMic.calibrated < 10) {
      webMic.calibrated++;
      webMic.noiseFloor = (webMic.noiseFloor * (webMic.calibrated - 1) + rms) / webMic.calibrated;
      return;
    }

    const thr = Math.max(0.016, webMic.noiseFloor * 2.35);
    const isVoice = rms > thr;
    if (!webMic.inSpeech) {
      if (isVoice) {
        webMic.speechFrames++;
        if (webMic.speechFrames >= 2) {
          webMic.inSpeech = true;
          webMic.silenceFrames = 0;
          send({ type: "voice_speech_start" });
          state.micMode = "speaking";
          updateStatusPill();
          beginUtteranceRecorder();
        }
      } else {
        webMic.speechFrames = 0;
        webMic.noiseFloor = webMic.noiseFloor * 0.96 + Math.min(rms, 0.05) * 0.04;
      }
    } else {
      if (isVoice) webMic.silenceFrames = 0;
      else webMic.silenceFrames++;
      const speechMs = performance.now() - webMic.startedAt;
      // Adaptive pause: 480ms (~14 frames) for short commands, 820ms (~23 frames) for multi-clause sentences
      const endSilenceFrames = speechMs >= 1300 ? 23 : 14;
      if (webMic.silenceFrames >= endSilenceFrames || speechMs >= 16000) {
        webMic.inSpeech = false;
        webMic.speechFrames = 0;
        webMic.silenceFrames = 0;
        finishUtteranceRecorder();
      }
    }
  }

  function submitPrompt() {
    const inp = $("promptInput");
    const txt = inp.value.trim();
    if (!txt) return;
    inp.value = "";
    send({ type: "prompt", text: txt });
  }

  // ---- Events ----
  $("drawerToggleBtn").addEventListener("click", () => toggleDrawer());
  $("micStopBtn").addEventListener("click", () => {
    const busy = state.status === "thinking" || state.status === "acting" || state.status === "confirm";
    if (busy) {
      stopTTS();
      send({ type: "stop" });
      return;
    }
    if (webMic.active) stopWebMic();
    else startWebMic();
  });

  const orbStage = $("orbStage");
  if (orbStage) {
    orbStage.addEventListener("mouseenter", () => {
      if (state.hoverLeaveTimer) { clearTimeout(state.hoverLeaveTimer); state.hoverLeaveTimer = 0; }
      state.orbHovered = true;
      orbStage.classList.add("hovered");
      syncHitRegions();
    });
    orbStage.addEventListener("mouseleave", () => {
      if (state.hoverLeaveTimer) clearTimeout(state.hoverLeaveTimer);
      state.hoverLeaveTimer = setTimeout(() => {
        state.hoverLeaveTimer = 0;
        state.orbHovered = false;
        orbStage.classList.remove("hovered");
        syncHitRegions();
      }, 220);
    });
  }

  $("closeBtn").addEventListener("click", (e) => {
    e.stopPropagation();
    state.orbHovered = false;
    if (orbStage) orbStage.classList.remove("hovered");
    stopTTS();
    const api = pyApi();
    if (api && api.hide_window) api.hide_window();
    else if (api && api.close_app) api.close_app();
  });

  $("sendBtn").addEventListener("click", submitPrompt);
  $("promptInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submitPrompt();
    }
  });

  $("modeActBtn").addEventListener("click", () => patch({ mode: "act" }));
  $("modeGuideBtn").addEventListener("click", () => patch({ mode: "guide" }));
  $("ttsBtn").addEventListener("click", () => {
    const next = state.config?.tts_enabled === false;
    if (!next) stopTTS();
    patch({ tts_enabled: next });
  });
  $("pinBtn").addEventListener("click", () => {
    const next = state.config?.always_on_top === false;
    patch({ always_on_top: next });
    const api = pyApi();
    if (api && api.set_always_on_top) api.set_always_on_top(next);
  });
  $("cockpitBtn").addEventListener("click", () => {
    const api = pyApi();
    if (api && api.open_cockpit) api.open_cockpit();
    else location.href = "/";
  });
  $("quitBtn").addEventListener("click", () => {
    stopTTS();
    stopWebMic();
    const api = pyApi();
    if (api && api.close_app) api.close_app();
    else window.close();
  });

  $("modelSelect").addEventListener("change", (e) => patch({ model: e.target.value }));
  $("effortSelect").addEventListener("change", (e) => patch({ thinking_level: e.target.value }));
  $("providerSelect").addEventListener("change", (e) => patch({ provider: e.target.value }));
  $("autoDeepToggle").addEventListener("change", (e) => patch({ auto_escalate_deep: e.target.checked }));
  $("ownInputToggle").addEventListener("change", (e) => patch({ own_input: e.target.checked }));
  $("overlayToggle").addEventListener("change", (e) => patch({ native_overlay: e.target.checked }));
  $("micSelect").addEventListener("change", (e) => {
    webMic.selectedDeviceId = e.target.value || "";
    if (webMic.active) {
      stopWebMic();
      startWebMic();
    }
  });

  $("confirmApproveBtn").addEventListener("click", () => {
    state.confirmOpen = false;
    $("confirmStrip").classList.add("hidden");
    updateStatusPill();
    syncWindowHeight();
    send({ type: "confirm_response", approved: true });
  });
  $("confirmDenyBtn").addEventListener("click", () => {
    state.confirmOpen = false;
    $("confirmStrip").classList.add("hidden");
    updateStatusPill();
    syncWindowHeight();
    send({ type: "confirm_response", approved: false });
  });

  if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
    navigator.mediaDevices.addEventListener("devicechange", async () => {
      const inputs = await refreshWebMicList();
      const ingenic = inputs.find((d) => PREFERRED_MIC_PATTERN.test(d.label || ""));
      if (ingenic && webMic.active && !PREFERRED_MIC_PATTERN.test(webMic.boundLabel)) {
        stopWebMic();
        startWebMic();
      }
    });
  }

  window.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      toggleDrawer();
    } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "d") {
      e.preventDefault();
      if (webMic.active) stopWebMic();
      else startWebMic();
    } else if (e.key === "Escape") {
      const now = performance.now();
      if (now - state.lastEscAt < 650) {
        state.lastEscAt = 0;
        stopTTS();
        send({ type: "stop" });
      } else {
        state.lastEscAt = now;
      }
    }
  });

  if ("ResizeObserver" in window && $("companionRoot")) {
    new ResizeObserver(() => scheduleHitRegionSync()).observe($("companionRoot"));
  }
  window.addEventListener("pywebviewready", () => scheduleHitRegionSync(true));
  window.addEventListener("load", () => scheduleHitRegionSync(true));
  window.addEventListener("resize", () => scheduleHitRegionSync());

  refreshWebMicList();
  connect();
  scheduleHitRegionSync(true);
})();
