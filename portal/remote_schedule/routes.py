"""Admin-only HTTP and SSE endpoints for Remote Schedule Testing."""

from __future__ import annotations

import copy
import hmac
import json
import os
import queue
import threading
import time
from collections import deque
from typing import Any

from flask import Blueprint, Response, jsonify, request, session, stream_with_context

from portal.auth import admin_required, csrf_required
from portal.remote_schedule.schema import (
    SCHEDULE_BLOCK_COLUMNS,
    TERMINAL_COMMAND_STATUSES,
    validate_device_id,
    validate_identifier,
    validate_sequence_payload,
)
from portal.remote_schedule.store import QueueChanged, RemoteScheduleStore, RemoteStoreUnavailable

bp = Blueprint(
    "remote_schedule",
    __name__,
    static_folder="static",
    static_url_path="/static/remote_schedule",
)

_store = RemoteScheduleStore()
SSE_KEEPALIVE_SECONDS = 15.0
MAX_COMMAND_PAYLOAD_BYTES = int(
    os.environ.get("REMOTE_SCHEDULE_MAX_PAYLOAD_BYTES", str(256 * 1024))
)
COMMAND_RATE_LIMIT_MAX = int(os.environ.get("REMOTE_SCHEDULE_RATE_LIMIT_MAX", "30"))
COMMAND_RATE_LIMIT_WINDOW_S = int(os.environ.get("REMOTE_SCHEDULE_RATE_LIMIT_WINDOW_S", "60"))


class _CommandRateLimiter:
    """Thread-safe sliding-window rate limiter for remote command launches."""

    def __init__(self, max_requests: int = 30, window_seconds: int = 60) -> None:
        self._max_requests = max(1, int(max_requests))
        self._window_seconds = max(1, int(window_seconds))
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def configure(self, max_requests: int, window_seconds: int) -> None:
        with self._lock:
            self._max_requests = max(1, int(max_requests))
            self._window_seconds = max(1, int(window_seconds))

    def allow(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self._window_seconds
        with self._lock:
            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._max_requests:
                retry_after = max(1, int(self._window_seconds - (now - bucket[0])) + 1)
                return False, retry_after
            bucket.append(now)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


_command_rate_limiter = _CommandRateLimiter(
    max_requests=COMMAND_RATE_LIMIT_MAX,
    window_seconds=COMMAND_RATE_LIMIT_WINDOW_S,
)


def reset_command_rate_limiter() -> None:
    """Reset tracked command launch counts (intended for unit tests)."""
    _command_rate_limiter.reset()


def get_store() -> RemoteScheduleStore:
    return _store


def set_store(store: RemoteScheduleStore) -> None:
    global _store
    _store = store


def _strip_prompt_secrets(prompt: dict[str, Any] | None, session_id: str) -> dict[str, Any] | None:
    if not isinstance(prompt, dict):
        return None
    sanitized = copy.deepcopy(prompt)
    prompt_origin = sanitized.pop("origin_session_id", None)
    sanitized.pop("responded_by_session_id", None)
    sanitized["is_origin_session"] = bool(
        isinstance(session_id, str)
        and session_id
        and isinstance(prompt_origin, str)
        and prompt_origin
        and hmac.compare_digest(prompt_origin, session_id)
    )
    return sanitized


def serialize_command_for_session(command: dict[str, Any], session_id: str) -> dict[str, Any]:
    """Return a client-safe copy of a command without exposing raw session tokens."""
    sanitized = copy.deepcopy(command)
    origin_sid = sanitized.pop("origin_session_id", None)
    sanitized.pop("expire_at", None)
    is_origin = bool(
        isinstance(session_id, str)
        and session_id
        and isinstance(origin_sid, str)
        and origin_sid
        and hmac.compare_digest(origin_sid, session_id)
    )
    sanitized["is_origin_session"] = is_origin
    sanitized["active_prompt"] = _strip_prompt_secrets(sanitized.get("active_prompt"), session_id)
    sanitized["prompt_history"] = [
        _strip_prompt_secrets(item, session_id)
        for item in (sanitized.get("prompt_history") or [])
        if isinstance(item, dict)
    ]
    return sanitized


@bp.errorhandler(RemoteStoreUnavailable)
def firestore_unavailable(error):
    return jsonify({"error": str(error)}), 503


@bp.get("/api/remote-schedule/agents")
@admin_required
def list_agents():
    agents = get_store().list_agents()
    return jsonify({"agents": agents, "columns": SCHEDULE_BLOCK_COLUMNS})


@bp.get("/api/remote-schedule/queue")
@admin_required
def get_queue():
    try:
        items = get_store().queue_summary(request.args.get("device_id"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(commands=items)


@bp.put("/api/remote-schedule/queue")
@admin_required
@csrf_required
def reorder_queue():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Expected a queue order"), 400
    try:
        for field in ("expected", "order"):
            if not isinstance(data.get(field), list):
                raise ValueError("Expected two command ID lists")
            for command_id in data[field]:
                validate_identifier(command_id)
        get_store().reorder_queue(data.get("device_id"), data["expected"], data["order"])
    except QueueChanged as exc:
        return jsonify(error=str(exc)), 409
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True)


@bp.get("/api/remote-schedule/commands")
@admin_required
def list_commands():
    raw_device_id = request.args.get("device_id")
    device_id = None
    if raw_device_id:
        try:
            device_id = validate_device_id(raw_device_id)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    raw_limit = request.args.get("limit", "25")
    try:
        limit = int(raw_limit)
    except ValueError:
        return jsonify({"error": "limit must be an integer"}), 400
    session_id = str(session.get("remote_session_id") or "")
    commands = [
        serialize_command_for_session(cmd, session_id)
        for cmd in get_store().list_commands(device_id=device_id, limit=limit)
    ]
    return jsonify({"commands": commands})


@bp.post("/api/remote-schedule/commands")
@admin_required
@csrf_required
def create_command():
    content_length = request.content_length
    if content_length is not None and content_length > MAX_COMMAND_PAYLOAD_BYTES:
        return (
            jsonify(
                {"error": f"Payload exceeds maximum size of {MAX_COMMAND_PAYLOAD_BYTES} bytes"}
            ),
            413,
        )
    raw_body = request.get_data(cache=True)
    if len(raw_body) > MAX_COMMAND_PAYLOAD_BYTES:
        return (
            jsonify(
                {"error": f"Payload exceeds maximum size of {MAX_COMMAND_PAYLOAD_BYTES} bytes"}
            ),
            413,
        )

    session_id = str(session.get("remote_session_id") or "")
    allowed, retry_after = _command_rate_limiter.allow(session_id or "anonymous")
    if not allowed:
        resp = jsonify(
            {
                "error": "Too many remote schedule commands launched. Please wait before retrying.",
                "retry_after_seconds": retry_after,
            }
        )
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    payload = request.get_json(silent=True)
    try:
        validated = validate_sequence_payload(payload)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    username = str(session.get("username") or "admin")
    command = get_store().create_command(
        device_id=validated["device_id"],
        sequence_name=validated["sequence_name"],
        blocks=validated["blocks"],
        origin_session_id=session_id,
        created_by=username,
    )
    return jsonify({"command": serialize_command_for_session(command, session_id)}), 201


@bp.post("/api/remote-schedule/resume")
@admin_required
@csrf_required
def resume_remote_sequence():
    """Queue a remote Resume Sequence command preserving portable priming logic."""
    session_id = str(session.get("remote_session_id") or "")
    allowed, retry_after = _command_rate_limiter.allow(session_id or "anonymous")
    if not allowed:
        resp = jsonify(
            {
                "error": "Too many remote schedule commands launched. Please wait before retrying.",
                "retry_after_seconds": retry_after,
            }
        )
        resp.headers["Retry-After"] = str(retry_after)
        return resp, 429

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "JSON request body is required"}), 400
    try:
        device_id = validate_device_id(payload.get("device_id"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    recovery_file = str(payload.get("recovery_file") or "").strip()
    if (
        not recovery_file
        or "/" in recovery_file
        or "\\" in recovery_file
        or ".." in recovery_file
        or not recovery_file.endswith(".json")
        or len(recovery_file) > 180
    ):
        return jsonify({"error": "Valid recovery_file (.json filename) is required"}), 400

    sequence_name = str(payload.get("sequence_name") or "Resumed Sequence").strip()[:160]
    raw_total = payload.get("total_blocks", 1)
    try:
        total_blocks = max(1, min(500, int(raw_total)))
    except (TypeError, ValueError):
        return jsonify({"error": "total_blocks must be an integer"}), 400

    resume_index: int | None = None
    raw_step = payload.get("resume_step")
    if raw_step is not None and str(raw_step).strip() != "":
        try:
            step_1based = int(raw_step)
        except (TypeError, ValueError):
            return jsonify({"error": "resume_step must be an integer >= 1"}), 400
        if step_1based < 1 or step_1based > total_blocks:
            return jsonify({"error": f"resume_step must be between 1 and {total_blocks}"}), 400
        resume_index = step_1based - 1

    username = str(session.get("username") or "admin")
    command = get_store().create_resume_command(
        device_id=device_id,
        recovery_file=recovery_file,
        sequence_name=sequence_name,
        total_blocks=total_blocks,
        resume_index=resume_index,
        origin_session_id=session_id,
        created_by=username,
    )
    return jsonify({"command": serialize_command_for_session(command, session_id)}), 201


@bp.get("/api/remote-schedule/commands/<command_id>")
@admin_required
def get_command(command_id: str):
    try:
        clean_cmd_id = validate_identifier(command_id, "command_id")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    command = get_store().get_command(clean_cmd_id)
    if command is None:
        return jsonify({"error": "Command not found"}), 404
    session_id = str(session.get("remote_session_id") or "")
    return jsonify({"command": serialize_command_for_session(command, session_id)})


@bp.post("/api/remote-schedule/commands/<command_id>/abort")
@admin_required
@csrf_required
def abort_command(command_id: str):
    """Trigger an emergency abort (allowed for any authenticated admin session)."""
    try:
        clean_cmd_id = validate_identifier(command_id, "command_id")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    session_id = str(session.get("remote_session_id") or "")
    username = str(session.get("username") or "admin")
    try:
        command = get_store().request_abort(clean_cmd_id, session_id, aborted_by=username)
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except KeyError:
        return jsonify({"error": "Command not found"}), 404
    return jsonify({"command": serialize_command_for_session(command, session_id)})


@bp.post("/api/remote-schedule/commands/<command_id>/prompts/<prompt_id>/respond")
@admin_required
@csrf_required
def respond_prompt(command_id: str, prompt_id: str):
    try:
        clean_cmd_id = validate_identifier(command_id, "command_id")
        clean_prompt_id = validate_identifier(prompt_id, "prompt_id")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return (
            jsonify({"error": "JSON body with decision ('confirm' or 'cancel') is required"}),
            400,
        )
    decision = payload.get("decision")
    session_id = str(session.get("remote_session_id") or "")

    try:
        command = get_store().respond_prompt(clean_cmd_id, clean_prompt_id, decision, session_id)
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except KeyError:
        return jsonify({"error": "Command not found"}), 404
    except ValueError as exc:
        msg = str(exc)
        lowered = msg.lower()
        status_code = (
            409
            if (
                "expired" in lowered
                or "no longer pending" in lowered
                or "terminal state" in lowered
                or "abort has been requested" in lowered
            )
            else 400
        )
        return jsonify({"error": msg}), status_code

    return jsonify({"command": serialize_command_for_session(command, session_id)})


@bp.get("/api/remote-schedule/commands/<command_id>/events")
@admin_required
def stream_command_events(command_id: str):
    try:
        clean_cmd_id = validate_identifier(command_id, "command_id")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    store = get_store()
    initial = store.get_command(clean_cmd_id)
    if initial is None:
        return jsonify({"error": "Command not found"}), 404

    session_id = str(session.get("remote_session_id") or "")
    once = request.args.get("once", "").strip().lower() in {"1", "true", "yes"}

    def _event_stream():
        updates: queue.Queue[dict[str, Any]] = queue.Queue()

        def _on_update(snapshot: dict[str, Any]) -> None:
            updates.put(snapshot)

        unsubscribe = store.subscribe(clean_cmd_id, _on_update)
        try:
            first_payload = serialize_command_for_session(initial, session_id)
            last_encoded = json.dumps(first_payload, sort_keys=True)
            yield f"event: command\ndata: {last_encoded}\n\n"
            if once or first_payload.get("status") in TERMINAL_COMMAND_STATUSES:
                return

            while True:
                try:
                    snapshot = updates.get(timeout=SSE_KEEPALIVE_SECONDS)
                except queue.Empty:
                    yield ": ping\n\n"
                    continue
                serialized = serialize_command_for_session(snapshot, session_id)
                encoded = json.dumps(serialized, sort_keys=True)
                if encoded == last_encoded:
                    continue
                last_encoded = encoded
                yield f"event: command\ndata: {encoded}\n\n"
                if serialized.get("status") in TERMINAL_COMMAND_STATUSES:
                    return
        finally:
            try:
                unsubscribe()
            except Exception:
                pass

    return Response(
        stream_with_context(_event_stream()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@bp.get("/api/remote-schedule/remote-control")
@admin_required
def get_remote_control_state():
    device_id = request.args.get("device_id", "").strip()
    if not device_id:
        return jsonify({"error": "device_id is required"}), 400
    from portal.cloud import clients as cloud
    from portal.cloud import firestore_schema as fs_schema

    fs = cloud.get_firestore_client()
    if fs is None:
        return jsonify({"error": "Firestore is unavailable"}), 503
    canonical_id = fs_schema.resolve_device_id(fs, device_id)
    snap = fs_schema.device_ref(fs, canonical_id).get()
    data = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    rc = data.get("remote_control") if isinstance(data.get("remote_control"), dict) else {}
    portable_enabled = bool(rc.get("portable_enabled", False))
    portal_enabled = bool(rc.get("portal_enabled", False))
    effective_enabled = portable_enabled and portal_enabled
    return jsonify(
        {
            "device_id": canonical_id,
            "portable_enabled": portable_enabled,
            "portal_enabled": portal_enabled,
            "enabled": effective_enabled,
            "updated_at_ms": rc.get("updated_at_ms"),
            "updated_by": rc.get("updated_by"),
        }
    )


@bp.post("/api/remote-schedule/remote-control")
@admin_required
@csrf_required
def set_remote_control_state():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "JSON request body is required"}), 400
    device_id = str(payload.get("device_id") or "").strip()
    if "portable_enabled" in payload:
        return (
            jsonify(
                {
                    "error": (
                        "portable_enabled can only be modified physically from the portable unit"
                    )
                }
            ),
            403,
        )
    portal_enabled = payload.get("portal_enabled", payload.get("enabled"))
    if not device_id or not isinstance(portal_enabled, bool):
        return jsonify({"error": "device_id and boolean portal_enabled are required"}), 400
    from portal.cloud import clients as cloud
    from portal.cloud import firestore_schema as fs_schema

    fs = cloud.get_firestore_client()
    if fs is None:
        return jsonify({"error": "Firestore is unavailable"}), 503
    canonical_id = fs_schema.resolve_device_id(fs, device_id)
    doc_ref = fs_schema.device_ref(fs, canonical_id)
    snap = doc_ref.get()
    existing = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    existing_rc = (
        existing.get("remote_control") if isinstance(existing.get("remote_control"), dict) else {}
    )
    portable_enabled = bool(existing_rc.get("portable_enabled", False))
    effective_enabled = portable_enabled and portal_enabled
    now_ms = int(time.time() * 1000)
    updated_by = str(session.get("username") or "portal_admin")
    rc = {
        "portal_enabled": portal_enabled,
        "enabled": effective_enabled,
        "portal_updated_at_ms": now_ms,
        "portal_updated_by": updated_by,
        "updated_at_ms": now_ms,
        "updated_by": updated_by,
        "source": "portal",
    }
    doc_ref.set({"remote_control": rc}, merge=True)
    return jsonify(
        {
            "device_id": canonical_id,
            "portable_enabled": portable_enabled,
            "portal_enabled": portal_enabled,
            "enabled": effective_enabled,
            "updated_at_ms": now_ms,
            "updated_by": updated_by,
            "source": "portal",
        }
    )


@bp.get("/api/remote-schedule/sequences")
@admin_required
def list_saved_sequences():
    device_id = request.args.get("device_id", "").strip() or "gelp_v0"
    from portal.cloud import clients as cloud
    from portal.cloud import firestore_schema as fs_schema

    fs = cloud.get_firestore_client()
    if fs is None:
        return jsonify({"error": "Firestore is unavailable"}), 503
    canonical_id = fs_schema.resolve_device_id(fs, device_id)
    items = []
    for snap in fs_schema.saved_sequences_collection(fs, canonical_id).stream():
        data = snap.to_dict() or {}
        name = str(data.get("sequence_name") or "").strip()
        blocks = data.get("blocks")
        if not name or not isinstance(blocks, list):
            continue
        items.append(
            {
                "sequence_id": snap.id,
                "sequence_name": name,
                "block_count": len(blocks),
                "blocks": blocks,
                "updated_at_ms": data.get("updated_at_ms"),
                "source": data.get("source"),
            }
        )
    items.sort(key=lambda x: x["sequence_name"].lower())
    return jsonify({"device_id": canonical_id, "sequences": items})


@bp.post("/api/remote-schedule/sequences")
@admin_required
@csrf_required
def save_cloud_sequence():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "JSON request body is required"}), 400
    device_id = str(payload.get("device_id") or "").strip() or "gelp_v0"
    sequence_name = str(payload.get("sequence_name") or "").strip()
    blocks = payload.get("blocks")
    if not sequence_name or not isinstance(blocks, list) or not blocks:
        return jsonify({"error": "sequence_name and non-empty blocks are required"}), 400
    import hashlib

    from portal.cloud import clients as cloud
    from portal.cloud import firestore_schema as fs_schema

    fs = cloud.get_firestore_client()
    if fs is None:
        return jsonify({"error": "Firestore is unavailable"}), 503
    canonical_id = fs_schema.resolve_device_id(fs, device_id)
    doc_id = hashlib.sha256(sequence_name.encode("utf-8")).hexdigest()[:24]
    now_ms = int(time.time() * 1000)
    doc_data = {
        "sequence_id": doc_id,
        "sequence_name": sequence_name,
        "device_id": canonical_id,
        "block_count": len(blocks),
        "blocks": [dict(b) for b in blocks if isinstance(b, dict)],
        "updated_at_ms": now_ms,
        "updated_by": str(session.get("username") or "portal_admin"),
        "source": "portal",
    }
    fs_schema.saved_sequences_collection(fs, canonical_id).document(doc_id).set(
        doc_data, merge=True
    )
    return jsonify(doc_data), 201
