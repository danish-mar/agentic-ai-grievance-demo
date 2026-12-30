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
      '<div class="rounded-xl border border-slate-200 bg-white p-4 space-y-3">' +
      '<div>' +
      '<div class="text-[13px] font-semibold text-slate-900">Validate &amp; Activate Policy Snapshot (Zero Restart)</div>' +
      '<div class="text-[12px] text-slate-500">Paste a JSON snapshot with <code>version_id</code>, <code>departments</code>, <code>categories</code>, <code>local_rules</code>, and <code>fields</code>. Invalid snapshots are rejected without modifying the active policy.</div>' +
      "</div>" +
      '<textarea data-d5-json rows="6" placeholder=\'{"version_id":"V4","departments":[...],"categories":[...],"local_rules":[...],"fields":[...]}\' class="w-full rounded-lg border border-slate-300 bg-slate-50 p-2.5 font-mono text-[12px] text-slate-800 focus:border-slate-500 focus:bg-white focus:outline-none"></textarea>' +
      '<div class="flex flex-wrap items-center gap-2">' +
      '<button type="button" data-d5-activate class="rounded-lg bg-slate-900 px-3.5 py-1.5 text-[12px] font-semibold text-white hover:bg-slate-800">' +
      "Validate &amp; Activate" +
      "</button>" +
      '<span data-d5-status class="text-[12px] text-slate-500"></span>' +
      "</div>" +
      '<div data-d5-feedback class="hidden"></div>' +
      "</div>" +
      "</div>";

    const refreshBtn = container.querySelector("[data-d5-refresh]");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", function () {
        if (ctx && typeof ctx.refresh === "function") ctx.refresh();
      });
    }

    const activateBtn = container.querySelector("[data-d5-activate]");
    const jsonBox = container.querySelector("[data-d5-json]");
    const statusEl = container.querySelector("[data-d5-status]");
    const feedbackEl = container.querySelector("[data-d5-feedback]");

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

        activateBtn.disabled = true;
        statusEl.textContent = "Validating & activating…";
        try {
          const res = await Ext.api("/api/governance/policies/activate", {
            method: "POST",
            headers: authHeaders(),
            body: JSON.stringify(parsed),
          });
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
            }, 300);
          }
        } catch (err) {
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
          activateBtn.disabled = false;
        }
      });
    }
  }

  Ext.register("governance", "E01", {
    "module-governance": renderPolicyPanel,
  });
})();
