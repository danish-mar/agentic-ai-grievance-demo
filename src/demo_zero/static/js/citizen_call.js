(function () {
  "use strict";

  let pc = null;
  let dc = null;
  let localStream = null;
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

  function handleDataEvent(raw) {
    let ev = null;
    try {
      ev = JSON.parse(raw);
    } catch (_) {
      return;
    }
    if (!ev || typeof ev !== "object") return;
    const type = ev.event_type || ev.type || "";
    if (type.includes("transcript") && ev.text) {
      const speaker = type.includes("input") || ev.role === "user" ? "You" : "AXIOM";
      appendTranscript(speaker, String(ev.text));
    } else if (ev.event_type === "interaction.status_update" && ev.status) {
      if ($("callSubtitle")) $("callSubtitle").textContent = `Status: ${ev.status}`;
    }
  }

  async function startCall() {
    showError("");
    const toggle = $("btnCallToggle");
    const label = $("btnCallLabel");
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

      pc = new RTCPeerConnection({
        iceServers: [
          { urls: "stun:stun.l.google.com:19302" },
          { urls: "stun:stun1.l.google.com:19302" },
        ],
      });
      localStream.getTracks().forEach((track) => pc.addTrack(track, localStream));

      pc.ontrack = (ev) => {
        const audio = $("remoteAudio");
        if (audio && ev.streams && ev.streams[0]) {
          audio.srcObject = ev.streams[0];
          audio.play().catch(() => {});
        }
      };

      dc = pc.createDataChannel("events");
      dc.onmessage = (ev) => handleDataEvent(ev.data);

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);

      // Wait for ICE gathering to finish (capped at 2s) so server gets reachable candidates
      if (pc.iceGatheringState !== "complete") {
        await new Promise((resolve) => {
          const timer = setTimeout(resolve, 2000);
          const check = () => {
            if (!pc || pc.iceGatheringState === "complete") {
              clearTimeout(timer);
              resolve();
            }
          };
          pc.addEventListener("icegatheringstatechange", check);
        });
      }
      const offerSdp = (pc.localDescription && pc.localDescription.sdp) || offer.sdp;

      const sep = sess.webrtcUrl.includes("?") ? "&" : "?";
      const sdpUrl = `${sess.webrtcUrl}${sep}auth_token=${encodeURIComponent(sess.authToken)}`;
      const sdpRes = await fetch(sdpUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
        },
        body: JSON.stringify({ offer_sdp: offerSdp }),
      });
      if (!sdpRes.ok) {
        const errText = await sdpRes.text().catch(() => "");
        throw new Error(`WebRTC negotiation failed (HTTP ${sdpRes.status}): ${errText.slice(0, 220)}`);
      }
      const sdpJson = await sdpRes.json();
      const answerSdp = sdpJson && sdpJson.answer_sdp;
      if (!answerSdp) {
        throw new Error("WebRTC negotiation response did not include answer_sdp.");
      }
      await pc.setRemoteDescription({ type: "answer", sdp: answerSdp });

      isLive = true;
      isMuted = false;
      setStatus("Live", "live");
      if ($("callSubtitle")) $("callSubtitle").textContent = "Full-duplex voice active · speak freely";
      if (label) label.textContent = "End Call";
      if (toggle) {
        toggle.classList.remove("bg-emerald-600", "hover:bg-emerald-500");
        toggle.classList.add("bg-red-600", "hover:bg-red-500");
        toggle.disabled = false;
      }
      if ($("btnMute")) $("btnMute").disabled = false;
      startTimer();
    } catch (err) {
      endCall();
      showError(err.message || "Could not start voice call.");
    }
  }

  function endCall() {
    isLive = false;
    isMuted = false;
    stopTimer();
    if (dc) {
      try { dc.close(); } catch (_) {}
      dc = null;
    }
    if (pc) {
      try { pc.close(); } catch (_) {}
      pc = null;
    }
    if (localStream) {
      localStream.getTracks().forEach((t) => t.stop());
      localStream = null;
    }
    setStatus("Ended", "idle");
    const toggle = $("btnCallToggle");
    const label = $("btnCallLabel");
    if (label) label.textContent = "Start Call";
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
