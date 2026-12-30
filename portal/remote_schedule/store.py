"""Firestore-backed (with thread-safe in-memory fallback) store for remote schedule execution."""

from __future__ import annotations

import copy
import hmac
import logging
import os
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from portal.cloud import clients as cloud
from portal.queue_order import next_command_id, order_reference, ordered_commands, read_queue
from portal.remote_schedule.schema import (
    TERMINAL_COMMAND_STATUSES,
    VALID_COMMAND_STATUSES,
    VALID_PROMPT_DECISIONS,
    validate_device_id,
)

logger = logging.getLogger(__name__)

REMOTE_AGENTS_COLLECTION = os.environ.get("REMOTE_AGENTS_COLLECTION", "remote_device_agents")
REMOTE_COMMANDS_COLLECTION = os.environ.get("REMOTE_COMMANDS_COLLECTION", "schedule_sequences")
REMOTE_SEQUENCE_STATE_SUBCOLLECTION = os.environ.get(
    "REMOTE_SEQUENCE_STATE_SUBCOLLECTION", "sequence_state"
)
SEQUENCE_STATE_DOC_ID = "live"
MAX_COMMAND_LOGS = 200
AGENT_ONLINE_THRESHOLD_MS = 20_000
SCHEDULE_COMMAND_TTL_DAYS = 90


def _default_now_ms() -> int:
    return int(time.time() * 1000)


def _command_expire_at() -> datetime:
    return datetime.now(UTC) + timedelta(days=SCHEDULE_COMMAND_TTL_DAYS)


class QueueChanged(RuntimeError):
    """The displayed queue has changed since the operator began moving an item."""


class RemoteStoreUnavailable(RuntimeError):
    """The shared remote execution queue cannot be reached."""


class RemoteScheduleStore:
    """Manages device agents, queued/running schedule commands, and session-bound plasma prompts."""

    def __init__(
        self,
        *,
        firestore_client_getter: Callable[[], Any] | None = None,
        now_ms_fn: Callable[[], int] | None = None,
        agents_collection: str = REMOTE_AGENTS_COLLECTION,
        commands_collection: str = REMOTE_COMMANDS_COLLECTION,
    ) -> None:
        self._allow_memory = firestore_client_getter is not None
        self._firestore_client_getter = (
            firestore_client_getter
            if firestore_client_getter is not None
            else cloud.get_firestore_client
        )
        self._now_ms = now_ms_fn or _default_now_ms
        self._agents_collection = agents_collection
        self._commands_collection = commands_collection

        self._lock = threading.RLock()
        self._queue_orders = {}
        self._agents: dict[str, dict[str, Any]] = {}
        self._commands: dict[str, dict[str, Any]] = {}
        self._sequence_states: dict[str, dict[str, Any]] = {}
        self._subscribers: dict[str, list[Callable[[dict[str, Any]], None]]] = {}
        self._queued_subscribers: dict[str, list[Callable[[list[dict[str, Any]]], None]]] = {}

    def _fs(self):
        try:
            client = self._firestore_client_getter()
        except Exception as exc:
            raise RemoteStoreUnavailable("Remote Schedule Firestore is unavailable") from exc
        if client is None and not self._allow_memory:
            raise RemoteStoreUnavailable("Remote Schedule requires a Firestore connection")
        return client

    def _append_log(self, command: dict[str, Any], message: str, level: str = "info") -> None:
        logs = list(command.get("logs") or [])
        logs.append(
            {
                "timestamp_ms": self._now_ms(),
                "level": level,
                "message": str(message),
            }
        )
        if len(logs) > MAX_COMMAND_LOGS:
            logs = logs[-MAX_COMMAND_LOGS:]
        command["logs"] = logs

    def _notify_memory_subscribers(self, command_id: str, snapshot: dict[str, Any]) -> None:
        with self._lock:
            callbacks = list(self._subscribers.get(command_id, ()))
        for cb in callbacks:
            try:
                cb(copy.deepcopy(snapshot))
            except Exception:
                logger.exception("Remote schedule subscriber callback failed")

    def _notify_queued_subscribers(self, device_id: str) -> None:
        with self._lock:
            callbacks = list(self._queued_subscribers.get(device_id, ()))
            if not callbacks:
                return
            queued = [
                copy.deepcopy(cmd)
                for cmd in self._commands.values()
                if cmd.get("device_id") == device_id and cmd.get("status") == "queued"
            ]
            queued = ordered_commands(queued, self._queue_orders.get(device_id, []))
        for cb in callbacks:
            try:
                cb(copy.deepcopy(queued))
            except Exception:
                logger.exception("Remote schedule queued-command subscriber callback failed")

    # ------------------------------------------------------------------ Agents
    def upsert_agent_heartbeat(
        self,
        device_id: str,
        *,
        status: str = "online",
        agent_version: str | None = None,
        saved_sequences: list[dict[str, Any]] | None = None,
        capabilities: dict[str, Any] | None = None,
        current_command_id: str | None = None,
        active_command_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_id = validate_device_id(device_id)
        now_ms = self._now_ms()
        cmd_id = active_command_id if active_command_id is not None else current_command_id
        record: dict[str, Any] = {
            "device_id": clean_id,
            "status": str(status or "online"),
            "last_seen_ms": now_ms,
            "last_heartbeat_ms": now_ms,
            "agent_version": agent_version,
            "saved_sequences": copy.deepcopy(saved_sequences or []),
            "capabilities": copy.deepcopy(capabilities or {}),
            "current_command_id": cmd_id,
            "active_command_id": cmd_id,
            "metadata": copy.deepcopy(metadata or {}),
        }

        fs = self._fs()
        if fs is not None:
            fs.collection(self._agents_collection).document(clean_id).set(record, merge=True)
            return copy.deepcopy(record)

        with self._lock:
            existing = self._agents.get(clean_id, {})
            merged = {**existing, **record}
            self._agents[clean_id] = merged
            return copy.deepcopy(merged)

    def _enrich_agent(self, agent: dict[str, Any], now_ms: int) -> dict[str, Any]:
        item = copy.deepcopy(agent)
        last_seen = int(item.get("last_seen_ms") or 0)
        age_ms = max(0, now_ms - last_seen) if last_seen else None
        is_online = bool(last_seen and age_ms is not None and age_ms <= AGENT_ONLINE_THRESHOLD_MS)
        item["heartbeat_age_ms"] = age_ms
        item["online"] = is_online
        if not is_online:
            item["effective_status"] = "offline"
        elif item.get("current_command_id") or item.get("status") == "busy":
            item["effective_status"] = "busy"
        else:
            item["effective_status"] = "online"
        return item

    def list_agents(self) -> list[dict[str, Any]]:
        now_ms = self._now_ms()
        fs = self._fs()
        if fs is not None:
            agents = []
            for snap in fs.collection(self._agents_collection).stream():
                data = snap.to_dict() or {}
                data.setdefault("device_id", snap.id)
                agents.append(self._enrich_agent(data, now_ms))
            agents.sort(key=lambda item: int(item.get("last_seen_ms") or 0), reverse=True)
            return agents

        with self._lock:
            agents = [self._enrich_agent(item, now_ms) for item in self._agents.values()]
        agents.sort(key=lambda item: int(item.get("last_seen_ms") or 0), reverse=True)
        return agents

    # ---------------------------------------------------------------- Commands
    def create_command(
        self,
        *,
        device_id: str,
        sequence_name: str,
        blocks: list[dict[str, Any]],
        origin_session_id: str,
        created_by: str,
    ) -> dict[str, Any]:
        if not isinstance(origin_session_id, str) or not origin_session_id.strip():
            raise ValueError("origin_session_id is required")
        clean_device_id = validate_device_id(device_id)

        now_ms = self._now_ms()
        command_id = uuid.uuid4().hex
        command: dict[str, Any] = {
            "command_id": command_id,
            "device_id": clean_device_id,
            "sequence_name": sequence_name,
            "blocks": copy.deepcopy(blocks),
            "status": "queued",
            "origin_session_id": origin_session_id,
            "created_by": str(created_by or "admin"),
            "created_at_ms": now_ms,
            "updated_at_ms": now_ms,
            "claimed_by": None,
            "claimed_at_ms": None,
            "progress": {
                "current_block": 0,
                "total_blocks": len(blocks),
                "percent": 0.0,
                "message": "Queued for device agent",
            },
            "logs": [
                {
                    "timestamp_ms": now_ms,
                    "level": "info",
                    "message": f"Sequence '{sequence_name}' queued for {device_id} by {created_by}",
                }
            ],
            "active_prompt": None,
            "prompt_history": [],
            "abort_requested": False,
            "error": None,
            "expire_at": _command_expire_at(),
        }

        fs = self._fs()
        if fs is not None:
            fs.collection(self._commands_collection).document(command_id).set(command)
            return copy.deepcopy(command)

        with self._lock:
            self._commands[command_id] = copy.deepcopy(command)
        self._notify_memory_subscribers(command_id, command)
        self._notify_queued_subscribers(clean_device_id)
        return copy.deepcopy(command)

    def create_resume_command(
        self,
        *,
        device_id: str,
        recovery_file: str,
        sequence_name: str,
        total_blocks: int,
        resume_index: int | None,
        origin_session_id: str,
        created_by: str,
    ) -> dict[str, Any]:
        if not isinstance(origin_session_id, str) or not origin_session_id.strip():
            raise ValueError("origin_session_id is required")
        clean_device_id = validate_device_id(device_id)
        now_ms = self._now_ms()
        command_id = uuid.uuid4().hex
        safe_total = max(1, int(total_blocks))
        step_label = (resume_index + 1) if isinstance(resume_index, int) else "auto"
        command: dict[str, Any] = {
            "command_id": command_id,
            "command_type": "resume",
            "device_id": clean_device_id,
            "sequence_name": sequence_name,
            "recovery_file": recovery_file,
            "resume_index": resume_index,
            "blocks": [],
            "status": "queued",
            "origin_session_id": origin_session_id,
            "created_by": str(created_by or "admin"),
            "created_at_ms": now_ms,
            "updated_at_ms": now_ms,
            "claimed_by": None,
            "claimed_at_ms": None,
            "progress": {
                "current_block": resume_index or 0,
                "total_blocks": safe_total,
                "percent": 0.0,
                "message": f"Queued resume from block {step_label}",
            },
            "logs": [
                {
                    "timestamp_ms": now_ms,
                    "level": "info",
                    "message": (
                        f"Resume '{sequence_name}' ({recovery_file}, block {step_label}) "
                        f"queued for {clean_device_id} by {created_by}"
                    ),
                }
            ],
            "active_prompt": None,
            "prompt_history": [],
            "abort_requested": False,
            "error": None,
            "expire_at": _command_expire_at(),
        }
        fs = self._fs()
        if fs is not None:
            fs.collection(self._commands_collection).document(command_id).set(command)
            return copy.deepcopy(command)
        with self._lock:
            self._commands[command_id] = copy.deepcopy(command)
        self._notify_memory_subscribers(command_id, command)
        self._notify_queued_subscribers(clean_device_id)
        return copy.deepcopy(command)

    def get_command(self, command_id: str) -> dict[str, Any] | None:
        if not isinstance(command_id, str) or not command_id.strip():
            return None
        fs = self._fs()
        if fs is not None:
            snap = fs.collection(self._commands_collection).document(command_id).get()
            if not snap.exists:
                return None
            data = snap.to_dict() or {}
            data.setdefault("command_id", snap.id)
            return copy.deepcopy(data)

        with self._lock:
            cmd = self._commands.get(command_id)
            return copy.deepcopy(cmd) if cmd is not None else None

    def list_commands(
        self,
        *,
        device_id: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 100))
        fs = self._fs()
        if fs is not None:
            collection = fs.collection(self._commands_collection)
            items = []
            stream_source = None
            try:
                from google.cloud import firestore as gc_firestore

                if not device_id and hasattr(collection, "order_by"):
                    stream_source = collection.order_by(
                        "created_at_ms", direction=gc_firestore.Query.DESCENDING
                    ).limit(safe_limit)
            except Exception:
                stream_source = None
            for snap in (stream_source if stream_source is not None else collection).stream():
                data = snap.to_dict() or {}
                data.setdefault("command_id", snap.id)
                if device_id and data.get("device_id") != device_id:
                    continue
                items.append(copy.deepcopy(data))
            items.sort(key=lambda item: int(item.get("created_at_ms") or 0), reverse=True)
            return items[:safe_limit]

        with self._lock:
            items = [
                copy.deepcopy(cmd)
                for cmd in self._commands.values()
                if not device_id or cmd.get("device_id") == device_id
            ]
        items.sort(key=lambda item: int(item.get("created_at_ms") or 0), reverse=True)
        return items[:safe_limit]

    def _order_ref(self, fs, device_id):
        return order_reference(fs, self._agents_collection, device_id, self._commands_collection)

    def queue_summary(self, device_id):
        clean_id = validate_device_id(device_id)
        fs = self._fs()
        if fs is None:
            items = self.list_queued_commands(clean_id)
        else:
            items = read_queue(
                self._build_queued_query(fs, clean_id), self._order_ref(fs, clean_id)
            )
        return [{"command_id": c["command_id"], "sequence_name": c["sequence_name"]} for c in items]

    def reorder_queue(self, device_id, expected, requested):
        clean_id = validate_device_id(device_id)

        def check(items):
            if [c["command_id"] for c in items] != expected:
                raise QueueChanged("Queue changed. Review the current order and try again.")
            if len(requested) != len(expected) or set(requested) != set(expected):
                raise ValueError("The new order must contain every queued command exactly once")

        fs = self._fs()
        if fs is None:
            with self._lock:
                check(self.list_queued_commands(clean_id))
                self._queue_orders[clean_id] = list(requested)
            self._notify_queued_subscribers(clean_id)
            return

        from google.cloud import firestore

        ref = self._order_ref(fs, clean_id)
        query = self._build_queued_query(fs, clean_id)

        @firestore.transactional
        def reorder(transaction):
            check(read_queue(query, ref, transaction))
            transaction.set(ref, {"command_ids": requested})

        reorder(fs.transaction())

    def list_queued_commands(self, device_id: str) -> list[dict[str, Any]]:
        clean_id = validate_device_id(device_id)
        fs = self._fs()
        if fs is not None:
            return read_queue(
                self._build_queued_query(fs, clean_id),
                self._order_ref(fs, clean_id),
                summaries=False,
            )

        with self._lock:
            items = [
                copy.deepcopy(cmd)
                for cmd in self._commands.values()
                if cmd.get("device_id") == clean_id and cmd.get("status") == "queued"
            ]
            return ordered_commands(items, self._queue_orders.get(clean_id, []))

    def claim_next_command(self, device_id):
        return self.claim_command(None, device_id)

    def _build_queued_query(self, fs: Any, device_id: str) -> Any:
        col = fs.collection(self._commands_collection)
        try:
            from google.cloud.firestore_v1.base_query import FieldFilter

            return col.where(filter=FieldFilter("device_id", "==", device_id)).where(
                filter=FieldFilter("status", "==", "queued")
            )
        except Exception:
            return col.where("device_id", "==", device_id).where("status", "==", "queued")

    def claim_command(
        self,
        command_id: str | None,
        device_id: str,
        *,
        claimed_by: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically transition a command from 'queued' to 'claimed' for device_id."""
        clean_id = validate_device_id(device_id)
        claimer = str(claimed_by or clean_id)
        now_ms = self._now_ms()

        fs = self._fs()
        if fs is not None:
            collection = fs.collection(self._commands_collection)
            doc_ref = collection.document(command_id) if command_id else None
            try:
                from google.cloud import firestore as gc_firestore

                @gc_firestore.transactional
                def _claim_in_tx(transaction, ref):
                    if ref is None:
                        head = next_command_id(
                            self._build_queued_query(fs, clean_id),
                            self._order_ref(fs, clean_id),
                            transaction,
                        )
                        if head is None:
                            return None
                        ref = collection.document(head)
                    snap = ref.get(transaction=transaction)
                    if not snap.exists:
                        return None
                    data = snap.to_dict() or {}
                    data.setdefault("command_id", snap.id)
                    if (
                        data.get("status") != "queued"
                        or data.get("device_id") != clean_id
                        or not isinstance(data.get("origin_session_id"), str)
                        or not data.get("origin_session_id", "").strip()
                    ):
                        return None
                    data["status"] = "claimed"
                    data["claimed_by"] = claimer
                    data["claimed_at_ms"] = now_ms
                    data["updated_at_ms"] = now_ms
                    self._append_log(data, f"Claimed by device agent '{claimer}'", level="info")
                    transaction.set(ref, data)
                    return copy.deepcopy(data)

                tx = fs.transaction()
                return _claim_in_tx(tx, doc_ref)
            except ImportError:
                if doc_ref is None:
                    raise
                snap = doc_ref.get()
                if not snap.exists:
                    return None
                data = snap.to_dict() or {}
                data.setdefault("command_id", snap.id)
                if (
                    data.get("status") != "queued"
                    or data.get("device_id") != clean_id
                    or not isinstance(data.get("origin_session_id"), str)
                    or not data.get("origin_session_id", "").strip()
                ):
                    return None
                data["status"] = "claimed"
                data["claimed_by"] = claimer
                data["claimed_at_ms"] = now_ms
                data["updated_at_ms"] = now_ms
                self._append_log(data, f"Claimed by device agent '{claimer}'", level="info")
                doc_ref.set(data)
                return copy.deepcopy(data)

        with self._lock:
            if command_id is None:
                queued = self.list_queued_commands(clean_id)
                command_id = next(
                    (c["command_id"] for c in queued if c.get("origin_session_id")), None
                )
                if command_id is None:
                    return None
            command = self._commands.get(command_id)
            if command is None:
                return None
            if (
                command.get("status") != "queued"
                or command.get("device_id") != clean_id
                or not isinstance(command.get("origin_session_id"), str)
                or not command.get("origin_session_id", "").strip()
            ):
                return None
            command["status"] = "claimed"
            command["claimed_by"] = claimer
            command["claimed_at_ms"] = now_ms
            command["updated_at_ms"] = now_ms
            self._append_log(command, f"Claimed by device agent '{claimer}'", level="info")
            snapshot = copy.deepcopy(command)
        self._notify_memory_subscribers(command_id, snapshot)
        self._notify_queued_subscribers(clean_id)
        return snapshot

    def update_command_state(
        self,
        command_id: str,
        *,
        status: str | None = None,
        progress: dict[str, Any] | None = None,
        error: str | None = None,
        log_message: str | None = None,
        log_level: str = "info",
    ) -> dict[str, Any]:
        """Update status, progress, error, and/or append a log entry on a command."""
        if status is not None and status not in VALID_COMMAND_STATUSES:
            raise ValueError(f"Unsupported command status: {status}")
        now_ms = self._now_ms()

        def _apply(command: dict[str, Any]) -> dict[str, Any]:
            if status is not None:
                if (
                    status == "running"
                    and command.get("abort_requested")
                    and command.get("status") not in TERMINAL_COMMAND_STATUSES
                ):
                    command["status"] = "abort_requested"
                else:
                    command["status"] = status
            if isinstance(progress, dict):
                merged_progress = dict(command.get("progress") or {})
                merged_progress.update(copy.deepcopy(progress))
                command["progress"] = merged_progress
            if error is not None:
                command["error"] = str(error)
            if log_message is not None:
                self._append_log(command, log_message, level=log_level)
            command["updated_at_ms"] = now_ms
            return command

        fs = self._fs()
        if fs is not None:
            doc_ref = fs.collection(self._commands_collection).document(command_id)
            snap = doc_ref.get()
            if not snap.exists:
                raise KeyError(f"Command '{command_id}' not found")
            command = _apply(snap.to_dict() or {})
            doc_ref.set(command)
            return copy.deepcopy(command)

        with self._lock:
            command = self._commands.get(command_id)
            if command is None:
                raise KeyError(f"Command '{command_id}' not found")
            prev_status = command.get("status")
            device_id = command.get("device_id")
            _apply(command)
            snapshot = copy.deepcopy(command)
        self._notify_memory_subscribers(command_id, snapshot)
        if prev_status == "queued" and snapshot.get("status") != "queued" and device_id:
            self._notify_queued_subscribers(device_id)
        return snapshot

    def append_command_log(
        self,
        command_id: str,
        message: str | None = None,
        *,
        level: str = "info",
        entries: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Append one or multiple log entries to a command."""
        now_ms = self._now_ms()
        batch: list[dict[str, Any]] = []
        if entries:
            for item in entries:
                if not isinstance(item, dict):
                    continue
                batch.append(
                    {
                        "timestamp_ms": int(item.get("timestamp_ms") or now_ms),
                        "level": str(item.get("level") or level or "info"),
                        "message": str(item.get("message") or ""),
                    }
                )
        if message is not None:
            batch.append(
                {
                    "timestamp_ms": now_ms,
                    "level": str(level or "info"),
                    "message": str(message),
                }
            )
        if not batch:
            existing = self.get_command(command_id)
            if existing is None:
                raise KeyError(f"Command '{command_id}' not found")
            return existing

        def _apply(command: dict[str, Any]) -> dict[str, Any]:
            logs = list(command.get("logs") or [])
            logs.extend(batch)
            if len(logs) > MAX_COMMAND_LOGS:
                logs = logs[-MAX_COMMAND_LOGS:]
            command["logs"] = logs
            command["updated_at_ms"] = now_ms
            return command

        fs = self._fs()
        if fs is not None:
            doc_ref = fs.collection(self._commands_collection).document(command_id)
            snap = doc_ref.get()
            if not snap.exists:
                raise KeyError(f"Command '{command_id}' not found")
            command = _apply(snap.to_dict() or {})
            doc_ref.set(command)
            return copy.deepcopy(command)

        with self._lock:
            command = self._commands.get(command_id)
            if command is None:
                raise KeyError(f"Command '{command_id}' not found")
            _apply(command)
            snapshot = copy.deepcopy(command)
        self._notify_memory_subscribers(command_id, snapshot)
        return snapshot

    def request_abort(
        self,
        command_id: str,
        session_id: str,
        *,
        aborted_by: str | None = None,
    ) -> dict[str, Any]:
        """Request an emergency abort on a command.

        Laboratory safety policy: unlike plasma confirmation prompts (which are
        strictly bound to ``origin_session_id``), emergency abort is permitted for
        any authenticated administrator session so that another operator can
        safely stop a sequence if the originating session disconnects.
        """
        if not isinstance(session_id, str) or not session_id.strip():
            raise PermissionError("A valid administrator session is required to abort")
        now_ms = self._now_ms()
        actor = str(aborted_by or "administrator").strip() or "administrator"

        def _apply(command: dict[str, Any]) -> bool:
            if command.get("status") in TERMINAL_COMMAND_STATUSES:
                return False
            origin_sid = command.get("origin_session_id")
            is_origin = bool(
                isinstance(origin_sid, str)
                and origin_sid
                and hmac.compare_digest(origin_sid, session_id)
            )
            scope_note = "originating session" if is_origin else "emergency admin override"
            was_queued = command.get("status") == "queued"
            command["abort_requested"] = True
            command["status"] = "aborted" if was_queued else "abort_requested"
            command["updated_at_ms"] = now_ms
            self._append_log(
                command,
                f"Abort requested by {actor} ({scope_note})",
                level="warning",
            )
            return True

        fs = self._fs()
        if fs is not None:
            doc_ref = fs.collection(self._commands_collection).document(command_id)
            snap = doc_ref.get()
            if not snap.exists:
                raise KeyError(f"Command '{command_id}' not found")
            command = snap.to_dict() or {}
            if not _apply(command):
                return copy.deepcopy(command)
            doc_ref.set(command)
            return copy.deepcopy(command)

        with self._lock:
            command = self._commands.get(command_id)
            if command is None:
                raise KeyError(f"Command '{command_id}' not found")
            if not _apply(command):
                return copy.deepcopy(command)
            snapshot = copy.deepcopy(command)
        self._notify_memory_subscribers(command_id, snapshot)
        return snapshot

    def publish_prompt(
        self,
        command_id: str,
        *,
        kind: str,
        message: str,
        ttl_ms: int = 60_000,
        prompt_id: str | None = None,
        origin_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Publish a pending plasma confirmation prompt bound to origin_session_id."""
        now_ms = self._now_ms()
        pid = prompt_id or secrets.token_urlsafe(16)
        ttl = max(50, int(ttl_ms))

        def _apply(command: dict[str, Any]) -> dict[str, Any]:
            cmd_origin = command.get("origin_session_id")
            if origin_session_id is not None:
                if (
                    isinstance(cmd_origin, str)
                    and cmd_origin
                    and not hmac.compare_digest(cmd_origin, origin_session_id)
                ):
                    raise PermissionError(
                        "origin_session_id does not match command origin_session_id"
                    )
                target_origin = origin_session_id
            else:
                target_origin = cmd_origin
            prompt = {
                "prompt_id": pid,
                "kind": str(kind or "plasma_on"),
                "message": str(message or "Confirm plasma state before continuing"),
                "origin_session_id": target_origin,
                "status": "pending",
                "created_at_ms": now_ms,
                "expires_at_ms": now_ms + ttl,
                "responded_at_ms": None,
                "responded_by_session_id": None,
            }
            command["active_prompt"] = prompt
            command["status"] = "waiting_prompt"
            command["updated_at_ms"] = now_ms
            self._append_log(
                command,
                f"Plasma confirmation required ({prompt['kind']})",
                level="warning",
            )
            return command

        fs = self._fs()
        if fs is not None:
            doc_ref = fs.collection(self._commands_collection).document(command_id)
            snap = doc_ref.get()
            if not snap.exists:
                raise KeyError(f"Command '{command_id}' not found")
            command = _apply(snap.to_dict() or {})
            doc_ref.set(command)
            return copy.deepcopy(command)

        with self._lock:
            command = self._commands.get(command_id)
            if command is None:
                raise KeyError(f"Command '{command_id}' not found")
            _apply(command)
            snapshot = copy.deepcopy(command)
        self._notify_memory_subscribers(command_id, snapshot)
        return snapshot

    def set_active_prompt(
        self,
        command_id: str,
        *,
        kind: str,
        message: str,
        ttl_ms: int = 120_000,
        prompt_id: str | None = None,
    ) -> dict[str, Any]:
        """Attach a pending plasma confirmation prompt bound to the command's origin_session_id."""
        return self.publish_prompt(
            command_id,
            kind=kind,
            message=message,
            ttl_ms=ttl_ms,
            prompt_id=prompt_id,
        )

    def expire_prompt(self, command_id: str, prompt_id: str) -> dict[str, Any] | None:
        """Mark a pending plasma prompt as expired if it is still active and pending."""
        now_ms = self._now_ms()

        def _apply(command: dict[str, Any]) -> bool:
            active_prompt = command.get("active_prompt")
            if not isinstance(active_prompt, dict):
                return False
            if active_prompt.get("prompt_id") != prompt_id:
                return False
            if active_prompt.get("status") != "pending":
                return False
            active_prompt["status"] = "expired"
            command["updated_at_ms"] = now_ms
            history = list(command.get("prompt_history") or [])
            history.append(copy.deepcopy(active_prompt))
            command["prompt_history"] = history
            self._append_log(command, "Plasma confirmation prompt expired", level="error")
            return True

        fs = self._fs()
        if fs is not None:
            doc_ref = fs.collection(self._commands_collection).document(command_id)
            try:
                from google.cloud import firestore as gc_firestore

                @gc_firestore.transactional
                def _expire_in_tx(transaction, ref):
                    snap = ref.get(transaction=transaction)
                    if not snap.exists:
                        return None
                    cmd = snap.to_dict() or {}
                    if not _apply(cmd):
                        return copy.deepcopy(cmd)
                    transaction.set(ref, cmd)
                    return copy.deepcopy(cmd)

                return _expire_in_tx(fs.transaction(), doc_ref)
            except ImportError:
                snap = doc_ref.get()
                if not snap.exists:
                    return None
                command = snap.to_dict() or {}
                if not _apply(command):
                    return copy.deepcopy(command)
                doc_ref.set(command)
                return copy.deepcopy(command)

        with self._lock:
            command = self._commands.get(command_id)
            if command is None:
                return None
            changed = _apply(command)
            snapshot = copy.deepcopy(command)
        if changed:
            self._notify_memory_subscribers(command_id, snapshot)
        return snapshot

    def respond_prompt(
        self,
        command_id: str,
        prompt_id: str,
        decision: str,
        session_id: str,
    ) -> dict[str, Any]:
        """Respond to a pending plasma prompt; strictly restricted to origin_session_id."""
        if not isinstance(decision, str) or decision not in VALID_PROMPT_DECISIONS:
            raise ValueError("decision must be 'confirm' or 'cancel'")
        if not isinstance(prompt_id, str) or not prompt_id.strip():
            raise ValueError("prompt_id is required")

        now_ms = self._now_ms()

        def _apply(command: dict[str, Any]) -> tuple[dict[str, Any], Exception | None]:
            active_prompt = command.get("active_prompt")
            if not isinstance(active_prompt, dict):
                return command, ValueError("No active plasma prompt for this command")

            cmd_origin = command.get("origin_session_id")
            prompt_origin = active_prompt.get("origin_session_id")
            if (
                not isinstance(session_id, str)
                or not session_id
                or not isinstance(cmd_origin, str)
                or not cmd_origin
                or not isinstance(prompt_origin, str)
                or not prompt_origin
                or not hmac.compare_digest(cmd_origin, session_id)
                or not hmac.compare_digest(prompt_origin, session_id)
            ):
                return command, PermissionError(
                    "Only the originating admin session can respond to this plasma prompt"
                )

            if active_prompt.get("prompt_id") != prompt_id:
                return command, ValueError("Prompt ID does not match the active prompt")

            if active_prompt.get("status") != "pending":
                return command, ValueError("Plasma prompt is no longer pending")

            if command.get("status") in TERMINAL_COMMAND_STATUSES:
                return command, ValueError("Command is already in a terminal state")

            is_plasma_off = str(active_prompt.get("kind") or "") in {
                "plasma_off",
                "abort_plasma_off",
            }
            if command.get("abort_requested") and decision == "confirm" and not is_plasma_off:
                return command, ValueError(
                    "Command abort has been requested; plasma prompt can no longer be confirmed"
                )

            expires_at_ms = int(active_prompt.get("expires_at_ms") or 0)
            if expires_at_ms and now_ms > expires_at_ms:
                active_prompt["status"] = "expired"
                command["updated_at_ms"] = now_ms
                history = list(command.get("prompt_history") or [])
                history.append(copy.deepcopy(active_prompt))
                command["prompt_history"] = history
                self._append_log(command, "Plasma confirmation prompt expired", level="error")
                return command, ValueError("Plasma prompt has expired")

            new_prompt_status = "confirmed" if decision == "confirm" else "cancelled"
            active_prompt["status"] = new_prompt_status
            active_prompt["responded_at_ms"] = now_ms
            active_prompt["responded_by_session_id"] = session_id

            history = list(command.get("prompt_history") or [])
            history.append(copy.deepcopy(active_prompt))
            command["prompt_history"] = history

            if decision == "cancel":
                command["abort_requested"] = True
                command["status"] = "abort_requested"
                self._append_log(
                    command,
                    f"Plasma prompt ({active_prompt.get('kind')}) cancelled; abort requested",
                    level="warning",
                )
            else:
                command["status"] = (
                    "abort_requested" if command.get("abort_requested") else "running"
                )
                self._append_log(
                    command,
                    f"Plasma prompt ({active_prompt.get('kind')}) confirmed by originating session",
                    level="info",
                )
            command["updated_at_ms"] = now_ms
            return command, None

        fs = self._fs()
        if fs is not None:
            doc_ref = fs.collection(self._commands_collection).document(command_id)
            try:
                from google.cloud import firestore as gc_firestore

                @gc_firestore.transactional
                def _respond_in_tx(transaction, ref):
                    snap = ref.get(transaction=transaction)
                    if not snap.exists:
                        return None, KeyError(f"Command '{command_id}' not found")
                    cmd, err = _apply(snap.to_dict() or {})
                    if isinstance(err, ValueError) and "expired" in str(err).lower():
                        transaction.set(ref, cmd)
                        return None, err
                    if err is not None:
                        return None, err
                    transaction.set(ref, cmd)
                    return copy.deepcopy(cmd), None

                result, err = _respond_in_tx(fs.transaction(), doc_ref)
                if err is not None:
                    raise err
                return result
            except ImportError:
                snap = doc_ref.get()
                if not snap.exists:
                    raise KeyError(f"Command '{command_id}' not found") from None
                command, err = _apply(snap.to_dict() or {})
                if isinstance(err, ValueError) and "expired" in str(err).lower():
                    doc_ref.set(command)
                    raise err from None
                if err is not None:
                    raise err from None
                doc_ref.set(command)
                return copy.deepcopy(command)

        with self._lock:
            command = self._commands.get(command_id)
            if command is None:
                raise KeyError(f"Command '{command_id}' not found")
            _, err = _apply(command)
            snapshot = copy.deepcopy(command)
        if isinstance(err, ValueError) and "expired" in str(err).lower():
            self._notify_memory_subscribers(command_id, snapshot)
            raise err
        if err is not None:
            raise err
        self._notify_memory_subscribers(command_id, snapshot)
        return snapshot

    # ---------------------------------------------- Ephemeral sequence state
    def publish_sequence_state(self, command_id: str, state: dict[str, Any]) -> dict[str, Any]:
        """Write/merge live state into the ephemeral per-sequence subcollection."""
        payload = copy.deepcopy(state)
        payload["command_id"] = command_id
        payload.setdefault("updated_at_ms", self._now_ms())
        fs = self._fs()
        if fs is not None:
            (
                fs.collection(self._commands_collection)
                .document(command_id)
                .collection(REMOTE_SEQUENCE_STATE_SUBCOLLECTION)
                .document(SEQUENCE_STATE_DOC_ID)
                .set(payload, merge=True)
            )
            return copy.deepcopy(payload)
        with self._lock:
            existing = dict(self._sequence_states.get(command_id) or {})
            existing.update(payload)
            self._sequence_states[command_id] = existing
            return copy.deepcopy(existing)

    def get_sequence_state(self, command_id: str) -> dict[str, Any] | None:
        """Read the ephemeral per-sequence state if it currently exists."""
        fs = self._fs()
        if fs is not None:
            snap = (
                fs.collection(self._commands_collection)
                .document(command_id)
                .collection(REMOTE_SEQUENCE_STATE_SUBCOLLECTION)
                .document(SEQUENCE_STATE_DOC_ID)
                .get()
            )
            if not getattr(snap, "exists", False):
                return None
            return copy.deepcopy(snap.to_dict() or {})
        with self._lock:
            state = self._sequence_states.get(command_id)
            return copy.deepcopy(state) if state is not None else None

    def cleanup_sequence_state(self, command_id: str) -> None:
        """Delete all documents in the ephemeral per-sequence subcollection."""
        fs = self._fs()
        if fs is not None:
            col_ref = (
                fs.collection(self._commands_collection)
                .document(command_id)
                .collection(REMOTE_SEQUENCE_STATE_SUBCOLLECTION)
            )
            deleted = False
            stream_fn = getattr(col_ref, "stream", None)
            if callable(stream_fn):
                for snap in stream_fn():
                    snap.reference.delete()
                    deleted = True
            if not deleted:
                col_ref.document(SEQUENCE_STATE_DOC_ID).delete()
            return
        with self._lock:
            self._sequence_states.pop(command_id, None)

    def subscribe(
        self,
        command_id: str,
        callback: Callable[[dict[str, Any]], None],
    ) -> Callable[[], None]:
        """Subscribe to command updates; returns an unsubscribe callable."""
        fs = self._fs()
        if fs is not None:
            doc_ref = fs.collection(self._commands_collection).document(command_id)

            def _on_snapshot(doc_snaps, _changes, _read_time):
                for snap in doc_snaps:
                    if snap.exists:
                        data = snap.to_dict() or {}
                        data.setdefault("command_id", snap.id)
                        callback(copy.deepcopy(data))

            watch = doc_ref.on_snapshot(_on_snapshot)
            return watch.unsubscribe

        with self._lock:
            listeners = self._subscribers.setdefault(command_id, [])
            listeners.append(callback)
            current = copy.deepcopy(self._commands.get(command_id))

        if current is not None:
            try:
                callback(current)
            except Exception:
                logger.exception("Initial remote schedule subscriber delivery failed")

        def _unsubscribe() -> None:
            with self._lock:
                items = self._subscribers.get(command_id)
                if not items:
                    return
                try:
                    items.remove(callback)
                except ValueError:
                    pass
                if not items:
                    self._subscribers.pop(command_id, None)

        return _unsubscribe

    def subscribe_queued_commands(
        self,
        device_id: str,
        callback: Callable[[list[dict[str, Any]]], None],
    ) -> Callable[[], None]:
        """Subscribe to queued commands for a specific device_id; returns unsubscribe callable."""
        clean_id = validate_device_id(device_id)
        fs = self._fs()
        if fs is not None:
            query = self._build_queued_query(fs, clean_id)

            def _on_snapshot(doc_snaps, _changes, _read_time):
                queued = []
                for snap in doc_snaps:
                    if snap.exists:
                        data = snap.to_dict() or {}
                        data.setdefault("command_id", snap.id)
                        if data.get("status") == "queued" and data.get("device_id") == clean_id:
                            queued.append(copy.deepcopy(data))
                queued.sort(key=lambda item: int(item.get("created_at_ms") or 0))
                callback(queued)

            watch = query.on_snapshot(_on_snapshot)
            return watch.unsubscribe

        with self._lock:
            listeners = self._queued_subscribers.setdefault(clean_id, [])
            listeners.append(callback)
            current = [
                copy.deepcopy(cmd)
                for cmd in self._commands.values()
                if cmd.get("device_id") == clean_id and cmd.get("status") == "queued"
            ]
            current = ordered_commands(current, self._queue_orders.get(clean_id, []))
        if current:
            try:
                callback(current)
            except Exception:
                logger.exception("Initial remote schedule queued subscriber delivery failed")

        def _unsubscribe() -> None:
            with self._lock:
                items = self._queued_subscribers.get(clean_id)
                if not items:
                    return
                try:
                    items.remove(callback)
                except ValueError:
                    pass
                if not items:
                    self._queued_subscribers.pop(clean_id, None)

        return _unsubscribe
