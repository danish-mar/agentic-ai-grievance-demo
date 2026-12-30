(function () {
  "use strict";

  const ALLOWED_EXT = new Set(["mp4", "webm", "mov"]);
  const MAX_BYTES = 10 * 1024 * 1024; // 10 MB (matches backend MAX_VIDEO_BYTES)

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    if (n >= 1024) return `${(n / 1024).toFixed(0)} KB`;
    return `${n} B`;
  }

  function getSavedToken(gid) {
    if (!gid) return "";
    const map = window.ticketTokens || {};
    if (map[gid]) return map[gid];
    try {
      const stored = JSON.parse(localStorage.getItem("axiom_ticket_tokens") || "{}");
      if (stored && stored[gid]) return stored[gid];
    } catch (_) {
      // ignore storage errors
    }
    const trackId = (document.getElementById("trackIdInput")?.value || "").trim();
    const trackTok = (document.getElementById("trackTokenInput")?.value || "").trim();
    if (trackId === gid && trackTok) return trackTok;
    const resTok = (document.getElementById("resToken")?.textContent || "").trim();
    const resId = (document.getElementById("resTicketId")?.textContent || "").trim();
    if (resId === gid && resTok && resTok !== "(not returned)") return resTok;
    return "";
  }

  function validateFile(file) {
    if (!file) return "Please choose a video file first.";
    const ext = (file.name || "").split(".").pop().toLowerCase();
    if (!ALLOWED_EXT.has(ext)) {
      return "Unsupported format. Please select an MP4, WebM, or MOV video.";
    }
    if (file.size <= 0) return "The selected video file is empty.";
    if (file.size > MAX_BYTES) {
      return `Video is too large (${formatBytes(file.size)}). Maximum allowed is 10 MB.`;
    }
    return null;
  }

  function buildWidget(container, gid, token) {
    if (!container || !gid || !token) return;
    if (container.dataset.videoBoundGid === gid && container.querySelector(".citizen-video-card")) {
      return;
    }
    container.dataset.videoBoundGid = gid;

    const old = container.querySelector(".citizen-video-card");
    if (old) old.remove();

    const card = document.createElement("div");
    card.className = "citizen-video-card rounded-xl bg-[#f4f7fa] border border-[#dce5ee] p-4 space-y-3 mt-3";
    card.innerHTML = `
      <div class="flex items-center justify-between gap-2">
        <div>
          <div class="text-[11px] font-semibold uppercase tracking-wider text-[#5f7185]">Video Evidence</div>
          <p class="text-[12px] text-[#4b5d70]">Attach a short clip (.mp4, .webm, or .mov · max 10 MB) for <span class="font-mono font-semibold text-[#0f1f30]">${esc(gid)}</span>.</p>
        </div>
        <span class="text-[11px] font-mono text-[#7a8da1] video-count"></span>
      </div>
      <div class="flex flex-col sm:flex-row sm:items-center gap-2.5">
        <input type="file" accept=".mp4,.webm,.mov,video/mp4,video/webm,video/quicktime"
          class="video-file-input block w-full text-[12px] text-[#33465a] file:mr-3 file:py-1.5 file:px-3 file:rounded-full file:border-0 file:text-[12px] file:font-semibold file:bg-[#0f1f30] file:text-white hover:file:bg-[#1a334e] cursor-pointer" />
        <button type="button" class="video-upload-btn btn-tap shrink-0 px-4 py-1.5 rounded-full bg-[#1f6b56] hover:bg-[#195947] text-white text-[12px] font-semibold disabled:opacity-50" disabled>
          Upload Video
        </button>
      </div>
      <div class="video-preview-wrap hidden rounded-lg border border-[#dce5ee] bg-white p-2 space-y-1.5">
        <div class="flex items-center justify-between text-[11px] text-[#5f7185]">
          <span class="video-preview-name font-medium text-[#0f1f30] truncate"></span>
          <span class="video-preview-size tabular shrink-0 ml-2"></span>
        </div>
        <video class="video-preview-el w-full max-h-48 rounded bg-black" controls muted playsinline preload="metadata"></video>
      </div>
      <div class="video-progress-wrap hidden space-y-1">
        <div class="flex justify-between text-[11px] text-[#5f7185] tabular">
          <span>Uploading…</span>
          <span class="video-progress-pct font-mono font-semibold text-[#0f1f30]">0%</span>
        </div>
        <div class="h-1.5 rounded-full bg-slate-200 overflow-hidden">
          <div class="video-progress-bar h-full bg-[#1f6b56] transition-all duration-150" style="width:0%"></div>
        </div>
      </div>
      <div class="video-feedback hidden rounded-lg px-3 py-2 text-[12px]"></div>
      <div class="video-list space-y-2"></div>
    `;

    container.appendChild(card);

    const fileInput = card.querySelector(".video-file-input");
    const uploadBtn = card.querySelector(".video-upload-btn");
    const previewWrap = card.querySelector(".video-preview-wrap");
    const previewName = card.querySelector(".video-preview-name");
    const previewSize = card.querySelector(".video-preview-size");
    const previewEl = card.querySelector(".video-preview-el");
    const progressWrap = card.querySelector(".video-progress-wrap");
    const progressBar = card.querySelector(".video-progress-bar");
    const progressPct = card.querySelector(".video-progress-pct");
    const feedbackEl = card.querySelector(".video-feedback");
    const listEl = card.querySelector(".video-list");
    const countEl = card.querySelector(".video-count");

    let previewUrl = null;
    let selectedFile = null;

    function showFeedback(msg, isError) {
      feedbackEl.textContent = msg;
      feedbackEl.className = isError
        ? "video-feedback rounded-lg px-3 py-2 text-[12px] bg-red-50 border border-red-200 text-[#b42318]"
        : "video-feedback rounded-lg px-3 py-2 text-[12px] bg-[#e6f4ee] border border-[#1f6b56]/25 text-[#1f6b56]";
    }

    function clearFeedback() {
      feedbackEl.className = "video-feedback hidden";
      feedbackEl.textContent = "";
    }

    function clearPreview() {
      if (previewUrl) {
        URL.revokeObjectURL(previewUrl);
        previewUrl = null;
      }
      previewEl.removeAttribute("src");
      previewEl.load();
      previewWrap.classList.add("hidden");
    }

    async function loadList() {
      try {
        const res = await fetch(`/api/grievances/${encodeURIComponent(gid)}/videos`, {
          headers: { "X-Ticket-Token": token },
        });
        if (!res.ok) return;
        const data = await res.json();
        const items = data.items || [];
        countEl.textContent = items.length ? `${items.length} uploaded` : "None yet";
        listEl.innerHTML = items
          .map((v) => {
            const src = `${v.url}?token=${encodeURIComponent(token)}`;
            return `
              <div class="rounded-lg bg-white border border-[#dce5ee] p-2.5 space-y-2">
                <div class="flex items-center justify-between gap-2 text-[11.5px]">
                  <span class="font-medium text-[#0f1f30] truncate">${esc(v.original_filename)}</span>
                  <div class="flex items-center gap-2 shrink-0">
                    <span class="font-mono text-[#7a8da1] tabular">${esc((v.format || "").toUpperCase())} · ${esc(formatBytes(v.size_bytes))}</span>
                    <button type="button" data-vid="${esc(v.video_id)}" class="video-del-btn text-[#b42318] hover:underline font-semibold">Remove</button>
                  </div>
                </div>
                <video src="${esc(src)}" class="w-full max-h-48 rounded bg-black" controls playsinline preload="metadata"></video>
              </div>
            `;
          })
          .join("");
        listEl.querySelectorAll(".video-del-btn").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const vid = btn.dataset.vid;
            btn.disabled = true;
            const dr = await fetch(`/api/grievances/${encodeURIComponent(gid)}/videos/${encodeURIComponent(vid)}`, {
              method: "DELETE",
              headers: { "X-Ticket-Token": token },
            });
            if (dr.ok) {
              showFeedback("Video removed.", false);
              loadList();
            } else {
              showFeedback("Could not remove video.", true);
              btn.disabled = false;
            }
          });
        });
      } catch (_) {
        // leave list empty on transient network error
      }
    }

    fileInput.addEventListener("change", () => {
      clearFeedback();
      clearPreview();
      const file = fileInput.files && fileInput.files[0];
      const err = validateFile(file);
      if (err) {
        selectedFile = null;
        uploadBtn.disabled = true;
        if (file) showFeedback(err, true);
        return;
      }
      selectedFile = file;
      uploadBtn.disabled = false;
      previewName.textContent = file.name;
      previewSize.textContent = formatBytes(file.size);
      previewUrl = URL.createObjectURL(file);
      previewEl.src = previewUrl;
      previewWrap.classList.remove("hidden");
    });

    uploadBtn.addEventListener("click", () => {
      if (!selectedFile) return;
      const err = validateFile(selectedFile);
      if (err) {
        showFeedback(err, true);
        return;
      }
      clearFeedback();
      uploadBtn.disabled = true;
      progressWrap.classList.remove("hidden");
      progressBar.style.width = "0%";
      progressPct.textContent = "0%";

      const fd = new FormData();
      fd.append("video", selectedFile, selectedFile.name);

      const xhr = new XMLHttpRequest();
      xhr.open("POST", `/api/grievances/${encodeURIComponent(gid)}/videos`);
      xhr.setRequestHeader("X-Ticket-Token", token);

      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable) {
          const pct = Math.min(100, Math.round((ev.loaded / ev.total) * 100));
          progressBar.style.width = `${pct}%`;
          progressPct.textContent = `${pct}%`;
        }
      };

      xhr.onload = () => {
        progressWrap.classList.add("hidden");
        if (xhr.status >= 200 && xhr.status < 300) {
          showFeedback("Video uploaded and linked to your ticket.", false);
          selectedFile = null;
          fileInput.value = "";
          clearPreview();
          loadList();
        } else {
          let msg = `Upload failed (HTTP ${xhr.status}).`;
          try {
            const j = JSON.parse(xhr.responseText || "{}");
            if (j.error) msg = j.error;
          } catch (_) {
            // keep default error
          }
          showFeedback(msg, true);
          uploadBtn.disabled = false;
        }
      };

      xhr.onerror = () => {
        progressWrap.classList.add("hidden");
        showFeedback("Network error during upload. Please try again.", true);
        uploadBtn.disabled = false;
      };

      xhr.send(fd);
    });

    loadList();
  }

  function syncResultSection() {
    const resIdEl = document.getElementById("resTicketId");
    const resSection = document.getElementById("resultSection");
    if (!resIdEl || !resSection || resSection.classList.contains("hidden")) return;
    const gid = (resIdEl.textContent || "").trim();
    const token = getSavedToken(gid);
    const host = resSection.querySelector(".lg\\:col-span-3") || resSection;
    if (gid && token) buildWidget(host, gid, token);
  }

  function syncTrackSection() {
    const trackResult = document.getElementById("trackResult");
    if (!trackResult || trackResult.classList.contains("hidden")) return;
    const m = (trackResult.textContent || "").match(/\bGRV-\d+\b/);
    const gid = m ? m[0] : (document.getElementById("trackIdInput")?.value || "").trim();
    const token = getSavedToken(gid);
    if (gid && token) buildWidget(trackResult, gid, token);
  }

  function boot() {
    syncResultSection();
    syncTrackSection();
    const resIdEl = document.getElementById("resTicketId");
    if (resIdEl) {
      new MutationObserver(() => syncResultSection()).observe(resIdEl, {
        childList: true,
        characterData: true,
        subtree: true,
      });
    }
    const trackResult = document.getElementById("trackResult");
    if (trackResult) {
      new MutationObserver((mutations) => {
        if (mutations.some((m) => m.target === trackResult && m.type === "childList")) {
          trackResult.dataset.videoBoundGid = "";
        }
        syncTrackSection();
      }).observe(trackResult, { childList: true, attributes: true, attributeFilter: ["class"] });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
