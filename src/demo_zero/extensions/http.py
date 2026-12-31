from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable

from flask import Blueprint, Flask, Response, current_app, jsonify, request

from ..config import Settings
from ..db import GrievanceDB
from .contracts import ExtensionRegistry
from .operations.e03 import TaskService, TaskValidationError
from .operations.e04 import MAX_EVIDENCE_REQUEST_BYTES, EvidenceService, EvidenceValidationError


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


def _yes_no(body: dict[str, Any], key: str, default: bool) -> bool:
    """Read a JSON true/false. Text such as "false" would otherwise count as true."""
    value = body.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be true or false.")
    return value


def _register_e03_routes(bp: Blueprint) -> None:
    def _service_or_503() -> tuple[TaskService | None, Any]:
        ctx = get_extension_context()
        if not ctx.flags.get("E03", False):
            return None, (jsonify({"error": "E03 tasks extension is disabled."}), 404)
        svc = current_app.extensions.get("axiom_e03_service")
        if svc is None:
            return None, (jsonify({"error": "E03 tasks service is not initialized."}), 503)
        return svc, None

    @bp.get("/grievances/<grievance_id>/tasks")
    def list_grievance_tasks(grievance_id: str):
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _service_or_503()
        if err:
            return err
        assert svc is not None
        with ctx.lock:
            tasks = svc.list_tasks(grievance_id)
            transfers = svc.list_transfers(grievance_id)
        return jsonify({"grievance_id": grievance_id, "tasks": tasks, "transfers": transfers})

    @bp.post("/grievances/<grievance_id>/tasks")
    def create_grievance_task(grievance_id: str):
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _service_or_503()
        if err:
            return err
        assert svc is not None
        body = request.get_json(silent=True) or {}
        officer_id = ctx.authenticated_officer() or "duty_officer"
        try:
            required = _yes_no(body, "required", True)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        try:
            with ctx.lock:
                task = svc.create_task(
                    grievance_id=grievance_id,
                    title=str(body.get("title") or ""),
                    department_id=str(body.get("department_id") or ""),
                    assignee=str(body.get("assignee") or ""),
                    required=required,
                    depends_on=body.get("depends_on") if isinstance(body.get("depends_on"), list) else [],
                    notes=str(body.get("notes") or ""),
                    officer_id=officer_id,
                )
        except TaskValidationError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(task), 201

    @bp.patch("/tasks/<task_id>/status")
    def update_e03_task_status(task_id: str):
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _service_or_503()
        if err:
            return err
        assert svc is not None
        body = request.get_json(silent=True) or {}
        officer_id = ctx.authenticated_officer() or "duty_officer"
        try:
            unfreeze = _yes_no(body, "unfreeze", False)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        try:
            with ctx.lock:
                task = svc.update_task_status(
                    task_id,
                    str(body.get("status") or ""),
                    notes=str(body.get("notes") or ""),
                    officer_id=officer_id,
                    unfreeze=unfreeze,
                    senior_officers=ctx.settings.senior_officers,
                )
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except TaskValidationError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify(task)

    @bp.put("/tasks/<task_id>/dependencies")
    def update_e03_task_deps(task_id: str):
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _service_or_503()
        if err:
            return err
        assert svc is not None
        body = request.get_json(silent=True) or {}
        deps = body.get("depends_on")
        if not isinstance(deps, list):
            return jsonify({"error": "depends_on must be a list of task_id strings."}), 400
        officer_id = ctx.authenticated_officer() or "duty_officer"
        try:
            with ctx.lock:
                task = svc.set_dependencies(task_id, deps, officer_id=officer_id)
        except TaskValidationError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(task)

    @bp.post("/tasks/<task_id>/transfer")
    def transfer_e03_task(task_id: str):
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _service_or_503()
        if err:
            return err
        assert svc is not None
        body = request.get_json(silent=True) or {}
        officer_id = ctx.authenticated_officer() or "duty_officer"
        try:
            progress_made = _yes_no(body, "progress_made", False)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        try:
            with ctx.lock:
                out = svc.transfer_task(
                    task_id,
                    str(body.get("to_department_id") or ""),
                    to_assignee=str(body.get("to_assignee") or ""),
                    progress_made=progress_made,
                    reason=str(body.get("reason") or ""),
                    officer_id=officer_id,
                )
        except TaskValidationError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify(out)


def _register_e04_routes(bp: Blueprint) -> None:
    def _service_or_503() -> tuple[EvidenceService | None, Any]:
        ctx = get_extension_context()
        if not ctx.flags.get("E04", False):
            return None, (jsonify({"error": "E04 field verification extension is disabled."}), 404)
        svc = current_app.extensions.get("axiom_e04_service")
        if svc is None:
            return None, (jsonify({"error": "E04 evidence service is not initialized."}), 503)
        if svc.evidence_dir is None and hasattr(ctx.settings, "evidence_dir"):
            svc.evidence_dir = ctx.settings.evidence_dir
        return svc, None

    @bp.get("/grievances/<grievance_id>/evidence")
    def list_grievance_evidence(grievance_id: str):
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _service_or_503()
        if err:
            return err
        assert svc is not None
        with ctx.lock:
            items = svc.list_submissions(grievance_id)
            needed = svc.needed_evidence(grievance_id)
        return jsonify(
            {
                "grievance_id": grievance_id,
                "items": items,
                "needed": needed,
                "viewer": ctx.authenticated_officer(),
            }
        )

    @bp.post("/grievances/<grievance_id>/evidence")
    def submit_grievance_evidence(grievance_id: str):
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _service_or_503()
        if err:
            return err
        assert svc is not None
        officer_id = ctx.authenticated_officer() or "duty_officer"
        request.max_content_length = MAX_EVIDENCE_REQUEST_BYTES
        if request.content_type and "multipart/form-data" in request.content_type:
            mode = (request.form.get("evidence_mode") or "").strip() or None
            work_note = request.form.get("work_note") or ""
            b_file = request.files.get("before_photo")
            a_file = request.files.get("after_photo")
            b_bytes = b_file.read() if b_file else None
            a_bytes = a_file.read() if a_file else None
            b_name = b_file.filename if b_file and b_file.filename else "before.jpg"
            a_name = a_file.filename if a_file and a_file.filename else "after.jpg"
        else:
            body = request.get_json(silent=True) or {}
            mode = (str(body.get("evidence_mode") or "")).strip() or None
            work_note = str(body.get("work_note") or "")
            b_bytes = None
            a_bytes = None
            b_name = "before.jpg"
            a_name = "after.jpg"
        try:
            with ctx.lock:
                sub = svc.submit_evidence(
                    grievance_id,
                    officer_id=officer_id,
                    evidence_mode=mode,
                    work_note=work_note,
                    before_bytes=b_bytes,
                    before_filename=b_name,
                    after_bytes=a_bytes,
                    after_filename=a_name,
                )
        except EvidenceValidationError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(sub), 201

    @bp.post("/evidence/<submission_id>/review")
    def review_e04_evidence(submission_id: str):
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _service_or_503()
        if err:
            return err
        assert svc is not None
        body = request.get_json(silent=True) or {}
        officer_id = ctx.authenticated_officer() or "duty_officer"
        try:
            with ctx.lock:
                sub = svc.review_submission(
                    submission_id,
                    str(body.get("decision") or ""),
                    officer_id=officer_id,
                    note=str(body.get("note") or ""),
                )
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except EvidenceValidationError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(sub)

    @bp.get("/evidence/<submission_id>/photo/<side>")
    def get_e04_evidence_photo(submission_id: str, side: str):
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _service_or_503()
        if err:
            return err
        assert svc is not None
        if side not in {"before", "after"}:
            return jsonify({"error": "Invalid photo side; expected 'before' or 'after'."}), 404
        with ctx.lock:
            result = svc.read_photo(submission_id, side)
        if result is None:
            return jsonify({"error": f"Photo not found for {submission_id} ({side})."}), 404
        raw_bytes, mime = result
        return Response(raw_bytes, mimetype=mime, headers={"Cache-Control": "no-store"})


def _register_e01_routes(bp: Blueprint) -> None:
    def _e01_service_or_err() -> tuple[Any | None, Any]:
        ctx = get_extension_context()
        if not ctx.flags.get("E01", False):
            return None, (jsonify({"error": "E01 live policy extension is disabled."}), 404)
        svc = current_app.extensions.get("axiom_e01_service")
        if svc is None:
            return None, (jsonify({"error": "E01 live policy service is not initialized."}), 503)
        return svc, None

    @bp.get("/policies")
    def list_policies():
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _e01_service_or_err()
        if err:
            return err
        return jsonify({"active_version": svc.get_active_version(), "versions": svc.list_versions()})

    @bp.post("/policies/activate")
    def activate_policy():
        from .governance.validator import validate_policy_rows

        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _e01_service_or_err()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        version_id = str(body.get("version_id") or "").strip()
        if not version_id:
            return jsonify({"error": "version_id is required."}), 400
        snap = validate_policy_rows(
            version_id=version_id,
            departments=list(body.get("departments") or []),
            categories=list(body.get("categories") or []),
            local_rules=list(body.get("local_rules") or []),
            fields=list(body.get("fields") or []),
        )
        if not snap.is_valid:
            return (
                jsonify(
                    {
                        "error": f"Policy snapshot '{version_id}' failed validation.",
                        "validation_errors": [e.format() for e in snap.errors],
                    }
                ),
                400,
            )
        officer_id = ctx.authenticated_officer() or "policy_admin"
        with ctx.lock:
            res = svc.activate_snapshot(
                snap, source_label=str(body.get("source_label") or "api"), officer_id=officer_id
            )
        return jsonify(res.__dict__)

    @bp.post("/policies/<version_id>/checkout")
    def checkout_policy(version_id: str):
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _e01_service_or_err()
        if err:
            return err
        try:
            with ctx.lock:
                res = svc.checkout_version(version_id)
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(res)

    @bp.delete("/policies/<version_id>")
    def delete_policy(version_id: str):
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        svc, err = _e01_service_or_err()
        if err:
            return err
        try:
            with ctx.lock:
                res = svc.delete_version(version_id)
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        return jsonify(res)

    @bp.get("/intake/schema")
    def get_intake_schema():
        svc, err = _e01_service_or_err()
        if err:
            return err
        category_id = str(request.args.get("category_id") or "").strip()
        taluka = str(request.args.get("taluka") or "").strip()
        return jsonify(svc.get_intake_schema(category_id, taluka))

    @bp.post("/grievances/<grievance_id>/supplement")
    def submit_supplement(grievance_id: str):
        ctx = get_extension_context()
        denied = ctx.require_ticket_or_officer(grievance_id)
        if denied:
            return denied
        svc, err = _e01_service_or_err()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        answers = body.get("answers")
        if not isinstance(answers, dict):
            return jsonify({"error": "answers object is required."}), 400
        with ctx.lock:
            out = svc.submit_supplement_answers(grievance_id, answers)
        if out is None:
            return jsonify({"error": "Grievance not found."}), 404
        return jsonify(out)

    @bp.post("/clock/advance")
    def advance_clock():
        ctx = get_extension_context()
        denied = ctx.require_officer()
        if denied:
            return denied
        if not ctx.flags.get("E01", False) and not ctx.flags.get("E07", False):
            return jsonify({"error": "Simulated clock requires E01 or E07 enabled."}), 404
        body = request.get_json(silent=True) or {}
        with ctx.lock:
            from .intelligence.routes import run_time_checks

            try:
                if body.get("reset"):
                    now = ctx.db.clock.reset(commit=False)
                else:
                    now = ctx.db.clock.advance(
                        seconds=float(body.get("seconds") or 0.0),
                        hours=float(body.get("hours") or 0.0),
                        days=float(body.get("days") or 0.0),
                        commit=False,
                    )
                checks = run_time_checks(ctx.db, ctx.registry, ctx.flags)
                ctx.db.conn.commit()
            except Exception:
                ctx.db.conn.rollback()
                raise
            offset_seconds = ctx.db.clock.get_offset_seconds()
        return jsonify(
            {
                "now": now.isoformat(timespec="seconds"),
                "offset_seconds": offset_seconds,
                "escalations": int(checks.get("escalations", 0)),
                "reminders": int(checks.get("reminders", 0)),
            }
        )


def register_extension_blueprints(app: Flask, ctx: ExtensionAppContext) -> dict[str, Blueprint]:
    """Attach shared context and register the three module Flask Blueprints."""
    app.extensions["axiom_ext_ctx"] = ctx
    blueprints = {
        "intelligence": _build_module_blueprint("intelligence", ("E02", "E06")),
        "governance": _build_module_blueprint("governance", ("E01", "E07")),
        "operations": _build_module_blueprint("operations", ("E03", "E04", "E05")),
    }
    _register_e01_routes(blueprints["governance"])
    _register_e03_routes(blueprints["operations"])
    _register_e04_routes(blueprints["operations"])
    from .governance.routes import register_routes as register_governance_routes
    from .intelligence.routes import register_routes as register_intelligence_routes

    register_governance_routes(blueprints["governance"])
    register_intelligence_routes(blueprints["intelligence"])
    for bp in blueprints.values():
        app.register_blueprint(bp)
    return blueprints
