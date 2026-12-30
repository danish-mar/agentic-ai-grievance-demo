from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable

from flask import Blueprint, Flask, current_app, jsonify

from ..config import Settings
from ..db import GrievanceDB
from .contracts import ExtensionRegistry


@dataclass
class ExtensionAppContext:
    """Shared app context passed to /api/intelligence, /api/governance, and /api/operations."""

    db: GrievanceDB
    lock: threading.Lock
    settings: Settings
    registry: ExtensionRegistry
    require_officer: Callable[[], Any]
    authenticated_officer: Callable[[], str | None]
    require_ticket_or_officer: Callable[..., Any]

    @property
    def flags(self) -> dict[str, bool]:
        return self.settings.extension_flags()


def get_extension_context() -> ExtensionAppContext:
    """Retrieve the shared ExtensionAppContext registered on the current Flask app."""
    return current_app.extensions["axiom_ext_ctx"]


def _build_module_blueprint(module_name: str, flag_codes: tuple[str, ...]) -> Blueprint:
    bp = Blueprint(f"ext_{module_name}", __name__, url_prefix=f"/api/{module_name}")

    @bp.get("/status")
    def module_status():
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        all_flags = ctx.flags
        return jsonify(
            {
                "module": module_name,
                "flags": {code: bool(all_flags.get(code, False)) for code in flag_codes},
                "registered": sorted(code for code in flag_codes if code in ctx.registry.registered_extensions),
                "has_db": ctx.db is not None,
                "has_lock": ctx.lock is not None,
            }
        )

    @bp.get("/panel")
    def module_panel():
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        all_flags = ctx.flags
        active = any(all_flags.get(code, False) for code in flag_codes)
        return jsonify(
            {
                "module": module_name,
                "active": active,
                "flags": {code: bool(all_flags.get(code, False)) for code in flag_codes},
                "html": "",
                "script_url": None,
            }
        )

    return bp


def register_extension_blueprints(app: Flask, ctx: ExtensionAppContext) -> dict[str, Blueprint]:
    """Attach shared context and register the three module Flask Blueprints."""
    app.extensions["axiom_ext_ctx"] = ctx
    blueprints = {
        "intelligence": _build_module_blueprint("intelligence", ("E02", "E06")),
        "governance": _build_module_blueprint("governance", ("E01", "E07")),
        "operations": _build_module_blueprint("operations", ("E03", "E04", "E05")),
    }
    for bp in blueprints.values():
        app.register_blueprint(bp)
    return blueprints
