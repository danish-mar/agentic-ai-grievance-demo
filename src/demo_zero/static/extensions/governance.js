/* Governance extension screens (Danish: D5 policy page, D6 offline submit). */
(function () {
  "use strict";

  if (typeof window === "undefined" || !window.AxiomExt) return;
  const Ext = window.AxiomExt;

  function esc(v) {
    return Ext.esc(v);
  }

  function renderVersionRows(versions) {
    if (!versions || !versions.length) {
      return (
        '<tr><td colspan="6" class="px-3 py-3 text-[12px] text-slate-500 text-center">' +
        "No live policy versions activated yet." +
        "</td></tr>"
      );
    }
    return versions
      .map(function (v) {
        const s = v.summary && typeof v.summary === "object" ? v.summary : {};
        const isActive = String(v.status || "").toUpperCase() === "ACTIVE";
        const badgeCls = isActive
          ? "bg-emerald-50 text-emerald-700 border-emerald-200"
          : "bg-slate-50 text-slate-600 border-slate-200";
        return (
          '<tr class="border-t border-slate-100 hover:bg-slate-50/70">' +
          '<td class="px-3 py-2 font-mono text-[12px] font-semibold text-slate-800">' +
          esc(v.version_id) +
          "</td>" +
          '<td class="px-3 py-2">' +
          '<span class="inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-semibold ' +
          badgeCls +
          '">' +
          esc(v.status || "UNKNOWN") +
          "</span></td>" +
          '<td class="px-3 py-2 text-[12px] text-slate-600">' +
          esc(s.departments ?? "-") +
          " / " +
          esc(s.categories ?? "-") +
          " / " +
          esc(s.local_rules ?? "-") +
          "</td>" +
          '<td class="px-3 py-2 text-[12px] text-slate-600">' +
          esc(s.open_reevaluated ?? 0) +
          " checked · " +
          esc(s.open_updated ?? 0) +
          " updated · " +
          esc(s.held_preserved ?? 0) +
          " held</td>" +
          '<td class="px-3 py-2 text-[12px] text-slate-500">' +
          esc(v.source_label || "-") +
          "</td>" +
          '<td class="px-3 py-2 font-mono text-[11px] text-slate-500">' +
          esc(v.activated_at || "-") +
          "</td>" +
          "</tr>"
        );
      })
      .join("");
  }

  async function renderPolicyPanel(container, ctx) {
    const authHeaders = function () {
      return Object.assign(
        { "Content-Type": "application/json" },
        ctx && typeof ctx.headers === "function" ? ctx.headers() : {}
      );
    };

    container.innerHTML =
      '<div class="rounded-xl border border-slate-200 bg-white p-4 text-[13px] text-slate-500">' +
      "Loading live policy versions…" +
      "</div>";

    let data = null;
    try {
      data = await Ext.api("/api/governance/policies", { headers: authHeaders() });
    } catch (err) {
      if (ctx.isStale()) return;
      container.innerHTML =
        '<div class="rounded-xl border border-red-200 bg-red-50 p-4 text-[12px] text-red-700">' +
        "Could not load live policies: " +
        esc(err && err.message ? err.message : String(err)) +
        "</div>";
      return;
    }

    if (ctx.isStale()) return;
    const activeVersion = (data && data.active_version) || "V1 (CSV Baseline)";
    const versions = Array.isArray(data && data.versions) ? data.versions : [];

    container.innerHTML =
      '<div class="space-y-4">' +
      '<div class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white p-4">' +
      "<div>" +
      '<div class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">Live Policy Engine (E01)</div>' +
      '<div class="mt-0.5 flex items-center gap-2">' +
      '<span class="text-[15px] font-bold text-slate-900">Active Policy:</span>' +
      '<span data-d5-active class="inline-flex items-center rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 font-mono text-[12px] font-bold text-emerald-700">' +
      esc(activeVersion) +
      "</span>" +
      "</div>" +
      "</div>" +
      '<button type="button" data-d5-refresh class="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-[12px] font-semibold text-slate-700 hover:bg-slate-50">' +
      "Refresh" +
      "</button>" +
      "</div>" +
      '<div class="overflow-x-auto rounded-xl border border-slate-200 bg-white">' +
      '<div class="border-b border-slate-100 px-4 py-2.5 text-[12px] font-semibold text-slate-700">Version History</div>' +
      '<table class="w-full border-collapse text-left">' +
      '<thead class="bg-slate-50 text-[11px] font-semibold uppercase tracking-wider text-slate-500">' +
      "<tr>" +
      '<th class="px-3 py-2">Version</th>' +
      '<th class="px-3 py-2">Status</th>' +
      '<th class="px-3 py-2">Depts / Cats / Rules</th>' +
      '<th class="px-3 py-2">Open Tickets</th>' +
      '<th class="px-3 py-2">Source</th>' +
      '<th class="px-3 py-2">Activated</th>' +
      "</tr>" +
      "</thead>" +
      "<tbody>" +
      renderVersionRows(versions) +
      "</tbody>" +
      "</table>" +
      "</div>" +
      '<div class="rounded-xl border border-slate-200 bg-white p-4 space-y-4">' +
      "<div>" +
      '<div class="text-[13px] font-semibold text-slate-900">Upload &amp; Activate Policy CSVs (Zero Restart)</div>' +
      '<div class="text-[12px] text-slate-500">Pick all 4 CSV files from a policy folder (e.g. <code>V2</code>, <code>V3</code>, <code>V4</code>, or test <code>invalid_V3</code>). Invalid packs are rejected without modifying the active policy.</div>' +
      "</div>" +
      '<label class="block text-[11.5px] font-semibold text-slate-700">Policy Version ID' +
      '<input data-d5-version type="text" placeholder="e.g. V2, V3, V4" class="mt-1 w-full sm:w-56 rounded-lg border border-slate-300 bg-slate-50 px-3 py-1.5 font-mono text-[12px] text-slate-800 focus:border-slate-500 focus:bg-white focus:outline-none" />' +
      "</label>" +
      '<div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">' +
      '<label class="block rounded-lg border border-slate-200 bg-slate-50/70 p-2.5 text-[11.5px] font-semibold text-slate-700">department_directory.csv' +
      '<input data-d5-csv="departments" type="file" accept=".csv,text/csv" class="mt-1.5 block w-full text-[11px] font-normal text-slate-600" />' +
      "</label>" +
      '<label class="block rounded-lg border border-slate-200 bg-slate-50/70 p-2.5 text-[11.5px] font-semibold text-slate-700">grievance_category_master.csv' +
      '<input data-d5-csv="categories" type="file" accept=".csv,text/csv" class="mt-1.5 block w-full text-[11px] font-normal text-slate-600" />' +
      "</label>" +
      '<label class="block rounded-lg border border-slate-200 bg-slate-50/70 p-2.5 text-[11.5px] font-semibold text-slate-700">local_rules.csv' +
      '<input data-d5-csv="local_rules" type="file" accept=".csv,text/csv" class="mt-1.5 block w-full text-[11px] font-normal text-slate-600" />' +
      "</label>" +
      '<label class="block rounded-lg border border-slate-200 bg-slate-50/70 p-2.5 text-[11.5px] font-semibold text-slate-700">fields.csv' +
      '<input data-d5-csv="fields" type="file" accept=".csv,text/csv" class="mt-1.5 block w-full text-[11px] font-normal text-slate-600" />' +
      "</label>" +
      "</div>" +
      '<div class="flex flex-wrap items-center gap-2">' +
      '<button type="button" data-d5-activate-csv class="rounded-lg bg-slate-900 px-4 py-1.5 text-[12px] font-semibold text-white hover:bg-slate-800">Validate &amp; Activate CSVs</button>' +
      '<span data-d5-status class="text-[12px] text-slate-500"></span>' +
      "</div>" +
      '<div data-d5-visualizer class="hidden rounded-xl border border-slate-200 bg-slate-950 p-4 text-slate-100">' +
      '<style>' +
      '@keyframes d5VoxelPop{0%{opacity:.12;transform:scale(.45)}65%{opacity:1;transform:scale(1.08)}100%{opacity:1;transform:scale(1)}}' +
      '@keyframes d5NodePulse{0%,100%{box-shadow:0 0 0 0 rgba(16,185,129,.45)}50%{box-shadow:0 0 0 6px rgba(16,185,129,0)}}' +
      '.d5-voxel{width:18px;height:18px;border-radius:3px;background:#1e293b;border:1px solid #334155;transition:background .2s ease,border-color .2s ease}' +
      '.d5-voxel.is-built{background:linear-gradient(135deg,#10b981,#059669);border-color:#34d399;animation:d5VoxelPop .34s cubic-bezier(.22,1,.36,1) forwards}' +
      '.d5-voxel.is-grass{background:linear-gradient(180deg,#4ade80 0%,#4ade80 32%,#92400e 33%,#78350f 100%);border-color:#86efac;animation:d5VoxelPop .34s cubic-bezier(.22,1,.36,1) forwards}' +
      '.d5-voxel.is-err{background:linear-gradient(135deg,#ef4444,#b91c1c);border-color:#fca5a5}' +
      '.d5-csv-node{border:1px solid #334155;background:#0f172a;border-radius:8px;padding:7px 9px;font-size:10.5px;transition:all .22s ease}' +
      '.d5-csv-node.is-ok{border-color:#10b981;background:rgba(16,185,129,.12);color:#a7f3d0;animation:d5NodePulse 1.1s ease 2}' +
      '.d5-csv-node.is-err{border-color:#ef4444;background:rgba(239,68,68,.15);color:#fecaca}' +
      '@media (prefers-reduced-motion:reduce){.d5-voxel.is-built,.d5-voxel.is-grass,.d5-csv-node.is-ok{animation:none}}' +
      '</style>' +
      '<div class="grid grid-cols-1 sm:grid-cols-3 gap-3 items-center">' +
      '<div class="space-y-2">' +
      '<div data-d5-node="departments" class="d5-csv-node font-mono">departments.csv</div>' +
      '<div data-d5-node="categories" class="d5-csv-node font-mono">categories.csv</div>' +
      "</div>" +
      '<div class="flex flex-col items-center gap-2">' +
      '<div data-d5-grid class="grid grid-cols-4 gap-1 p-2 rounded-lg border border-slate-800 bg-slate-900/90">' +
      Array.from({ length: 16 }).map(function (_, i) { return '<div class="d5-voxel" data-v="' + i + '"></div>'; }).join("") +
      "</div>" +
      '<div data-d5-stage class="font-mono text-[10.5px] text-emerald-300 text-center">Ready to build chunks…</div>' +
      "</div>" +
      '<div class="space-y-2">' +
      '<div data-d5-node="local_rules" class="d5-csv-node font-mono">local_rules.csv</div>' +
      '<div data-d5-node="fields" class="d5-csv-node font-mono">fields.csv</div>' +
      "</div>" +
      "</div>" +
      "</div>" +
      '<div data-d5-feedback class="hidden"></div>' +
      '<details class="pt-1 border-t border-slate-100">' +
      '<summary class="cursor-pointer select-none text-[11.5px] font-medium text-slate-500 hover:text-slate-800">Advanced: paste raw JSON snapshot instead</summary>' +
      '<div class="mt-2.5 space-y-2">' +
      '<textarea data-d5-json rows="5" placeholder=\'{"version_id":"V4","departments":[...],"categories":[...],"local_rules":[...],"fields":[...]}\' class="w-full rounded-lg border border-slate-300 bg-slate-50 p-2.5 font-mono text-[12px] text-slate-800 focus:border-slate-500 focus:bg-white focus:outline-none"></textarea>' +
      '<button type="button" data-d5-activate class="rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 text-[12px] font-semibold text-slate-700 hover:bg-slate-50">Activate JSON</button>' +
      "</div>" +
      "</details>" +
      "</div>" +
      "</div>";

    const refreshBtn = container.querySelector("[data-d5-refresh]");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", function () {
        if (ctx && typeof ctx.refresh === "function") ctx.refresh();
      });
    }

    const activateBtn = container.querySelector("[data-d5-activate]");
    const activateCsvBtn = container.querySelector("[data-d5-activate-csv]");
    const versionInput = container.querySelector("[data-d5-version]");
    const jsonBox = container.querySelector("[data-d5-json]");
    const statusEl = container.querySelector("[data-d5-status]");
    const feedbackEl = container.querySelector("[data-d5-feedback]");

    function parseCsvWithBom(rawText) {
      const text = String(rawText || "").replace(/^\uFEFF/, "");
      const rows = [];
      let row = [];
      let field = "";
      let inQuotes = false;
      for (let i = 0; i < text.length; i++) {
        const ch = text[i];
        const next = text[i + 1];
        if (inQuotes) {
          if (ch === '"' && next === '"') {
            field += '"';
            i++;
          } else if (ch === '"') {
            inQuotes = false;
          } else {
            field += ch;
          }
        } else {
          if (ch === '"') {
            inQuotes = true;
          } else if (ch === ",") {
            row.push(field);
            field = "";
          } else if (ch === "\r" && next === "\n") {
            row.push(field);
            rows.push(row);
            row = [];
            field = "";
            i++;
          } else if (ch === "\n" || ch === "\r") {
            row.push(field);
            rows.push(row);
            row = [];
            field = "";
          } else {
            field += ch;
          }
        }
      }
      if (field.length || row.length) {
        row.push(field);
        rows.push(row);
      }
      if (!rows.length) return [];
      const headers = rows[0].map(function (h) {
        return String(h || "").trim();
      });
      const out = [];
      for (let r = 1; r < rows.length; r++) {
        const vals = rows[r];
        if (!vals.some(function (v) { return String(v || "").trim() !== ""; })) continue;
        const obj = {};
        headers.forEach(function (h, idx) {
          if (h) obj[h] = vals[idx] !== undefined ? String(vals[idx]).trim() : "";
        });
        out.push(obj);
      }
      return out;
    }

    async function submitSnapshot(parsed, triggerBtn) {
      if (!statusEl || !feedbackEl) return;
      feedbackEl.classList.add("hidden");
      feedbackEl.innerHTML = "";
      const visEl = container.querySelector("[data-d5-visualizer]");
      const stageEl = container.querySelector("[data-d5-stage]");
      const voxels = visEl ? Array.from(visEl.querySelectorAll(".d5-voxel")) : [];
      const nodes = visEl ? Array.from(visEl.querySelectorAll(".d5-csv-node")) : [];
      let buildTimer = null;
      if (visEl) {
        visEl.classList.remove("hidden");
        voxels.forEach(function (v) { v.className = "d5-voxel"; });
        nodes.forEach(function (n) { n.className = "d5-csv-node font-mono"; });
        if (stageEl) stageEl.textContent = "Generating policy & RAG chunks…";
        const order = ["departments", "categories", "local_rules", "fields"];
        order.forEach(function (k, idx) {
          setTimeout(function () {
            const node = visEl.querySelector('[data-d5-node="' + k + '"]');
            if (node && !node.classList.contains("is-err")) node.classList.add("is-ok");
          }, idx * 140);
        });
        let step = 0;
        buildTimer = setInterval(function () {
          if (step < voxels.length) {
            voxels[step].classList.add(step < 4 ? "is-grass" : "is-built");
            step++;
          } else {
            clearInterval(buildTimer);
            buildTimer = null;
          }
        }, 70);
      }
      if (triggerBtn) triggerBtn.disabled = true;
      statusEl.textContent = "Validating & activating…";
      try {
        const res = await Ext.api("/api/governance/policies/activate", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify(parsed),
        });
        if (buildTimer) clearInterval(buildTimer);
        if (visEl) {
          voxels.forEach(function (v, i) { v.classList.add(i < 4 ? "is-grass" : "is-built"); });
          nodes.forEach(function (n) { n.classList.add("is-ok"); });
          if (stageEl) stageEl.textContent = "✓ World built · " + (res.version_id || "LIVE") + " active";
        }
        if (ctx.isStale()) return;
        feedbackEl.className =
          "rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-[12px] text-emerald-800";
        feedbackEl.innerHTML =
          "<strong>Activated " +
          esc(res.version_id) +
          "</strong> — " +
          esc(res.departments_upserted ?? 0) +
          " depts, " +
          esc(res.categories_upserted ?? 0) +
          " categories, " +
          esc(res.open_tickets_reevaluated ?? 0) +
          " open checked (" +
          esc(res.open_tickets_updated ?? 0) +
          " updated, " +
          esc(res.held_tickets_preserved ?? 0) +
          " held preserved)." +
          (res.reloaded_categories ? " Classifier reloaded live." : "");
        feedbackEl.classList.remove("hidden");
        statusEl.textContent = "Done.";
        if (ctx && typeof ctx.refresh === "function") {
          setTimeout(function () {
            if (!ctx.isStale()) ctx.refresh();
          }, 1600);
        }
      } catch (err) {
        if (buildTimer) clearInterval(buildTimer);
        if (visEl) {
          voxels.forEach(function (v) { v.className = "d5-voxel is-err"; });
          nodes.forEach(function (n) { n.classList.remove("is-ok"); n.classList.add("is-err"); });
          if (stageEl) stageEl.textContent = "✕ Rolled back — active policy unchanged";
        }
        if (ctx.isStale()) return;
        const vErrs =
          err && err.data && Array.isArray(err.data.validation_errors)
            ? err.data.validation_errors
            : [];
        let html =
          "<strong>Rejected:</strong> " +
          esc(err && err.message ? err.message : String(err));
        if (vErrs.length) {
          html +=
            '<ul class="mt-1.5 list-disc pl-5 space-y-0.5">' +
            vErrs
              .map(function (item) {
                return "<li>" + esc(item) + "</li>";
              })
              .join("") +
            "</ul>";
        }
        feedbackEl.className =
          "rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700";
        feedbackEl.innerHTML = html;
        feedbackEl.classList.remove("hidden");
        statusEl.textContent = "Active policy unchanged.";
      } finally {
        if (triggerBtn) triggerBtn.disabled = false;
      }
    }

    if (activateCsvBtn && statusEl && feedbackEl) {
      activateCsvBtn.addEventListener("click", async function () {
        const versionId = ((versionInput && versionInput.value) || "").trim();
        if (!versionId) {
          feedbackEl.className =
            "rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700";
          feedbackEl.innerHTML = "Please enter a Policy Version ID (e.g. V2, V3, V4).";
          feedbackEl.classList.remove("hidden");
          return;
        }
        const payload = { version_id: versionId, source_label: "csv-upload" };
        const keys = ["departments", "categories", "local_rules", "fields"];
        for (const k of keys) {
          const inp = container.querySelector('[data-d5-csv="' + k + '"]');
          const file = inp && inp.files && inp.files[0];
          if (!file) {
            feedbackEl.className =
              "rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700";
            feedbackEl.innerHTML = "Please select all 4 CSV files (missing <code>" + esc(k) + "</code>).";
            feedbackEl.classList.remove("hidden");
            return;
          }
          payload[k] = parseCsvWithBom(await file.text());
        }
        await submitSnapshot(payload, activateCsvBtn);
      });
    }

    if (activateBtn && jsonBox && statusEl && feedbackEl) {
      activateBtn.addEventListener("click", async function () {
        feedbackEl.classList.add("hidden");
        feedbackEl.innerHTML = "";
        let parsed = null;
        try {
          parsed = JSON.parse(jsonBox.value || "");
        } catch (parseErr) {
          feedbackEl.className =
            "rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700";
          feedbackEl.innerHTML = "Invalid JSON: " + esc(parseErr.message);
          feedbackEl.classList.remove("hidden");
          return;
        }
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          feedbackEl.className =
            "rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700";
          feedbackEl.innerHTML = "Policy snapshot must be a JSON object.";
          feedbackEl.classList.remove("hidden");
          return;
        }
        await submitSnapshot(parsed, activateBtn);
      });
    }
  }

  Ext.register("governance", "E01", {
    "module-governance": renderPolicyPanel,
  });

  // ---------------------------------------------------------------------------
  // D6 (E05): Citizen offline drafts, idempotent retry & lost-token recovery
  // ---------------------------------------------------------------------------
  const STORAGE_KEY = "axiom_e05_draft_v1";

  function randomHex(bytes) {
    const arr = new Uint8Array(bytes || 12);
    if (window.crypto && typeof window.crypto.getRandomValues === "function") {
      window.crypto.getRandomValues(arr);
    } else {
      for (let i = 0; i < arr.length; i++) arr[i] = Math.floor(Math.random() * 256);
    }
    return Array.from(arr)
      .map(function (b) {
        return b.toString(16).padStart(2, "0");
      })
      .join("");
  }

  function loadLocalDraft() {
    try {
      const raw = window.localStorage.getItem(STORAGE_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_e) {
      return null;
    }
  }

  function saveLocalDraft(obj) {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(obj));
      return true;
    } catch (_e) {
      return false;
    }
  }

  function renderOfflineDraftPanel(container, ctx) {
    const saved = loadLocalDraft() || {
      draft_id: "draft-" + randomHex(6),
      idempotency_key: "idem-" + randomHex(8),
      recovery_nonce: "nonce-" + randomHex(10),
      raw_text: "",
      taluka: "",
      locality: "",
      updated_at: "",
    };

    container.innerHTML =
      '<div class="rounded-lg border border-[#dce5ee] bg-[#f8fafc] px-3.5 py-2.5 space-y-2">' +
      '<div class="flex flex-wrap items-center justify-between gap-2">' +
      '<div class="flex items-center gap-2">' +
      '<span data-d6-online class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10.5px] font-semibold ' +
      (navigator.onLine
        ? "border-emerald-200 bg-emerald-50 text-emerald-700"
        : "border-amber-200 bg-amber-50 text-amber-700") +
      '">' +
      (navigator.onLine ? "● Online" : "● Offline") +
      "</span>" +
      '<span class="text-[12px] text-[#4b5d70]">Save a backup in your browser or retry safely without duplicates.</span>' +
      "</div>" +
      '<div class="flex flex-wrap items-center gap-1.5">' +
      '<button type="button" data-d6-save class="rounded-md border border-[#cfdbe7] bg-white px-2.5 py-1 text-[11.5px] font-semibold text-[#0f1f30] hover:bg-[#eef3f7]">Save Draft</button>' +
      '<button type="button" data-d6-retry class="rounded-md bg-[#0f1f30] px-2.5 py-1 text-[11.5px] font-semibold text-white hover:bg-[#1e344b]">Safe Retry</button>' +
      '<button type="button" data-d6-recover class="rounded-md border border-[#cfdbe7] bg-white px-2.5 py-1 text-[11.5px] font-semibold text-[#4b5d70] hover:bg-[#eef3f7]">Recover Token</button>' +
      "</div>" +
      "</div>" +
      '<div data-d6-feedback class="hidden"></div>' +
      '<details class="text-[11px] text-[#64748b]">' +
      '<summary class="cursor-pointer select-none hover:text-[#0f1f30]">Technical details (auto-managed)</summary>' +
      '<div class="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">' +
      '<label class="block font-medium">Draft ID' +
      '<input data-d6-draft-id type="text" value="' +
      esc(saved.draft_id) +
      '" class="mt-0.5 w-full rounded-md border border-[#cfdbe7] bg-white px-2 py-1 font-mono text-[11px] text-[#0f1f30]" />' +
      "</label>" +
      '<label class="block font-medium">Retry Key (Idempotency)' +
      '<input data-d6-idem type="text" value="' +
      esc(saved.idempotency_key) +
      '" class="mt-0.5 w-full rounded-md border border-[#cfdbe7] bg-white px-2 py-1 font-mono text-[11px] text-[#0f1f30]" />' +
      "</label>" +
      "</div>" +
      "</details>" +
      "</div>";

    const idEl = container.querySelector("[data-d6-draft-id]");
    const idemEl = container.querySelector("[data-d6-idem]");
    const fbEl = container.querySelector("[data-d6-feedback]");

    function showFeedback(kind, html) {
      if (!fbEl) return;
      const cls =
        kind === "ok"
          ? "border-emerald-200 bg-emerald-50 text-emerald-800"
          : kind === "warn"
            ? "border-amber-200 bg-amber-50 text-amber-800"
            : "border-red-200 bg-red-50 text-red-700";
      fbEl.className = "rounded-md border px-2.5 py-1.5 text-[11.5px] " + cls;
      fbEl.innerHTML = html;
      fbEl.classList.remove("hidden");
    }

    function readForm() {
      const current = loadLocalDraft() || {};
      const pageRaw = document.getElementById("complaintInput");
      const pageNorm = document.getElementById("editNorm");
      const pageTaluka = document.getElementById("editTaluka");
      const pageLoc = document.getElementById("editLocality");

      const rawText = (
        (pageRaw && pageRaw.value) ||
        (pageNorm && pageNorm.value) ||
        current.raw_text ||
        ""
      ).trim();
      const normText = ((pageNorm && pageNorm.value) || rawText).trim();
      const taluka = ((pageTaluka && pageTaluka.value) || current.taluka || "").trim();
      const locality = ((pageLoc && pageLoc.value) || current.locality || "").trim();

      return {
        draft_id: (idEl && idEl.value.trim()) || current.draft_id || saved.draft_id,
        idempotency_key: (idemEl && idemEl.value.trim()) || current.idempotency_key || saved.idempotency_key,
        recovery_nonce: current.recovery_nonce || saved.recovery_nonce || "nonce-" + randomHex(10),
        raw_text: rawText,
        normalized_english: normText,
        taluka: taluka,
        locality: locality,
        updated_at: new Date().toISOString(),
      };
    }

    const saveBtn = container.querySelector("[data-d6-save]");
    if (saveBtn) {
      saveBtn.addEventListener("click", async function () {
        const d = readForm();
        if (!d.raw_text) {
          showFeedback("err", "Type your complaint in the box above first, then click Save Draft.");
          return;
        }
        saveLocalDraft(d);
        try {
          await Ext.api("/api/governance/drafts", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              draft_id: d.draft_id,
              idempotency_key: d.idempotency_key,
              payload: {
                raw_text: d.raw_text,
                normalized_english: d.normalized_english,
                broad_location_taluka: d.taluka,
                broad_location_locality: d.locality,
              },
            }),
          });
          if (ctx.isStale()) return;
          showFeedback("ok", "Draft saved safely in your browser &amp; backed up on the server.");
        } catch (_err) {
          if (ctx.isStale()) return;
          showFeedback("warn", "Saved locally in your browser — click <strong>Safe Retry</strong> when back online.");
        }
      });
    }

    const retryBtn = container.querySelector("[data-d6-retry]");
    if (retryBtn) {
      retryBtn.addEventListener("click", async function () {
        const d = readForm();
        if (!d.raw_text) {
          showFeedback("err", "Type your complaint in the box above first.");
          return;
        }
        saveLocalDraft(d);
        retryBtn.disabled = true;
        try {
          const res = await Ext.api("/api/grievances", {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "Idempotency-Key": d.idempotency_key,
            },
            body: JSON.stringify({
              raw_text: d.raw_text,
              normalized_english: d.normalized_english,
              language: "en",
              broad_location_taluka: d.taluka,
              broad_location_locality: d.locality,
              recovery_nonce: d.recovery_nonce,
            }),
          });
          if (ctx.isStale()) return;
          if (res.replayed) {
            showFeedback(
              "ok",
              "Already submitted — returned existing ticket <strong>" +
                esc(res.grievance_id) +
                "</strong> (no duplicate created)."
            );
          } else {
            showFeedback(
              "ok",
              "Submitted ticket <strong>" +
                esc(res.grievance_id) +
                "</strong> (" +
                esc(res.status || "submitted") +
                "). Safe retry key stored."
            );
          }
        } catch (err) {
          if (ctx.isStale()) return;
          showFeedback("err", esc(err && err.message ? err.message : String(err)));
        } finally {
          retryBtn.disabled = false;
        }
      });
    }

    const recoverBtn = container.querySelector("[data-d6-recover]");
    if (recoverBtn) {
      recoverBtn.addEventListener("click", async function () {
        const d = readForm();
        recoverBtn.disabled = true;
        try {
          const res = await Ext.api("/api/governance/recover", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              idempotency_key: d.idempotency_key,
              recovery_nonce: d.recovery_nonce,
            }),
          });
          if (ctx.isStale()) return;
          showFeedback(
            "ok",
            "Recovered access to <strong>" +
              esc(res.grievance_id) +
              "</strong>. Fresh ticket token issued (old token revoked)."
          );
        } catch (err) {
          if (ctx.isStale()) return;
          showFeedback("err", esc(err && err.message ? err.message : "No submitted ticket found to recover yet."));
        } finally {
          recoverBtn.disabled = false;
        }
      });
    }
  }

  Ext.register("governance", "E05", {
    "citizen-form": renderOfflineDraftPanel,
  });
})();
