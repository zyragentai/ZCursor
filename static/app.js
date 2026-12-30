(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const state = {
    ws: null,
    config: null,
    status: "idle",
    activeStreamEl: null,
    lastEscAt: 0,
    voiceActive: false,
    recognition: null,
    mediaRecorder: null,
    audioChunks: [],
  };

  // ---- WebSocket Connection (auto-reconnect) ----
  function connect() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws`);
    state.ws = ws;

    ws.onopen = () => {
      setStatus("idle", "Connected");
    };

    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      handleMessage(msg);
    };

    ws.onclose = () => {
      setStatus("idle", "Reconnecting…");
      setTimeout(connect, 900);
    };
  }

  function send(payload) {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify(payload));
    }
  }

  // ---- Inbound Message Router ----
  function handleMessage(msg) {
    switch (msg.type) {
      case "init":
        applyConfig(msg.config);
        setStatus(msg.status || "idle", "Ready");
        renderAnnotations(msg.annotations || []);
        updateMetrics(msg.metrics || {});
        if (msg.warmup_ms != null) {
          const tag = (msg.config?.provider === "agy") ? "agy ACP" : "HTTP/2";
          $("warmupBadge").textContent = `${tag} · ${msg.warmup_ms}ms`;
        }
        break;
      case "warmup":
        if (msg.warmup_ms != null) {
          const tag = msg.provider === "agy" ? "agy ACP" : "HTTP/2";
          $("warmupBadge").textContent = `${tag} · ${msg.warmup_ms}ms`;
        }
        break;
      case "config":
        applyConfig(msg.config);
        break;
      case "frame":
        renderFrame(msg);
        break;
      case "status":
        setStatus(msg.status, msg.detail || "");
        break;
      case "metrics":
        updateMetrics(msg.metrics || {});
        break;
      case "run_start":
        if ($("modelWarnBanner") && !msg.escalated) {
          $("modelWarnBanner").classList.add("hidden");
        }
        onRunStart(msg);
        break;
      case "model_warning":
        if ($("modelWarnBanner")) {
          $("modelWarnText").textContent = msg.text || "Using Helium Medium for this deep task — might be slower.";
          $("modelWarnBanner").classList.remove("hidden");
        }
        appendCard("note", "Helium Medium", msg.text || "Escalated for deep task — might be slower.");
        break;
      case "text_delta":
        appendStreamText(msg.delta || "");
        break;
      case "thought_delta":
        // Keep UI ultra-clean; surface subtle activity in status
        $("subbarStatus").textContent = "Reasoning (LOW)…";
        break;
      case "action":
        appendActionRow(msg);
        break;
      case "annotations":
        renderAnnotations(msg.items || []);
        break;
      case "cursor":
        renderCursorRipple(msg.x, msg.y, msg.click);
        break;
      case "confirm_request":
        showConfirmModal(msg.action_summary, msg.risk_reason);
        break;
      case "run_done":
        hideConfirmModal();
        if ($("modelWarnBanner")) $("modelWarnBanner").classList.add("hidden");
        state.activeStreamEl = null;
        if (msg.summary) {
          $("subbarStatus").textContent = msg.summary;
        }
        break;
      case "error":
        hideConfirmModal();
        appendCard("error", "Error", msg.text || "Unknown error");
        break;
      case "voice_state":
        state.voiceActive = !!msg.live;
        $("micBtn").classList.toggle("active", state.voiceActive);
        $("skydivePill").classList.toggle("listening", msg.state === "speaking");
        $("micLabel").textContent = !msg.live ? "Live Voice" : (msg.state === "speaking" ? "Hearing…" : (msg.state === "transcribing" ? "STT…" : "Live ON"));
        if (msg.state === "speaking") setStatus("listening", "Hearing you…");
        else if (msg.live && state.status === "listening") setStatus("idle", "Live Voice ON · just talk");
        break;
      case "voice_transcript":
        $("subbarStatus").textContent = `Heard "${msg.text}" (${msg.stt_ms}ms)`;
        break;
      case "tts":
        speakText(msg.text || "");
        break;
      case "system_note":
        appendCard("note", "System", msg.text || "");
        break;
      case "session_reset":
        $("feedList").innerHTML = `<div class="empty-feed">Session cleared. Ready for your next command.</div>`;
        renderAnnotations([]);
        break;
    }
  }

  // ---- Rendering ----
  function renderFrame(msg) {
    const img = $("screenFeed");
    img.src = "data:image/jpeg;base64," + msg.b64;
    $("stagePlaceholder").classList.add("hidden");
    $("mGrab").textContent = `${msg.capture_ms}ms`;
    $("mEnc").textContent = `${msg.encode_ms}ms`;
    $("mKb").textContent = `${msg.kb}KB`;
    $("screenResLabel").textContent = `${msg.screen_w}×${msg.screen_h} → ${msg.w}×${msg.h}`;
  }

  function setStatus(status, detail) {
    state.status = status;
    const dot = $("statusDot");
    dot.className = "status-dot " + (status !== "idle" ? status : "");
    const label = detail || (status === "idle" ? "Ready" : status);
    $("statusText").textContent = label;
    if (detail) $("subbarStatus").textContent = detail;

    const busy = status === "thinking" || status === "acting" || status === "confirm";
    $("stopBtn").classList.toggle("hidden", !busy);
  }

  function updateMetrics(m) {
    if (m.ttft_ms != null) $("mTtft").textContent = `${m.ttft_ms}ms`;
    if (m.capture_ms != null) $("mGrab").textContent = `${m.capture_ms}ms`;
    if (m.encode_ms != null) $("mEnc").textContent = `${m.encode_ms}ms`;
    if (m.action_ms != null) $("mAct").textContent = `${m.action_ms}ms`;
    if (m.frame_kb != null) $("mKb").textContent = `${m.frame_kb}KB`;
  }

  function applyConfig(cfg) {
    if (!cfg) return;
    state.config = cfg;

    const prov = cfg.provider === "agy" ? "agy" : "api";
    $("modelChipLabel").textContent = `${prov} · ${cfg.model} · ${cfg.thinking_level}`;
    $("demoBadge").classList.toggle("hidden", !cfg.demo_mode);
    $("providerSelect").value = cfg.provider || "agy";
    $("providerHint").textContent = cfg.provider === "agy"
      ? (cfg.agy_available
          ? "Live via persistent `agy acp --stdio` session (signed-in Antigravity auth, zero API key needed)."
          : "`agy` CLI not detected on PATH — install agy or switch to Direct Gemini REST API.")
      : "Direct HTTP/2 SSE to generativelanguage.googleapis.com (requires GEMINI_API_KEY below).";

    $("modeGuideBtn").classList.toggle("active", cfg.mode === "guide");
    $("modeActBtn").classList.toggle("active", cfg.mode === "act");
    $("speedLabel").textContent = cfg.speed === "fastest" ? "Fast" : "Sharp";

    $("nativeOverlayBtn").classList.toggle("active", !!cfg.native_overlay);
    $("overlayToggle").checked = !!cfg.native_overlay;
    if ($("ownInputToggle")) $("ownInputToggle").checked = cfg.own_input !== false;
    if ($("autoDeepToggle")) $("autoDeepToggle").checked = cfg.auto_escalate_deep !== false;
    $("confirmToggle").checked = !!cfg.confirm_sensitive;
    $("demoToggle").checked = !!cfg.demo_mode;

    $("apiKeyStatus").textContent = cfg.provider === "agy"
      ? (cfg.agy_available ? "Not needed while using `agy` provider." : "Add a Gemini API key or install `agy`.")
      : (cfg.has_api_key
          ? "API key configured. Live Gemini REST requests active."
          : "No GEMINI_API_KEY set — Demo Mode active until you add a key or switch to `agy`.");

    // Populate model dropdown
    const sel = $("modelSelect");
    if (sel.options.length === 0 && Array.isArray(cfg.models)) {
      for (const m of cfg.models) {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = `${m.label} (${m.id})`;
        sel.appendChild(opt);
      }
    }
    const found = Array.from(sel.options).some((o) => o.value === cfg.model);
    if (!found) {
      const opt = document.createElement("option");
      opt.value = cfg.model;
      opt.textContent = `${cfg.model} (custom)`;
      sel.appendChild(opt);
    }
    sel.value = cfg.model;
    const preset = (cfg.models || []).find((m) => m.id === cfg.model);
    $("modelNotes").textContent = preset ? preset.notes : "Custom model ID active.";

    document.querySelectorAll(".think-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.level === cfg.thinking_level);
    });
  }

  function clearEmptyFeed() {
    const empty = $("feedList").querySelector(".empty-feed");
    if (empty) empty.remove();
  }

  function onRunStart(msg) {
    clearEmptyFeed();
    const list = $("feedList");

    const userCard = document.createElement("div");
    userCard.className = "feed-card user";
    userCard.innerHTML = `<div class="card-meta"><span>YOU · ${escapeHtml(msg.mode.toUpperCase())}</span><span>${escapeHtml(msg.model)}</span></div><div>${escapeHtml(msg.prompt)}</div>`;
    list.appendChild(userCard);

    const asstCard = document.createElement("div");
    asstCard.className = "feed-card assistant";
    asstCard.innerHTML = `<div class="card-meta"><span>SKYDIVE</span><span>${escapeHtml(msg.thinking_level)}</span></div><div class="stream-text"></div>`;
    list.appendChild(asstCard);
    state.activeStreamEl = asstCard.querySelector(".stream-text");
    list.scrollTop = list.scrollHeight;
  }

  function appendStreamText(delta) {
    if (!state.activeStreamEl) {
      onRunStart({ prompt: "", mode: state.config?.mode || "guide", model: state.config?.model || "", thinking_level: state.config?.thinking_level || "LOW" });
    }
    state.activeStreamEl.textContent += delta;
    $("feedList").scrollTop = $("feedList").scrollHeight;
  }

  function appendActionRow(msg) {
    clearEmptyFeed();
    const list = $("feedList");
    const row = document.createElement("div");
    row.className = "action-row";
    const coords = msg.x != null && msg.y != null ? ` (${msg.x},${msg.y})` : "";
    row.innerHTML = `
      <span class="action-tool">${escapeHtml(msg.name)}</span>
      <span class="action-label" title="${escapeHtml(msg.label || "")}">${escapeHtml(msg.label || "")}${coords}</span>
      <span class="action-ms">${msg.ms != null ? msg.ms + "ms" : ""}</span>
    `;
    list.appendChild(row);
    list.scrollTop = list.scrollHeight;
  }

  function appendCard(cls, title, text) {
    clearEmptyFeed();
    const list = $("feedList");
    const card = document.createElement("div");
    card.className = `feed-card ${cls}`;
    card.innerHTML = `<div class="card-meta"><span>${escapeHtml(title)}</span></div><div>${escapeHtml(text)}</div>`;
    list.appendChild(card);
    list.scrollTop = list.scrollHeight;
  }

  // ---- SVG Annotation Renderer (0..1000 normalized space) ----
  function renderAnnotations(items) {
    const layer = $("annotationsLayer");
    layer.innerHTML = "";
    const NS = "http://www.w3.org/2000/svg";

    for (const item of items) {
      const g = document.createElementNS(NS, "g");
      const x = clamp(Number(item.x ?? 500), 10, 990);
      const y = clamp(Number(item.y ?? 500), 10, 990);
      const rawColor = item.color || "#ff5c2b";
      const color = rawColor.toLowerCase() === "#38bdf8" ? "#ff5c2b" : rawColor;
      const shape = item.shape || "ring";
      let labelY = Math.max(36, y - 46);

      if (shape === "box") {
        const w = clamp(Number(item.width || 140), 40, 600);
        const h = clamp(Number(item.height || 70), 30, 500);
        const rect = document.createElementNS(NS, "rect");
        rect.setAttribute("x", String(x - w / 2));
        rect.setAttribute("y", String(y - h / 2));
        rect.setAttribute("width", String(w));
        rect.setAttribute("height", String(h));
        rect.setAttribute("rx", "10");
        rect.setAttribute("fill", color + "18");
        rect.setAttribute("stroke", color);
        rect.setAttribute("stroke-width", "3.5");
        g.appendChild(rect);
        labelY = Math.max(34, y - h / 2 - 24);
      } else if (shape === "arrow") {
        const sx = clamp(x - 85, 20, 980);
        const sy = clamp(y - 75, 20, 980);
        const line = document.createElementNS(NS, "line");
        line.setAttribute("x1", String(sx));
        line.setAttribute("y1", String(sy));
        line.setAttribute("x2", String(x));
        line.setAttribute("y2", String(y));
        line.setAttribute("stroke", color);
        line.setAttribute("stroke-width", "4.5");
        line.setAttribute("stroke-linecap", "round");
        g.appendChild(line);

        const dot = document.createElementNS(NS, "circle");
        dot.setAttribute("cx", String(x));
        dot.setAttribute("cy", String(y));
        dot.setAttribute("r", "10");
        dot.setAttribute("fill", color);
        dot.setAttribute("stroke", "#ffffff");
        dot.setAttribute("stroke-width", "2.5");
        g.appendChild(dot);
        labelY = Math.max(34, sy - 16);
      } else {
        const ring = document.createElementNS(NS, "circle");
        ring.setAttribute("cx", String(x));
        ring.setAttribute("cy", String(y));
        ring.setAttribute("r", "26");
        ring.setAttribute("stroke", color);
        ring.setAttribute("class", "ann-ring");
        g.appendChild(ring);

        const core = document.createElementNS(NS, "circle");
        core.setAttribute("cx", String(x));
        core.setAttribute("cy", String(y));
        core.setAttribute("r", "6");
        core.setAttribute("fill", color);
        core.setAttribute("stroke", "#ffffff");
        core.setAttribute("stroke-width", "2");
        g.appendChild(core);
      }

      if (item.text) {
        const txt = String(item.text).slice(0, 48);
        const estW = Math.min(340, Math.max(96, txt.length * 9 + 26));
        const bx = clamp(x, estW / 2 + 10, 990 - estW / 2);

        const pill = document.createElementNS(NS, "rect");
        pill.setAttribute("x", String(bx - estW / 2));
        pill.setAttribute("y", String(labelY - 17));
        pill.setAttribute("width", String(estW));
        pill.setAttribute("height", "28");
        pill.setAttribute("rx", "14");
        pill.setAttribute("fill", "#ffffff");
        pill.setAttribute("stroke", "#071a31");
        pill.setAttribute("stroke-width", "1.8");
        g.appendChild(pill);

        const label = document.createElementNS(NS, "text");
        label.setAttribute("x", String(bx));
        label.setAttribute("y", String(labelY + 2));
        label.setAttribute("text-anchor", "middle");
        label.setAttribute("fill", "#071a31");
        label.setAttribute("font-size", "14");
        label.setAttribute("font-weight", "600");
        label.setAttribute("font-family", "Segoe UI, sans-serif");
        label.textContent = txt;
        g.appendChild(label);
      }

      layer.appendChild(g);
    }
  }

  function renderCursorRipple(x, y, isClick) {
    const layer = $("cursorLayer");
    const NS = "http://www.w3.org/2000/svg";
    const c = document.createElementNS(NS, "circle");
    c.setAttribute("cx", String(clamp(Number(x ?? 500), 0, 1000)));
    c.setAttribute("cy", String(clamp(Number(y ?? 500), 0, 1000)));
    c.setAttribute("r", isClick ? "18" : "10");
    c.setAttribute("class", "cursor-ripple");
    layer.appendChild(c);
    setTimeout(() => c.remove(), 700);
  }

  // ---- Safety Confirmation ----
  function showConfirmModal(summary, reason) {
    $("confirmTitle").textContent = summary || "Approve sensitive action?";
    $("confirmReason").textContent = reason || "Skydive paused before performing a sensitive action.";
    $("confirmModal").classList.remove("hidden");
  }

  function hideConfirmModal() {
    $("confirmModal").classList.add("hidden");
  }

  // ---- Prompt Dispatch ----
  function submitPrompt(customText) {
    const input = $("promptInput");
    const text = (customText != null ? customText : input.value).trim();
    if (!text) return;
    if (customText == null) input.value = "";
    send({ type: "prompt", text });
  }

  // ---- Instant Neural TTS (Edge WebView2 Microsoft Natural Voices) ----
  const tts = { speaking: false, duckUntil: 0, voice: null };
  function pickNaturalVoice() {
    if (!("speechSynthesis" in window)) return null;
    const vs = window.speechSynthesis.getVoices() || [];
    return vs.find((v) => /aria.*natural|jenny.*natural|natural/i.test(v.name) && /^en/i.test(v.lang))
      || vs.find((v) => /^en/i.test(v.lang))
      || vs[0] || null;
  }
  if ("speechSynthesis" in window) {
    tts.voice = pickNaturalVoice();
    window.speechSynthesis.onvoiceschanged = () => { tts.voice = pickNaturalVoice(); };
  }
  function speakText(text) {
    const clean = String(text || "").replace(/\[Demo[^\]]*\]\s*/g, "").trim();
    if (!clean || state.config?.tts_enabled === false || !("speechSynthesis" in window)) return;
    try { window.speechSynthesis.cancel(); } catch {}
    const u = new SpeechSynthesisUtterance(clean.slice(0, 240));
    if (!tts.voice) tts.voice = pickNaturalVoice();
    if (tts.voice) u.voice = tts.voice;
    u.rate = 1.14;
    u.onstart = () => { tts.speaking = true; };
    u.onend = () => { tts.speaking = false; tts.duckUntil = performance.now() + 260; };
    u.onerror = () => { tts.speaking = false; };
    window.speechSynthesis.speak(u);
  }

  // ---- Always-On Live Web Mic (Web Audio VAD + Opus + Groq Whisper Turbo) ----
  const webMic = {
    active: false,
    stream: null,
    ctx: null,
    analyser: null,
    data: null,
    timer: 0,
    inSpeech: false,
    speechFrames: 0,
    silenceFrames: 0,
    noiseFloor: 0.012,
    calibrated: 0,
    recorder: null,
    chunks: [],
    startedAt: 0,
  };

  async function toggleVoice() {
    if (webMic.active) {
      stopVoice();
      return;
    }
    try {
      const baseAudio = { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 };
      let devs = navigator.mediaDevices.enumerateDevices ? await navigator.mediaDevices.enumerateDevices() : [];
      let ingenic = devs.find((d) => d.kind === "audioinput" && /ingenic/i.test(d.label || ""));
      let stream = await navigator.mediaDevices.getUserMedia({
        audio: ingenic && ingenic.deviceId ? { ...baseAudio, deviceId: { exact: ingenic.deviceId } } : baseAudio,
      });
      const trackLabel = (stream.getAudioTracks()[0] && stream.getAudioTracks()[0].label) || "";
      if (!/ingenic/i.test(trackLabel) && navigator.mediaDevices.enumerateDevices) {
        devs = await navigator.mediaDevices.enumerateDevices();
        ingenic = devs.find((d) => d.kind === "audioinput" && /ingenic/i.test(d.label || ""));
        if (ingenic && ingenic.deviceId) {
          stream.getTracks().forEach((t) => t.stop());
          stream = await navigator.mediaDevices.getUserMedia({
            audio: { ...baseAudio, deviceId: { exact: ingenic.deviceId } },
          });
        }
      }
      const boundLabel = (stream.getAudioTracks()[0] && stream.getAudioTracks()[0].label) || "Web Mic";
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
      webMic.active = true;
      webMic.inSpeech = false;
      webMic.speechFrames = 0;
      webMic.silenceFrames = 0;
      webMic.noiseFloor = 0.012;
      webMic.calibrated = 0;
      state.voiceActive = true;
      setVoiceUI(true, `Live ON · ${boundLabel}`);

      webMic.timer = setInterval(() => {
        if (!webMic.active || !webMic.analyser || tts.speaking || performance.now() < tts.duckUntil) return;
        webMic.analyser.getFloatTimeDomainData(webMic.data);
        let sum = 0;
        for (let i = 0; i < webMic.data.length; i++) sum += webMic.data[i] * webMic.data[i];
        const rms = Math.sqrt(sum / webMic.data.length);
        if (webMic.calibrated < 10) {
          webMic.calibrated++;
          webMic.noiseFloor = (webMic.noiseFloor * (webMic.calibrated - 1) + rms) / webMic.calibrated;
          return;
        }
        const thr = Math.max(0.018, webMic.noiseFloor * 2.4);
        const isVoice = rms > thr;
        if (!webMic.inSpeech) {
          if (isVoice) {
            webMic.speechFrames++;
            if (webMic.speechFrames >= 2) {
              webMic.inSpeech = true;
              webMic.silenceFrames = 0;
              send({ type: "voice_speech_start" });
              $("micLabel").textContent = "Hearing…";
              setStatus("listening", "Hearing you…");
              const mime = MediaRecorder.isTypeSupported("audio/webm;codecs=opus") ? "audio/webm;codecs=opus" : "audio/webm";
              const mr = new MediaRecorder(webMic.stream, { mimeType: mime, audioBitsPerSecond: 24000 });
              webMic.chunks = [];
              webMic.startedAt = performance.now();
              mr.ondataavailable = (e) => { if (e.data && e.data.size > 0) webMic.chunks.push(e.data); };
              mr.onstop = async () => {
                const dur = performance.now() - webMic.startedAt;
                const blob = new Blob(webMic.chunks, { type: mime });
                webMic.chunks = [];
                if (dur >= 320 && blob.size > 800) {
                  $("micLabel").textContent = "STT…";
                  try {
                    const r = await fetch("/api/transcribe?run=1", { method: "POST", headers: { "Content-Type": mime }, body: blob });
                    const d = await r.json();
                    if (d.text) $("subbarStatus").textContent = `Heard "${d.text}" (${d.stt_ms}ms)`;
                  } catch (e) {
                    appendCard("error", "Mic", "Transcribe failed: " + e.message);
                  }
                }
                if (webMic.active) {
                  $("micLabel").textContent = "Live ON";
                  if (state.status === "listening") setStatus("idle", "Live Web Mic ON · just speak");
                }
              };
              webMic.recorder = mr;
              mr.start(100);
            }
          } else {
            webMic.speechFrames = 0;
            webMic.noiseFloor = webMic.noiseFloor * 0.96 + Math.min(rms, 0.05) * 0.04;
          }
        } else {
          if (isVoice) webMic.silenceFrames = 0;
          else webMic.silenceFrames++;
          if (webMic.silenceFrames >= 9 || performance.now() - webMic.startedAt >= 12000) {
            webMic.inSpeech = false;
            webMic.speechFrames = 0;
            webMic.silenceFrames = 0;
            if (webMic.recorder && webMic.recorder.state !== "inactive") {
              try { webMic.recorder.stop(); } catch {}
            }
          }
        }
      }, 35);
    } catch (err) {
      appendCard("error", "Mic", "Web mic unavailable: " + err.message);
      stopVoice();
    }
  }

  function stopVoice() {
    webMic.active = false;
    state.voiceActive = false;
    if (webMic.timer) { clearInterval(webMic.timer); webMic.timer = 0; }
    if (webMic.recorder && webMic.recorder.state !== "inactive") {
      try { webMic.recorder.onstop = null; webMic.recorder.stop(); } catch {}
    }
    webMic.recorder = null;
    webMic.inSpeech = false;
    if (webMic.ctx) { try { webMic.ctx.close(); } catch {} webMic.ctx = null; }
    if (webMic.stream) {
      webMic.stream.getTracks().forEach((t) => t.stop());
      webMic.stream = null;
    }
    setVoiceUI(false, "Live Web Mic off");
  }

  function setVoiceUI(active, label) {
    $("micBtn").classList.toggle("active", active);
    $("skydivePill").classList.toggle("listening", active);
    $("micLabel").textContent = active ? "Live ON" : "Voice";
    if (active) $("subbarStatus").textContent = label;
    else if (state.status === "listening") setStatus("idle", "Ready");
  }

  function blobToBase64(blob) {
    return new Promise((resolve) => {
      const r = new FileReader();
      r.onloadend = () => resolve(String(r.result || "").split(",")[1] || "");
      r.readAsDataURL(blob);
    });
  }

  // ---- Drawer Controls ----
  function openDrawer() {
    $("drawerBackdrop").classList.remove("hidden");
    $("settingsDrawer").classList.remove("hidden");
  }
  function closeDrawer() {
    $("drawerBackdrop").classList.add("hidden");
    $("settingsDrawer").classList.add("hidden");
  }

  function patchConfig(patch) {
    send({ type: "config_patch", patch });
  }

  // ---- Event Listeners ----
  $("sendBtn").addEventListener("click", () => submitPrompt());
  $("promptInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submitPrompt();
    }
  });
  $("stopBtn").addEventListener("click", () => send({ type: "stop" }));
  $("clearAnnBtn").addEventListener("click", () => send({ type: "clear_annotations" }));
  $("resetBtn").addEventListener("click", () => send({ type: "reset" }));

  $("modeGuideBtn").addEventListener("click", () => patchConfig({ mode: "guide" }));
  $("modeActBtn").addEventListener("click", () => patchConfig({ mode: "act" }));
  $("speedToggleBtn").addEventListener("click", () => {
    const next = state.config?.speed === "fastest" ? "balanced" : "fastest";
    patchConfig({ speed: next });
  });
  $("nativeOverlayBtn").addEventListener("click", () => {
    patchConfig({ native_overlay: !state.config?.native_overlay });
  });
  $("micBtn").addEventListener("click", (e) => toggleVoice(e.shiftKey));

  $("confirmApproveBtn").addEventListener("click", () => {
    hideConfirmModal();
    send({ type: "confirm_response", approved: true });
  });
  $("confirmDenyBtn").addEventListener("click", () => {
    hideConfirmModal();
    send({ type: "confirm_response", approved: false });
  });

  $("modelChipBtn").addEventListener("click", openDrawer);
  $("settingsBtn").addEventListener("click", openDrawer);
  $("closeDrawerBtn").addEventListener("click", closeDrawer);
  $("drawerBackdrop").addEventListener("click", closeDrawer);

  $("providerSelect").addEventListener("change", (e) => patchConfig({ provider: e.target.value }));
  $("modelSelect").addEventListener("change", (e) => patchConfig({ model: e.target.value }));
  $("applyCustomModelBtn").addEventListener("click", () => {
    const val = $("customModelInput").value.trim();
    if (val) patchConfig({ model: val });
  });

  document.querySelectorAll(".think-btn").forEach((btn) => {
    btn.addEventListener("click", () => patchConfig({ thinking_level: btn.dataset.level }));
  });

  $("saveKeyBtn").addEventListener("click", () => {
    const key = $("apiKeyInput").value.trim();
    if (!key) return;
    patchConfig({ api_key: key, persist_api_key: true, demo_mode: false });
    $("apiKeyInput").value = "";
  });

  $("confirmToggle").addEventListener("change", (e) => patchConfig({ confirm_sensitive: e.target.checked }));
  $("overlayToggle").addEventListener("change", (e) => patchConfig({ native_overlay: e.target.checked }));
  if ($("ownInputToggle")) {
    $("ownInputToggle").addEventListener("change", (e) => patchConfig({ own_input: e.target.checked }));
  }
  if ($("autoDeepToggle")) {
    $("autoDeepToggle").addEventListener("change", (e) => patchConfig({ auto_escalate_deep: e.target.checked }));
  }
  $("demoToggle").addEventListener("change", (e) => patchConfig({ demo_mode: e.target.checked }));

  $("runBenchBtn").addEventListener("click", async () => {
    $("benchOut").textContent = "Benchmarking…";
    try {
      const res = await fetch("/api/benchmark");
      const data = await res.json();
      const lines = [
        `Model: ${data.model} (${data.thinking_level}) · Speed: ${data.speed}`,
        `HTTP/2 TLS Warmup: ${data.tls_warmup_ms ?? "n/a"} ms`,
        ...data.samples.map(
          (s, i) => `#${i + 1}: grab=${s.capture_ms}ms  enc=${s.encode_ms}ms  wall=${s.wall_ms}ms  (${s.kb}KB ${s.resolution})`
        ),
      ];
      $("benchOut").textContent = lines.join("\n");
    } catch (err) {
      $("benchOut").textContent = "Benchmark failed: " + err.message;
    }
  });

  document.querySelectorAll(".qp-chip").forEach((chip) => {
    chip.addEventListener("click", () => submitPrompt(chip.dataset.prompt));
  });

  // Global keyboard shortcuts inside HUD: Ctrl+D toggles Voice, Esc×2 kills run
  window.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "d") {
      e.preventDefault();
      toggleVoice(false);
    } else if (e.key === "Escape") {
      const now = performance.now();
      if (now - state.lastEscAt < 650) {
        state.lastEscAt = 0;
        send({ type: "stop" });
      } else {
        state.lastEscAt = now;
      }
    }
  });

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  // Show "⊟ Pill" button when running inside the native pywebview desktop GUI
  function initNativePillButton() {
    const btn = $("backToPillBtn");
    if (!btn) return;
    const show = () => btn.classList.remove("hidden");
    if (window.pywebview || location.search.includes("native=1")) show();
    window.addEventListener("pywebviewready", show);
    btn.addEventListener("click", () => {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.open_pill) {
        window.pywebview.api.open_pill();
      } else {
        location.href = "/pill";
      }
    });
  }

  initNativePillButton();
  connect();
})();
