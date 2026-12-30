(function () {
  "use strict";

  const INPUT_RATE = 16000;
  const OUTPUT_RATE = 24000;

  let ws = null;
  let localStream = null;
  let inputCtx = null;
  let outputCtx = null;
  let processorNode = null;
  let nextPlayTime = 0;
  let isLive = false;
  let isMuted = false;
  let isConnecting = false;
  let connectAttemptId = 0;
  let ringtoneAudio = null;
  let ringCtx = null;
  let ringPhaseTimer = null;
  let timerHandle = null;
  let startedAt = 0;
  const userTranscriptParts = [];

  function playSingleRingBurst(ctx, startOffset, durationSec) {
    // Classic dual-tone phone ringback (400Hz + 450Hz)
    const osc1 = ctx.createOscillator();
    const osc2 = ctx.createOscillator();
    const gain = ctx.createGain();
    osc1.type = "sine";
    osc2.type = "sine";
    osc1.frequency.value = 400;
    osc2.frequency.value = 450;
    gain.gain.setValueAtTime(0.0001, ctx.currentTime + startOffset);
    gain.gain.exponentialRampToValueAtTime(0.09, ctx.currentTime + startOffset + 0.04);
    gain.gain.setValueAtTime(0.09, ctx.currentTime + startOffset + durationSec - 0.05);
    gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + startOffset + durationSec);
    osc1.connect(gain);
    osc2.connect(gain);
    gain.connect(ctx.destination);
    osc1.start(ctx.currentTime + startOffset);
    osc2.start(ctx.currentTime + startOffset);
    osc1.stop(ctx.currentTime + startOffset + durationSec + 0.02);
    osc2.stop(ctx.currentTime + startOffset + durationSec + 0.02);
  }

  function startCallerTune() {
    stopCallerTune();
    // Phase 1: realistic double phone ring (~2.4s)
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      ringCtx = new AudioCtx();
      playSingleRingBurst(ringCtx, 0.05, 0.85);
      playSingleRingBurst(ringCtx, 1.25, 0.85);
    } catch (_) {}

    // Phase 2: transition smoothly into the MiSide caller tune
    ringPhaseTimer = setTimeout(() => {
      if (!isConnecting) return;
      if ($("callSubtitle")) $("callSubtitle").textContent = "Please wait, your call is being connected.";
      try {
        ringtoneAudio = new Audio("/api/call/ringtone");
        ringtoneAudio.loop = true;
        ringtoneAudio.volume = 0.4;
        ringtoneAudio.play().catch(() => {});
      } catch (_) {}
    }, 2400);
  }

  function stopCallerTune() {
    if (ringPhaseTimer) {
      clearTimeout(ringPhaseTimer);
      ringPhaseTimer = null;
    }
    if (ringCtx) {
      try { ringCtx.close(); } catch (_) {}
      ringCtx = null;
    }
    if (ringtoneAudio) {
      try {
        ringtoneAudio.pause();
        ringtoneAudio.currentTime = 0;
      } catch (_) {}
      ringtoneAudio = null;
    }
  }

  const $ = (id) => document.getElementById(id);

  let snowRaf = null;
  let snowFlakes = [];

  function startSnow() {
    const canvas = $("snowCanvas");
    if (!canvas) return;
    canvas.classList.add("snow-active");
    const resize = () => {
      canvas.width = window.innerWidth;
      canvas.height = window.innerHeight;
    };
    resize();
    if (!snowFlakes.length) {
      snowFlakes = Array.from({ length: 65 }, () => ({
        x: Math.random() * canvas.width,
        y: Math.random() * canvas.height,
        r: 1.8 + Math.random() * 3.2,
        vy: 0.7 + Math.random() * 1.4,
        vx: -0.4 + Math.random() * 0.8,
        a: 0.45 + Math.random() * 0.5,
      }));
    }
    const ctx = canvas.getContext("2d");
    const step = () => {
      if (!isConnecting) return;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      for (const f of snowFlakes) {
        f.y += f.vy;
        f.x += f.vx + Math.sin(f.y * 0.015) * 0.35;
        if (f.y > canvas.height + 8) {
          f.y = -8;
          f.x = Math.random() * canvas.width;
        }
        if (f.x > canvas.width + 8) f.x = -8;
        if (f.x < -8) f.x = canvas.width + 8;
        ctx.beginPath();
        ctx.arc(f.x, f.y, f.r, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(255, 255, 255, ${f.a})`;
        ctx.shadowColor = "rgba(148, 197, 232, 0.7)";
        ctx.shadowBlur = 4;
        ctx.fill();
      }
      snowRaf = requestAnimationFrame(step);
    };
    cancelAnimationFrame(snowRaf);
    snowRaf = requestAnimationFrame(step);
  }

  function stopSnow() {
    const canvas = $("snowCanvas");
    if (canvas) canvas.classList.remove("snow-active");
    if (snowRaf) {
      cancelAnimationFrame(snowRaf);
      snowRaf = null;
    }
  }

  function setStatus(label, state) {
    const pill = $("callStatusPill");
    const orb = $("callOrb");
    const halo = $("ringHalo");
    if (pill) pill.textContent = label;
    if (halo) halo.classList.toggle("hidden", state !== "connecting");
    if (orb) {
      orb.classList.remove("orb-idle", "orb-connecting", "orb-live", "orb-muted");
      orb.classList.add(
        state === "live"
          ? "orb-live"
          : state === "connecting"
            ? "orb-connecting"
            : state === "muted"
              ? "orb-muted"
              : "orb-idle"
      );
    }
  }

  function showError(msg) {
    const el = $("callError");
    if (!el) return;
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  let lastTranscriptSpeaker = "";
  let lastTranscriptSpan = null;

  function appendTranscript(speaker, text) {
    const log = $("transcriptLog");
    if (!log || !text) return;
    if (log.querySelector("p.italic")) log.innerHTML = "";

    // Coalesce streaming word/chunk deltas into one clean bubble per speaker turn
    if (speaker !== "System" && lastTranscriptSpeaker === speaker && lastTranscriptSpan) {
      lastTranscriptSpan.textContent += text;
    } else {
      const p = document.createElement("p");
      p.className = "leading-relaxed";
      const who = document.createElement("span");
      who.className =
        speaker === "You"
          ? "font-semibold text-[#1f6b56] mr-1.5"
          : speaker === "System"
            ? "font-semibold text-amber-700 mr-1.5"
            : "font-semibold text-[#0f5f76] mr-1.5";
      who.textContent = `${speaker}:`;
      const body = document.createElement("span");
      body.textContent = text;
      p.appendChild(who);
      p.appendChild(body);
      log.appendChild(p);
      lastTranscriptSpeaker = speaker === "System" ? "" : speaker;
      lastTranscriptSpan = speaker === "System" ? null : body;
    }

    const box = $("transcriptBox");
    if (box) box.scrollTop = box.scrollHeight;

    if (speaker === "You") {
      userTranscriptParts.push(text);
      const fileBtn = $("btnFileFromCall");
      if (fileBtn) fileBtn.disabled = false;
    }
  }

  function startTimer() {
    startedAt = Date.now();
    clearInterval(timerHandle);
    timerHandle = setInterval(() => {
      const s = Math.floor((Date.now() - startedAt) / 1000);
      const mm = String(Math.floor(s / 60)).padStart(2, "0");
      const ss = String(s % 60).padStart(2, "0");
      if ($("callTimer")) $("callTimer").textContent = `${mm}:${ss}`;
    }, 500);
  }

  function stopTimer() {
    clearInterval(timerHandle);
    timerHandle = null;
  }

  function floatTo16BitPCM(float32) {
    const pcm = new Int16Array(float32.length);
    for (let i = 0; i < float32.length; i++) {
      const s = Math.max(-1, Math.min(1, float32[i]));
      pcm[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
    }
    return pcm;
  }

  function downsampleBuffer(buffer, inputRate, targetRate) {
    if (inputRate === targetRate) return buffer;
    const ratio = inputRate / targetRate;
    const newLen = Math.round(buffer.length / ratio);
    const out = new Float32Array(newLen);
    let offsetResult = 0;
    let offsetBuffer = 0;
    while (offsetResult < newLen) {
      const nextOffsetBuffer = Math.round((offsetResult + 1) * ratio);
      let accum = 0;
      let count = 0;
      for (let i = offsetBuffer; i < nextOffsetBuffer && i < buffer.length; i++) {
        accum += buffer[i];
        count++;
      }
      out[offsetResult] = count > 0 ? accum / count : 0;
      offsetResult++;
      offsetBuffer = nextOffsetBuffer;
    }
    return out;
  }

  function arrayBufferToBase64(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = "";
    const chunkSize = 0x8000;
    for (let i = 0; i < bytes.length; i += chunkSize) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize));
    }
    return btoa(binary);
  }

  function playPcm24Base64(b64) {
    if (!outputCtx || !b64) return;
    if (outputCtx.state === "suspended") outputCtx.resume().catch(() => {});
    const binary = atob(b64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    const pcm16 = new Int16Array(bytes.buffer);
    const audioBuf = outputCtx.createBuffer(1, pcm16.length, OUTPUT_RATE);
    const channel = audioBuf.getChannelData(0);
    for (let i = 0; i < pcm16.length; i++) channel[i] = pcm16[i] / 0x8000;

    const src = outputCtx.createBufferSource();
    src.buffer = audioBuf;
    src.connect(outputCtx.destination);
    const now = outputCtx.currentTime;
    if (nextPlayTime < now) nextPlayTime = now + 0.02;
    src.start(nextPlayTime);
    nextPlayTime += audioBuf.duration;
  }

  function showTicketBanner(data) {
    const banner = $("ticketBanner");
    if (!banner || !data) return;
    banner.classList.remove("hidden");
    const dept = (data.department && data.department.department_name) || "Pending triage";
    banner.innerHTML = `
      <div class="font-semibold text-[#1f6b56]">Ticket Filed: <span class="font-mono text-[#0f1f30]">${data.grievance_id}</span></div>
      <div class="text-[#33465a]">Status: ${data.status || "Received"} · ${dept}</div>
      ${data.access_token ? `<div class="text-[11px] font-mono text-[#4b5d70] break-all">Token: ${data.access_token}</div>` : ""}
    `;
    try {
      const saved = JSON.parse(localStorage.getItem("axiom_ticket_tokens") || "{}");
      if (data.grievance_id && data.access_token) {
        saved[data.grievance_id] = data.access_token;
        localStorage.setItem("axiom_ticket_tokens", JSON.stringify(saved));
      }
    } catch (_) {}
  }

  async function executeCheckStatusTool(ev) {
    const args = ev.arguments || {};
    const gid = String(args.grievance_id || "").trim().toUpperCase();
    const tok = String(args.token || "").trim();
    if (!gid || !tok) {
      ws && ws.readyState === WebSocket.OPEN && ws.send(JSON.stringify({
        event_type: "function_result",
        call_id: ev.call_id,
        name: ev.name,
        is_error: true,
        result: { error: "Both grievance_id and private token are required." },
      }));
      return;
    }
    try {
      const res = await fetch(`/api/grievances/${encodeURIComponent(gid)}?token=${encodeURIComponent(tok)}`);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      appendTranscript("System", `Checked ${gid}: ${data.status}`);
      ws && ws.readyState === WebSocket.OPEN && ws.send(JSON.stringify({
        event_type: "function_result",
        call_id: ev.call_id,
        name: ev.name,
        is_error: false,
        result: {
          grievance_id: data.grievance_id,
          status: data.status,
          department: data.department_name || "Pending officer review",
          due_date: data.due_date || null,
          resolution_text: data.resolution_text || null,
        },
      }));
    } catch (err) {
      ws && ws.readyState === WebSocket.OPEN && ws.send(JSON.stringify({
        event_type: "function_result",
        call_id: ev.call_id,
        name: ev.name,
        is_error: true,
        result: { error: err.message || "Could not verify ticket." },
      }));
    }
  }

  async function executeFileGrievanceTool(ev) {
    const args = ev.arguments || {};
    const complaint = String(args.complaint || "").trim();
    const rawText = String(args.raw_text || complaint).trim();
    if (!complaint && !rawText) {
      ws && ws.send(JSON.stringify({
        event_type: "function_result",
        call_id: ev.call_id,
        name: ev.name,
        is_error: true,
        result: { error: "Missing complaint text." },
      }));
      return;
    }

    appendTranscript("System", `Filing grievance: ${complaint || rawText}`);
    try {
      const res = await fetch("/api/grievances", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          raw_text: rawText || complaint,
          normalized_english: complaint || rawText,
          language: String(args.language || "en"),
          broad_location_taluka: String(args.taluka || "Unknown"),
          broad_location_locality: String(args.locality || "Unknown"),
          intake_channel: "voice_call",
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      showTicketBanner(data);
      appendTranscript("System", `Registered ${data.grievance_id} (${data.status || "Received"})`);
      ws && ws.readyState === WebSocket.OPEN && ws.send(JSON.stringify({
        event_type: "function_result",
        call_id: ev.call_id,
        name: ev.name,
        is_error: false,
        // Never send secret access_token back to the model — keep it strictly on screen & localStorage
        result: {
          grievance_id: data.grievance_id,
          status: data.status,
          department: (data.department && data.department.department_name) || "Pending officer review",
          due_date: data.due_date || null,
        },
      }));
    } catch (err) {
      ws && ws.readyState === WebSocket.OPEN && ws.send(JSON.stringify({
        event_type: "function_result",
        call_id: ev.call_id,
        name: ev.name,
        is_error: true,
        result: { error: err.message || "Failed to file grievance." },
      }));
    }
  }

  function handleServerEvent(raw) {
    let ev = null;
    try {
      ev = JSON.parse(typeof raw === "string" ? raw : new TextDecoder().decode(raw));
    } catch (_) {
      return;
    }
    if (!ev || typeof ev !== "object") return;
    const type = ev.event_type || ev.type || "";

    if (type === "interaction.connected") {
      stopCallerTune();
      stopSnow();
      isConnecting = false;
      isLive = true;
      isMuted = false;
      setStatus("Live", "live");
      if ($("callSubtitle")) $("callSubtitle").textContent = "Vaani is listening · speak freely";
      if ($("btnCallLabel")) $("btnCallLabel").textContent = "End Call";
      const toggle = $("btnCallToggle");
      if (toggle) {
        toggle.classList.remove("bg-[#1f6b56]", "hover:bg-[#195947]");
        toggle.classList.add("bg-red-600", "hover:bg-red-500");
        toggle.disabled = false;
      }
      if ($("btnMute")) $("btnMute").disabled = false;
      startTimer();
      // Prompt Vaani to greet the caller first the moment the call connects
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(
          JSON.stringify({
            event_type: "input",
            content: [
              {
                type: "text",
                text: "The call just connected. Greet the caller first in English as Vaani, AXIOM ZERO's AI assistant ('Hello, I'm Vaani, AXIOM ZERO's AI assistant. Tell me, what's the problem?'), then adapt to whatever language the caller speaks next.",
              },
            ],
          })
        );
      }
      return;
    }

    if (type === "function_call" && ev.name === "file_grievance") {
      executeFileGrievanceTool(ev);
      return;
    }

    if (type === "function_call" && ev.name === "check_ticket_status") {
      executeCheckStatusTool(ev);
      return;
    }

    if (type === "output.audio.append" && ev.data) {
      playPcm24Base64(ev.data);
      return;
    }

    if (type.includes("transcript") && ev.text) {
      const isUser =
        type.includes("input") ||
        type.includes("user") ||
        ev.role === "user" ||
        ev.source === "user" ||
        ev.speaker === "user";
      appendTranscript(isUser ? "You" : "Vaani", String(ev.text));
      return;
    }

    if (type === "error") {
      const msg = (ev.error && (ev.error.message || JSON.stringify(ev.error))) || "Live API error.";
      showError(msg);
      endCall();
    }
  }

  async function startCall() {
    showError("");
    const myAttempt = ++connectAttemptId;
    isConnecting = true;
    const toggle = $("btnCallToggle");
    if (toggle) {
      toggle.disabled = false;
      toggle.classList.remove("bg-[#1f6b56]", "hover:bg-[#195947]");
      toggle.classList.add("bg-red-600", "hover:bg-red-500");
    }
    if ($("btnCallLabel")) $("btnCallLabel").textContent = "End Call";
    setStatus("Connecting…", "connecting");
    if ($("callSubtitle")) $("callSubtitle").textContent = "Ringing… please wait";

    // Soft Christmas snowfall + ringback + MiSide caller tune while connecting
    startSnow();
    startCallerTune();
    const holdMs = 7000 + Math.floor(Math.random() * 1001);
    const holdPromise = new Promise((resolve) => setTimeout(resolve, holdMs));

    try {
      const sessPromise = fetch("/api/call/session", { method: "POST" }).then(async (r) => {
        const body = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(body.error || `Failed to create live session (HTTP ${r.status}).`);
        return body;
      });
      const micPromise = navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });

      const [sess, stream] = await Promise.all([sessPromise, micPromise, holdPromise]);
      if (myAttempt !== connectAttemptId || !isConnecting) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      localStream = stream;

      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      inputCtx = new AudioCtx();
      outputCtx = new AudioCtx({ sampleRate: OUTPUT_RATE });
      nextPlayTime = 0;

      const wsUrl = `wss://generativelanguage.googleapis.com/v1beta/interactions/live?auth_token=${encodeURIComponent(sess.authToken)}`;
      ws = new WebSocket(wsUrl);
      ws.binaryType = "arraybuffer";

      ws.onopen = () => {
        ws.send(JSON.stringify({ event_type: "interaction.connect", id: sess.interactionId }));

        const source = inputCtx.createMediaStreamSource(localStream);
        processorNode = inputCtx.createScriptProcessor(4096, 1, 1);
        processorNode.onaudioprocess = (ev) => {
          if (!ws || ws.readyState !== WebSocket.OPEN || !isLive || isMuted) return;
          const rawFloat = ev.inputBuffer.getChannelData(0);
          const down = downsampleBuffer(rawFloat, inputCtx.sampleRate, INPUT_RATE);
          const pcm16 = floatTo16BitPCM(down);
          ws.send(
            JSON.stringify({
              event_type: "input.audio.append",
              data: arrayBufferToBase64(pcm16.buffer),
            })
          );
        };
        source.connect(processorNode);
        processorNode.connect(inputCtx.destination);
      };

      ws.onmessage = (ev) => handleServerEvent(ev.data);
      ws.onerror = () => {
        showError("WebSocket connection error. Check network / API key.");
        endCall();
      };
      ws.onclose = (ev) => {
        if (isLive) {
          endCall();
          if (ev.reason) showError(`Call ended (${ev.code}): ${ev.reason}`);
        }
      };
    } catch (err) {
      endCall();
      showError(err.message || "Could not start voice call.");
    }
  }

  function endCall() {
    connectAttemptId++;
    isConnecting = false;
    isLive = false;
    isMuted = false;
    lastTranscriptSpeaker = "";
    lastTranscriptSpan = null;
    stopCallerTune();
    stopSnow();
    stopTimer();
    if (processorNode) {
      try { processorNode.disconnect(); } catch (_) {}
      processorNode = null;
    }
    if (ws) {
      try { ws.close(); } catch (_) {}
      ws = null;
    }
    if (localStream) {
      localStream.getTracks().forEach((t) => t.stop());
      localStream = null;
    }
    if (inputCtx) {
      try { inputCtx.close(); } catch (_) {}
      inputCtx = null;
    }
    if (outputCtx) {
      try { outputCtx.close(); } catch (_) {}
      outputCtx = null;
    }
    setStatus("Ended", "idle");
    const toggle = $("btnCallToggle");
    if ($("btnCallLabel")) $("btnCallLabel").textContent = "Start Call";
    if (toggle) {
      toggle.classList.remove("bg-red-600", "hover:bg-red-500");
      toggle.classList.add("bg-[#1f6b56]", "hover:bg-[#195947]");
      toggle.disabled = false;
    }
    if ($("btnMute")) $("btnMute").disabled = true;
  }

  function toggleMute() {
    if (!localStream || !isLive) return;
    isMuted = !isMuted;
    localStream.getAudioTracks().forEach((t) => { t.enabled = !isMuted; });
    setStatus(isMuted ? "Muted" : "Live", isMuted ? "muted" : "live");
  }

  async function fileGrievanceFromCall() {
    const transcript = userTranscriptParts.join(" ").trim();
    if (!transcript) {
      showError("No caller transcript captured yet.");
      return;
    }
    const btn = $("btnFileFromCall");
    if (btn) btn.disabled = true;
    showError("");
    try {
      const res = await fetch("/api/grievances", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          raw_text: transcript,
          normalized_english: transcript,
          language: "en",
          broad_location_taluka: "Unknown",
          broad_location_locality: "Unknown",
          intake_channel: "voice_call",
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `Submission failed (HTTP ${res.status}).`);
      const banner = $("ticketBanner");
      if (banner) {
        banner.classList.remove("hidden");
        banner.innerHTML = `
          <div class="font-semibold text-emerald-300">Ticket Filed: <span class="font-mono">${data.grievance_id}</span></div>
          <div class="text-slate-200">Status: ${data.status || "Received"}</div>
          <div class="text-[11px] font-mono text-slate-300 break-all">Token: ${data.access_token || ""}</div>
        `;
      }
    } catch (err) {
      showError(err.message);
      if (btn) btn.disabled = false;
    }
  }

  function boot() {
    $("btnCallToggle")?.addEventListener("click", () => (isLive || isConnecting ? endCall() : startCall()));
    $("btnMute")?.addEventListener("click", toggleMute);
    $("btnFileFromCall")?.addEventListener("click", fileGrievanceFromCall);

    const statusForm = $("callStatusForm");
    if (statusForm) {
      statusForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const gid = ($("callStatusId")?.value || "").trim().toUpperCase();
        const tok = ($("callStatusTok")?.value || "").trim();
        const out = $("callStatusResult");
        if (!out) return;
        out.className = "rounded-lg px-3 py-2 text-[12px] bg-white border border-[#dce5ee] text-[#4b5d70]";
        out.textContent = "Checking…";
        try {
          const res = await fetch(`/api/grievances/${encodeURIComponent(gid)}?token=${encodeURIComponent(tok)}`);
          const data = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
          out.className = "rounded-lg px-3 py-2 text-[12px] bg-[#e6f4ee] border border-[#1f6b56]/25 text-[#0f1f30]";
          out.innerHTML = `<div class="font-semibold text-[#1f6b56]">${data.grievance_id} · ${data.status}</div><div class="text-[#33465a] mt-0.5">${data.department_name || "Pending officer review"}${data.due_date ? ` · Due ${data.due_date}` : ""}</div>`;
        } catch (err) {
          out.className = "rounded-lg px-3 py-2 text-[12px] bg-red-50 border border-red-200 text-[#b42318]";
          out.textContent = err.message || "Could not look up ticket.";
        }
      });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
