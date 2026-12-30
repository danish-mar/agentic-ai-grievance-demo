(function (global) {
  "use strict";

  const registry = [];
  const slotGens = Object.create(null);

  function esc(text) {
    return String(text == null ? "" : text).replace(/[&<>"']/g, function (ch) {
      return {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      }[ch];
    });
  }

  function isFlagEnabled(flagCode) {
    if (!flagCode) return true;
    const flags = global.AXIOM_EXT_FLAGS;
    if (!flags || typeof flags !== "object") return false;
    return Boolean(flags[flagCode]);
  }

  async function api(path, options) {
    const opts = Object.assign({}, options || {});
    const res = await fetch(path, opts);
    const contentType = res.headers.get("content-type") || "";
    let data = null;
    if (contentType.includes("application/json")) {
      try {
        data = await res.json();
      } catch (_e) {
        data = null;
      }
    } else {
      const txt = await res.text();
      // Never show a server error page to people; the plain message below is used instead.
      data = txt && res.ok ? { message: txt } : null;
    }
    if (!res.ok) {
      const msg =
        (data && (data.error || data.message)) ||
        "Something went wrong (HTTP " + res.status + "). Please try again.";
      const err = new Error(msg);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function register(moduleName, flagCode, slotHandlers) {
    if (!moduleName || !slotHandlers || typeof slotHandlers !== "object") return;
    registry.push({
      module: String(moduleName),
      flag: flagCode ? String(flagCode) : "",
      slots: Object.assign({}, slotHandlers),
    });
  }

  function renderSlotError(box, partLabel, err) {
    const msg = err && err.message ? err.message : String(err || "Unknown error");
    box.innerHTML =
      '<div class="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">' +
      "Extension error (" +
      esc(partLabel) +
      "): " +
      esc(msg) +
      "</div>";
  }

  function buildCtx(slotName, rawCtx) {
    const src = rawCtx || {};
    const ctx = {
      ticketId: src.ticketId || null,
      headers:
        typeof src.headers === "function"
          ? src.headers
          : function () {
              return {};
            },
      refresh:
        typeof src.refresh === "function"
          ? src.refresh
          : function () {
              return renderSlot(slotName, rawCtx);
            },
    };
    if (src.ticketToken !== undefined && src.ticketToken !== null) {
      ctx.ticketToken = src.ticketToken;
    }
    return ctx;
  }

  function renderSlot(slotName, rawCtx) {
    const el = document.querySelector('[data-ext-slot="' + slotName + '"]');
    if (!el) return;

    const gen = (slotGens[slotName] || 0) + 1;
    slotGens[slotName] = gen;

    const matching = registry.filter(function (entry) {
      return (
        typeof entry.slots[slotName] === "function" &&
        isFlagEnabled(entry.flag)
      );
    });

    el.innerHTML = "";
    if (!matching.length) {
      el.classList.add("hidden");
      return;
    }
    el.classList.remove("hidden");

    const ctx = buildCtx(slotName, rawCtx);
    matching.forEach(function (entry) {
      const box = document.createElement("div");
      const partLabel = entry.module + ":" + (entry.flag || "core");
      box.setAttribute("data-ext-part", partLabel);
      el.appendChild(box);

      const safeCtx = Object.assign({}, ctx, {
        isStale: function () {
          return slotGens[slotName] !== gen;
        },
      });

      try {
        const result = entry.slots[slotName](box, safeCtx);
        if (result && typeof result.then === "function") {
          result.catch(function (err) {
            if (slotGens[slotName] === gen) {
              renderSlotError(box, partLabel, err);
            }
          });
        }
      } catch (err) {
        if (slotGens[slotName] === gen) {
          renderSlotError(box, partLabel, err);
        }
      }
    });
  }

  global.AxiomExt = {
    register: register,
    renderSlot: renderSlot,
    api: api,
    esc: esc,
    isFlagEnabled: isFlagEnabled,
    _registry: registry,
  };
})(window);
