/* Officer Console CSV Export UI
 * Self-contained module: keeps console.html changes to a single <script> tag.
 */
(function () {
  'use strict';

  const VIEW_EXPORT_MAP = {
    overview: { url: '/api/export/grievances.csv', filename: 'grievances.csv', label: 'Export Grievances CSV' },
    queue: { url: '/api/export/grievances.csv', filename: 'grievances.csv', label: 'Export Queue CSV' },
    groups: { url: '/api/export/groups.csv', filename: 'incident_groups.csv', label: 'Export Groups CSV' },
    sla: { url: '/api/export/sla.csv', filename: 'sla_overdue.csv', label: 'Export SLA CSV' },
    workorders: { url: '/api/export/workorders.csv', filename: 'work_orders.csv', label: 'Export Work Orders CSV' },
    departments: { url: '/api/export/departments.csv', filename: 'departments.csv', label: 'Export Departments CSV' },
    audit: { url: '/api/export/audit.csv', filename: 'audit_trail.csv', label: 'Export Audit CSV' },
  };

  let btnEl = null;

  function currentViewName() {
    const activeBtn = document.querySelector('.nav-btn.active[data-view]');
    if (activeBtn) return activeBtn.getAttribute('data-view') || 'overview';
    return window.activeView || 'overview';
  }

  function ensureButton() {
    if (btnEl && btnEl.isConnected) return btnEl;
    const anchor = document.getElementById('officerAvatarBtn') || document.querySelector('header');
    if (!anchor || !anchor.parentElement) return null;

    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'consoleCsvExportBtn';
    btn.className = 'hidden sm:inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border border-slate-300 bg-white text-[12px] font-semibold text-slate-700 hover:bg-slate-100 transition mr-1';
    btn.title = 'Download current page data as CSV';
    btn.addEventListener('click', handleExportClick);
    anchor.parentElement.insertBefore(btn, anchor);
    btnEl = btn;
    return btn;
  }

  function updateButton() {
    const btn = ensureButton();
    if (!btn) return;
    const view = currentViewName();
    const spec = VIEW_EXPORT_MAP[view];
    if (!spec) {
      btn.classList.add('hidden');
      return;
    }
    btn.classList.remove('hidden');
    btn.textContent = spec.label;
  }

  async function handleExportClick() {
    const view = currentViewName();
    const spec = VIEW_EXPORT_MAP[view];
    if (!spec) return;

    const btn = ensureButton();
    const origText = spec.label;
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Downloading...';
    }
    try {
      const headers = typeof window.officerHeaders === 'function' ? window.officerHeaders() : {};
      const res = await fetch(spec.url, { credentials: 'same-origin', headers });
      if (res.status === 401) {
        if (typeof window.openOfficerModal === 'function') window.openOfficerModal();
        return;
      }
      if (!res.ok) {
        alert(`CSV export failed (HTTP ${res.status}).`);
        return;
      }
      const blob = await res.blob();
      const dlUrl = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = dlUrl;
      a.download = spec.filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(dlUrl), 1000);
    } catch (_err) {
      alert('Network error while exporting CSV.');
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = origText;
      }
    }
  }

  // Hook switchView so the button updates cleanly whenever the officer changes tabs.
  const origSwitchView = window.switchView;
  if (typeof origSwitchView === 'function') {
    window.switchView = function (viewName) {
      const result = origSwitchView.apply(this, arguments);
      updateButton();
      return result;
    };
  }

  window.AxiomCsvExport = {
    exportCurrent: handleExportClick,
    updateButton,
    VIEW_EXPORT_MAP,
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', updateButton);
  } else {
    updateButton();
  }
})();
