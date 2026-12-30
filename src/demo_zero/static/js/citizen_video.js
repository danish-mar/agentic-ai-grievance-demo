(function () {
  "use strict";

  const ALLOWED_VIDEO_EXT = new Set(["mp4", "webm", "mov"]);
  const ALLOWED_PHOTO_EXT = new Set(["jpg", "jpeg", "png", "webp"]);
  const ALLOWED_EXT = new Set([...ALLOWED_VIDEO_EXT, ...ALLOWED_PHOTO_EXT]);
  const ACCEPT_ATTR =
    ".mp4,.webm,.mov,.jpg,.jpeg,.png,.webp,video/mp4,video/webm,video/quicktime,image/jpeg,image/png,image/webp";
  const MAX_BYTES = 10 * 1024 * 1024; // 10 MB (matches backend MAX_VIDEO_BYTES)
  const DRAFT_KEY = "axiom_e05_draft_v1";

  let queuedVideoFiles = [];
  let queuedPreviewUrls = [];
  let autoUploadedForGid = "";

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

  function readDraft() {
    try {
      const raw = localStorage.getItem(DRAFT_KEY);
      return raw ? JSON.parse(raw) : {};
    } catch (_) {
      return {};
    }
  }

  function writeDraft(patch) {
    try {
      const current = readDraft();
      const next = { ...current, ...patch, saved_at: new Date().toISOString() };
      localStorage.setItem(DRAFT_KEY, JSON.stringify(next));
      return next;
    } catch (_) {
      return null;
    }
  }

  function getSavedToken(gid) {
    if (!gid) return "";
    if (window.currentTicketToken && document.getElementById("resTicketId")?.textContent?.trim() === gid) {
      return window.currentTicketToken;
    }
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

  function isPhotoFile(file) {
    if (!file) return false;
    const ext = (file.name || "").split(".").pop().toLowerCase();
    return ALLOWED_PHOTO_EXT.has(ext) || (file.type || "").startsWith("image/");
  }

  function validateFile(file) {
    if (!file) return "Please choose a video or photo file first.";
    const ext = (file.name || "").split(".").pop().toLowerCase();
    if (!ALLOWED_EXT.has(ext)) {
      return "Unsupported format. Allowed: MP4, WebM, MOV, JPG, PNG, or WebP.";
    }
    if (file.size <= 0) return "The selected file is empty.";
    if (file.size > MAX_BYTES) {
      return `File is too large (${formatBytes(file.size)}). Maximum allowed is 10 MB.`;
    }
    return null;
  }

  function uploadVideoXHR(gid, token, file, onProgress) {
    return new Promise((resolve, reject) => {
      const fd = new FormData();
      fd.append("video", file, file.name);
      const xhr = new XMLHttpRequest();
      xhr.open("POST", `/api/grievances/${encodeURIComponent(gid)}/videos`);
      xhr.setRequestHeader("X-Ticket-Token", token);
      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable && typeof onProgress === "function") {
          onProgress(Math.min(100, Math.round((ev.loaded / ev.total) * 100)));
        }
      };
      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) {
          try {
            resolve(JSON.parse(xhr.responseText || "{}"));
          } catch (_) {
            resolve({});
          }
        } else {
          let msg = `Upload failed (HTTP ${xhr.status}).`;
          try {
            const j = JSON.parse(xhr.responseText || "{}");
            if (j.error) msg = j.error;
          } catch (_) {
            // keep default error
          }
          reject(new Error(msg));
        }
      };
      xhr.onerror = () => reject(new Error("Network error during upload. Please try again."));
      xhr.send(fd);
    });
  }

  function mountAutoSaveDraft() {
    const textarea = document.getElementById("complaintInput");
    if (!textarea || textarea.dataset.autosaveBound === "1") return;
    textarea.dataset.autosaveBound = "1";

    // Subtle draft-saved pill next to "PII Screened"
    let badge = document.getElementById("autosaveStatusBadge");
    if (!badge) {
      const piiPill = textarea.closest(".civic-card")?.querySelector("span.rounded-full");
      if (piiPill && piiPill.parentElement) {
        const wrap = document.createElement("div");
        wrap.className = "flex items-center gap-2 shrink-0";
        piiPill.parentElement.insertBefore(wrap, piiPill);
        badge = document.createElement("span");
        badge.id = "autosaveStatusBadge";
        badge.className =
          "hidden inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-[#f4f7fa] text-[#5f7185] text-[11px] font-medium border border-[#dce5ee]";
        wrap.appendChild(badge);
        wrap.appendChild(piiPill);
      }
    }

    function setBadge(label, active) {
      if (!badge) return;
      if (!label) {
        badge.classList.add("hidden");
        return;
      }
      badge.classList.remove("hidden");
      badge.innerHTML = `<span class="w-1.5 h-1.5 rounded-full ${active ? "bg-[#1f7a5c]" : "bg-[#9db0c3]"}"></span>${esc(label)}`;
    }

    // Restore saved draft into complaint textarea if empty
    const saved = readDraft();
    const restoredText = saved.raw_text || saved.complaint_text || "";
    if (!textarea.value && restoredText) {
      textarea.value = restoredText;
      if (typeof window.updateCharCount === "function") window.updateCharCount();
      setBadge("Draft restored", true);
    }

    let timer = null;
    textarea.addEventListener("input", () => {
      setBadge("Saving…", false);
      clearTimeout(timer);
      timer = setTimeout(() => {
        const val = textarea.value;
        writeDraft({ raw_text: val });
        setBadge(val.trim() ? "Draft saved" : "", !!val.trim());
      }, 250);
    });

    ["editTaluka", "editLocality"].forEach((id) => {
      const el = document.getElementById(id);
      if (!el || el.dataset.autosaveBound === "1") return;
      el.dataset.autosaveBound = "1";
      el.addEventListener("input", () => {
        writeDraft(id === "editTaluka" ? { taluka: el.value } : { locality: el.value });
      });
    });
  }

  function mountSubmitCardVideoPicker() {
    const audioInput = document.getElementById("audioUpload");
    if (!audioInput || document.getElementById("btnAddVideoInline")) return;
    const toolbar = audioInput.parentElement;
    if (!toolbar) return;

    const divider = document.createElement("div");
    divider.className = "h-5 w-px bg-[#dce5ee] hidden sm:block";

    const btn = document.createElement("button");
    btn.id = "btnAddVideoInline";
    btn.type = "button";
    btn.className =
      "btn-tap inline-flex items-center gap-2 px-4 py-2 rounded-full bg-white border border-[#9db0c3] hover:border-[#0f1f30] text-[13px] font-medium text-[#0f1f30]";
    btn.innerHTML = `
      <svg class="w-4 h-4 text-[#0f1f30]" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24">
        <path stroke-linecap="round" stroke-linejoin="round" d="M15 10l4.553-2.276A1 1 0 0121 8.618v6.764a1 1 0 01-1.447.894L15 14M5 18h8a2 2 0 002-2V8a2 2 0 00-2-2H5a2 2 0 00-2 2v8a2 2 0 002 2z"/>
      </svg>
      <span>Attach Video / Photo</span>
    `;

    const fileInput = document.createElement("input");
    fileInput.type = "file";
    fileInput.id = "videoUploadInline";
    fileInput.accept = ACCEPT_ATTR;
    fileInput.multiple = true;
    fileInput.className = "hidden";

    btn.addEventListener("click", () => fileInput.click());

    toolbar.appendChild(divider);
    toolbar.appendChild(btn);
    toolbar.appendChild(fileInput);

    // Compact preview container right below the toolbar row
    const rowOuter = toolbar.parentElement;
    const previewBox = document.createElement("div");
    previewBox.id = "inlineVideoPreviewBox";
    previewBox.className = "hidden rounded-xl bg-[#f4f7fa] border border-[#dce5ee] p-3 space-y-2";
    rowOuter.parentElement.insertBefore(previewBox, rowOuter.nextSibling);

    function clearInlineVideo() {
      queuedPreviewUrls.forEach((u) => URL.revokeObjectURL(u));
      queuedPreviewUrls = [];
      queuedVideoFiles = [];
      fileInput.value = "";
      previewBox.innerHTML = "";
      previewBox.classList.add("hidden");
    }

    function renderInlineQueue(errorMsg) {
      if (!queuedVideoFiles.length && !errorMsg) {
        previewBox.innerHTML = "";
        previewBox.classList.add("hidden");
        return;
      }
      previewBox.classList.remove("hidden");
      const errHtml = errorMsg
        ? `<div class="text-[12px] text-[#b42318] flex items-center justify-between gap-2"><span>${esc(errorMsg)}</span></div>`
        : "";
      const itemsHtml = queuedVideoFiles
        .map((file, idx) => {
          const url = queuedPreviewUrls[idx];
          const thumbHtml = isPhotoFile(file)
            ? `<img src="${esc(url)}" alt="Preview" class="w-16 h-12 rounded-lg object-cover bg-white border border-[#dce5ee] shrink-0" />`
            : `<video src="${esc(url)}" class="w-16 h-12 rounded-lg object-cover bg-black shrink-0" muted playsinline preload="metadata"></video>`;
          return `
            <div class="flex items-center gap-3">
              ${thumbHtml}
              <div class="min-w-0 flex-1">
                <div class="text-[12px] font-semibold text-[#0f1f30] truncate">${esc(file.name)}</div>
                <div class="text-[11px] text-[#5f7185] tabular">${esc(formatBytes(file.size))}</div>
              </div>
              <button type="button" data-qidx="${idx}" class="inline-video-remove text-[11.5px] text-[#b42318] font-semibold hover:underline shrink-0">Remove</button>
            </div>
          `;
        })
        .join("");
      const footer = queuedVideoFiles.length
        ? `<div class="text-[11px] text-[#5f7185] pt-0.5">${queuedVideoFiles.length} file${queuedVideoFiles.length === 1 ? "" : "s"} queued · uploads automatically when you submit</div>`
        : "";
      previewBox.innerHTML = `${errHtml}<div class="space-y-2">${itemsHtml}</div>${footer}`;
      previewBox.querySelectorAll(".inline-video-remove").forEach((rm) => {
        rm.addEventListener("click", () => {
          const i = Number(rm.dataset.qidx);
          if (queuedPreviewUrls[i]) URL.revokeObjectURL(queuedPreviewUrls[i]);
          queuedPreviewUrls.splice(i, 1);
          queuedVideoFiles.splice(i, 1);
          renderInlineQueue("");
        });
      });
    }

    fileInput.addEventListener("change", () => {
      const files = Array.from(fileInput.files || []);
      if (!files.length) return;
      let firstErr = "";
      for (const file of files) {
        const err = validateFile(file);
        if (err) {
          if (!firstErr) firstErr = `${file.name}: ${err}`;
          continue;
        }
        queuedVideoFiles.push(file);
        queuedPreviewUrls.push(URL.createObjectURL(file));
      }
      fileInput.value = "";
      autoUploadedForGid = "";
      renderInlineQueue(firstErr);
    });

    // Expose clear helper so post-submit auto-upload cleans up preview
    window._axiomClearInlineVideo = clearInlineVideo;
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
          <div class="text-[11px] font-semibold uppercase tracking-wider text-[#5f7185]">Video &amp; Photo Evidence</div>
          <p class="text-[12px] text-[#4b5d70]">Attach a video (.mp4, .webm, .mov) or photo (.jpg, .png, .webp · max 10 MB) for <span class="font-mono font-semibold text-[#0f1f30]">${esc(gid)}</span>.</p>
        </div>
        <span class="text-[11px] font-mono text-[#7a8da1] video-count"></span>
      </div>
      <div class="flex flex-col sm:flex-row sm:items-center gap-2.5">
        <input type="file" accept="${ACCEPT_ATTR}"
          class="video-file-input block w-full text-[12px] text-[#33465a] file:mr-3 file:py-1.5 file:px-3 file:rounded-full file:border-0 file:text-[12px] file:font-semibold file:bg-[#0f1f30] file:text-white hover:file:bg-[#1a334e] cursor-pointer" />
        <button type="button" class="video-upload-btn btn-tap shrink-0 px-4 py-1.5 rounded-full bg-[#1f6b56] hover:bg-[#195947] text-white text-[12px] font-semibold disabled:opacity-50" disabled>
          Upload Media
        </button>
      </div>
      <div class="video-preview-wrap hidden rounded-lg border border-[#dce5ee] bg-white p-2 space-y-1.5">
        <div class="flex items-center justify-between text-[11px] text-[#5f7185]">
          <span class="video-preview-name font-medium text-[#0f1f30] truncate"></span>
          <span class="video-preview-size tabular shrink-0 ml-2"></span>
        </div>
        <div class="video-preview-slot"></div>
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
    const previewSlot = card.querySelector(".video-preview-slot");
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
      if (previewSlot) previewSlot.innerHTML = "";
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
            const isPhoto = v.kind === "photo" || (v.mime_type || "").startsWith("image/");
            const mediaHtml = isPhoto
              ? `<img src="${esc(src)}" alt="${esc(v.original_filename)}" class="w-full max-h-60 object-contain rounded bg-white border border-[#dce5ee]" />`
              : `<video src="${esc(src)}" class="w-full max-h-48 rounded bg-black" controls playsinline preload="metadata"></video>`;
            return `
              <div class="rounded-lg bg-white border border-[#dce5ee] p-2.5 space-y-2">
                <div class="flex items-center justify-between gap-2 text-[11.5px]">
                  <span class="font-medium text-[#0f1f30] truncate">${esc(v.original_filename)}</span>
                  <div class="flex items-center gap-2 shrink-0">
                    <span class="font-mono text-[#7a8da1] tabular">${esc((v.format || "").toUpperCase())} · ${esc(formatBytes(v.size_bytes))}</span>
                    <button type="button" data-vid="${esc(v.video_id)}" class="video-del-btn text-[#b42318] hover:underline font-semibold">Remove</button>
                  </div>
                </div>
                ${mediaHtml}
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

    async function doUpload(file) {
      const err = validateFile(file);
      if (err) {
        showFeedback(err, true);
        return;
      }
      clearFeedback();
      uploadBtn.disabled = true;
      progressWrap.classList.remove("hidden");
      progressBar.style.width = "0%";
      progressPct.textContent = "0%";
      try {
        await uploadVideoXHR(gid, token, file, (pct) => {
          progressBar.style.width = `${pct}%`;
          progressPct.textContent = `${pct}%`;
        });
        progressWrap.classList.add("hidden");
        showFeedback("Video uploaded and linked to your ticket.", false);
        selectedFile = null;
        fileInput.value = "";
        clearPreview();
        loadList();
      } catch (uploadErr) {
        progressWrap.classList.add("hidden");
        showFeedback(uploadErr.message || "Upload failed.", true);
        uploadBtn.disabled = false;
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
      if (previewSlot) {
        previewSlot.innerHTML = isPhotoFile(file)
          ? `<img src="${esc(previewUrl)}" alt="Preview" class="w-full max-h-48 object-contain rounded bg-white" />`
          : `<video src="${esc(previewUrl)}" class="w-full max-h-48 rounded bg-black" controls muted playsinline preload="metadata"></video>`;
      }
      previewWrap.classList.remove("hidden");
    });

    uploadBtn.addEventListener("click", () => {
      if (selectedFile) doUpload(selectedFile);
    });

    loadList();

    // Auto-upload any queued photos/videos attached on the Submit Complaint card
    if (queuedVideoFiles.length && autoUploadedForGid !== gid) {
      const filesToSend = queuedVideoFiles.slice();
      autoUploadedForGid = gid;
      if (typeof window._axiomClearInlineVideo === "function") {
        window._axiomClearInlineVideo();
      }
      (async () => {
        for (const f of filesToSend) {
          await doUpload(f);
        }
      })();
    }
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

  function clearSubmittedDraft() {
    try {
      const current = readDraft();
      const next = { ...current };
      delete next.raw_text;
      delete next.complaint_text;
      delete next.taluka;
      delete next.locality;
      delete next.idempotency_key;
      delete next.draft_id;
      delete next.recovery_nonce;
      next.saved_at = new Date().toISOString();
      localStorage.setItem(DRAFT_KEY, JSON.stringify(next));
    } catch (_) {
      // ignore storage errors
    }
    const ta = document.getElementById("complaintInput");
    if (ta) {
      ta.value = "";
      if (typeof window.updateCharCount === "function") window.updateCharCount();
    }
    const badge = document.getElementById("autosaveStatusBadge");
    if (badge) badge.classList.add("hidden");
  }

  function installFetchAutoUploadHook() {
    if (window._axiomVideoFetchHooked || typeof window.fetch !== "function") return;
    window._axiomVideoFetchHooked = true;
    const origFetch = window.fetch.bind(window);
    window.fetch = async function (...args) {
      const resp = await origFetch(...args);
      try {
        const reqUrl = typeof args[0] === "string" ? args[0] : (args[0] && args[0].url) || "";
        const reqInit = args[1] || {};
        const method = String(reqInit.method || (args[0] && args[0].method) || "GET").toUpperCase();
        if (method === "POST" && /\/api\/grievances(?:\?|$)/.test(reqUrl) && (resp.status === 201 || resp.status === 200)) {
          const isCreated = resp.status === 201;
          const clone = resp.clone();
          clone.json().then((data) => {
            const gid = data && data.grievance_id;
            const tok = (data && data.access_token) || (gid && getSavedToken(gid));
            if (isCreated && gid) {
              clearSubmittedDraft();
            }
            if (gid && tok && queuedVideoFiles.length && autoUploadedForGid !== gid) {
              const filesToSend = queuedVideoFiles.slice();
              autoUploadedForGid = gid;
              if (typeof window._axiomClearInlineVideo === "function") {
                window._axiomClearInlineVideo();
              }
              (async () => {
                for (const f of filesToSend) {
                  await uploadVideoXHR(gid, tok, f).catch(() => {});
                }
                const resSection = document.getElementById("resultSection");
                if (resSection) {
                  resSection.querySelectorAll(".citizen-video-card").forEach((c) => c.remove());
                  resSection.querySelectorAll("[data-video-bound-gid]").forEach((el) => {
                    el.dataset.videoBoundGid = "";
                  });
                }
                syncResultSection();
              })();
            }
          }).catch(() => {});
        }
      } catch (_) {
        // never break the original fetch response
      }
      return resp;
    };
  }

  function boot() {
    installFetchAutoUploadHook();
    mountAutoSaveDraft();
    mountSubmitCardVideoPicker();
    syncResultSection();
    syncTrackSection();

    const resIdEl = document.getElementById("resTicketId");
    const resSection = document.getElementById("resultSection");
    if (resIdEl) {
      new MutationObserver(() => syncResultSection()).observe(resIdEl, {
        childList: true,
        characterData: true,
        subtree: true,
      });
    }
    if (resSection) {
      new MutationObserver(() => syncResultSection()).observe(resSection, {
        attributes: true,
        attributeFilter: ["class"],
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
