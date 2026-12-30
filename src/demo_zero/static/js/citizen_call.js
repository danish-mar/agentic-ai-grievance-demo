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
  let timerHandle = null;
  let startedAt = 0;
  const userTranscriptParts = [];

  const $ = (id) => document.getElementById(id);

  function setStatus(label, state) {
    const pill = $("callStatusPill");
    const orb = $("callOrb");
    if (pill) pill.textContent = label;
    if (orb) {
      orb.classList.remove("orb-idle", "orb-live", "orb-muted");
      orb.classList.add(state === "live" ? "orb-live" : state === "muted" ? "orb-muted" : "orb-idle");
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

  function appendTranscript(speaker, text) {
    const log = $("transcriptLog");
    if (!log || !text) return;
    if (log.querySelector("p.italic")) log.innerHTML = "";
    const p = document.createElement("p");
    const who = document.createElement("span");
    who.className = speaker === "You" ? "font-semibold text-emerald-300 mr-1.5" : "font-semibold text-sky-300 mr-1.5";
    who.textContent = `${speaker}:`;
    const body = document.createElement("span");
    body.textContent = text;
    p.appendChild(who);
    p.appendChild(body);
    log.appendChild(p);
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
      <div class="font-semibold text-emerald-300">Ticket Filed: <span class="font-mono">${data.grievance_id}</span></div>
      <div class="text-slate-200">Status: ${data.status || "Received"} · ${dept}</div>
      ${data.access_token ? `<div class="text-[11px] font-mono text-slate-300 break-all">Token: ${data.access_token}</div>` : ""}
    `;
    try {
      const saved = JSON.parse(localStorage.getItem("axiom_ticket_tokens") || "{}");
      if (data.grievance_id && data.access_token) {
        saved[data.grievance_id] = data.access_token;
        localStorage.setItem("axiom_ticket_tokens", JSON.stringify(saved));
      }
    } catch (_) {}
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
      isLive = true;
      isMuted = false;
      setStatus("Live", "live");
      if ($("callSubtitle")) $("callSubtitle").textContent = "Full-duplex voice active · speak freely";
      if ($("btnCallLabel")) $("btnCallLabel").textContent = "End Call";
      const toggle = $("btnCallToggle");
      if (toggle) {
        toggle.classList.remove("bg-emerald-600", "hover:bg-emerald-500");
        toggle.classList.add("bg-red-600", "hover:bg-red-500");
        toggle.disabled = false;
      }
      if ($("btnMute")) $("btnMute").disabled = false;
      startTimer();
      return;
    }

    if (type === "function_call" && ev.name === "file_grievance") {
      executeFileGrievanceTool(ev);
      return;
    }

    if (type === "output.audio.append" && ev.data) {
      playPcm24Base64(ev.data);
      return;
    }

    if (type.includes("transcript") && ev.text) {
      const speaker = type.includes("input") || ev.role === "user" ? "You" : "AXIOM";
      appendTranscript(speaker, String(ev.text));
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
    const toggle = $("btnCallToggle");
    if (toggle) toggle.disabled = true;
    setStatus("Connecting…", "idle");

    try {
      const sessRes = await fetch("/api/call/session", { method: "POST" });
      const sess = await sessRes.json().catch(() => ({}));
      if (!sessRes.ok) {
        throw new Error(sess.error || `Failed to create live session (HTTP ${sessRes.status}).`);
      }

      localStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });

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
    isLive = false;
    isMuted = false;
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
      toggle.classList.add("bg-emerald-600", "hover:bg-emerald-500");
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
    $("btnCallToggle")?.addEventListener("click", () => (isLive ? endCall() : startCall()));
    $("btnMute")?.addEventListener("click", toggleMute);
    $("btnFileFromCall")?.addEventListener("click", fileGrievanceFromCall);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
