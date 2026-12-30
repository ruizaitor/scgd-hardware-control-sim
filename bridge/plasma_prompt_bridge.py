"""Low-latency plasma confirmation prompt bridge for remote schedule execution.

Intercepts operator plasma confirmation prompts (plasma ON / plasma OFF / abort)
when a remote schedule command is active, publishes them to Firestore (or an
injected RemoteScheduleStore) bound exclusively to the originating admin
session (`origin_session_id`), and wakes the worker thread immediately via
`on_snapshot` + `threading.Event` when the initiating session responds.
"""

from __future__ import annotations

import copy
import hmac
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_COMMANDS_COLLECTION = os.environ.get("REMOTE_COMMANDS_COLLECTION", "schedule_sequences")
DEFAULT_SEQUENCE_STATE_SUBCOLLECTION = os.environ.get(
    "REMOTE_SEQUENCE_STATE_SUBCOLLECTION", "sequence_state"
)
SEQUENCE_STATE_DOC_ID = "live"


def _now_ms() -> int:
    return int(time.time() * 1000)


def infer_prompt_kind(message: str | None) -> str:
    """Infer prompt kind from an operator confirmation message."""
    text = str(message or "").strip().lower()
    if (
        "abort" in text
        or "stopping peripherals" in text
        or "sequence error" in text
        or "detener perif" in text
    ):
        return "abort_plasma_off"
    if (
        "turn on" in text
        or "switch on" in text
        or "encender" in text
        or "ignite" in text
        or "ignition" in text
    ):
        return "plasma_on"
    if (
        "turn off" in text
        or "switch off" in text
        or "put discharge off" in text
        or "discharge off" in text
        or "apagar" in text
    ):
        return "plasma_off"
    return "operator_confirm"


class RemotePlasmaPromptBridge:
    """Bridges plasma ON/OFF prompts between the Raspberry Pi and the remote admin session."""

    def __init__(
        self,
        *,
        store: Any | None = None,
        firestore_client: Any | None = None,
        device_id: str | None = None,
        commands_collection: str = DEFAULT_COMMANDS_COLLECTION,
        sequence_state_subcollection: str = DEFAULT_SEQUENCE_STATE_SUBCOLLECTION,
        now_ms_fn: Callable[[], int] | None = None,
    ) -> None:
        self._store = store
        self._firestore_client = firestore_client
        self._device_id = device_id
        self._commands_collection = commands_collection
        self._sequence_state_subcollection = sequence_state_subcollection
        self._now_ms = now_ms_fn or _now_ms

        self._ctx_lock = threading.RLock()
        self._context_stack: list[dict[str, str]] = []

    def get_active_context(self) -> dict[str, str] | None:
        with self._ctx_lock:
            if not self._context_stack:
                return None
            return dict(self._context_stack[-1])

    def is_remote_active(self) -> bool:
        with self._ctx_lock:
            return bool(self._context_stack)

    @contextmanager
    def remote_execution_scope(
        self,
        command_id: str,
        origin_session_id: str,
        device_id: str | None = None,
    ):
        """Activate a thread-safe remote execution scope for the duration of a command."""
        if not isinstance(command_id, str) or not command_id.strip():
            raise ValueError("command_id is required for remote_execution_scope")
        if not isinstance(origin_session_id, str) or not origin_session_id.strip():
            raise ValueError("origin_session_id is required for remote_execution_scope")

        ctx = {
            "command_id": command_id.strip(),
            "origin_session_id": origin_session_id.strip(),
            "device_id": str(device_id or self._device_id or ""),
        }
        with self._ctx_lock:
            self._context_stack.append(ctx)
        try:
            yield dict(ctx)
        finally:
            with self._ctx_lock:
                for idx in range(len(self._context_stack) - 1, -1, -1):
                    if self._context_stack[idx] is ctx:
                        self._context_stack.pop(idx)
                        break

    def _mirror_prompt_to_sequence_state(
        self,
        command_id: str,
        *,
        status: str,
        active_prompt: dict[str, Any] | None,
        now_ms: int,
    ) -> None:
        """Immediately mirror plasma prompt state to the ephemeral per-sequence collection."""
        payload = {
            "command_id": command_id,
            "device_id": self._device_id,
            "status": status,
            "active_prompt": copy.deepcopy(active_prompt)
            if isinstance(active_prompt, dict)
            else None,
            "updated_at_ms": now_ms,
        }
        try:
            if self._store is not None:
                pub = getattr(self._store, "publish_sequence_state", None)
                if callable(pub):
                    pub(command_id, payload)
                return
            if self._firestore_client is None:
                return
            (
                self._firestore_client.collection(self._commands_collection)
                .document(command_id)
                .collection(self._sequence_state_subcollection)
                .document(SEQUENCE_STATE_DOC_ID)
                .set(payload, merge=True)
            )
        except Exception:
            logger.debug(
                "Failed to mirror plasma prompt to ephemeral sequence state for '%s'",
                command_id,
                exc_info=True,
            )

    def _publish_prompt(
        self,
        command_id: str,
        *,
        prompt_id: str,
        kind: str,
        message: str,
        origin_session_id: str,
        ttl_ms: int,
    ) -> None:
        now_ms = self._now_ms()
        prompt = {
            "prompt_id": prompt_id,
            "kind": kind,
            "message": str(message),
            "origin_session_id": origin_session_id,
            "status": "pending",
            "created_at_ms": now_ms,
            "expires_at_ms": now_ms + ttl_ms,
            "responded_at_ms": None,
            "responded_by_session_id": None,
        }
        if self._store is not None:
            self._store.publish_prompt(
                command_id,
                kind=kind,
                message=message,
                ttl_ms=ttl_ms,
                prompt_id=prompt_id,
                origin_session_id=origin_session_id,
            )
            self._mirror_prompt_to_sequence_state(
                command_id, status="waiting_prompt", active_prompt=prompt, now_ms=now_ms
            )
            return

        if self._firestore_client is None:
            raise RuntimeError(
                "RemotePlasmaPromptBridge requires either 'store' or 'firestore_client'"
            )

        doc_ref = self._firestore_client.collection(self._commands_collection).document(command_id)
        doc_ref.set(
            {
                "active_prompt": prompt,
                "status": "waiting_prompt",
                "updated_at_ms": now_ms,
            },
            merge=True,
        )
        self._mirror_prompt_to_sequence_state(
            command_id, status="waiting_prompt", active_prompt=prompt, now_ms=now_ms
        )

    def _mark_prompt_expired(self, command_id: str, prompt_id: str) -> None:
        if self._store is not None:
            self._store.expire_prompt(command_id, prompt_id)
            return

        if self._firestore_client is None:
            return

        now_ms = self._now_ms()
        doc_ref = self._firestore_client.collection(self._commands_collection).document(command_id)
        try:
            snap = doc_ref.get()
            if not snap.exists:
                return
            data = snap.to_dict() or {}
            active_prompt = data.get("active_prompt")
            if (
                not isinstance(active_prompt, dict)
                or active_prompt.get("prompt_id") != prompt_id
                or active_prompt.get("status") != "pending"
            ):
                return
            active_prompt["status"] = "expired"
            history = list(data.get("prompt_history") or [])
            history.append(copy.deepcopy(active_prompt))
            doc_ref.set(
                {
                    "active_prompt": active_prompt,
                    "prompt_history": history,
                    "updated_at_ms": now_ms,
                },
                merge=True,
            )
        except Exception:
            logger.exception("Failed to mark prompt '%s' as expired", prompt_id)

    def _restore_running_status(self, command_id: str, *, already_running: bool = False) -> None:
        now_ms = self._now_ms()
        if already_running:
            self._mirror_prompt_to_sequence_state(
                command_id, status="running", active_prompt=None, now_ms=now_ms
            )
            return
        if self._store is not None:
            try:
                cmd = self._store.get_command(command_id)
                if isinstance(cmd, dict) and (
                    cmd.get("abort_requested")
                    or cmd.get("status") in {"abort_requested", "aborted", "failed", "completed"}
                ):
                    self._mirror_prompt_to_sequence_state(
                        command_id,
                        status=str(cmd.get("status") or "abort_requested"),
                        active_prompt=None,
                        now_ms=now_ms,
                    )
                    return
                self._store.update_command_state(command_id, status="running")
                self._mirror_prompt_to_sequence_state(
                    command_id, status="running", active_prompt=None, now_ms=now_ms
                )
            except Exception:
                logger.exception("Failed to restore running status on store")
            return

        if self._firestore_client is None:
            return

        doc_ref = self._firestore_client.collection(self._commands_collection).document(command_id)
        try:
            snap = doc_ref.get()
            if not snap.exists:
                return
            data = snap.to_dict() or {}
            if data.get("abort_requested") or data.get("status") in {
                "abort_requested",
                "aborted",
                "failed",
                "completed",
            }:
                return
            if data.get("status") != "running":
                doc_ref.set({"status": "running", "updated_at_ms": now_ms}, merge=True)
            self._mirror_prompt_to_sequence_state(
                command_id, status="running", active_prompt=None, now_ms=now_ms
            )
        except Exception:
            logger.exception("Failed to restore running status on Firestore")

    def _subscribe_command(
        self,
        command_id: str,
        callback: Callable[[dict[str, Any]], None],
    ) -> Callable[[], None]:
        if self._store is not None:
            return self._store.subscribe(command_id, callback)

        if self._firestore_client is None:
            raise RuntimeError(
                "RemotePlasmaPromptBridge requires either 'store' or 'firestore_client'"
            )

        doc_ref = self._firestore_client.collection(self._commands_collection).document(command_id)

        def _on_snapshot(doc_snaps, _changes, _read_time):
            for snap in doc_snaps:
                if snap.exists:
                    data = snap.to_dict() or {}
                    data.setdefault("command_id", snap.id)
                    callback(copy.deepcopy(data))

        watch = doc_ref.on_snapshot(_on_snapshot)
        return watch.unsubscribe

    def request_confirmation(
        self,
        message: str,
        kind: str | None = None,
        timeout: float = 60.0,
        logger: Callable[[str], None] | None = None,
    ) -> bool | None:
        """Bridge an operator plasma confirmation prompt to the originating remote session.

        Returns:
            - ``None`` if no remote execution scope is active (caller should use local Tkinter UI).
            - ``True`` immediately when the originating remote session confirms the prompt.
            - ``False`` if the prompt is cancelled, aborted, or times out (fail-safe).
        """
        ctx = self.get_active_context()
        if ctx is None:
            return None

        command_id = ctx["command_id"]
        origin_session_id = ctx["origin_session_id"]
        resolved_kind = kind or infer_prompt_kind(message)
        timeout_s = max(0.05, float(timeout))
        ttl_ms = max(50, int(timeout_s * 1000))
        prompt_id = secrets.token_urlsafe(16)

        if logger is not None:
            logger(
                f"-> Waiting for remote confirmation ({resolved_kind}, "
                f"timeout {timeout_s:g}s): {message}"
            )

        decision_event = threading.Event()
        state_lock = threading.Lock()
        outcome = {"confirmed": None, "reason": None, "already_running": False}

        def _handle_snapshot(snapshot: dict[str, Any]) -> None:
            if not isinstance(snapshot, dict):
                return
            with state_lock:
                if decision_event.is_set():
                    return

                active_prompt = snapshot.get("active_prompt")
                prompt_matches = (
                    isinstance(active_prompt, dict) and active_prompt.get("prompt_id") == prompt_id
                )

                is_plasma_off = resolved_kind in {"plasma_off", "abort_plasma_off"}
                abort_blocks_prompt = (
                    snapshot.get("status") in {"aborted", "failed"}
                    if is_plasma_off
                    else (
                        bool(snapshot.get("abort_requested"))
                        or snapshot.get("status") in {"abort_requested", "aborted", "failed"}
                    )
                )
                if abort_blocks_prompt:
                    outcome["confirmed"] = False
                    outcome["reason"] = "abort_requested"
                    decision_event.set()
                    return

                if not prompt_matches:
                    return

                p_status = active_prompt.get("status")
                if p_status == "confirmed":
                    responder = active_prompt.get("responded_by_session_id")
                    prompt_origin = active_prompt.get("origin_session_id")
                    cmd_origin = snapshot.get("origin_session_id")
                    snap_device = snapshot.get("device_id")
                    expires_at_ms = int(active_prompt.get("expires_at_ms") or 0)
                    responded_at_ms = int(active_prompt.get("responded_at_ms") or 0)
                    check_time_ms = responded_at_ms or self._now_ms()

                    device_ok = (
                        not self._device_id or not snap_device or snap_device == self._device_id
                    )
                    cmd_origin_ok = cmd_origin is None or (
                        isinstance(cmd_origin, str)
                        and bool(cmd_origin)
                        and hmac.compare_digest(cmd_origin, origin_session_id)
                    )
                    prompt_origin_ok = (
                        isinstance(prompt_origin, str)
                        and bool(prompt_origin)
                        and hmac.compare_digest(prompt_origin, origin_session_id)
                    )
                    responder_ok = (
                        isinstance(responder, str)
                        and bool(responder)
                        and hmac.compare_digest(responder, origin_session_id)
                    )
                    not_expired = not expires_at_ms or check_time_ms <= expires_at_ms

                    if (
                        device_ok
                        and cmd_origin_ok
                        and prompt_origin_ok
                        and responder_ok
                        and not_expired
                    ):
                        outcome["confirmed"] = True
                        outcome["reason"] = "confirmed"
                        outcome["already_running"] = snapshot.get("status") == "running"
                        decision_event.set()
                    else:
                        logging.getLogger(__name__).warning(
                            "Ignoring prompt '%s' confirmation (session/device/expiry mismatch)",
                            prompt_id,
                        )
                elif p_status in {"cancelled", "expired"}:
                    outcome["confirmed"] = False
                    outcome["reason"] = str(p_status)
                    decision_event.set()

        unsubscribe = self._subscribe_command(command_id, _handle_snapshot)
        try:
            self._publish_prompt(
                command_id,
                prompt_id=prompt_id,
                kind=resolved_kind,
                message=str(message),
                origin_session_id=origin_session_id,
                ttl_ms=ttl_ms,
            )
            signaled = decision_event.wait(timeout=timeout_s)
        finally:
            try:
                unsubscribe()
            except Exception:
                pass

        if signaled and outcome["confirmed"] is True:
            self._restore_running_status(command_id, already_running=outcome["already_running"])
            if logger is not None:
                logger(f"-> Remote confirmation received ({resolved_kind})")
            return True

        if not signaled or outcome["confirmed"] is None:
            self._mark_prompt_expired(command_id, prompt_id)
            if logger is not None:
                logger(f"-> Remote confirmation timed out ({resolved_kind}); aborting safely")
            return False

        if logger is not None:
            reason = outcome["reason"] or "cancelled"
            logger(f"-> Remote confirmation denied ({resolved_kind}: {reason})")
        return False
