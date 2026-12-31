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

  function renderBar() {
    // Remove old floating pill if present
    const oldBar = document.getElementById("axiomAccountBar");
    if (oldBar) oldBar.remove();

    // Replace the sidebar's bottom "Officer access" card with Logout (+ Admin Settings strictly for ADMIN)
    const legacyBtn = document.querySelector("button[onclick='openOfficerModal()']");
    if (!legacyBtn || !legacyBtn.parentElement) return;
    const footer = legacyBtn.parentElement;
    legacyBtn.style.display = "none";

    let slot = document.getElementById("axiomSidebarAuthSlot");
    if (!slot) {
      slot = document.createElement("div");
      slot.id = "axiomSidebarAuthSlot";
      slot.className = "space-y-1.5";
      footer.insertBefore(slot, legacyBtn);
    }

    if (!currentAccount || !currentAccount.authenticated) {
      slot.innerHTML = "";
      return;
    }

    const isAdmin = currentAccount.role === "ADMIN";
    const lvlLabel =
      currentAccount.role === "OFFICER"
        ? "Officer · L0"
        : currentAccount.role === "SUPERVISOR"
          ? "Supervisor · L1"
          : currentAccount.role === "SENIOR_OFFICER"
            ? "Senior Officer · L2"
            : currentAccount.role === "ADMIN"
              ? "Admin"
              : "Officer";

    slot.innerHTML = `
      ${
        isAdmin
          ? `<button id="btnSidebarAdminSettings" type="button"
              class="axiom-press w-full text-left px-3 py-2 rounded-lg bg-white/5 hover:bg-white/10 border border-white/10 flex items-center gap-2.5 text-[12.5px] font-medium text-slate-100">
              <svg class="w-4 h-4 text-emerald-400 shrink-0" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" d="M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 002.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 001.065 2.572c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 00-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 00-2.572 1.065c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 00-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 00-1.065-2.572c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 001.066-2.573c-.94-1.543.826-3.31 2.37-2.37.996.608 2.296.07 2.572-1.065z"/>
                <path stroke-linecap="round" stroke-linejoin="round" d="M15 12a3 3 0 11-6 0 3 3 0 016 0z"/>
              </svg>
              <span>Admin Settings</span>
            </button>`
          : ""
      }
      <button id="btnSidebarLogout" type="button"
        class="axiom-press w-full text-left px-3 py-2.5 rounded-lg bg-white/5 hover:bg-red-500/15 border border-white/10 hover:border-red-400/40 flex items-center justify-between gap-2 group">
        <div class="min-w-0 leading-tight">
          <div class="text-[12px] font-semibold text-white truncate">${esc(currentAccount.display_name || currentAccount.officer_id)}</div>
          <div class="text-[11px] flex items-center gap-1.5 text-slate-300">
            <span class="w-1.5 h-1.5 rounded-full bg-emerald-400"></span>
            <span>${esc(lvlLabel)}</span>
          </div>
        </div>
        <span class="inline-flex items-center gap-1 text-[11px] font-semibold text-slate-300 group-hover:text-red-300 shrink-0">
          <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" d="M17 16l4-4m0 0l-4-4m4 4H7m6 4v1a2 2 0 01-2 2H6a2 2 0 01-2-2V7a2 2 0 012-2h5a2 2 0 012 2v1"/>
          </svg>
          <span>Sign out</span>
        </span>
      </button>
    `;

    if (isAdmin) {
      slot.querySelector("#btnSidebarAdminSettings").addEventListener("click", openAdminModal);
    }
    slot.querySelector("#btnSidebarLogout").addEventListener("click", async () => {
      await fetch("/api/auth/logout", { method: "POST", credentials: "same-origin" });
      currentAccount = null;
      renderBar();
      showPasswordGate();
    });
  }

  function ensureStyles() {
    if (document.getElementById("axiomAuthStyles")) return;
    const style = document.createElement("style");
    style.id = "axiomAuthStyles";
    style.textContent = `
      @keyframes axiomModalIn {
        from { opacity: 0; transform: scale(0.96) translateY(6px); }
        to { opacity: 1; transform: scale(1) translateY(0); }
      }
      @keyframes axiomFadeIn {
        from { opacity: 0; }
        to { opacity: 1; }
      }
      .axiom-modal-backdrop { animation: axiomFadeIn 150ms cubic-bezier(0.23, 1, 0.32, 1) both; }
      .axiom-modal-panel { animation: axiomModalIn 200ms cubic-bezier(0.23, 1, 0.32, 1) both; }
      .axiom-press { transition: transform 120ms cubic-bezier(0.23, 1, 0.32, 1), background-color 140ms ease, border-color 140ms ease; }
      .axiom-press:active { transform: scale(0.97); }
      .axiom-field {
        width: 100%;
        border-radius: 10px;
        background: #ffffff;
        border: 1px solid #d5dfe9;
        padding: 8px 11px;
        font-size: 13px;
        color: #0f1f30;
        transition: border-color 140ms ease, box-shadow 140ms ease;
      }
      .axiom-field:focus {
        outline: none;
        border-color: #1f6b56;
        box-shadow: 0 0 0 3px rgba(31, 107, 86, 0.12);
      }
    `;
    document.head.appendChild(style);
  }

  function openModal(title, subtitle, bodyHtml) {
    ensureStyles();
    closeModal();
    const wrap = document.createElement("div");
    wrap.id = "axiomAccountModal";
    wrap.className = "axiom-modal-backdrop fixed inset-0 z-50 bg-[#0b1622]/55 backdrop-blur-[6px] flex items-center justify-center p-4";
    wrap.innerHTML = `
      <div class="axiom-modal-panel w-full max-w-[680px] rounded-2xl bg-white shadow-[0_24px_70px_rgba(10,20,32,0.28)] overflow-hidden max-h-[88vh] flex flex-col">
        <div class="flex items-start justify-between gap-4 px-6 pt-5 pb-4 border-b border-[#edf1f5]">
          <div>
            <h3 class="text-[17px] font-semibold tracking-[-0.02em] text-[#0f1f30]">${esc(title)}</h3>
            ${subtitle ? `<p class="text-[12.5px] text-[#5f7185] mt-0.5">${esc(subtitle)}</p>` : ""}
          </div>
          <button type="button" id="axiomModalClose" aria-label="Close"
            class="axiom-press w-8 h-8 rounded-full flex items-center justify-center text-[#7a8da1] hover:text-[#0f1f30] hover:bg-[#f1f5f9] text-[18px] leading-none">&times;</button>
        </div>
        <div id="axiomModalBody" class="overflow-y-auto flex-1">${bodyHtml}</div>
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
    ensureStyles();
    // Locate main console content area so Admin Settings renders as a real full-width PAGE (not a dialog)
    const mainArea =
      document.querySelector("main") ||
      document.querySelector("#view-overview")?.parentElement;
    if (!mainArea) return;

    // Hide all sibling console views cleanly while Admin Settings page is open
    Array.from(mainArea.children).forEach((child) => {
      if (child.id === "axiomAdminSettingsPage") return;
      if (child.dataset.admPrevHidden === undefined) {
        child.dataset.admPrevHidden = child.classList.contains("hidden") ? "1" : "0";
      }
      child.classList.add("hidden");
    });

    // Clicking any other sidebar nav item closes Admin Settings page & restores console views
    document.querySelectorAll("aside nav button, aside nav a").forEach((navEl) => {
      if (navEl.dataset.admCloseBound === "1") return;
      navEl.dataset.admCloseBound = "1";
      navEl.addEventListener("click", () => closeAdminSettingsPage());
    });

    let page = document.getElementById("axiomAdminSettingsPage");
    if (!page) {
      page = document.createElement("section");
      page.id = "axiomAdminSettingsPage";
      page.className = "axiom-modal-panel p-6 sm:p-8 max-w-5xl space-y-6";
      mainArea.appendChild(page);
    }
    page.classList.remove("hidden");

    page.innerHTML = `
      <div class="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 class="text-[22px] font-bold tracking-[-0.02em] text-[#0f1f30]">Admin Settings</h1>
          <p class="text-[13px] text-[#5f7185] mt-0.5">Manage officer accounts, hierarchy roles, two-factor access, and demo data.</p>
        </div>
        <button type="button" id="admBackBtn"
          class="axiom-press px-4 py-2 rounded-xl bg-white border border-[#d5dfe9] hover:border-[#0f1f30] text-[12.5px] font-semibold text-[#0f1f30]">
          &larr; Back to Console
        </button>
      </div>

      <div id="admMsg" class="hidden rounded-xl px-4 py-3 text-[12.5px]"></div>

      <!-- Officer Accounts Card -->
      <div class="bg-white rounded-2xl border border-[#dce5ee] shadow-sm overflow-hidden">
        <div class="px-6 py-4 border-b border-[#edf1f5] flex items-center justify-between">
          <div>
            <h2 class="text-[15px] font-semibold text-[#0f1f30]">Officer Accounts</h2>
            <p class="text-[12px] text-[#5f7185]">Assign Level 0–2 hierarchy roles or create new Admin accounts.</p>
          </div>
          <span id="admCount" class="text-[12px] font-mono text-[#7a8da1] tabular"></span>
        </div>

        <form id="admCreateForm" class="px-6 py-5 bg-[#f7f9fb] border-b border-[#edf1f5] space-y-3.5">
          <div class="text-[12px] font-semibold text-[#33465a]">Add an account</div>
          <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
            <label class="block space-y-1">
              <span class="text-[11.5px] font-medium text-[#4b5d70]">Username</span>
              <input name="username" placeholder="e.g. ravi.k" required class="axiom-field" autocomplete="off" />
            </label>
            <label class="block space-y-1">
              <span class="text-[11.5px] font-medium text-[#4b5d70]">Full name</span>
              <input name="display_name" placeholder="e.g. Ravi Kulkarni" class="axiom-field" />
            </label>
            <label class="block space-y-1">
              <span class="text-[11.5px] font-medium text-[#4b5d70]">Temporary password</span>
              <input name="password" type="password" placeholder="At least 8 characters" required class="axiom-field" autocomplete="new-password" />
            </label>
            <label class="block space-y-1">
              <span class="text-[11.5px] font-medium text-[#4b5d70]">Department ID <span class="text-[#8b9cb0] font-normal">(optional)</span></span>
              <input name="department_id" placeholder="e.g. DEP01" class="axiom-field font-mono" />
            </label>
          </div>
          <div class="flex flex-col sm:flex-row sm:items-end justify-between gap-3 pt-0.5">
            <label class="block space-y-1 sm:w-64">
              <span class="text-[11.5px] font-medium text-[#4b5d70]">Role</span>
              <select name="role" class="axiom-field">
                ${ROLES.map((r) => `<option value="${r.value}">${esc(r.label)}</option>`).join("")}
              </select>
            </label>
            <button type="submit"
              class="axiom-press px-5 py-2.5 rounded-xl bg-[#1f6b56] hover:bg-[#195947] text-white text-[13px] font-semibold shadow-sm">
              Create account
            </button>
          </div>
        </form>

        <div class="px-6 py-4">
          <div id="admList" class="divide-y divide-[#edf1f5]">Loading accounts…</div>
        </div>
      </div>

      <!-- Access Hierarchy Card -->
      <div class="bg-white rounded-2xl border border-[#dce5ee] shadow-sm p-6 space-y-3">
        <h2 class="text-[15px] font-semibold text-[#0f1f30]">Access Hierarchy</h2>
        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 text-[12px]">
          <div class="rounded-xl bg-[#f7f9fb] border border-[#e5ecf3] p-3.5"><div class="font-semibold text-[#1f6b56]">Officer · L0</div><div class="text-[#5f7185] mt-1">View queue, triage, add tasks/evidence, resolve tickets.</div></div>
          <div class="rounded-xl bg-[#f7f9fb] border border-[#e5ecf3] p-3.5"><div class="font-semibold text-amber-800">Supervisor · L1</div><div class="text-[#5f7185] mt-1">Reassign tickets, review evidence, handle L1 escalations.</div></div>
          <div class="rounded-xl bg-[#f7f9fb] border border-[#e5ecf3] p-3.5"><div class="font-semibold text-indigo-800">Senior · L2</div><div class="text-[#5f7185] mt-1">Cross-dept view, sensitive cases, policy activation.</div></div>
          <div class="rounded-xl bg-[#f7f9fb] border border-[#e5ecf3] p-3.5"><div class="font-semibold text-[#0f1f30]">Admin</div><div class="text-[#5f7185] mt-1">Full account management, 2FA resets &amp; demo reset.</div></div>
        </div>
      </div>

      <!-- Database Seed & Embeddings Card -->
      <div class="bg-white rounded-2xl border border-[#dce5ee] shadow-sm p-6 space-y-4">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 class="text-[15px] font-semibold text-[#0f1f30]">Seed Database &amp; Embeddings</h2>
            <p class="text-[12.5px] text-[#5f7185] mt-1">
              Loads departments, categories, and historical CSV precedents, then builds vector embeddings in the active database and Qdrant (if configured).
            </p>
          </div>
          <button id="admSeedBtn" type="button"
            class="axiom-press px-5 py-2.5 rounded-xl bg-[#1f6b56] hover:bg-[#195947] text-white text-[13px] font-semibold shadow-sm disabled:opacity-50 shrink-0">
            Seed database &amp; embeddings
          </button>
        </div>
        <div id="admSeedMsg" class="hidden rounded-xl px-4 py-3 text-[12.5px]"></div>
      </div>

      <!-- Danger Zone: Reset Demo Tickets / Clear Everything -->
      <div class="bg-white rounded-2xl border border-red-200 shadow-sm p-6 space-y-4">
        <div>
          <h2 class="text-[15px] font-semibold text-[#b42318]">Danger Zone · Reset &amp; Clear Data</h2>
          <p class="text-[12.5px] text-[#5f7185] mt-1">
            <strong class="text-[#0f1f30]">Reset live demo data</strong> removes only live test tickets and keeps seeded CSV precedents.
            <strong class="text-[#0f1f30]">Clear everything</strong> wipes <em>all</em> tickets, seeded precedents, categories, departments, SQL/Postgres embeddings, Qdrant collections, and uploaded media. Officer accounts are always kept.
          </p>
        </div>
        <form id="admResetForm" class="flex flex-col sm:flex-row sm:items-end gap-3 flex-wrap">
          <label class="block space-y-1 sm:w-56">
            <span class="text-[11.5px] font-medium text-[#b42318]">Type <code class="font-mono font-bold">RESET</code> to confirm</span>
            <input id="admResetConfirm" type="text" placeholder="RESET" autocomplete="off" required class="axiom-field font-mono" />
          </label>
          <button id="admResetBtn" type="submit" data-scope="live"
            class="axiom-press px-4 py-2.5 rounded-xl bg-white border border-red-300 hover:bg-red-50 text-[#b42318] text-[13px] font-semibold disabled:opacity-50">
            Reset live demo data
          </button>
          <button id="admClearAllBtn" type="button" data-scope="all"
            class="axiom-press px-5 py-2.5 rounded-xl bg-[#b42318] hover:bg-red-800 text-white text-[13px] font-semibold shadow-sm disabled:opacity-50">
            Clear everything (incl. seeds &amp; embeddings)
          </button>
        </form>
        <div id="admResetMsg" class="hidden rounded-xl px-4 py-3 text-[12.5px]"></div>
      </div>
    `;

    page.querySelector("#admBackBtn").addEventListener("click", closeAdminSettingsPage);

    const msgEl = page.querySelector("#admMsg");
    const listEl = page.querySelector("#admList");
    const countEl = page.querySelector("#admCount");
    const selfUsername = (currentAccount && currentAccount.officer_id) || "";

    const showMsg = (m, isErr) => {
      msgEl.textContent = m;
      msgEl.className = isErr
        ? "rounded-xl px-4 py-3 text-[12.5px] bg-red-50 border border-red-200 text-[#b42318]"
        : "rounded-xl px-4 py-3 text-[12.5px] bg-[#e6f4ee] border border-[#1f6b56]/25 text-[#1f6b56]";
    };

    async function loadList() {
      try {
        const data = await api("/api/admin/officers");
        const items = data.items || [];
        countEl.textContent = `${items.length} account${items.length === 1 ? "" : "s"}`;
        listEl.innerHTML = items
          .map((a) => {
            const isSelf = a.username === selfUsername;
            return `
              <div class="py-3.5 flex flex-wrap items-center justify-between gap-3">
                <div class="min-w-0 flex-1 space-y-1">
                  <div class="flex items-center gap-2 flex-wrap">
                    <span class="text-[13.5px] font-semibold text-[#0f1f30]">${esc(a.display_name)}</span>
                    <span class="font-mono text-[11.5px] text-[#7a8da1]">@${esc(a.username)}</span>
                    ${isSelf ? `<span class="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-[#eef3f7] text-[#4b5d70]">You</span>` : ""}
                    ${a.active ? "" : `<span class="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-red-50 text-[#b42318] border border-red-200">Disabled</span>`}
                  </div>
                  <div class="flex items-center gap-2.5 text-[11.5px] text-[#5f7185] flex-wrap">
                    ${a.totp_enabled ? `<span class="inline-flex items-center gap-1 text-[#1f6b56] font-medium"><span class="w-1.5 h-1.5 rounded-full bg-[#1f7a5c]"></span>2FA active</span>` : `<span class="inline-flex items-center gap-1 text-amber-700 font-medium"><span class="w-1.5 h-1.5 rounded-full bg-amber-500"></span>2FA pending setup</span>`}
                    ${a.department_id ? `<span class="font-mono text-[#7a8da1]">Dept ${esc(a.department_id)}</span>` : ""}
                  </div>
                </div>
                <div class="flex items-center gap-2 shrink-0 flex-wrap">
                  ${
                    isSelf
                      ? roleBadge(a.role)
                      : `<select data-act="role" data-u="${esc(a.username)}" class="rounded-lg bg-[#f7f9fb] border border-[#d5dfe9] px-2 py-1 text-[11.5px] font-medium text-[#0f1f30] focus:outline-none focus:border-[#1f6b56]">
                          ${ROLES.map((r) => `<option value="${r.value}" ${r.value === a.role ? "selected" : ""}>${esc(r.label)}</option>`).join("")}
                        </select>`
                  }
                  <button type="button" data-act="reset_totp" data-u="${esc(a.username)}"
                    class="axiom-press px-2.5 py-1 rounded-lg border border-[#d5dfe9] bg-white hover:bg-[#f7f9fb] text-[#33465a] text-[11.5px] font-medium">
                    Reset 2FA
                  </button>
                  ${
                    isSelf
                      ? ""
                      : `<button type="button" data-act="toggle_active" data-u="${esc(a.username)}" data-active="${a.active ? "1" : "0"}"
                          class="axiom-press px-2.5 py-1 rounded-lg border ${a.active ? "border-red-200 text-[#b42318] hover:bg-red-50" : "border-[#1f6b56]/30 text-[#1f6b56] hover:bg-[#e6f4ee]"} bg-white text-[11.5px] font-medium">
                          ${a.active ? "Disable" : "Enable"}
                        </button>`
                  }
                </div>
              </div>
            `;
          })
          .join("");

        listEl.querySelectorAll("select[data-act='role']").forEach((sel) => {
          sel.addEventListener("change", async () => {
            const u = sel.dataset.u;
            const role = sel.value;
            try {
              await api(`/api/admin/officers/${encodeURIComponent(u)}`, {
                method: "PATCH",
                body: JSON.stringify({ role }),
              });
              showMsg(`Updated @${u} to ${role}.`, false);
              loadList();
            } catch (err) {
              showMsg(err.message, true);
              loadList();
            }
          });
        });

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
                showMsg(`2FA reset for @${u}. They will scan a new QR code on next sign-in.`, false);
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
        listEl.innerHTML = `<div class="py-4 text-[12.5px] text-[#b42318]">${esc(err.message)}</div>`;
      }
    }

    page.querySelector("#admCreateForm").addEventListener("submit", async (e) => {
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

    const refreshConsoleData = () => {
      if (typeof window.loadSummary === "function") {
        try { window.loadSummary(); } catch (_) {}
      }
      if (typeof window.loadOverview === "function") {
        try { window.loadOverview(); } catch (_) {}
      }
    };

    const seedBtn = page.querySelector("#admSeedBtn");
    const seedMsgEl = page.querySelector("#admSeedMsg");
    seedBtn.addEventListener("click", async () => {
      const origLabel = seedBtn.textContent;
      seedBtn.disabled = true;
      seedBtn.textContent = "Seeding…";
      seedMsgEl.className = "hidden";
      try {
        const res = await api("/api/admin/seed-demo", {
          method: "POST",
          body: JSON.stringify({ force: false }),
        });
        const text = res.cached
          ? `Already seeded (${res.departments} depts, ${res.categories} categories, ${res.history} precedents). Indexed ${res.embeddings_indexed} missing embedding(s).`
          : `Seed complete — loaded ${res.departments} depts, ${res.categories} categories, ${res.history} precedents, and indexed ${res.embeddings_indexed} embedding(s).`;
        seedMsgEl.textContent = text;
        seedMsgEl.className = "rounded-xl px-4 py-3 text-[12.5px] bg-[#e6f4ee] border border-[#1f6b56]/25 text-[#1f6b56]";
        showMsg(text, false);
        refreshConsoleData();
      } catch (err) {
        seedMsgEl.textContent = err.message;
        seedMsgEl.className = "rounded-xl px-4 py-3 text-[12.5px] bg-red-50 border border-red-200 text-[#b42318]";
        showMsg(err.message, true);
      } finally {
        seedBtn.disabled = false;
        seedBtn.textContent = origLabel;
      }
    });

    async function runReset(scope, triggerBtn) {
      const confirmVal = (page.querySelector("#admResetConfirm").value || "").trim();
      const liveBtn = page.querySelector("#admResetBtn");
      const allBtn = page.querySelector("#admClearAllBtn");
      const resetMsgEl = page.querySelector("#admResetMsg");
      if (confirmVal.toUpperCase() !== "RESET") {
        const msg = "Type RESET in the confirmation box first.";
        resetMsgEl.textContent = msg;
        resetMsgEl.className = "rounded-xl px-4 py-3 text-[12.5px] bg-red-50 border border-red-200 text-[#b42318]";
        return;
      }
      const origLabel = triggerBtn.textContent;
      liveBtn.disabled = true;
      allBtn.disabled = true;
      triggerBtn.textContent = scope === "all" ? "Clearing everything…" : "Resetting…";
      resetMsgEl.className = "hidden";
      try {
        const res = await api("/api/admin/reset-demo", {
          method: "POST",
          body: JSON.stringify({ confirm: confirmVal, scope }),
        });
        page.querySelector("#admResetConfirm").value = "";
        const qCount = (res.cleared_qdrant_collections || []).length;
        const text =
          scope === "all"
            ? `Full wipe complete — deleted all ${res.deleted_tickets} ticket(s) (including seeds), categories, departments, embeddings${qCount ? `, and ${qCount} Qdrant collection(s)` : ""}. Click "Seed database & embeddings" to re-seed.`
            : `Reset complete — deleted ${res.deleted_tickets} live demo ticket(s); ${res.remaining_seeded} seeded precedent(s) kept intact.`;
        resetMsgEl.textContent = text;
        resetMsgEl.className = "rounded-xl px-4 py-3 text-[12.5px] bg-[#e6f4ee] border border-[#1f6b56]/25 text-[#1f6b56]";
        showMsg(text, false);
        refreshConsoleData();
      } catch (err) {
        resetMsgEl.textContent = err.message;
        resetMsgEl.className = "rounded-xl px-4 py-3 text-[12.5px] bg-red-50 border border-red-200 text-[#b42318]";
        showMsg(err.message, true);
      } finally {
        liveBtn.disabled = false;
        allBtn.disabled = false;
        triggerBtn.textContent = origLabel;
      }
    }

    page.querySelector("#admResetForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      await runReset("live", page.querySelector("#admResetBtn"));
    });
    page.querySelector("#admClearAllBtn").addEventListener("click", async () => {
      await runReset("all", page.querySelector("#admClearAllBtn"));
    });

    loadList();
  }

  function closeAdminSettingsPage() {
    const page = document.getElementById("axiomAdminSettingsPage");
    if (!page || page.classList.contains("hidden")) return;
    page.classList.add("hidden");
    const mainArea = page.parentElement;
    if (!mainArea) return;
    Array.from(mainArea.children).forEach((child) => {
      if (child.id === "axiomAdminSettingsPage") return;
      if (child.dataset.admPrevHidden === "0") {
        child.classList.remove("hidden");
      }
      delete child.dataset.admPrevHidden;
    });
  }

  function formatMediaBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    if (n >= 1024) return `${(n / 1024).toFixed(0)} KB`;
    return `${n} B`;
  }

  function mountConsoleCitizenMedia() {
    const drIdEl = document.getElementById("drId");
    const drBody = document.getElementById("drBody");
    if (!drIdEl || !drBody || drIdEl.dataset.mediaBound === "1") return;
    drIdEl.dataset.mediaBound = "1";

    let lastLoadedGid = "";
    async function loadForTicket(gid) {
      if (!gid || !/^GRV-\d+$/i.test(gid) || gid === lastLoadedGid) return;
      lastLoadedGid = gid;
      const host = document.getElementById("drCitizenMedia");
      if (!host) return;

      let card = document.getElementById("axiomConsoleCitizenMedia");
      if (!card) {
        card = document.createElement("div");
        card.id = "axiomConsoleCitizenMedia";
        card.className = "bg-white rounded-2xl border border-slate-200/80 shadow-sm p-5 space-y-3 text-[12.5px]";
        host.appendChild(card);
      }
      card.innerHTML = `
        <div class="flex items-center justify-between">
          <div class="text-[11px] font-bold uppercase tracking-wider text-slate-600">Citizen Media</div>
          <span class="text-[11px] text-slate-400">Loading…</span>
        </div>
      `;

      try {
        const res = await fetch(`/api/grievances/${encodeURIComponent(gid)}/videos`, {
          credentials: "same-origin",
        });
        // Another ticket was opened meanwhile: never show this ticket's media on it.
        if (gid !== lastLoadedGid) return;
        if (!res.ok) {
          lastLoadedGid = "";
          card.innerHTML = `
            <div class="text-[11px] font-bold uppercase tracking-wider text-slate-600">Citizen Media</div>
            <p class="text-[12px] text-slate-500">Sign in to view citizen attachments.</p>
          `;
          return;
        }
        const data = await res.json();
        if (gid !== lastLoadedGid) return;
        const items = data.items || [];
        if (!items.length) {
          card.innerHTML = `
            <div class="flex items-center justify-between">
              <div class="text-[11px] font-bold uppercase tracking-wider text-slate-600">Citizen Media</div>
              <span class="text-[11px] text-slate-400">0 files</span>
            </div>
            <p class="text-[12px] text-slate-500">No photos or videos were attached by the citizen.</p>
          `;
          return;
        }
        card.innerHTML = `
          <div class="flex items-center justify-between">
            <div class="text-[11px] font-bold uppercase tracking-wider text-slate-600">Citizen Media</div>
            <span class="text-[11px] text-slate-500 tabular">${items.length} file${items.length === 1 ? "" : "s"}</span>
          </div>
          <div class="space-y-3">
            ${items
              .map((v) => {
                const isPhoto = v.kind === "photo" || (v.mime_type || "").startsWith("image/");
                const mediaEl = isPhoto
                  ? `<a href="${esc(v.url)}" target="_blank" rel="noopener noreferrer" class="block">
                      <img src="${esc(v.url)}" alt="${esc(v.original_filename)}" class="w-full max-h-64 object-contain rounded-xl bg-slate-50 border border-slate-200" />
                    </a>`
                  : `<video src="${esc(v.url)}" controls playsinline preload="metadata" class="w-full max-h-64 rounded-xl bg-black"></video>`;
                return `
                  <div class="space-y-1.5">
                    <div class="flex items-center justify-between gap-2 text-[11.5px]">
                      <span class="font-medium text-slate-800 truncate">${esc(v.original_filename)}</span>
                      <span class="font-mono text-slate-400 shrink-0 tabular">${esc((v.format || "").toUpperCase())} · ${esc(formatMediaBytes(v.size_bytes))}</span>
                    </div>
                    ${mediaEl}
                  </div>
                `;
              })
              .join("")}
          </div>
        `;
      } catch (_) {
        if (gid !== lastLoadedGid) return;
        lastLoadedGid = "";
        card.innerHTML = `
          <div class="text-[11px] font-bold uppercase tracking-wider text-slate-600">Citizen Media</div>
          <p class="text-[12px] text-red-600">Could not load citizen attachments.</p>
        `;
      }
    }

    const obs = new MutationObserver(() => {
      const gid = (drIdEl.textContent || "").trim();
      loadForTicket(gid);
    });
    obs.observe(drIdEl, { childList: true, characterData: true, subtree: true });
    loadForTicket((drIdEl.textContent || "").trim());
  }

  async function boot() {
    mountConsoleCitizenMedia();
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
