/* Lightweight i18n engine for AXIOM ZERO (en / mr / hi)
 * Standalone module (G-1): zero edits to index.html or console.html required here.
 * Usage:
 *   await AxiomI18n.init();
 *   AxiomI18n.t('nav.overview');
 *   await AxiomI18n.setLang('mr');
 *   HTML attributes supported: data-i18n, data-i18n-placeholder, data-i18n-title, data-i18n-aria-label
 */
(function () {
  'use strict';

  const SUPPORTED_LANGS = ['en', 'mr', 'hi'];
  const DEFAULT_LANG = 'en';
  const STORAGE_KEY = 'axiom_ui_lang';
  const BASE_PATH = '/static/i18n';

  const cache = {};
  let currentLang = DEFAULT_LANG;
  let initialized = false;

  function normalizeLang(lang) {
    const raw = String(lang || '').trim().toLowerCase();
    return SUPPORTED_LANGS.includes(raw) ? raw : DEFAULT_LANG;
  }

  function readStoredLang() {
    try {
      return normalizeLang(window.localStorage.getItem(STORAGE_KEY) || DEFAULT_LANG);
    } catch (_err) {
      return DEFAULT_LANG;
    }
  }

  function storeLang(lang) {
    try {
      window.localStorage.setItem(STORAGE_KEY, lang);
    } catch (_err) {
      // Ignore storage errors in restricted browsing modes.
    }
  }

  async function loadPack(lang) {
    const code = normalizeLang(lang);
    if (cache[code]) return cache[code];
    const res = await fetch(`${BASE_PATH}/${code}.json`, { cache: 'default' });
    if (!res.ok) {
      throw new Error(`Failed to load i18n pack: ${code} (${res.status})`);
    }
    const data = await res.json();
    cache[code] = data && typeof data === 'object' ? data : {};
    return cache[code];
  }

  function interpolate(text, vars) {
    if (!vars || typeof vars !== 'object') return text;
    return String(text).replace(/\{(\w+)\}/g, (match, name) => (
      Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : match
    ));
  }

  function t(key, vars) {
    const activePack = cache[currentLang] || {};
    const fallbackPack = cache[DEFAULT_LANG] || {};
    const raw = activePack[key] !== undefined ? activePack[key] : fallbackPack[key];
    if (raw === undefined) return String(key);
    return interpolate(String(raw), vars);
  }

  function applyTranslations(root) {
    const scope = root || document;
    if (!scope || !scope.querySelectorAll) return;

    scope.querySelectorAll('[data-i18n]').forEach((el) => {
      const key = el.getAttribute('data-i18n');
      if (key) el.textContent = t(key);
    });
    scope.querySelectorAll('[data-i18n-placeholder]').forEach((el) => {
      const key = el.getAttribute('data-i18n-placeholder');
      if (key) el.setAttribute('placeholder', t(key));
    });
    scope.querySelectorAll('[data-i18n-title]').forEach((el) => {
      const key = el.getAttribute('data-i18n-title');
      if (key) el.setAttribute('title', t(key));
    });
    scope.querySelectorAll('[data-i18n-aria-label]').forEach((el) => {
      const key = el.getAttribute('data-i18n-aria-label');
      if (key) el.setAttribute('aria-label', t(key));
    });

    if (document.documentElement) {
      document.documentElement.setAttribute('lang', currentLang);
    }
  }

  async function setLang(lang) {
    const next = normalizeLang(lang);
    await loadPack(DEFAULT_LANG);
    await loadPack(next);
    currentLang = next;
    storeLang(next);
    applyTranslations(document);
    try {
      window.dispatchEvent(new CustomEvent('axiom:langchange', { detail: { lang: currentLang } }));
    } catch (_err) {
      // Ignore if CustomEvent is unavailable.
    }
    return currentLang;
  }

  async function init(initialLang) {
    const target = initialLang ? normalizeLang(initialLang) : readStoredLang();
    await loadPack(DEFAULT_LANG);
    if (target !== DEFAULT_LANG) {
      await loadPack(target).catch(() => {});
    }
    currentLang = cache[target] ? target : DEFAULT_LANG;
    initialized = true;
    applyTranslations(document);
    return currentLang;
  }

  const api = {
    SUPPORTED_LANGS,
    DEFAULT_LANG,
    STORAGE_KEY,
    init,
    t,
    setLang,
    getLang: () => currentLang,
    isReady: () => initialized,
    applyTranslations,
  };

  window.AxiomI18n = api;
  window.t = t;
})();
