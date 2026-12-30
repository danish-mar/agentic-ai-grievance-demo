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

  function removeGate() {
    const gate = document.getElementById("axiomLoginGate");
    if (gate) gate.remove();
    document.documentElement.style.overflow = "";
    document.body.style.overflow = "";
  }

  function hideLegacySignInUI() {
    document.querySelectorAll("button").forEach((b) => {
      const txt = (b.textContent || "").trim();
      if (
        (txt === "Sign In" || txt === "Sign Out") &&
        !b.closest("#axiomLoginGate") &&
        !b.closest("#axiomAccountBar")
      ) {
        b.style.display = "none";
      }
      if (txt.includes("Export") && txt.includes("CSV")) {
        b.style.whiteSpace = "nowrap";
        b.style.flexShrink = "0";
      }
    });
    // Hide duplicate legacy "admin · Senior" pill in top header so breadcrumb & search have room
    document.querySelectorAll("header span, header div").forEach((el) => {
      if (el.closest("#axiomAccountBar") || el.children.length > 0) return;
      const t = (el.textContent || "").trim();
      if (t.includes("· Senior") || t === "admin · Officer" || t.endsWith("· Officer")) {
        el.style.display = "none";
      }
    });
    const search = document.querySelector("header input[type='search'], header input[placeholder*='Search']");
    if (search) {
      search.style.maxWidth = "220px";
      search.parentElement && (search.parentElement.style.minWidth = "140px");
    }
  }

  function renderFullScreenGate(innerHtml) {
    let gate = document.getElementById("axiomLoginGate");
    if (!gate) {
      gate = document.createElement("div");
      gate.id = "axiomLoginGate";
      gate.className =
        "fixed inset-0 z-[100] flex items-center justify-center p-4 select-none";
      gate.style.background =
        "radial-gradient(1200px 600px at 15% 10%, rgba(31,107,86,0.22), transparent 60%), radial-gradient(900px 500px at 85% 90%, rgba(59,110,165,0.18), transparent 60%), #0a1420";
      document.body.appendChild(gate);
    }
    document.documentElement.style.overflow = "hidden";
    document.body.style.overflow = "hidden";

    gate.innerHTML = `
      <div class="w-full max-w-[420px] rounded-3xl bg-white/[0.97] border border-white/20 shadow-[0_32px_80px_rgba(0,0,0,0.45)] overflow-hidden">
        <div class="px-8 pt-8 pb-5 text-center space-y-3">
          <div class="inline-flex items-center justify-center w-12 h-12 rounded-2xl bg-[#0f1f30] text-white shadow-md mx-auto">
            <svg class="w-6 h-6" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M12 3l8 16H4L12 3z"/>
              <path d="M9.5 14h5"/>
            </svg>
          </div>
          <div>
            <div class="text-[11px] font-bold uppercase tracking-[0.22em] text-[#1f6b56]">AXIOM ZERO</div>
            <h1 class="text-[22px] font-bold tracking-[-0.025em] text-[#0f1f30] mt-0.5">Operations Console</h1>
          </div>
        </div>
        <div id="gateContent" class="px-8 pb-8 space-y-4">${innerHtml}</div>
        <div class="px-8 py-3.5 bg-[#f4f7fa] border-t border-[#e5ecf3] flex items-center justify-between text-[11px] text-[#5f7185]">
          <span>Protected · Role-based access</span>
          <a href="/" class="font-semibold text-[#1f6b56] hover:underline">Citizen Portal &nearr;</a>
        </div>
      </div>
    `;
    return gate.querySelector("#gateContent");
  }

  function showPasswordGate() {
    const content = renderFullScreenGate(`
      <p class="text-[12.5px] text-[#5f7185] text-center -mt-1">
        Sign in with your account. Your access level is resolved automatically.
      </p>
      <div id="accLoginErr" class="hidden rounded-xl bg-red-50 border border-red-200 px-3.5 py-2.5 text-[12px] text-[#b42318]"></div>
      <form id="accLoginForm" class="space-y-3.5">
        <label class="block space-y-1.5">
          <span class="text-[10.5px] font-bold uppercase tracking-wider text-[#5f7185]">Username</span>
          <input id="accUser" type="text" autocomplete="username" required placeholder="e.g. admin"
            class="w-full rounded-xl bg-[#fbfcfd] border border-[#cfdbe7] px-3.5 py-2.5 text-[13.5px] text-[#0f1f30] focus:outline-none focus:bg-white focus:border-[#1f6b56] focus:ring-4 focus:ring-[#1f6b56]/10 transition" />
        </label>
        <label class="block space-y-1.5">
          <span class="text-[10.5px] font-bold uppercase tracking-wider text-[#5f7185]">Password</span>
          <input id="accPass" type="password" autocomplete="current-password" required placeholder="••••••••"
            class="w-full rounded-xl bg-[#fbfcfd] border border-[#cfdbe7] px-3.5 py-2.5 text-[13.5px] text-[#0f1f30] focus:outline-none focus:bg-white focus:border-[#1f6b56] focus:ring-4 focus:ring-[#1f6b56]/10 transition" />
        </label>
        <button id="accLoginBtn" type="submit"
          class="w-full py-2.5 rounded-xl bg-[#1f6b56] hover:bg-[#195947] active:scale-[0.99] text-white text-[13.5px] font-semibold shadow-sm transition disabled:opacity-60">
          Continue
        </button>
      </form>
      <div class="pt-1 text-center">
        <button id="btnSwitchToToken" type="button" class="text-[11.5px] text-[#5f7185] hover:text-[#0f1f30] underline underline-offset-2">
          Use legacy access token instead
        </button>
      </div>
    `);

    const errEl = content.querySelector("#accLoginErr");
    const btn = content.querySelector("#accLoginBtn");
    const showErr = (m) => {
      errEl.textContent = m;
      errEl.classList.remove("hidden");
    };

    content.querySelector("#btnSwitchToToken").addEventListener("click", showTokenGate);
    content.querySelector("#accLoginForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      errEl.classList.add("hidden");
      btn.disabled = true;
      btn.textContent = "Checking…";
      const username = content.querySelector("#accUser").value.trim();
      const password = content.querySelector("#accPass").value;
      try {
        const res = await api("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({ username, password }),
        });
        if (res.totp_setup_required) {
          showTotpSetupGate(res.username);
        } else if (res.totp_required) {
          showTotpVerifyGate(res.username);
        } else if (res.authenticated) {
          currentAccount = res;
          removeGate();
          window.location.reload();
        }
      } catch (err) {
        showErr(err.message);
        btn.disabled = false;
        btn.textContent = "Continue";
      }
    });
    setTimeout(() => content.querySelector("#accUser")?.focus(), 40);
  }

  function showTokenGate() {
    const content = renderFullScreenGate(`
      <p class="text-[12.5px] text-[#5f7185] text-center -mt-1">Sign in using an officer access token.</p>
      <div id="tokErr" class="hidden rounded-xl bg-red-50 border border-red-200 px-3.5 py-2.5 text-[12px] text-[#b42318]"></div>
      <form id="tokForm" class="space-y-3.5">
        <label class="block space-y-1.5">
          <span class="text-[10.5px] font-bold uppercase tracking-wider text-[#5f7185]">Officer ID (optional)</span>
          <input id="tokOid" type="text" placeholder="e.g. priya"
            class="w-full rounded-xl bg-[#fbfcfd] border border-[#cfdbe7] px-3.5 py-2.5 text-[13.5px] text-[#0f1f30] focus:outline-none focus:bg-white focus:border-[#1f6b56]" />
        </label>
        <label class="block space-y-1.5">
          <span class="text-[10.5px] font-bold uppercase tracking-wider text-[#5f7185]">Access Token</span>
          <input id="tokVal" type="password" required placeholder="Enter officer access token"
            class="w-full rounded-xl bg-[#fbfcfd] border border-[#cfdbe7] px-3.5 py-2.5 text-[13.5px] text-[#0f1f30] focus:outline-none focus:bg-white focus:border-[#1f6b56]" />
        </label>
        <button type="submit" class="w-full py-2.5 rounded-xl bg-[#0f1f30] hover:bg-[#1a334e] text-white text-[13.5px] font-semibold">
          Sign In
        </button>
      </form>
      <div class="pt-1 text-center">
        <button id="btnBackToAccount" type="button" class="text-[11.5px] text-[#5f7185] hover:text-[#0f1f30] underline underline-offset-2">
          Back to account login
        </button>
      </div>
    `);
    const errEl = content.querySelector("#tokErr");
    content.querySelector("#btnBackToAccount").addEventListener("click", showPasswordGate);
    content.querySelector("#tokForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      errEl.classList.add("hidden");
      try {
        const res = await api("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({
            officer_id: content.querySelector("#tokOid").value.trim(),
            token: content.querySelector("#tokVal").value.trim(),
          }),
        });
        if (res.authenticated) {
          currentAccount = res;
          removeGate();
          window.location.reload();
        }
      } catch (err) {
        errEl.textContent = err.message;
        errEl.classList.remove("hidden");
      }
    });
  }

  async function showTotpSetupGate(username) {
    try {
      const setup = await api("/api/auth/totp/setup", { method: "POST", body: JSON.stringify({}) });
      const content = renderFullScreenGate(`
        <p class="text-[12.5px] text-[#5f7185] text-center -mt-1">
          Mandatory first-time 2FA setup for <span class="font-mono font-semibold text-[#0f1f30]">@${esc(username)}</span>.
        </p>
        <div class="rounded-2xl bg-[#f4f7fa] border border-[#dce5ee] p-4 space-y-2.5 text-center">
          ${setup.qr_data_uri ? `<div class="inline-block rounded-xl bg-white p-2.5 border border-[#dce5ee] shadow-sm"><img src="${esc(setup.qr_data_uri)}" alt="2FA QR Code" class="w-44 h-44 mx-auto" /></div>` : ""}
          <div class="text-[10px] font-bold uppercase tracking-wider text-[#5f7185]">Or enter key manually</div>
          <div class="font-mono text-[13px] font-bold text-[#0f1f30] select-all tracking-wider break-all">${esc(setup.secret)}</div>
          <a href="${esc(setup.otpauth_uri)}" class="inline-block text-[#1f6b56] font-semibold underline text-[11.5px]">Open in authenticator app</a>
        </div>
        <div id="totpErr" class="hidden rounded-xl bg-red-50 border border-red-200 px-3.5 py-2.5 text-[12px] text-[#b42318]"></div>
        <form id="totpForm" class="space-y-3">
          <label class="block space-y-1.5">
            <span class="text-[10.5px] font-bold uppercase tracking-wider text-[#5f7185]">Enter 6-digit code to confirm</span>
            <input id="totpCode" type="text" inputmode="numeric" maxlength="6" placeholder="000000" required
              class="w-full rounded-xl bg-[#fbfcfd] border border-[#cfdbe7] px-3.5 py-2.5 text-[18px] font-mono tracking-[0.38em] text-center text-[#0f1f30] focus:outline-none focus:bg-white focus:border-[#1f6b56]" />
          </label>
          <button type="submit" class="w-full py-2.5 rounded-xl bg-[#1f6b56] hover:bg-[#195947] text-white text-[13.5px] font-semibold">
            Verify &amp; Enter Console
          </button>
        </form>
      `);
      const errEl = content.querySelector("#totpErr");
      content.querySelector("#totpForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        errEl.classList.add("hidden");
        try {
          const me = await api("/api/auth/totp/verify", {
            method: "POST",
            body: JSON.stringify({ code: content.querySelector("#totpCode").value.trim() }),
          });
          currentAccount = me;
          removeGate();
          window.location.reload();
        } catch (err) {
          errEl.textContent = err.message;
          errEl.classList.remove("hidden");
        }
      });
      setTimeout(() => content.querySelector("#totpCode")?.focus(), 40);
    } catch (err) {
      showPasswordGate();
    }
  }

  function showTotpVerifyGate(username) {
    const content = renderFullScreenGate(`
      <p class="text-[12.5px] text-[#5f7185] text-center -mt-1">
        Enter the 6-digit authenticator code for <span class="font-mono font-semibold text-[#0f1f30]">@${esc(username)}</span>.
      </p>
      <div id="totpErr" class="hidden rounded-xl bg-red-50 border border-red-200 px-3.5 py-2.5 text-[12px] text-[#b42318]"></div>
      <form id="totpForm" class="space-y-3">
        <input id="totpCode" type="text" inputmode="numeric" maxlength="6" placeholder="000000" required
          class="w-full rounded-xl bg-[#fbfcfd] border border-[#cfdbe7] px-3.5 py-2.5 text-[18px] font-mono tracking-[0.38em] text-center text-[#0f1f30] focus:outline-none focus:bg-white focus:border-[#1f6b56]" />
        <button type="submit" class="w-full py-2.5 rounded-xl bg-[#1f6b56] hover:bg-[#195947] text-white text-[13.5px] font-semibold">
          Verify &amp; Sign In
        </button>
      </form>
      <div class="pt-1 text-center">
        <button id="btnBackToPass" type="button" class="text-[11.5px] text-[#5f7185] hover:text-[#0f1f30] underline underline-offset-2">
          Use a different account
        </button>
      </div>
    `);
    const errEl = content.querySelector("#totpErr");
    content.querySelector("#btnBackToPass").addEventListener("click", showPasswordGate);
    content.querySelector("#totpForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      errEl.classList.add("hidden");
      try {
        const me = await api("/api/auth/totp/verify", {
          method: "POST",
          body: JSON.stringify({ code: content.querySelector("#totpCode").value.trim() }),
        });
        currentAccount = me;
        removeGate();
        window.location.reload();
      } catch (err) {
        errEl.textContent = err.message;
        errEl.classList.remove("hidden");
      }
    });
    setTimeout(() => content.querySelector("#totpCode")?.focus(), 40);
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
      bar.innerHTML = "";
      return;
    }
    const isAdmin = currentAccount.role === "ADMIN";
    bar.innerHTML = `
      <div class="flex items-center gap-2 rounded-full bg-white/95 backdrop-blur border border-[#dce5ee] shadow-lg pl-3.5 pr-2 py-1.5 text-[12px]">
        <span class="w-2 h-2 rounded-full bg-[#1f7a5c]"></span>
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
      showPasswordGate();
    });
  }

  function openModal(title, bodyHtml) {
    closeModal();
    const wrap = document.createElement("div");
    wrap.id = "axiomAccountModal";
    wrap.className = "fixed inset-0 z-50 bg-[#0f1f30]/55 backdrop-blur-sm flex items-center justify-center p-4";
    wrap.innerHTML = `
      <div class="w-full max-w-2xl rounded-2xl bg-white border border-[#dce5ee] shadow-2xl overflow-hidden max-h-[90vh] flex flex-col">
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
    // Immediately put up the opaque gate so zero console data flashes before /api/auth/me returns
    try {
      const me = await api("/api/auth/me");
      if (me.authenticated) {
        currentAccount = me;
        removeGate();
        hideLegacySignInUI();
        setTimeout(hideLegacySignInUI, 150);
        setTimeout(hideLegacySignInUI, 600);
        renderBar();
        return;
      }
    } catch (_) {
      // fail closed to login gate
    }
    currentAccount = null;
    hideLegacySignInUI();
    renderBar();
    showPasswordGate();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
