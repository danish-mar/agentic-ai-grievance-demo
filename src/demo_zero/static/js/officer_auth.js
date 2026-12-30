/* Officer Console Login / Sign Out UI (cookie-session backed via /api/auth/*)
 * Self-contained module: keeps console.html changes to a single <script> tag.
 */
(function () {
  'use strict';

  const state = {
    sessionOfficerId: null,
    isSenior: false,
    modalEl: null,
    controlsEl: null,
  };

  // Preserve original helpers so X-Officer-Token callers stay 100% compatible.
  const origGetOfficerToken = window.getOfficerToken;
  const origOfficerHeaders = window.officerHeaders;
  const origUpdateAuthBadge = window.updateAuthBadge;
  const origOpenOfficerModal = window.openOfficerModal;
  const origClearOfficerToken = window.clearOfficerToken;

  function hasSessionAuth() {
    return Boolean(state.sessionOfficerId);
  }

  window.getOfficerToken = function () {
    const stored = typeof origGetOfficerToken === 'function' ? origGetOfficerToken() : '';
    if (stored) return stored;
    return hasSessionAuth() ? '__session__' : '';
  };

  window.officerHeaders = function (extra = {}) {
    const stored = typeof origGetOfficerToken === 'function' ? origGetOfficerToken() : '';
    if (stored) {
      return typeof origOfficerHeaders === 'function'
        ? origOfficerHeaders(extra)
        : { ...extra, 'X-Officer-Token': stored };
    }
    // Cookie session travels automatically with same-origin requests.
    return { ...extra };
  };

  function refreshActiveView() {
    try {
      if (typeof window.loadSummary === 'function') window.loadSummary();
      if (typeof window.switchView === 'function' && window.activeView) {
        window.switchView(window.activeView);
      } else if (typeof window.loadOverviewQueue === 'function') {
        window.loadOverviewQueue();
      }
    } catch (_err) {
      // Ignore refresh errors on initial boot.
    }
  }

  function renderControls() {
    const labelEl = document.getElementById('sidebarAuthLabel');
    const dotEl = document.getElementById('sidebarAuthDot');
    const authed = hasSessionAuth() || Boolean(typeof origGetOfficerToken === 'function' && origGetOfficerToken());
    const officerName = state.sessionOfficerId || window.activeOfficerId || 'Officer';

    if (dotEl) {
      dotEl.className = authed
        ? 'w-1.5 h-1.5 rounded-full bg-emerald-400'
        : 'w-1.5 h-1.5 rounded-full bg-amber-400';
    }
    if (labelEl && labelEl.lastElementChild) {
      const seniorTag = authed && state.isSenior ? ' (Senior)' : '';
      labelEl.lastElementChild.textContent = authed ? `${officerName}${seniorTag}` : 'Signed out';
    }

    if (!state.controlsEl) {
      const avatarBtn = document.getElementById('officerAvatarBtn');
      if (avatarBtn && avatarBtn.parentElement) {
        const wrap = document.createElement('div');
        wrap.id = 'officerAuthControls';
        wrap.className = 'inline-flex items-center gap-2 ml-2';
        avatarBtn.parentElement.insertBefore(wrap, avatarBtn);
        state.controlsEl = wrap;
      }
    }
    if (!state.controlsEl) return;

    if (authed) {
      state.controlsEl.innerHTML = '';
      const badge = document.createElement('span');
      badge.className = 'hidden sm:inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-[11px] font-medium bg-emerald-50 text-emerald-800 border border-emerald-200';
      badge.textContent = state.isSenior ? `${officerName} · Senior` : officerName;

      const btn = document.createElement('button');
      btn.type = 'button';
      btn.id = 'officerSignOutBtn';
      btn.className = 'px-2.5 py-1 rounded-lg border border-slate-300 bg-white text-[12px] font-semibold text-slate-700 hover:bg-slate-100 transition';
      btn.textContent = 'Sign Out';
      btn.addEventListener('click', signOut);

      state.controlsEl.appendChild(badge);
      state.controlsEl.appendChild(btn);
    } else {
      state.controlsEl.innerHTML = '';
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.id = 'officerSignInBtn';
      btn.className = 'px-3 py-1 rounded-lg bg-[#0f1f30] text-white text-[12px] font-semibold hover:bg-slate-800 transition';
      btn.textContent = 'Sign In';
      btn.addEventListener('click', openLoginModal);
      state.controlsEl.appendChild(btn);
    }
  }

  window.updateAuthBadge = function () {
    if (typeof origUpdateAuthBadge === 'function') origUpdateAuthBadge();
    renderControls();
  };

  function ensureLoginModal() {
    if (state.modalEl) return state.modalEl;
    const modal = document.createElement('div');
    modal.id = 'officerLoginModal';
    modal.className = 'hidden fixed inset-0 z-50 bg-slate-900/50 backdrop-blur-xs flex items-center justify-center p-4';
    modal.innerHTML = `
      <div class="w-full max-w-sm bg-white rounded-xl border border-slate-200 shadow-xl p-5 space-y-4">
        <div class="flex items-start justify-between">
          <div>
            <h3 class="text-[15px] font-bold text-[#0f1f30]">Officer Sign In</h3>
            <p class="text-[12px] text-slate-500 mt-0.5">Sign in with your officer access token to manage grievances.</p>
          </div>
          <button type="button" data-close class="text-slate-400 hover:text-slate-700 text-lg leading-none" aria-label="Close">&times;</button>
        </div>
        <form id="officerLoginForm" class="space-y-3">
          <div>
            <label for="loginOfficerId" class="block text-[11px] font-semibold text-slate-600 uppercase tracking-wider mb-1">Officer ID (optional)</label>
            <input id="loginOfficerId" type="text" autocomplete="username" placeholder="e.g. priya, arjun, meera"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-[13px] focus:outline-none focus:ring-2 focus:ring-[#1f7a5c]/30 focus:border-[#1f7a5c]" />
          </div>
          <div>
            <label for="loginOfficerToken" class="block text-[11px] font-semibold text-slate-600 uppercase tracking-wider mb-1">Access Token</label>
            <input id="loginOfficerToken" type="password" autocomplete="current-password" required placeholder="Enter officer access token"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-[13px] focus:outline-none focus:ring-2 focus:ring-[#1f7a5c]/30 focus:border-[#1f7a5c]" />
          </div>
          <div id="officerLoginErr" class="hidden text-[12px] text-[#b42318]"></div>
          <div class="flex items-center justify-end gap-2 pt-1">
            <button type="button" data-close class="px-3 py-1.5 rounded-lg border border-slate-300 text-[12px] font-medium text-slate-600 hover:bg-slate-50">Cancel</button>
            <button type="submit" id="officerLoginSubmit" class="px-4 py-1.5 rounded-lg bg-[#1f7a5c] text-white text-[12px] font-semibold hover:opacity-95">Sign In</button>
          </div>
        </form>
      </div>
    `;
    modal.querySelectorAll('[data-close]').forEach((el) => {
      el.addEventListener('click', () => modal.classList.add('hidden'));
    });
    modal.addEventListener('click', (e) => {
      if (e.target === modal) modal.classList.add('hidden');
    });
    modal.querySelector('#officerLoginForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const errEl = modal.querySelector('#officerLoginErr');
      const btn = modal.querySelector('#officerLoginSubmit');
      const officerId = modal.querySelector('#loginOfficerId').value.trim();
      const token = modal.querySelector('#loginOfficerToken').value.trim();
      errEl.classList.add('hidden');
      if (!token) {
        errEl.textContent = 'Access token is required.';
        errEl.classList.remove('hidden');
        return;
      }
      btn.disabled = true;
      btn.textContent = 'Signing in...';
      try {
        const res = await fetch('/api/auth/login', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ officer_id: officerId || undefined, token }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.authenticated) {
          errEl.textContent = data.error || 'Invalid officer credentials.';
          errEl.classList.remove('hidden');
          return;
        }
        // Clear any legacy sessionStorage token so HttpOnly cookie is the single source of truth.
        sessionStorage.removeItem('officerToken');
        state.sessionOfficerId = data.officer_id;
        state.isSenior = Boolean(data.is_senior);
        window.activeOfficerId = data.officer_id;
        modal.querySelector('#loginOfficerToken').value = '';
        modal.classList.add('hidden');
        renderControls();
        refreshActiveView();
      } catch (_err) {
        errEl.textContent = 'Network error while signing in.';
        errEl.classList.remove('hidden');
      } finally {
        btn.disabled = false;
        btn.textContent = 'Sign In';
      }
    });
    document.body.appendChild(modal);
    state.modalEl = modal;
    return modal;
  }

  function openLoginModal() {
    const modal = ensureLoginModal();
    modal.querySelector('#officerLoginErr').classList.add('hidden');
    modal.classList.remove('hidden');
    const tokInput = modal.querySelector('#loginOfficerToken');
    if (tokInput) setTimeout(() => tokInput.focus(), 50);
  }

  async function signOut() {
    try {
      await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
    } catch (_err) {
      // Clear local state regardless of transient network error.
    }
    state.sessionOfficerId = null;
    state.isSenior = false;
    window.activeOfficerId = '';
    sessionStorage.removeItem('officerToken');
    if (typeof origClearOfficerToken === 'function') {
      try { origClearOfficerToken(); } catch (_err) { /* ignore */ }
    }
    renderControls();
    refreshActiveView();
  }

  window.openOfficerModal = function () {
    openLoginModal();
  };

  window.clearOfficerToken = function () {
    signOut();
  };

  async function checkSession() {
    try {
      const res = await fetch('/api/auth/me', {
        credentials: 'same-origin',
        headers: typeof origOfficerHeaders === 'function' ? origOfficerHeaders() : {},
      });
      if (!res.ok) return;
      const data = await res.json();
      if (data && data.authenticated) {
        state.sessionOfficerId = data.officer_id;
        state.isSenior = Boolean(data.is_senior);
        window.activeOfficerId = data.officer_id;
        renderControls();
        refreshActiveView();
      } else {
        renderControls();
      }
    } catch (_err) {
      renderControls();
    }
  }

  // Expose minimal API for testing/debugging.
  window.AxiomOfficerAuth = {
    openLoginModal,
    signOut,
    checkSession,
    getState: () => ({ ...state }),
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', checkSession);
  } else {
    checkSession();
  }
})();
