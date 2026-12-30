/* Intelligence extension screens (G7: Escalation, G8: Hotspots, G9: Safety badge, G10: Policy questions). */
(function (global) {
  "use strict";

  if (!global.AxiomExt) return;

  const esc = global.AxiomExt.esc;
  const api = global.AxiomExt.api;

  function authHeaders(ctx, extra) {
    const base = (ctx && typeof ctx.headers === "function" ? ctx.headers() : {}) || {};
    const out = Object.assign({}, base, extra || {});
    if (ctx && ctx.ticketToken && !out["X-Ticket-Token"]) {
      out["X-Ticket-Token"] = ctx.ticketToken;
    }
    return out;
  }

  function formatDeadline(val) {
    if (!val) return "None (terminal)";
    return String(val).replace("T", " ").replace("+00:00", " UTC");
  }

  // ------------------------------------------------------------------
  // G7: E07 Escalation timeline & simulated clock controls (officer-ticket)
  // ------------------------------------------------------------------
  async function renderEscalation(el, ctx) {
    const gid = ctx.ticketId;
    if (!gid) {
      el.innerHTML = "";
      return;
    }
    el.innerHTML = '<div class="text-[12px] text-slate-500 py-1">Loading escalation timeline…</div>';

    let payload;
    try {
      payload = await api(
        "/api/intelligence/grievances/" + encodeURIComponent(gid) + "/escalations",
        { headers: authHeaders(ctx) }
      );
    } catch (err) {
      if (ctx.isStale()) return;
      el.innerHTML =
        '<div class="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">' +
        "Unable to load escalation timeline: " + esc(err.message || err) + "</div>";
      return;
    }
    if (ctx.isStale()) return;

    const events = Array.isArray(payload && payload.escalations) ? payload.escalations : [];
    const rowsHtml = events.length
      ? events
          .map(function (ev) {
            return (
              '<li class="rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-[12px]">' +
              '<div class="flex flex-wrap items-center justify-between gap-2">' +
              '<span class="font-semibold text-slate-900">Level ' + esc(ev.level) + " — " + esc(ev.role_label) + "</span>" +
              '<span class="px-1.5 py-0.5 rounded bg-indigo-50 text-indigo-800 border border-indigo-200 text-[11px]">' +
              esc(ev.trigger_reason) + "</span>" +
              "</div>" +
              '<div class="text-slate-600 mt-0.5">Next deadline: ' + esc(formatDeadline(ev.level_due_at)) + "</div>" +
              "</li>"
            );
          })
          .join("")
      : '<div class="text-[12px] text-slate-500">Level 0 — Duty officer (no escalation events yet).</div>';

    el.innerHTML =
      '<div class="rounded-xl border border-slate-200 bg-white p-3 space-y-2">' +
      '<div class="flex flex-wrap items-center justify-between gap-2">' +
      '<div class="text-[12px] font-semibold text-slate-900">Escalation Timeline (E07)</div>' +
      '<div class="flex flex-wrap items-center gap-1">' +
      '<button type="button" data-clock-hours="6" class="px-2 py-1 rounded border border-slate-300 bg-white hover:bg-slate-50 text-[11px] font-medium">+6h</button>' +
      '<button type="button" data-clock-hours="12" class="px-2 py-1 rounded border border-slate-300 bg-white hover:bg-slate-50 text-[11px] font-medium">+12h</button>' +
      '<button type="button" data-clock-hours="24" class="px-2 py-1 rounded border border-slate-300 bg-white hover:bg-slate-50 text-[11px] font-medium">+24h</button>' +
      '<button type="button" data-clock-reset="1" class="px-2 py-1 rounded border border-amber-300 bg-amber-50 hover:bg-amber-100 text-[11px] font-medium text-amber-900">Reset</button>' +
      "</div>" +
      "</div>" +
      '<div data-esc-msg class="text-[11px] text-slate-600 hidden"></div>' +
      '<ul class="space-y-1.5">' + rowsHtml + "</ul>" +
      "</div>";

    const msgEl = el.querySelector("[data-esc-msg]");
    async function moveClock(body, label) {
      if (msgEl) {
        msgEl.className = "text-[11px] text-slate-600";
        msgEl.textContent = label + "…";
      }
      try {
        const res = await api("/api/governance/clock/advance", {
          method: "POST",
          headers: authHeaders(ctx, { "Content-Type": "application/json" }),
          body: JSON.stringify(body),
        });
        if (ctx.isStale()) return;
        await renderEscalation(el, ctx);
        const afterMsg = el.querySelector("[data-esc-msg]");
        if (afterMsg) {
          afterMsg.className = "text-[11px] text-emerald-700";
          afterMsg.textContent =
            label + " done · escalations: " + esc(res.escalations || 0) +
            " · reminders: " + esc(res.reminders || 0) +
            " · history preserved.";
        }
      } catch (err) {
        if (msgEl) {
          msgEl.className = "text-[11px] text-red-700";
          msgEl.textContent = "Clock update failed: " + (err.message || err);
        }
      }
    }

    el.querySelectorAll("[data-clock-hours]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const hrs = Number(btn.getAttribute("data-clock-hours"));
        moveClock({ hours: hrs }, "Clock +" + hrs + "h");
      });
    });
    const resetBtn = el.querySelector("[data-clock-reset]");
    if (resetBtn) {
      resetBtn.addEventListener("click", function () {
        moveClock({ reset: true }, "Clock reset");
      });
    }
  }

  // ------------------------------------------------------------------
  // G8: E06 Recurring Hotspots panel (module-intelligence)
  // ------------------------------------------------------------------
  async function renderHotspots(el, ctx) {
    el.innerHTML = '<div class="text-[12px] text-slate-500 py-1">Loading hotspots…</div>';

    let payload;
    try {
      payload = await api("/api/intelligence/hotspots", { headers: authHeaders(ctx) });
    } catch (err) {
      if (ctx.isStale()) return;
      el.innerHTML =
        '<div class="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">' +
        "Unable to load hotspots: " + esc(err.message || err) + "</div>";
      return;
    }
    if (ctx.isStale()) return;

    const hotspots = Array.isArray(payload && payload.hotspots) ? payload.hotspots : [];
    const cardsHtml = hotspots.length
      ? hotspots
          .map(function (hs) {
            const st = String(hs.status || "PROPOSED").toUpperCase();
            const badgeCls =
              st === "APPROVED"
                ? "bg-emerald-50 text-emerald-800 border-emerald-200"
                : st === "DISMISSED"
                ? "bg-slate-100 text-slate-600 border-slate-200"
                : "bg-amber-50 text-amber-800 border-amber-200";
            const caseIds = Array.isArray(hs.case_ids) ? hs.case_ids.join(", ") : "";
            const dates = Array.isArray(hs.incident_dates) ? hs.incident_dates.join(", ") : "";
            const reviewMeta = hs.reviewed_by
              ? '<div class="text-[11px] text-slate-600">Reviewed by ' +
                esc(hs.reviewed_by) +
                (hs.review_note ? " — " + esc(hs.review_note) : "") +
                "</div>"
              : "";
            return (
              '<div class="rounded-xl border border-slate-200 bg-white p-3 space-y-2" data-hotspot-id="' +
              esc(hs.proposal_id) + '">' +
              '<div class="flex flex-wrap items-center justify-between gap-2">' +
              '<div class="text-[12px] font-semibold text-slate-900">' +
              esc(hs.locality) + ", " + esc(hs.taluka) + " (" + esc(hs.category_id) + ")" +
              "</div>" +
              '<span class="px-2 py-0.5 rounded border text-[11px] font-semibold ' + badgeCls + '">' +
              esc(st) + "</span>" +
              "</div>" +
              '<div class="text-[12px] text-slate-700">' + esc(hs.summary) + "</div>" +
              '<div class="text-[11px] text-slate-600"><strong>Cases:</strong> ' + esc(caseIds) + "</div>" +
              '<div class="text-[11px] text-slate-600"><strong>Dates:</strong> ' + esc(dates) + "</div>" +
              reviewMeta +
              '<div class="flex flex-wrap items-center gap-2 pt-1">' +
              '<input type="text" data-hs-note placeholder="Optional review note" value="' +
              esc(hs.review_note || "") +
              '" class="flex-1 min-w-[160px] px-2 py-1 rounded border border-slate-300 text-[11px]">' +
              '<button type="button" data-hs-decision="APPROVED" data-hs-id="' + esc(hs.proposal_id) +
              '" class="px-2.5 py-1 rounded bg-emerald-600 hover:bg-emerald-700 text-white text-[11px] font-medium">Approve</button>' +
              '<button type="button" data-hs-decision="DISMISSED" data-hs-id="' + esc(hs.proposal_id) +
              '" class="px-2.5 py-1 rounded border border-slate-300 bg-white hover:bg-slate-50 text-slate-800 text-[11px] font-medium">Dismiss</button>' +
              "</div>" +
              "</div>"
            );
          })
          .join("")
      : '<div class="rounded-lg border border-slate-200 bg-slate-50 px-3 py-3 text-[12px] text-slate-600">' +
        'No recurring hotspots detected yet. Click "Find hotspots" to scan separate repaired incidents.' +
        "</div>";

    el.innerHTML =
      '<div class="space-y-3">' +
      '<div class="flex flex-wrap items-center justify-between gap-2">' +
      '<div class="text-[13px] font-semibold text-slate-900">Recurring Hotspots (E06)</div>' +
      '<button type="button" data-hs-detect class="px-3 py-1.5 rounded-lg bg-slate-900 hover:bg-slate-800 text-white text-[12px] font-medium">Find hotspots</button>' +
      "</div>" +
      '<div data-hs-msg class="text-[11px] text-slate-600 hidden"></div>' +
      '<div class="space-y-2">' + cardsHtml + "</div>" +
      "</div>";

    const msgEl = el.querySelector("[data-hs-msg]");
    const detectBtn = el.querySelector("[data-hs-detect]");
    if (detectBtn) {
      detectBtn.addEventListener("click", async function () {
        detectBtn.disabled = true;
        try {
          const res = await api("/api/intelligence/hotspots/detect", {
            method: "POST",
            headers: authHeaders(ctx, { "Content-Type": "application/json" }),
            body: "{}",
          });
          if (ctx.isStale()) return;
          await renderHotspots(el, ctx);
          const afterMsg = el.querySelector("[data-hs-msg]");
          if (afterMsg) {
            afterMsg.className = "text-[11px] text-emerald-700";
            afterMsg.textContent = "Scan complete · new proposals: " + esc(res.count || 0) + ".";
          }
        } catch (err) {
          if (msgEl) {
            msgEl.className = "text-[11px] text-red-700";
            msgEl.textContent = "Detection failed: " + (err.message || err);
          }
        } finally {
          detectBtn.disabled = false;
        }
      });
    }

    el.querySelectorAll("[data-hs-decision]").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        const pid = btn.getAttribute("data-hs-id");
        const decision = btn.getAttribute("data-hs-decision");
        const card = el.querySelector('[data-hotspot-id="' + pid + '"]');
        const noteInput = card ? card.querySelector("[data-hs-note]") : null;
        const note = noteInput ? noteInput.value : "";
        btn.disabled = true;
        try {
          await api("/api/intelligence/hotspots/" + encodeURIComponent(pid) + "/review", {
            method: "POST",
            headers: authHeaders(ctx, { "Content-Type": "application/json" }),
            body: JSON.stringify({ decision: decision, note: note }),
          });
          if (ctx.isStale()) return;
          await renderHotspots(el, ctx);
        } catch (err) {
          if (msgEl) {
            msgEl.className = "text-[11px] text-red-700";
            msgEl.textContent = "Review failed: " + (err.message || err);
          }
        } finally {
          btn.disabled = false;
        }
      });
    });
  }

  // ------------------------------------------------------------------
  // G9: E02 Blocked prompt-injection badge (officer-ticket, metadata only)
  // ------------------------------------------------------------------
  async function renderSafetyBadge(el, ctx) {
    const gid = ctx.ticketId;
    if (!gid) {
      el.innerHTML = "";
      return;
    }
    let payload;
    try {
      payload = await api(
        "/api/intelligence/grievances/" + encodeURIComponent(gid) + "/security-events",
        { headers: authHeaders(ctx) }
      );
    } catch (_err) {
      if (ctx.isStale()) return;
      el.innerHTML = "";
      return;
    }
    if (ctx.isStale()) return;

    const badge = payload && payload.badge;
    const events = Array.isArray(payload && payload.events) ? payload.events : [];
    if (!badge || !badge.blocked || !events.length) {
      el.innerHTML = "";
      return;
    }

    const codes = Array.isArray(badge.risk_codes) ? badge.risk_codes.join(", ") : "";
    el.innerHTML =
      '<div class="inline-flex flex-wrap items-center gap-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-1.5 text-[12px] text-rose-900">' +
      '<span class="px-2 py-0.5 rounded bg-rose-600 text-white text-[11px] font-bold uppercase">Blocked</span>' +
      "<span>Unsafe instruction stripped (" + esc(codes) + ") · " +
      esc(badge.count || events.length) + " event(s)</span>" +
      "</div>";
  }

  // ------------------------------------------------------------------
  // G10: E01 Follow-up policy questions (citizen-ticket)
  // ------------------------------------------------------------------
  function parseConstraintOptions(constraint) {
    const raw = String(constraint || "").trim();
    if (!raw) return [];
    const sep = raw.indexOf("|") >= 0 ? "|" : raw.indexOf(",") >= 0 ? "," : null;
    if (!sep) return [];
    return raw
      .split(sep)
      .map(function (s) { return s.trim(); })
      .filter(Boolean);
  }

  function parseIntegerRange(constraint) {
    const m = String(constraint || "").trim().match(/^(-?\d+)\s*\.\.\s*(-?\d+)$/);
    if (!m) return null;
    return { min: Number(m[1]), max: Number(m[2]) };
  }

  function parseMissingFields(ticket) {
    if (!ticket) return [];
    if (Array.isArray(ticket.missing_fields)) return ticket.missing_fields.slice();
    if (ticket.missing_fields_json) {
      try {
        const parsed = JSON.parse(String(ticket.missing_fields_json));
        if (Array.isArray(parsed)) return parsed;
      } catch (_e) {
        return [];
      }
    }
    return [];
  }

  async function renderPolicyQuestions(el, ctx) {
    const gid = ctx.ticketId;
    if (!gid) {
      el.innerHTML = "";
      return;
    }

    const tokenQs = ctx.ticketToken ? "?token=" + encodeURIComponent(ctx.ticketToken) : "";
    let ticket;
    try {
      ticket = await api("/api/grievances/" + encodeURIComponent(gid) + tokenQs, {
        headers: authHeaders(ctx),
      });
    } catch (_err) {
      if (ctx.isStale()) return;
      el.innerHTML = "";
      return;
    }
    if (ctx.isStale()) return;

    const missing = parseMissingFields(ticket);
    if (!missing.length) {
      el.innerHTML = "";
      return;
    }

    const catId = (ticket.category && ticket.category.category_id) || ticket.category_id || "";
    const taluka = ticket.broad_location_taluka || (ticket.location && ticket.location.taluka) || "";
    let fieldMap = {};
    try {
      const schema = await api(
        "/api/governance/intake/schema?category_id=" +
          encodeURIComponent(catId) +
          "&taluka=" +
          encodeURIComponent(taluka),
        { headers: authHeaders(ctx) }
      );
      (Array.isArray(schema && schema.fields) ? schema.fields : []).forEach(function (f) {
        if (f && f.field_id) fieldMap[f.field_id] = f;
      });
    } catch (_err) {
      fieldMap = {};
    }
    if (ctx.isStale()) return;

    const inputsHtml = missing
      .map(function (fid) {
        const meta = fieldMap[fid] || { field_id: fid, prompt: fid, type: "text", constraint: "" };
        const ftype = String(meta.type || "text").toLowerCase();
        const label = esc(meta.prompt || meta.label || fid);
        const constraint = String(meta.constraint || "").trim();
        let control;
        if (ftype === "boolean" || ftype === "bool" || ftype === "yes_no") {
          control =
            '<select data-pq-field="' + esc(fid) + '" data-pq-type="' + esc(ftype) +
            '" class="w-full px-2.5 py-1.5 rounded border border-slate-300 bg-white text-[12px]">' +
            '<option value="">Select…</option>' +
            '<option value="true">Yes</option>' +
            '<option value="false">No</option>' +
            "</select>";
        } else if (ftype === "choice" || ftype === "enum" || ftype === "select") {
          const opts = parseConstraintOptions(constraint);
          control =
            '<select data-pq-field="' + esc(fid) + '" data-pq-type="' + esc(ftype) +
            '" class="w-full px-2.5 py-1.5 rounded border border-slate-300 bg-white text-[12px]">' +
            '<option value="">Select…</option>' +
            opts
              .map(function (o) {
                return '<option value="' + esc(o) + '">' + esc(o) + "</option>";
              })
              .join("") +
            "</select>";
        } else if (ftype === "integer" || ftype === "int" || ftype === "number" || ftype === "float") {
          const range = parseIntegerRange(constraint);
          control =
            '<input type="number" data-pq-field="' + esc(fid) + '" data-pq-type="' + esc(ftype) +
            '" data-pq-constraint="' + esc(constraint) + '"' +
            (range ? ' min="' + esc(range.min) + '" max="' + esc(range.max) + '"' : "") +
            ' class="w-full px-2.5 py-1.5 rounded border border-slate-300 text-[12px]">';
        } else {
          control =
            '<input type="text" data-pq-field="' + esc(fid) + '" data-pq-type="text"' +
            ' class="w-full px-2.5 py-1.5 rounded border border-slate-300 text-[12px]">';
        }
        const hint = constraint
          ? '<span class="text-[10px] text-slate-500"> (' + esc(constraint) + ")</span>"
          : "";
        return (
          '<label class="block space-y-1">' +
          '<span class="text-[12px] font-medium text-slate-800">' + label + hint + "</span>" +
          control +
          "</label>"
        );
      })
      .join("");

    el.innerHTML =
      '<form data-pq-form class="rounded-xl border border-indigo-200 bg-indigo-50/50 p-3 space-y-2.5">' +
      '<div class="text-[12px] font-semibold text-indigo-950">Additional details needed for ticket ' + esc(gid) + "</div>" +
      inputsHtml +
      '<div data-pq-err class="text-[11px] text-red-700 hidden"></div>' +
      '<button type="submit" class="px-3 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white text-[12px] font-medium">Submit answers</button>' +
      "</form>";

    const form = el.querySelector("[data-pq-form]");
    const errEl = el.querySelector("[data-pq-err]");
    if (!form) return;

    form.addEventListener("submit", async function (e) {
      e.preventDefault();
      if (errEl) {
        errEl.className = "text-[11px] text-red-700 hidden";
        errEl.textContent = "";
      }
      const answers = {};
      const validationErrors = [];
      form.querySelectorAll("[data-pq-field]").forEach(function (input) {
        const fid = input.getAttribute("data-pq-field");
        const ftype = input.getAttribute("data-pq-type") || "text";
        const constraint = input.getAttribute("data-pq-constraint") || "";
        const raw = String(input.value || "").trim();
        if (!raw) return;
        if (ftype === "integer" || ftype === "int") {
          const num = Number(raw);
          if (!Number.isInteger(num)) {
            validationErrors.push(fid + " must be a whole number.");
            return;
          }
          const range = parseIntegerRange(constraint);
          if (range && (num < range.min || num > range.max)) {
            validationErrors.push(fid + " must be between " + range.min + " and " + range.max + ".");
            return;
          }
          answers[fid] = num;
        } else if (ftype === "number" || ftype === "float") {
          const num = Number(raw);
          if (!Number.isFinite(num)) {
            validationErrors.push(fid + " must be a valid number.");
            return;
          }
          answers[fid] = num;
        } else if (ftype === "boolean" || ftype === "bool" || ftype === "yes_no") {
          answers[fid] = raw === "true";
        } else {
          answers[fid] = raw;
        }
      });

      if (validationErrors.length) {
        if (errEl) {
          errEl.className = "text-[11px] text-red-700";
          errEl.textContent = validationErrors.join(" ");
        }
        return;
      }
      if (!Object.keys(answers).length) {
        if (errEl) {
          errEl.className = "text-[11px] text-red-700";
          errEl.textContent = "Please fill in at least one requested answer.";
        }
        return;
      }

      try {
        const out = await api(
          "/api/governance/grievances/" + encodeURIComponent(gid) + "/supplement" + tokenQs,
          {
            method: "POST",
            headers: authHeaders(ctx, { "Content-Type": "application/json" }),
            body: JSON.stringify({ answers: answers }),
          }
        );
        if (ctx.isStale()) return;
        const stillInvalid = Array.isArray(out && out.invalid_fields) ? out.invalid_fields : [];
        if (stillInvalid.length) {
          if (errEl) {
            errEl.className = "text-[11px] text-red-700";
            errEl.textContent = "Please check invalid value(s) for: " + stillInvalid.join(", ") + ".";
          }
          return;
        }
        await renderPolicyQuestions(el, ctx);
      } catch (err) {
        if (errEl) {
          errEl.className = "text-[11px] text-red-700";
          errEl.textContent = "Could not save answers: " + (err.message || err);
        }
      }
    });
  }

  global.AxiomExt.register("intelligence", "E07", { "officer-ticket": renderEscalation });
  global.AxiomExt.register("intelligence", "E06", { "module-intelligence": renderHotspots });
  global.AxiomExt.register("intelligence", "E02", { "officer-ticket": renderSafetyBadge });
  global.AxiomExt.register("intelligence", "E01", { "citizen-ticket": renderPolicyQuestions });
})(window);
