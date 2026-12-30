(function () {
  "use strict";

  const ROLES = [
    { value: "OFFICER", label: "Officer (Level 0)" },
    { value: "SUPERVISOR", label: "Supervisor (Level 1)" },
    { value: "SENIOR_OFFICER", label: "Senior Officer (Level 2)" },
    { value: "ADMIN", label: "Admin" },
  ];

  let currentAccount = null;

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function roleBadge(role) {
    const map = {
      ADMIN: "bg-[#0f1f30] text-white",
      SENIOR_OFFICER: "bg-indigo-100 text-indigo-800 border border-indigo-200",
      SUPERVISOR: "bg-amber-100 text-amber-800 border border-amber-200",
      OFFICER: "bg-emerald-50 text-[#1f6b56] border border-[#1f6b56]/20",
    };
    const cls = map[role] || "bg-slate-100 text-slate-700";
    const lvl = role === "OFFICER" ? " · L0" : role === "SUPERVISOR" ? " · L1" : role === "SENIOR_OFFICER" ? " · L2" : "";
    return `<span class="inline-flex items-center px-2 py-0.5 rounded-full text-[10.5px] font-semibold ${cls}">${esc(role)}${lvl}</span>`;
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function ensureBar() {
    let bar = document.getElementById("axiomAccountBar");
    if (bar) return bar;
    bar = document.createElement("div");
    bar.id = "axiomAccountBar";
    bar.className = "fixed bottom-4 right-4 z-40 flex items-center gap-2";
    document.body.appendChild(bar);
    return bar;
  }

  function renderBar() {
    const bar = ensureBar();
    if (!currentAccount || !currentAccount.authenticated) {
      bar.innerHTML = `
        <button id="btnOpenAccountLogin" type="button"
          class="px-3.5 py-2 rounded-full bg-[#0f1f30] hover:bg-[#1a334e] text-white text-[12px] font-semibold shadow-lg transition">
          Account Sign In
        </button>`;
      bar.querySelector("#btnOpenAccountLogin").addEventListener("click", openLoginModal);
      return;
    }
    const isAdmin = currentAccount.role === "ADMIN";
    bar.innerHTML = `
      <div class="flex items-center gap-2 rounded-full bg-white/95 backdrop-blur border border-[#dce5ee] shadow-lg pl-3 pr-2 py-1.5 text-[12px]">
        <span class="font-semibold text-[#0f1f30]">${esc(currentAccount.display_name || currentAccount.officer_id)}</span>
        ${currentAccount.role ? roleBadge(currentAccount.role) : ""}
        ${isAdmin ? `<button id="btnManageOfficers" type="button" class="px-2.5 py-1 rounded-full bg-[#1f6b56] hover:bg-[#195947] text-white text-[11px] font-semibold">Manage Officers</button>` : ""}
        <button id="btnAccountLogout" type="button" class="px-2.5 py-1 rounded-full border border-[#cfdbe7] hover:bg-slate-50 text-[#33465a] text-[11px] font-semibold">Sign Out</button>
      </div>`;
    if (isAdmin) {
      bar.querySelector("#btnManageOfficers").addEventListener("click", openAdminModal);
    }
    bar.querySelector("#btnAccountLogout").addEventListener("click", async () => {
      await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
      currentAccount = null;
      renderBar();
      window.location.reload();
    });
  }

  function openModal(title, bodyHtml) {
    closeModal();
    const wrap = document.createElement("div");
    wrap.id = "axiomAccountModal";
    wrap.className = "fixed inset-0 z-50 bg-[#0f1f30]/45 backdrop-blur-sm flex items-center justify-center p-4";
    wrap.innerHTML = `
      <div class="w-full max-w-xl rounded-2xl bg-white border border-[#dce5ee] shadow-2xl overflow-hidden max-h-[90vh] flex flex-col">
        <div class="flex items-center justify-between px-5 py-3.5 border-b border-[#eef3f7]">
          <h3 class="text-[15px] font-bold text-[#0f1f30]">${esc(title)}</h3>
          <button type="button" id="axiomModalClose" class="text-[#7a8da1] hover:text-[#0f1f30] text-[18px] leading-none px-1">&times;</button>
        </div>
        <div id="axiomModalBody" class="p-5 overflow-y-auto space-y-4">${bodyHtml}</div>
      </div>`;
    document.body.appendChild(wrap);
    wrap.querySelector("#axiomModalClose").addEventListener("click", closeModal);
    wrap.addEventListener("click", (e) => {
      if (e.target === wrap) closeModal();
    });
    return wrap.querySelector("#axiomModalBody");
  }

  function closeModal() {
    const el = document.getElementById("axiomAccountModal");
    if (el) el.remove();
  }

  function openLoginModal() {
    const body = openModal(
      "Officer Account Sign In",
      `
        <p class="text-[12.5px] text-[#5f7185]">Sign in with your account credentials. Your role (Officer, Supervisor, Senior Officer, or Admin) is resolved automatically.</p>
        <div id="accLoginErr" class="hidden rounded-lg bg-red-50 border border-red-200 px-3 py-2 text-[12px] text-[#b42318]"></div>
        <form id="accLoginForm" class="space-y-3">
          <label class="block space-y-1">
            <span class="text-[11px] font-semibold uppercase tracking-wider text-[#5f7185]">Username</span>
            <input id="accUser" type="text" autocomplete="username" required
              class="w-full rounded-lg bg-[#fbfcfd] border border-[#cfdbe7] px-3 py-2 text-[13px] text-[#0f1f30] focus:outline-none focus:bg-white focus:border-[#1f6b56]" />
          </label>
          <label class="block space-y-1">
            <span class="text-[11px] font-semibold uppercase tracking-wider text-[#5f7185]">Password</span>
            <input id="accPass" type="password" autocomplete="current-password" required
              class="w-full rounded-lg bg-[#fbfcfd] border border-[#cfdbe7] px-3 py-2 text-[13px] text-[#0f1f30] focus:outline-none focus:bg-white focus:border-[#1f6b56]" />
          </label>
          <button type="submit" class="w-full py-2.5 rounded-full bg-[#1f6b56] hover:bg-[#195947] text-white text-[13px] font-semibold">Continue</button>
        </form>
      `
    );

    const errEl = body.querySelector("#accLoginErr");
    const showErr = (m) => {
      errEl.textContent = m;
      errEl.classList.remove("hidden");
    };

    body.querySelector("#accLoginForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      errEl.classList.add("hidden");
      const username = body.querySelector("#accUser").value.trim();
      const password = body.querySelector("#accPass").value;
      try {
        const res = await api("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({ username, password }),
        });
        if (res.totp_setup_required) {
          openTotpSetupStep(res.username);
        } else if (res.totp_required) {
          openTotpVerifyStep(res.username);
        } else if (res.authenticated) {
          currentAccount = res;
          closeModal();
          renderBar();
          window.location.reload();
        }
      } catch (err) {
        showErr(err.message);
      }
    });
  }

  async function openTotpSetupStep(username) {
    try {
      const setup = await api("/api/auth/totp/setup", { method: "POST", body: JSON.stringify({}) });
      const body = openModal(
        "Mandatory 2FA Setup (TOTP)",
        `
          <p class="text-[12.5px] text-[#5f7185]">First-time login for <span class="font-mono font-semibold text-[#0f1f30]">${esc(username)}</span> requires an authenticator app (Google Authenticator / Authy / 1Password).</p>
          <div class="rounded-xl bg-[#f4f7fa] border border-[#dce5ee] p-3.5 space-y-2 text-[12px]">
            <div class="text-[10.5px] font-semibold uppercase tracking-wider text-[#5f7185]">Setup Key (Manual Entry)</div>
            <div class="font-mono text-[14px] font-bold text-[#0f1f30] select-all break-all">${esc(setup.secret)}</div>
            <a href="${esc(setup.otpauth_uri)}" class="inline-block text-[#1f6b56] font-semibold underline text-[11.5px]">Open in authenticator app</a>
          </div>
          <div id="totpErr" class="hidden rounded-lg bg-red-50 border border-red-200 px-3 py-2 text-[12px] text-[#b42318]"></div>
          <form id="totpForm" class="space-y-3">
            <label class="block space-y-1">
              <span class="text-[11px] font-semibold uppercase tracking-wider text-[#5f7185]">6-Digit Code</span>
              <input id="totpCode" type="text" inputmode="numeric" maxlength="6" placeholder="123456" required
                class="w-full rounded-lg bg-[#fbfcfd] border border-[#cfdbe7] px-3 py-2 text-[15px] font-mono tracking-[0.3em] text-center text-[#0f1f30] focus:outline-none focus:bg-white focus:border-[#1f6b56]" />
            </label>
            <button type="submit" class="w-full py-2.5 rounded-full bg-[#1f6b56] hover:bg-[#195947] text-white text-[13px] font-semibold">Verify &amp; Enable 2FA</button>
          </form>
        `
      );
      const errEl = body.querySelector("#totpErr");
      body.querySelector("#totpForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        errEl.classList.add("hidden");
        try {
          const me = await api("/api/auth/totp/verify", {
            method: "POST",
            body: JSON.stringify({ code: body.querySelector("#totpCode").value.trim() }),
          });
          currentAccount = me;
          closeModal();
          renderBar();
          window.location.reload();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.classList.remove("hidden");
        }
      });
    } catch (err) {
      openModal("2FA Setup Error", `<p class="text-[13px] text-[#b42318]">${esc(err.message)}</p>`);
    }
  }

  function openTotpVerifyStep(username) {
    const body = openModal(
      "Two-Factor Verification",
      `
        <p class="text-[12.5px] text-[#5f7185]">Enter the 6-digit code from your authenticator app for <span class="font-mono font-semibold text-[#0f1f30]">${esc(username)}</span>.</p>
        <div id="totpErr" class="hidden rounded-lg bg-red-50 border border-red-200 px-3 py-2 text-[12px] text-[#b42318]"></div>
        <form id="totpForm" class="space-y-3">
          <input id="totpCode" type="text" inputmode="numeric" maxlength="6" placeholder="123456" required
            class="w-full rounded-lg bg-[#fbfcfd] border border-[#cfdbe7] px-3 py-2 text-[16px] font-mono tracking-[0.35em] text-center text-[#0f1f30] focus:outline-none focus:bg-white focus:border-[#1f6b56]" />
          <button type="submit" class="w-full py-2.5 rounded-full bg-[#1f6b56] hover:bg-[#195947] text-white text-[13px] font-semibold">Verify &amp; Sign In</button>
        </form>
      `
    );
    const errEl = body.querySelector("#totpErr");
    body.querySelector("#totpForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      errEl.classList.add("hidden");
      try {
        const me = await api("/api/auth/totp/verify", {
          method: "POST",
          body: JSON.stringify({ code: body.querySelector("#totpCode").value.trim() }),
        });
        currentAccount = me;
        closeModal();
        renderBar();
        window.location.reload();
      } catch (err) {
        errEl.textContent = err.message;
        errEl.classList.remove("hidden");
      }
    });
  }

  async function openAdminModal() {
    const body = openModal(
      "Manage Officer Accounts (ADMIN)",
      `
        <div id="admMsg" class="hidden rounded-lg px-3 py-2 text-[12px]"></div>
        <form id="admCreateForm" class="rounded-xl bg-[#f4f7fa] border border-[#dce5ee] p-3.5 grid grid-cols-1 sm:grid-cols-2 gap-2.5 text-[12px]">
          <input name="username" placeholder="username" required class="rounded-lg bg-white border border-[#cfdbe7] px-2.5 py-1.5" />
          <input name="display_name" placeholder="Display Name" class="rounded-lg bg-white border border-[#cfdbe7] px-2.5 py-1.5" />
          <input name="password" type="password" placeholder="Temp password (8+ chars)" required class="rounded-lg bg-white border border-[#cfdbe7] px-2.5 py-1.5" />
          <input name="department_id" placeholder="Dept ID (optional)" class="rounded-lg bg-white border border-[#cfdbe7] px-2.5 py-1.5" />
          <select name="role" class="rounded-lg bg-white border border-[#cfdbe7] px-2.5 py-1.5">
            ${ROLES.map((r) => `<option value="${r.value}">${esc(r.label)}</option>`).join("")}
          </select>
          <button type="submit" class="rounded-full bg-[#0f1f30] hover:bg-[#1a334e] text-white font-semibold py-1.5">Create Account</button>
        </form>
        <div id="admList" class="space-y-2 text-[12px]">Loading accounts…</div>
      `
    );

    const msgEl = body.querySelector("#admMsg");
    const listEl = body.querySelector("#admList");
    const showMsg = (m, isErr) => {
      msgEl.textContent = m;
      msgEl.className = isErr
        ? "rounded-lg px-3 py-2 text-[12px] bg-red-50 border border-red-200 text-[#b42318]"
        : "rounded-lg px-3 py-2 text-[12px] bg-[#e6f4ee] border border-[#1f6b56]/25 text-[#1f6b56]";
    };

    async function loadList() {
      try {
        const data = await api("/api/admin/officers");
        const items = data.items || [];
        listEl.innerHTML = items
          .map(
            (a) => `
              <div class="rounded-xl bg-white border border-[#dce5ee] p-3 flex flex-wrap items-center justify-between gap-2">
                <div class="space-y-0.5 min-w-0">
                  <div class="flex items-center gap-2 flex-wrap">
                    <span class="font-semibold text-[#0f1f30]">${esc(a.display_name)}</span>
                    <span class="font-mono text-[11px] text-[#7a8da1]">@${esc(a.username)}</span>
                    ${roleBadge(a.role)}
                    ${a.totp_enabled ? `<span class="text-[10.5px] text-[#1f6b56] font-semibold">2FA ON</span>` : `<span class="text-[10.5px] text-amber-700 font-semibold">2FA PENDING</span>`}
                    ${a.active ? "" : `<span class="text-[10.5px] text-[#b42318] font-semibold">DISABLED</span>`}
                  </div>
                  ${a.department_id ? `<div class="text-[11px] text-[#5f7185] font-mono">Dept: ${esc(a.department_id)}</div>` : ""}
                </div>
                <div class="flex items-center gap-1.5 shrink-0">
                  <button type="button" data-act="reset_totp" data-u="${esc(a.username)}" class="px-2.5 py-1 rounded-full border border-[#cfdbe7] hover:bg-slate-50 text-[11px] font-semibold">Reset 2FA</button>
                  <button type="button" data-act="toggle_active" data-u="${esc(a.username)}" data-active="${a.active ? "1" : "0"}"
                    class="px-2.5 py-1 rounded-full border border-[#cfdbe7] hover:bg-slate-50 text-[11px] font-semibold">
                    ${a.active ? "Disable" : "Enable"}
                  </button>
                </div>
              </div>
            `
          )
          .join("");
        listEl.querySelectorAll("button[data-act]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const u = btn.dataset.u;
            const act = btn.dataset.act;
            try {
              if (act === "reset_totp") {
                await api(`/api/admin/officers/${encodeURIComponent(u)}`, {
                  method: "PATCH",
                  body: JSON.stringify({ reset_totp: true }),
                });
                showMsg(`2FA reset for @${u}. They will re-enroll on next sign-in.`, false);
              } else {
                const nextActive = btn.dataset.active !== "1";
                await api(`/api/admin/officers/${encodeURIComponent(u)}`, {
                  method: "PATCH",
                  body: JSON.stringify({ active: nextActive }),
                });
                showMsg(`Account @${u} ${nextActive ? "enabled" : "disabled"}.`, false);
              }
              loadList();
            } catch (err) {
              showMsg(err.message, true);
            }
          });
        });
      } catch (err) {
        listEl.innerHTML = `<div class="text-[#b42318]">${esc(err.message)}</div>`;
      }
    }

    body.querySelector("#admCreateForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const payload = {
        username: fd.get("username"),
        display_name: fd.get("display_name"),
        password: fd.get("password"),
        department_id: fd.get("department_id") || null,
        role: fd.get("role"),
      };
      try {
        await api("/api/admin/officers", { method: "POST", body: JSON.stringify(payload) });
        e.target.reset();
        showMsg(`Created @${payload.username} (${payload.role}).`, false);
        loadList();
      } catch (err) {
        showMsg(err.message, true);
      }
    });

    loadList();
  }

  async function boot() {
    try {
      const me = await api("/api/auth/me");
      currentAccount = me.authenticated ? me : null;
    } catch (_) {
      currentAccount = null;
    }
    renderBar();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
