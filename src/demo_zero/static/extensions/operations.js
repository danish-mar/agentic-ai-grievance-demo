/* Operations extension screens (J9: E03 Tasks UI, J10: E04 Evidence UI). */
(function (global) {
  "use strict";

  if (!global.AxiomExt) return;

  const esc = global.AxiomExt.esc;
  const api = global.AxiomExt.api;

  const REASON_LABELS = {
    EXIF_AND_HASH_CHECKS_MATCHED: "Hashes and camera metadata matched.",
    MISSING_EXIF_TIMESTAMP: "Photo date/time metadata missing (marked uncertain).",
    MISSING_EXIF_GPS: "Photo location metadata missing (marked uncertain).",
    IDENTICAL_BEFORE_AFTER: "Before and after photos are identical.",
    AFTER_PRECEDES_BEFORE_EXIF: "After photo timestamp is earlier than before photo.",
    OFFICER_NOTE_PROVIDED: "Officer work note recorded.",
  };

  const NEEDED_LABELS = {
    none: "This ticket can be closed without evidence. You can still add some.",
    officer_note: "To close this ticket you need: a work note.",
    before_after: "To close this ticket you need: two photos (before and after), approved by another officer.",
  };

  const REVIEW_LABELS = {
    PENDING_REVIEW: "waiting for review",
    APPROVED: "approved",
    REJECTED: "rejected",
  };

  function humanReason(code) {
    const raw = String(code || "");
    if (REASON_LABELS[raw]) return REASON_LABELS[raw];
    if (raw.startsWith("REUSED_EXACT_PHOTO:")) {
      return "Exact photo copy reused from another ticket (" + raw.split(":").slice(1).join(" · ") + ").";
    }
    if (raw.startsWith("RESUBMITTED_AFTER_PHOTO:")) {
      return "This after photo was already sent on this ticket and not accepted.";
    }
    if (raw.startsWith("SIMILAR_TO_OTHER_TICKET:")) {
      return "Visually similar photo found on another ticket (" + raw.split(":").slice(1).join(" · ") + ").";
    }
    if (raw.startsWith("NEAR_IDENTICAL_BEFORE_AFTER:")) {
      return "Before and after photos appear nearly identical.";
    }
    if (raw.startsWith("GPS_MISMATCH_GT_500M:")) {
      return "GPS locations are more than 500 m apart (" + raw.split(":")[1] + ").";
    }
    return raw.replace(/_/g, " ");
  }

  function statusBadgeClass(status) {
    const s = String(status || "").toUpperCase();
    if (s === "DONE" || s === "APPROVED" || s === "MATCHED") {
      return "bg-emerald-50 text-emerald-800 border-emerald-200";
    }
    if (s === "FROZEN" || s === "REJECTED" || s === "SUSPICIOUS") {
      return "bg-red-50 text-red-800 border-red-200";
    }
    if (s === "BLOCKED" || s === "UNCERTAIN" || s === "PENDING_REVIEW") {
      return "bg-amber-50 text-amber-800 border-amber-200";
    }
    return "bg-slate-100 text-slate-700 border-slate-200";
  }

  async function loadDepartments(headers) {
    try {
      const data = await api("/api/departments", { headers: headers });
      const items = (data && data.items) || (Array.isArray(data) ? data : []);
      if (items.length) return items;
    } catch (_e) {
      // Fall back to empty list; officer can still enter dept ID manually.
    }
    return [];
  }

  async function fetchAuthPhotoUrl(path, headers) {
    const res = await fetch(path, { headers: headers });
    if (!res.ok) return null;
    const blob = await res.blob();
    return URL.createObjectURL(blob);
  }

  // ------------------------------------------------------------------
  // J9: E03 Department Tasks & A->B->A Loop Breaker UI
  // ------------------------------------------------------------------
  async function renderTasks(el, ctx) {
    const gid = ctx.ticketId;
    if (!gid) {
      el.innerHTML = "";
      return;
    }
    el.innerHTML = '<div class="text-[12px] text-slate-500 py-1">Loading tasks…</div>';

    let payload;
    let depts = [];
    try {
      const results = await Promise.all([
        api("/api/operations/grievances/" + encodeURIComponent(gid) + "/tasks", {
          headers: ctx.headers(),
        }),
        loadDepartments(ctx.headers()),
      ]);
      payload = results[0];
      depts = results[1];
    } catch (err) {
      if (ctx.isStale && ctx.isStale()) return;
      el.innerHTML =
        '<div class="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">' +
        "Unable to load tasks: " + esc(err.message) + "</div>";
      return;
    }
    if (ctx.isStale && ctx.isStale()) return;

    const tasks = (payload && payload.tasks) || [];
    const byId = Object.create(null);
    tasks.forEach(function (t) { byId[t.task_id] = t; });

    const deptOptionsHtml = depts.length
      ? depts
          .map(function (d) {
            return (
              '<option value="' + esc(d.department_id) + '">' +
              esc(d.department_id) + " · " + esc(d.department_name || d.department_id) +
              "</option>"
            );
          })
          .join("")
      : '<option value="D001">D001</option><option value="D002">D002</option><option value="D003">D003</option>';

    const listHtml = tasks.length
      ? tasks
          .map(function (t) {
            const deps = Array.isArray(t.depends_on) ? t.depends_on : [];
            const depNames = deps
              .map(function (id) { return byId[id] ? byId[id].title : id; })
              .join(", ");
            const waitingHtml =
              t.status === "BLOCKED" && depNames
                ? '<div class="text-[11px] text-amber-800 mt-1">Waiting for: ' + esc(depNames) + "</div>"
                : "";
            const frozenHtml =
              t.status === "FROZEN"
                ? '<div class="mt-1 rounded border border-red-200 bg-red-50 px-2 py-1 text-[11px] text-red-800">' +
                  "<strong>Frozen (transfer loop):</strong> " +
                  esc(t.frozen_reason || "Escalated.") +
                  " Escalated to: <strong>" + esc(t.escalated_to || "senior officer") + "</strong>" +
                  "</div>"
                : "";
            const btns = [];
            if (t.status === "OPEN") {
              btns.push(
                '<button data-task-action="status" data-task-id="' + esc(t.task_id) + '" data-next="IN_PROGRESS" ' +
                'class="px-2 py-1 rounded border border-slate-300 bg-white text-[11px] font-medium hover:bg-slate-50">Start</button>'
              );
            }
            if (t.status === "OPEN" || t.status === "IN_PROGRESS") {
              btns.push(
                '<button data-task-action="status" data-task-id="' + esc(t.task_id) + '" data-next="DONE" ' +
                'class="px-2 py-1 rounded bg-emerald-700 text-white text-[11px] font-medium hover:opacity-90">Mark Done</button>'
              );
            }
            if (t.status === "FROZEN") {
              btns.push(
                '<button data-task-action="unfreeze" data-task-id="' + esc(t.task_id) + '" ' +
                'class="px-2 py-1 rounded bg-amber-600 text-white text-[11px] font-medium hover:opacity-90">Unfreeze</button>'
              );
            }
            const transferRow =
              t.status !== "DONE" && t.status !== "CANCELLED" && t.status !== "FROZEN"
                ? '<div class="flex flex-wrap items-center gap-1.5 mt-2">' +
                  '<select data-transfer-dept="' + esc(t.task_id) + '" class="rounded border border-slate-300 bg-white px-1.5 py-0.5 text-[11px]">' +
                  deptOptionsHtml + "</select>" +
                  '<label class="text-[11px] text-slate-600 flex items-center gap-1">' +
                  '<input type="checkbox" data-transfer-prog="' + esc(t.task_id) + '"> Progress made</label>' +
                  '<button data-task-action="transfer" data-task-id="' + esc(t.task_id) + '" ' +
                  'class="px-2 py-0.5 rounded border border-slate-300 bg-white text-[11px] hover:bg-slate-50">Transfer</button>' +
                  "</div>"
                : "";

            const others = tasks.filter(function (o) { return o.task_id !== t.task_id; });
            const waitsRow =
              transferRow && others.length
                ? '<details class="mt-1.5 text-[11px] text-slate-700" data-waits-for="' + esc(t.task_id) + '">' +
                  '<summary class="cursor-pointer text-slate-600">Change what it waits for</summary>' +
                  '<div class="mt-1 space-y-1">' +
                  others
                    .map(function (o) {
                      return (
                        '<label class="flex items-center gap-1.5"><input type="checkbox" value="' + esc(o.task_id) + '"' +
                        (deps.indexOf(o.task_id) >= 0 ? " checked" : "") + "> " + esc(o.title) + "</label>"
                      );
                    })
                    .join("") +
                  '<button data-task-action="deps" data-task-id="' + esc(t.task_id) + '" ' +
                  'class="px-2 py-0.5 rounded border border-slate-300 bg-white text-[11px] hover:bg-slate-50">Save</button>' +
                  "</div></details>"
                : "";

            return (
              '<div class="rounded-lg border border-slate-200 bg-slate-50/70 p-2.5 space-y-1" data-task-card="' + esc(t.task_id) + '">' +
              '<div class="flex items-center justify-between gap-2">' +
              '<div class="font-medium text-[12px] text-slate-900">' + esc(t.title) +
              ' <span class="font-mono text-[10px] text-slate-500">(' + esc(t.department_id) + ")</span></div>" +
              '<span class="px-1.5 py-0.5 rounded border text-[10px] font-semibold ' + statusBadgeClass(t.status) + '">' +
              esc(t.status) + "</span></div>" +
              waitingHtml + frozenHtml +
              (btns.length ? '<div class="flex flex-wrap gap-1.5 mt-1.5">' + btns.join("") + "</div>" : "") +
              transferRow + waitsRow +
              "</div>"
            );
          })
          .join("")
      : '<div class="text-[12px] text-slate-500">No department tasks added yet.</div>';

    const depCheckboxes = tasks.length
      ? '<div class="space-y-1"><div class="text-[11px] font-medium text-slate-600">Waits for (optional):</div>' +
        tasks
          .map(function (t) {
            return (
              '<label class="flex items-center gap-1.5 text-[11px] text-slate-700">' +
              '<input type="checkbox" data-new-task-dep value="' + esc(t.task_id) + '"> ' +
              esc(t.title) + " (" + esc(t.department_id) + ")</label>"
            );
          })
          .join("") + "</div>"
      : "";

    el.innerHTML =
      '<div class="space-y-2.5">' +
      '<div class="flex items-center justify-between">' +
      '<h4 class="text-[12px] font-semibold text-slate-800 uppercase tracking-wide">Department Tasks (E03)</h4>' +
      '<span class="text-[11px] text-slate-500">' + tasks.length + " task(s)</span></div>" +
      '<div data-tasks-error class="hidden rounded-lg border border-red-200 bg-red-50 px-2.5 py-1.5 text-[11.5px] text-red-700"></div>' +
      '<div class="space-y-2">' + listHtml + "</div>" +
      '<div class="rounded-lg border border-dashed border-slate-300 bg-white p-2.5 space-y-2">' +
      '<div class="text-[11px] font-semibold text-slate-700">Add Task</div>' +
      '<div class="flex flex-wrap gap-1.5">' +
      '<input data-new-task-title type="text" placeholder="e.g. Pipe repair" class="flex-1 min-w-[140px] rounded border border-slate-300 px-2 py-1 text-[12px]">' +
      '<select data-new-task-dept class="rounded border border-slate-300 bg-white px-2 py-1 text-[12px]">' + deptOptionsHtml + "</select>" +
      "</div>" +
      depCheckboxes +
      '<div class="flex items-center justify-between">' +
      '<label class="text-[11px] text-slate-600 flex items-center gap-1"><input type="checkbox" data-new-task-req checked> Required to close</label>' +
      '<button data-task-action="create" class="px-3 py-1 rounded bg-slate-900 text-white text-[11.5px] font-medium hover:opacity-90">Add Task</button>' +
      "</div></div></div>";

    const errBox = el.querySelector("[data-tasks-error]");
    function showErr(msg) {
      if (!errBox) return;
      errBox.textContent = String(msg || "Action failed.");
      errBox.classList.remove("hidden");
      errBox.scrollIntoView({ block: "nearest" });
    }

    el.querySelectorAll("[data-task-action]").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        const action = btn.getAttribute("data-task-action");
        const tid = btn.getAttribute("data-task-id");
        btn.disabled = true;
        try {
          if (action === "create") {
            const title = (el.querySelector("[data-new-task-title]").value || "").trim();
            const dept = el.querySelector("[data-new-task-dept]").value;
            const req = Boolean(el.querySelector("[data-new-task-req]").checked);
            const deps = Array.prototype.slice
              .call(el.querySelectorAll("[data-new-task-dep]:checked"))
              .map(function (cb) { return cb.value; });
            await api("/api/operations/grievances/" + encodeURIComponent(gid) + "/tasks", {
              method: "POST",
              headers: Object.assign({ "Content-Type": "application/json" }, ctx.headers()),
              body: JSON.stringify({ title: title, department_id: dept, required: req, depends_on: deps }),
            });
          } else if (action === "status") {
            await api("/api/operations/tasks/" + encodeURIComponent(tid) + "/status", {
              method: "PATCH",
              headers: Object.assign({ "Content-Type": "application/json" }, ctx.headers()),
              body: JSON.stringify({ status: btn.getAttribute("data-next") }),
            });
          } else if (action === "unfreeze") {
            await api("/api/operations/tasks/" + encodeURIComponent(tid) + "/status", {
              method: "PATCH",
              headers: Object.assign({ "Content-Type": "application/json" }, ctx.headers()),
              body: JSON.stringify({ status: "OPEN", unfreeze: true }),
            });
          } else if (action === "deps") {
            const waits = Array.prototype.slice
              .call(el.querySelectorAll('[data-waits-for="' + tid + '"] input:checked'))
              .map(function (cb) { return cb.value; });
            await api("/api/operations/tasks/" + encodeURIComponent(tid) + "/dependencies", {
              method: "PUT",
              headers: Object.assign({ "Content-Type": "application/json" }, ctx.headers()),
              body: JSON.stringify({ depends_on: waits }),
            });
          } else if (action === "transfer") {
            const toDept = el.querySelector('[data-transfer-dept="' + tid + '"]').value;
            const prog = Boolean(el.querySelector('[data-transfer-prog="' + tid + '"]').checked);
            await api("/api/operations/tasks/" + encodeURIComponent(tid) + "/transfer", {
              method: "POST",
              headers: Object.assign({ "Content-Type": "application/json" }, ctx.headers()),
              body: JSON.stringify({ to_department_id: toDept, progress_made: prog }),
            });
          }
          await renderTasks(el, ctx);
        } catch (err) {
          showErr(err.message);
          btn.disabled = false;
        }
      });
    });
  }

  // ------------------------------------------------------------------
  // J10: E04 Photo Evidence & Field Verification UI
  // ------------------------------------------------------------------
  async function renderEvidence(el, ctx) {
    const gid = ctx.ticketId;
    if (!gid) {
      el.innerHTML = "";
      return;
    }
    el.innerHTML = '<div class="text-[12px] text-slate-500 py-1">Loading evidence…</div>';

    let payload;
    try {
      payload = await api("/api/operations/grievances/" + encodeURIComponent(gid) + "/evidence", {
        headers: ctx.headers(),
      });
    } catch (err) {
      if (ctx.isStale && ctx.isStale()) return;
      el.innerHTML =
        '<div class="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">' +
        "Unable to load evidence: " + esc(err.message) + "</div>";
      return;
    }
    if (ctx.isStale && ctx.isStale()) return;

    const items = (payload && payload.items) || [];
    const needed = (payload && payload.needed) || "none";
    const viewer = String((payload && payload.viewer) || "").toLowerCase();
    const cardsHtml = items.length
      ? items
          .map(function (s) {
            const reasons = Array.isArray(s.reasons) ? s.reasons : [];
            const reasonHtml = reasons.length
              ? '<ul class="list-disc pl-4 text-[11px] text-slate-600 space-y-0.5">' +
                reasons.map(function (r) { return "<li>" + esc(humanReason(r)) + "</li>"; }).join("") +
                "</ul>"
              : "";
            const photosHtml =
              s.evidence_mode === "before_after"
                ? '<div class="grid grid-cols-2 gap-2 mt-1.5" data-photo-pair="' + esc(s.submission_id) + '">' +
                  '<div class="rounded border border-slate-200 bg-white p-1 text-center text-[10px] text-slate-500" data-photo-slot="before">Before</div>' +
                  '<div class="rounded border border-slate-200 bg-white p-1 text-center text-[10px] text-slate-500" data-photo-slot="after">After</div>' +
                  "</div>"
                : '<div class="text-[11.5px] text-slate-700 bg-white rounded border border-slate-200 px-2 py-1.5 mt-1">' +
                  esc(s.work_note || "") + "</div>";
            const pending = s.review_status === "PENDING_REVIEW" && !s.superseded_at;
            const mine = viewer && String(s.submitted_by || "").toLowerCase() === viewer;
            const supersededHtml = s.superseded_at
              ? '<div class="text-[11px] text-amber-800">The citizen disputed this ticket after this was sent, so it no longer counts.</div>'
              : "";
            const reviewBtns =
              pending && mine
                ? '<div class="text-[11.5px] font-medium text-amber-800 mt-1">Another officer must review this.</div>'
                : pending
                ? '<div class="flex gap-1.5 mt-2">' +
                  '<button data-ev-review="APPROVED" data-ev-id="' + esc(s.submission_id) + '" ' +
                  'class="px-2.5 py-1 rounded bg-emerald-700 text-white text-[11px] font-medium hover:opacity-90">Approve</button>' +
                  '<button data-ev-review="REJECTED" data-ev-id="' + esc(s.submission_id) + '" ' +
                  'class="px-2.5 py-1 rounded bg-white border border-red-300 text-red-700 text-[11px] font-medium hover:bg-red-50">Reject</button>' +
                  "</div>"
                : "";

            return (
              '<div class="rounded-lg border border-slate-200 bg-slate-50/70 p-2.5 space-y-1">' +
              '<div class="flex flex-wrap items-center justify-between gap-1.5">' +
              '<span class="font-mono text-[11px] font-semibold text-slate-800">' + esc(s.submission_id) +
              " · " + (s.evidence_mode === "before_after" ? "photos" : "work note") + "</span>" +
              '<div class="flex items-center gap-1">' +
              '<span class="px-1.5 py-0.5 rounded border text-[10px] font-semibold ' + statusBadgeClass(s.assessment) + '">' +
              esc(s.assessment) + "</span>" +
              '<span class="px-1.5 py-0.5 rounded border text-[10px] font-semibold ' + statusBadgeClass(s.review_status) + '">' +
              esc(REVIEW_LABELS[s.review_status] || s.review_status) + "</span></div></div>" +
              '<div class="text-[10.5px] text-slate-500">Uploaded by: ' + esc(s.submitted_by || "—") +
              (s.reviewed_by ? " · Reviewed by: " + esc(s.reviewed_by) : "") + "</div>" +
              photosHtml + reasonHtml + supersededHtml + reviewBtns +
              "</div>"
            );
          })
          .join("")
      : '<div class="text-[12px] text-slate-500">No evidence uploaded yet.</div>';

    const photoForm =
      '<div class="text-[11px] font-semibold text-slate-700">Upload Before / After Photos</div>' +
      '<div class="grid grid-cols-2 gap-1.5 text-[11px]">' +
      '<label class="space-y-0.5"><span class="text-slate-600">Before</span>' +
      '<input data-ev-before type="file" accept="image/jpeg,image/png,image/webp" class="w-full text-[11px]"></label>' +
      '<label class="space-y-0.5"><span class="text-slate-600">After</span>' +
      '<input data-ev-after type="file" accept="image/jpeg,image/png,image/webp" class="w-full text-[11px]"></label>' +
      "</div>" +
      '<div class="text-[10.5px] text-slate-500">JPEG, PNG or WEBP, up to 5 MB each.</div>' +
      '<button data-ev-upload="photos" class="px-3 py-1 rounded bg-slate-900 text-white text-[11.5px] font-medium hover:opacity-90">Upload Photos</button>';
    const noteForm =
      '<div class="text-[11px] font-semibold text-slate-700">Submit Work Note</div>' +
      '<input data-ev-note type="text" placeholder="Describe work completed..." class="w-full rounded border border-slate-300 px-2 py-1 text-[12px]">' +
      '<button data-ev-upload="note" class="px-3 py-1 rounded border border-slate-300 bg-white text-[11.5px] font-medium hover:bg-slate-50">Submit Work Note</button>';
    // The policy decides: show only the form that counts, or both when nothing is required.
    const formsHtml =
      needed === "before_after"
        ? photoForm
        : needed === "officer_note"
        ? noteForm
        : photoForm + '<div class="border-t border-slate-100 pt-2 space-y-1.5">' + noteForm + "</div>";

    el.innerHTML =
      '<div class="space-y-2.5">' +
      '<div class="flex items-center justify-between">' +
      '<h4 class="text-[12px] font-semibold text-slate-800 uppercase tracking-wide">Field Evidence (E04)</h4>' +
      '<span class="text-[11px] text-slate-500">' + items.length + " submission(s)</span></div>" +
      '<div data-ev-needed="' + esc(needed) + '" class="rounded-lg border border-sky-200 bg-sky-50 px-2.5 py-1.5 text-[11.5px] text-sky-900">' +
      esc(NEEDED_LABELS[needed] || NEEDED_LABELS.none) + "</div>" +
      '<div data-ev-error class="hidden rounded-lg border border-red-200 bg-red-50 px-2.5 py-1.5 text-[11.5px] text-red-700"></div>' +
      '<div class="space-y-2">' + cardsHtml + "</div>" +
      '<div class="rounded-lg border border-dashed border-slate-300 bg-white p-2.5 space-y-2">' +
      formsHtml +
      "</div></div>";

    const errBox = el.querySelector("[data-ev-error]");
    function showErr(msg) {
      if (!errBox) return;
      errBox.textContent = String(msg || "Action failed.");
      errBox.classList.remove("hidden");
      errBox.scrollIntoView({ block: "nearest" });
    }

    // Load authenticated side-by-side images safely via object URLs.
    items.forEach(function (s) {
      if (s.evidence_mode !== "before_after") return;
      ["before", "after"].forEach(function (side) {
        const slot = el.querySelector(
          '[data-photo-pair="' + s.submission_id + '"] [data-photo-slot="' + side + '"]'
        );
        if (!slot) return;
        fetchAuthPhotoUrl(
          "/api/operations/evidence/" + encodeURIComponent(s.submission_id) + "/photo/" + side,
          ctx.headers()
        ).then(function (objUrl) {
          if (ctx.isStale && ctx.isStale()) {
            if (objUrl) URL.revokeObjectURL(objUrl);
            return;
          }
          if (!objUrl) {
            slot.textContent = side === "before" ? "Before (unavailable)" : "After (unavailable)";
            return;
          }
          slot.innerHTML =
            '<img src="' + objUrl + '" alt="' + esc(side) + '" class="w-full h-24 object-cover rounded">' +
            '<div class="text-[10px] text-slate-500 mt-0.5 capitalize">' + esc(side) + "</div>";
        });
      });
    });

    const uploadPhotosBtn = el.querySelector('[data-ev-upload="photos"]');
    if (uploadPhotosBtn) {
      uploadPhotosBtn.addEventListener("click", async function () {
        const bFile = el.querySelector("[data-ev-before]").files[0];
        const aFile = el.querySelector("[data-ev-after]").files[0];
        if (!bFile || !aFile) {
          showErr("Please choose both before and after photos.");
          return;
        }
        const fd = new FormData();
        fd.append("before_photo", bFile);
        fd.append("after_photo", aFile);
        uploadPhotosBtn.disabled = true;
        try {
          await api("/api/operations/grievances/" + encodeURIComponent(gid) + "/evidence", {
            method: "POST",
            headers: ctx.headers(),
            body: fd,
          });
          await renderEvidence(el, ctx);
        } catch (err) {
          showErr(err.message);
          uploadPhotosBtn.disabled = false;
        }
      });
    }

    const uploadNoteBtn = el.querySelector('[data-ev-upload="note"]');
    if (uploadNoteBtn) {
      uploadNoteBtn.addEventListener("click", async function () {
        const note = (el.querySelector("[data-ev-note]").value || "").trim();
        uploadNoteBtn.disabled = true;
        try {
          await api("/api/operations/grievances/" + encodeURIComponent(gid) + "/evidence", {
            method: "POST",
            headers: Object.assign({ "Content-Type": "application/json" }, ctx.headers()),
            body: JSON.stringify({ evidence_mode: "officer_note", work_note: note }),
          });
          await renderEvidence(el, ctx);
        } catch (err) {
          showErr(err.message);
          uploadNoteBtn.disabled = false;
        }
      });
    }

    el.querySelectorAll("[data-ev-review]").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        btn.disabled = true;
        try {
          await api(
            "/api/operations/evidence/" + encodeURIComponent(btn.getAttribute("data-ev-id")) + "/review",
            {
              method: "POST",
              headers: Object.assign({ "Content-Type": "application/json" }, ctx.headers()),
              body: JSON.stringify({ decision: btn.getAttribute("data-ev-review") }),
            }
          );
          await renderEvidence(el, ctx);
        } catch (err) {
          showErr(err.message);
          btn.disabled = false;
        }
      });
    });
  }

  function renderOperationsOverview(el) {
    el.innerHTML =
      '<div class="rounded-xl border border-slate-200 bg-white p-5 space-y-1.5">' +
      '<h3 class="text-[14px] font-semibold text-slate-900">Operations</h3>' +
      '<p class="text-[13px] text-slate-600">Department tasks and photo evidence are inside each ticket. Open any ticket from the Grievance Queue to manage linked tasks, loop protection, and before/after photo verification.</p>' +
      "</div>";
  }

  global.AxiomExt.register("operations", "E03", {
    "officer-ticket": renderTasks,
    "module-operations": renderOperationsOverview,
  });
  global.AxiomExt.register("operations", "E04", {
    "officer-ticket": renderEvidence,
  });
})(window);
