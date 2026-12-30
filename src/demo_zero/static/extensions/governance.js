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
      '<div class="flex flex-wrap items-center justify-between gap-2">' +
      "<div>" +
      '<div class="text-[13px] font-semibold text-slate-900">Live Policy &amp; RAG World Builder (Zero Restart)</div>' +
      '<div class="text-[12px] text-slate-500">Drop or click each of the 4 CSV nodes around the RAG core to charge its pipe, then activate the new policy world.</div>' +
      "</div>" +
      '<label class="flex items-center gap-2 text-[11.5px] font-semibold text-slate-700">Version' +
      '<input data-d5-version type="text" placeholder="V4" class="w-28 rounded-lg border border-slate-300 bg-slate-50 px-2.5 py-1 font-mono text-[12px] text-slate-800 focus:border-emerald-500 focus:bg-white focus:outline-none" />' +
      "</label>" +
      "</div>" +
      '<style>' +
      '@keyframes d5PipeFlow{to{stroke-dashoffset:-24}}' +
      '@keyframes d5Rise{0%{transform:translateY(0) scale(.6);opacity:0}30%{opacity:.9}100%{transform:translateY(-24px) scale(1.1);opacity:0}}' +
      '.d5-stage{position:relative;border-radius:14px;background:linear-gradient(180deg,#0f172a 0%,#0b1220 100%);border:1px solid #1e293b;padding:20px;overflow:hidden}' +
      '.d5-pipe{fill:none;stroke:#1e293b;stroke-width:3;stroke-linecap:round;stroke-linejoin:round;transition:stroke .35s ease}' +
      '.d5-pipe.is-ready{stroke:#10b981;stroke-dasharray:6 6;animation:d5PipeFlow .85s linear infinite}' +
      '.d5-pipe.is-done{stroke:#34d399;stroke-dasharray:none;animation:none}' +
      '.d5-pipe.is-err{stroke:#ef4444;stroke-dasharray:none;animation:none}' +
      '.d5-drop-card{position:relative;z-index:2;border:1.5px dashed #334155;background:rgba(15,23,42,.95);border-radius:12px;padding:10px 11px;cursor:pointer;transition:all .22s cubic-bezier(.22,1,.36,1);user-select:none}' +
      '.d5-drop-card:hover,.d5-drop-card.is-drag{border-color:#34d399;background:rgba(16,185,129,.1);transform:translateY(-2px)}' +
      '.d5-drop-card.is-ready{border-style:solid;border-color:#10b981;background:rgba(16,185,129,.12);box-shadow:0 0 18px rgba(16,185,129,.16)}' +
      '.d5-drop-card.is-err{border-style:solid;border-color:#ef4444;background:rgba(239,68,68,.14)}' +
      '.d5-brew-core{position:relative;z-index:2;width:100%;max-width:340px;margin:0 auto;border:1.5px solid #334155;background:#0f172a;border-radius:14px;padding:14px 18px;overflow:hidden;transition:border-color .28s ease,box-shadow .28s ease}' +
      '.d5-brew-core.is-armed{border-color:#10b981;box-shadow:0 0 28px rgba(16,185,129,.22)}' +
      '.d5-brew-core.is-err{border-color:#ef4444;box-shadow:0 0 24px rgba(239,68,68,.22)}' +
      '.d5-liquid{position:absolute;inset:auto 0 0 0;height:0%;background:linear-gradient(180deg,rgba(52,211,153,.28) 0%,rgba(16,185,129,.42) 100%);transition:height 520ms cubic-bezier(.22,1,.36,1);pointer-events:none}' +
      '.d5-liquid.is-err{background:linear-gradient(180deg,rgba(248,113,113,.25) 0%,rgba(220,38,38,.4) 100%)}' +
      '.d5-bubbles{position:absolute;inset:0;pointer-events:none;opacity:0;transition:opacity .25s ease}' +
      '.d5-brew-core.is-brewing .d5-bubbles{opacity:1}' +
      '.d5-bubble{position:absolute;bottom:8px;width:5px;height:5px;border-radius:99px;background:#6ee7b7;animation:d5Rise 1.15s ease-in infinite}' +
      '.d5-prog-fill{height:100%;width:0%;border-radius:99px;background:linear-gradient(90deg,#10b981,#34d399,#22d3ee);transition:width 360ms cubic-bezier(.22,1,.36,1)}' +
      '.d5-term{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px;line-height:1.55;background:#020617;border:1px solid #1e293b;border-radius:10px;padding:10px 12px;max-height:150px;overflow-y:auto;color:#cbd5e1}' +
      '@media (prefers-reduced-motion:reduce){.d5-pipe.is-ready,.d5-bubble{animation:none !important}.d5-prog-fill,.d5-liquid,.d5-drop-card{transition:none !important}}' +
      '</style>' +
      '<div data-d5-visualizer class="d5-stage space-y-3">' +
      '<div class="relative">' +
      '<svg data-d5-pipes-svg class="hidden sm:block absolute inset-0 w-full h-full pointer-events-none" style="z-index:1;overflow:visible">' +
      '<path data-d5-pipe="departments" class="d5-pipe" d="" />' +
      '<path data-d5-pipe="categories" class="d5-pipe" d="" />' +
      '<path data-d5-pipe="local_rules" class="d5-pipe" d="" />' +
      '<path data-d5-pipe="fields" class="d5-pipe" d="" />' +
      "</svg>" +
      '<div class="relative z-[2] grid grid-cols-2 gap-6 max-w-2xl mx-auto">' +
      '<label data-d5-card="departments" class="d5-drop-card block text-slate-200">' +
      '<input data-d5-csv="departments" type="file" accept=".csv,text/csv" class="hidden" />' +
      '<div class="flex items-center justify-between gap-1.5"><span class="font-mono text-[10.5px] font-bold truncate">departments.csv</span><span data-d5-badge="departments" class="text-[9.5px] font-mono text-slate-400 shrink-0">DROP</span></div>' +
      '<div data-d5-meta="departments" class="mt-1 text-[10px] text-slate-400 truncate">Click or drop CSV</div>' +
      "</label>" +
      '<label data-d5-card="categories" class="d5-drop-card block text-slate-200">' +
      '<input data-d5-csv="categories" type="file" accept=".csv,text/csv" class="hidden" />' +
      '<div class="flex items-center justify-between gap-1.5"><span class="font-mono text-[10.5px] font-bold truncate">categories.csv</span><span data-d5-badge="categories" class="text-[9.5px] font-mono text-slate-400 shrink-0">DROP</span></div>' +
      '<div data-d5-meta="categories" class="mt-1 text-[10px] text-slate-400 truncate">Click or drop CSV</div>' +
      "</label>" +
      "</div>" +
      '<div class="h-10 hidden sm:block"></div>' +
      '<div data-d5-core class="d5-brew-core text-center">' +
      '<div data-d5-liquid class="d5-liquid"></div>' +
      '<div class="d5-bubbles">' +
      '<span class="d5-bubble" style="left:18%;animation-delay:0s"></span>' +
      '<span class="d5-bubble" style="left:36%;animation-delay:.35s"></span>' +
      '<span class="d5-bubble" style="left:54%;animation-delay:.18s"></span>' +
      '<span class="d5-bubble" style="left:71%;animation-delay:.52s"></span>' +
      '<span class="d5-bubble" style="left:85%;animation-delay:.28s"></span>' +
      "</div>" +
      '<div class="relative z-[2] space-y-1">' +
      '<div class="text-[10.5px] font-mono font-bold uppercase tracking-widest text-emerald-300">RAG · Policy Core</div>' +
      '<div data-d5-stage class="font-mono text-[12px] font-semibold text-white">Waiting for 4 CSV pipes (0/4)</div>' +
      '<div class="text-[10px] font-mono text-slate-400">2 top + 2 bottom conduits → validate → brew live</div>' +
      "</div>" +
      "</div>" +
      '<div class="h-10 hidden sm:block"></div>' +
      '<div class="relative z-[2] grid grid-cols-2 gap-6 max-w-2xl mx-auto">' +
      '<label data-d5-card="local_rules" class="d5-drop-card block text-slate-200">' +
      '<input data-d5-csv="local_rules" type="file" accept=".csv,text/csv" class="hidden" />' +
      '<div class="flex items-center justify-between gap-1.5"><span class="font-mono text-[10.5px] font-bold truncate">local_rules.csv</span><span data-d5-badge="local_rules" class="text-[9.5px] font-mono text-slate-400 shrink-0">DROP</span></div>' +
      '<div data-d5-meta="local_rules" class="mt-1 text-[10px] text-slate-400 truncate">Click or drop CSV</div>' +
      "</label>" +
      '<label data-d5-card="fields" class="d5-drop-card block text-slate-200">' +
      '<input data-d5-csv="fields" type="file" accept=".csv,text/csv" class="hidden" />' +
      '<div class="flex items-center justify-between gap-1.5"><span class="font-mono text-[10.5px] font-bold truncate">fields.csv</span><span data-d5-badge="fields" class="text-[9.5px] font-mono text-slate-400 shrink-0">DROP</span></div>' +
      '<div data-d5-meta="fields" class="mt-1 text-[10px] text-slate-400 truncate">Click or drop CSV</div>' +
      "</label>" +
      "</div>" +
      "</div>" +
      '<div class="space-y-1.5">' +
      '<div class="flex items-center justify-between text-[11px] font-mono">' +
      '<span data-d5-status class="text-slate-300">Pipeline idle · drop 4 CSVs to arm the RAG core</span>' +
      '<span data-d5-pct class="text-emerald-300 font-bold">0%</span>' +
      "</div>" +
      '<div class="h-2 w-full rounded-full bg-slate-800 overflow-hidden"><div data-d5-prog class="d5-prog-fill"></div></div>' +
      "</div>" +
      '<div data-d5-term class="d5-term">' +
      '<div class="text-slate-500">$ axiom-rag --watch  # ready for policy snapshot CSVs</div>' +
      "</div>" +
      '<div class="flex flex-wrap items-center justify-between gap-2">' +
      '<button type="button" data-d5-activate-csv class="rounded-lg bg-emerald-600 px-4 py-1.5 text-[12px] font-semibold text-white hover:bg-emerald-500 disabled:opacity-50 disabled:cursor-not-allowed">Build &amp; Activate World</button>' +
      '<span class="text-[10.5px] font-mono text-slate-400">Invalid packs roll back atomically — active policy stays live.</span>' +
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

    const WORLD_MAP = [
      "t-sky", "t-sky", "t-leaf", "t-leaf", "t-sky", "t-sky",
      "t-sky", "t-leaf", "t-leaf", "t-leaf", "t-leaf", "t-sky",
      "t-sky", "t-sky", "t-wood", "t-wood", "t-sky", "t-sky",
      "t-grass", "t-grass", "t-grass", "t-grass", "t-grass", "t-grass",
      "t-stone", "t-ore", "t-stone", "t-stone", "t-ore", "t-stone",
      "t-stone", "t-stone", "t-ore", "t-stone", "t-stone", "t-stone",
    ];
    const visEl = container.querySelector("[data-d5-visualizer]");
    const coreEl = container.querySelector("[data-d5-core]");
    const stageEl = container.querySelector("[data-d5-stage]");
    const progEl = container.querySelector("[data-d5-prog]");
    const pctEl = container.querySelector("[data-d5-pct]");
    const termEl = container.querySelector("[data-d5-term]");
    const loadedFiles = {};

    function termLog(msg, tone) {
      if (!termEl) return;
      const ts = new Date().toTimeString().slice(0, 8);
      const cls =
        tone === "ok"
          ? "text-emerald-300"
          : tone === "err"
            ? "text-red-300"
            : tone === "warn"
              ? "text-amber-300"
              : "text-slate-300";
      const line = document.createElement("div");
      line.className = cls;
      line.textContent = "[" + ts + "] " + msg;
      termEl.appendChild(line);
      termEl.scrollTop = termEl.scrollHeight;
    }

    function setProgress(pct, label) {
      const clamped = Math.max(0, Math.min(100, Math.round(pct)));
      if (progEl) progEl.style.width = clamped + "%";
      if (pctEl) pctEl.textContent = clamped + "%";
      if (label && statusEl) statusEl.textContent = label;
    }

    const csvKeys = ["departments", "categories", "local_rules", "fields"];

    function layoutPipes() {
      const svgEl = container.querySelector("[data-d5-pipes-svg]");
      if (!svgEl || !coreEl) return;
      const svgRect = svgEl.getBoundingClientRect();
      if (!svgRect.width || !svgRect.height) return;
      const coreRect = coreEl.getBoundingClientRect();
      const coreTop = coreRect.top - svgRect.top;
      const coreBottom = coreRect.bottom - svgRect.top;
      const coreLeft = coreRect.left - svgRect.left;
      const coreWidth = coreRect.width;
      const cfg = {
        departments: { edge: "top", slot: 0.3 },
        categories: { edge: "top", slot: 0.7 },
        local_rules: { edge: "bottom", slot: 0.3 },
        fields: { edge: "bottom", slot: 0.7 },
      };
      csvKeys.forEach(function (k) {
        const card = container.querySelector('[data-d5-card="' + k + '"]');
        const pipe = container.querySelector('[data-d5-pipe="' + k + '"]');
        if (!card || !pipe) return;
        const r = card.getBoundingClientRect();
        const c = cfg[k];
        const x1 = r.left + r.width / 2 - svgRect.left;
        const y1 = (c.edge === "top" ? r.bottom : r.top) - svgRect.top;
        const x2 = coreLeft + coreWidth * c.slot;
        const y2 = c.edge === "top" ? coreTop : coreBottom;
        const midY = (y1 + y2) / 2;
        pipe.setAttribute(
          "d",
          "M " + x1.toFixed(1) + " " + y1.toFixed(1) +
          " L " + x1.toFixed(1) + " " + midY.toFixed(1) +
          " L " + x2.toFixed(1) + " " + midY.toFixed(1) +
          " L " + x2.toFixed(1) + " " + y2.toFixed(1)
        );
      });
    }
    requestAnimationFrame(function () { requestAnimationFrame(layoutPipes); });
    window.addEventListener("resize", layoutPipes);

    async function handleFileSelected(key, file) {
      if (!file) return;
      const card = container.querySelector('[data-d5-card="' + key + '"]');
      const pipe = container.querySelector('[data-d5-pipe="' + key + '"]');
      const badge = container.querySelector('[data-d5-badge="' + key + '"]');
      const meta = container.querySelector('[data-d5-meta="' + key + '"]');
      try {
        const text = await file.text();
        const rows = parseCsvWithBom(text);
        loadedFiles[key] = { name: file.name, rows: rows };
        if (card) { card.classList.remove("is-err"); card.classList.add("is-ready"); }
        if (pipe) { pipe.classList.remove("is-err", "is-done"); pipe.classList.add("is-ready"); }
        if (badge) { badge.textContent = rows.length + " ROWS"; badge.className = "text-[10px] font-mono text-emerald-300 font-bold"; }
        if (meta) meta.textContent = file.name;
        termLog("loaded " + key + " <- " + file.name + " (" + rows.length + " rows)", "ok");
      } catch (err) {
        if (card) { card.classList.remove("is-ready"); card.classList.add("is-err"); }
        if (pipe) { pipe.classList.remove("is-ready", "is-done"); pipe.classList.add("is-err"); }
        if (badge) { badge.textContent = "ERR"; badge.className = "text-[10px] font-mono text-red-300 font-bold"; }
        termLog("failed reading " + key + ": " + (err && err.message ? err.message : String(err)), "err");
      }
      const readyCount = csvKeys.filter(function (k) { return Boolean(loadedFiles[k]); }).length;
      setProgress(readyCount * 15, readyCount === 4 ? "All 4 pipes charged — ready to build RAG world!" : "Loaded " + readyCount + "/4 CSV pipes…");
      if (stageEl) stageEl.textContent = readyCount === 4 ? "All 4 pipes ready · click Build" : "Waiting for 4 CSV pipes (" + readyCount + "/4)";
      if (coreEl) coreEl.classList.toggle("is-armed", readyCount === 4);
      layoutPipes();
    }

    csvKeys.forEach(function (k) {
      const inp = container.querySelector('[data-d5-csv="' + k + '"]');
      const card = container.querySelector('[data-d5-card="' + k + '"]');
      if (inp) {
        inp.addEventListener("change", function () {
          const f = inp.files && inp.files[0];
          if (f) handleFileSelected(k, f);
        });
      }
      if (card) {
        card.addEventListener("dragover", function (e) { e.preventDefault(); card.classList.add("is-drag"); });
        card.addEventListener("dragleave", function () { card.classList.remove("is-drag"); });
        card.addEventListener("drop", function (e) {
          e.preventDefault();
          card.classList.remove("is-drag");
          const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
          if (f) handleFileSelected(k, f);
        });
      }
    });

    async function submitSnapshot(parsed, triggerBtn) {
      if (!statusEl || !feedbackEl) return;
      feedbackEl.classList.add("hidden");
      feedbackEl.innerHTML = "";
      const liquidEl = container.querySelector("[data-d5-liquid]");
      if (liquidEl) { liquidEl.classList.remove("is-err"); liquidEl.style.height = "38%"; }
      if (coreEl) { coreEl.classList.remove("is-err"); coreEl.classList.add("is-brewing", "is-armed"); }
      setProgress(65, "Validating schema, foreign keys & safety guards…");
      termLog("$ POST /api/governance/policies/activate (" + (parsed.version_id || "?") + ")", "info");
      if (stageEl) stageEl.textContent = "Brewing & validating 4 CSVs…";
      if (triggerBtn) triggerBtn.disabled = true;
      try {
        const res = await Ext.api("/api/governance/policies/activate", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify(parsed),
        });
        setProgress(88, "All 4 verified! Finalizing live policy core…");
        if (liquidEl) liquidEl.style.height = "78%";
        termLog("validation OK · sealing policy core & reloading classifier…", "ok");
        csvKeys.forEach(function (k) {
          const pipe = container.querySelector('[data-d5-pipe="' + k + '"]');
          if (pipe) { pipe.classList.remove("is-ready", "is-err"); pipe.classList.add("is-done"); }
        });
        await new Promise(function (resolve) { setTimeout(resolve, 420); });
        if (liquidEl) liquidEl.style.height = "100%";
        if (coreEl) coreEl.classList.remove("is-brewing");
        setProgress(100, "Policy core ready · " + (res.version_id || "LIVE") + " is active!");
        if (stageEl) stageEl.textContent = "✓ Live · " + (res.version_id || "ACTIVE");
        termLog(
          "LIVE: " + res.version_id + " (" + (res.departments_upserted ?? 0) + " depts, " +
          (res.categories_upserted ?? 0) + " cats, " + (res.open_tickets_reevaluated ?? 0) + " open checked, " +
          (res.held_tickets_preserved ?? 0) + " held preserved)",
          "ok"
        );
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
        if (ctx && typeof ctx.refresh === "function") {
          setTimeout(function () {
            if (!ctx.isStale()) ctx.refresh();
          }, 2200);
        }
      } catch (err) {
        if (liquidEl) { liquidEl.classList.add("is-err"); liquidEl.style.height = "100%"; }
        if (coreEl) { coreEl.classList.remove("is-brewing", "is-armed"); coreEl.classList.add("is-err"); }
        csvKeys.forEach(function (k) {
          const pipe = container.querySelector('[data-d5-pipe="' + k + '"]');
          if (pipe) { pipe.classList.remove("is-ready", "is-done"); pipe.classList.add("is-err"); }
        });
        setProgress(100, "Rollback complete — active policy unchanged.");
        if (stageEl) stageEl.textContent = "✕ Rejected · rolled back";
        termLog("REJECTED: " + (err && err.message ? err.message : String(err)), "err");
        const vErrs =
          err && err.data && Array.isArray(err.data.validation_errors)
            ? err.data.validation_errors
            : [];
        vErrs.forEach(function (item) { termLog("  -> " + item, "err"); });
        if (ctx.isStale()) return;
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
          termLog("missing version_id — enter V2, V3, or V4 above", "warn");
          return;
        }
        const payload = { version_id: versionId, source_label: "csv-upload" };
        for (const k of csvKeys) {
          if (!loadedFiles[k]) {
            feedbackEl.className =
              "rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700";
            feedbackEl.innerHTML = "Please drop or select all 4 CSV files (missing <code>" + esc(k) + "</code>).";
            feedbackEl.classList.remove("hidden");
            termLog("waiting on missing pipe: " + k, "warn");
            return;
          }
          payload[k] = loadedFiles[k].rows;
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
