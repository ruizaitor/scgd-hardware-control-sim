"""Fast, low-latency Raspberry Pi bridge agent for Remote Schedule Testing.

Uses Firestore ``on_snapshot`` (sub-second gRPC push) with automatic fast-polling
fallback and exponential-backoff stream reconnection, atomic ``queued -> claimed``
transactions, lightweight heartbeats, batched real-time log/progress streaming,
instant remote-abort detection, and session-bound plasma prompt bridging.
"""

from __future__ import annotations

import copy
import logging
import os
import queue
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from bridge.plasma_prompt_bridge import RemotePlasmaPromptBridge

logger = logging.getLogger(__name__)
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._:@-]+$")
MAX_DEVICE_ID_LENGTH = 128

DEFAULT_AGENTS_COLLECTION = os.environ.get("REMOTE_AGENTS_COLLECTION", "remote_device_agents")
DEFAULT_COMMANDS_COLLECTION = os.environ.get(
    "REMOTE_COMMANDS_COLLECTION", "remote_schedule_commands"
)
MAX_COMMAND_LOGS = 200


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class RemoteExecutionContext:
    """Execution handle passed to the Raspberry Pi sequence runner."""

    command_id: str
    origin_session_id: str
    device_id: str
    prompt_bridge: RemotePlasmaPromptBridge
    abort_event: threading.Event
    _bridge: RemoteScheduleBridge = field(repr=False)

    def is_abort_requested(self) -> bool:
        return self.abort_event.is_set()

    def report_progress(
        self,
        step: int,
        total: int,
        phase: str = "",
        message: str | None = None,
    ) -> None:
        self._bridge.report_progress(
            step,
            total,
            phase,
            message=message,
            command_id=self.command_id,
        )

    def append_log(self, text: str, level: str = "info", *, flush: bool = False) -> None:
        self._bridge.append_log(
            text,
            level=level,
            command_id=self.command_id,
            flush=flush,
        )


class RemoteScheduleBridge:
    """Background agent bridging a portable GELP unit with Firestore / RemoteScheduleStore."""

    def __init__(
        self,
        device_id: str,
        *,
        store: Any | None = None,
        firestore_client: Any | None = None,
        on_execute: Callable[[dict[str, Any], RemoteExecutionContext], Any] | None = None,
        on_abort: Callable[[dict[str, Any]], None] | None = None,
        saved_sequences_provider: Callable[[], list[dict[str, Any]]] | None = None,
        prompt_bridge: RemotePlasmaPromptBridge | None = None,
        heartbeat_interval_s: float = 10.0,
        poll_interval_s: float = 0.5,
        log_flush_interval_s: float = 0.15,
        log_batch_size: int = 8,
        agent_version: str = "1.0.0",
        capabilities: dict[str, Any] | None = None,
        agents_collection: str = DEFAULT_AGENTS_COLLECTION,
        commands_collection: str = DEFAULT_COMMANDS_COLLECTION,
        now_ms_fn: Callable[[], int] | None = None,
    ) -> None:
        if not isinstance(device_id, str) or not device_id.strip():
            raise ValueError("device_id is required")
        clean_device_id = device_id.strip()
        if (
            clean_device_id != device_id
            or len(clean_device_id) > MAX_DEVICE_ID_LENGTH
            or clean_device_id in {".", ".."}
            or ".." in clean_device_id
            or not _DEVICE_ID_RE.fullmatch(clean_device_id)
        ):
            raise ValueError("device_id contains unsupported characters")
        if store is None and firestore_client is None:
            raise ValueError("RemoteScheduleBridge requires 'store' or 'firestore_client'")

        self.device_id = clean_device_id
        self._store = store
        self._firestore_client = firestore_client
        self._on_execute = on_execute
        self._on_abort = on_abort
        self._saved_sequences_provider = saved_sequences_provider
        self._heartbeat_interval_s = max(0.05, float(heartbeat_interval_s))
        self._poll_interval_s = max(0.05, float(poll_interval_s))
        self._log_flush_interval_s = max(0.02, float(log_flush_interval_s))
        self._log_batch_size = max(1, int(log_batch_size))
        self._agent_version = str(agent_version or "1.0.0")
        self._agents_collection = agents_collection
        self._commands_collection = commands_collection
        self._now_ms = now_ms_fn or _now_ms

        base_caps = {
            "plasma_prompt_bridge": True,
            "fast_snapshot": True,
            "remote_abort": True,
        }
        if isinstance(capabilities, dict):
            base_caps.update(capabilities)
        self._capabilities = base_caps

        self.prompt_bridge = prompt_bridge or RemotePlasmaPromptBridge(
            store=store,
            firestore_client=firestore_client,
            device_id=self.device_id,
            commands_collection=commands_collection,
            now_ms_fn=self._now_ms,
        )

        self._stop_event = threading.Event()
        self._state_lock = threading.RLock()
        self._active_command_id: str | None = None
        self._started = False

        self._candidate_queue: queue.Queue[str] = queue.Queue()
        self._queued_unsubscribe: Callable[[], None] | None = None
        self._snapshot_healthy = False

        self._log_lock = threading.Lock()
        self._log_buffer: dict[str, list[dict[str, Any]]] = {}
        self._log_last_flush: dict[str, float] = {}

        self._threads: list[threading.Thread] = []

    @property
    def active_command_id(self) -> str | None:
        with self._state_lock:
            return self._active_command_id

    # ------------------------------------------------------------ Lifecycle
    def start(self) -> None:
        """Start snapshot listener, fast polling fallback, worker, and heartbeat threads."""
        with self._state_lock:
            if self._started:
                return
            self._started = True
            self._stop_event.clear()

        self._publish_heartbeat()
        self._attach_queued_listener()

        worker_thread = threading.Thread(
            target=self._worker_loop,
            name=f"gelp-bridge-worker-{self.device_id}",
            daemon=True,
        )
        heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            name=f"gelp-bridge-heartbeat-{self.device_id}",
            daemon=True,
        )
        poll_thread = threading.Thread(
            target=self._fallback_poll_loop,
            name=f"gelp-bridge-poll-{self.device_id}",
            daemon=True,
        )
        log_flush_thread = threading.Thread(
            target=self._log_flush_loop,
            name=f"gelp-bridge-logs-{self.device_id}",
            daemon=True,
        )
        self._threads = [worker_thread, heartbeat_thread, poll_thread, log_flush_thread]
        for t in self._threads:
            t.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop all listeners and background threads cleanly."""
        with self._state_lock:
            if not self._started:
                return
            self._started = False
            self._stop_event.set()
            unsub = self._queued_unsubscribe
            self._queued_unsubscribe = None

        if unsub is not None:
            try:
                unsub()
            except Exception:
                pass

        # Wake worker thread if blocked on candidate queue
        try:
            self._candidate_queue.put_nowait("")
        except Exception:
            pass

        self.flush_logs()

        deadline = time.monotonic() + max(0.1, float(timeout))
        for t in self._threads:
            remaining = max(0.05, deadline - time.monotonic())
            if t.is_alive():
                t.join(timeout=remaining)
        self._threads = []

    # ------------------------------------------------------------ Heartbeat
    def _get_saved_sequences(self) -> list[dict[str, Any]]:
        if self._saved_sequences_provider is None:
            return []
        try:
            raw = self._saved_sequences_provider()
            return copy.deepcopy(raw) if isinstance(raw, list) else []
        except Exception:
            logger.exception("Failed to read saved sequences for heartbeat")
            return []

    def _publish_heartbeat(self) -> None:
        active_cmd = self.active_command_id
        status = "busy" if active_cmd else "online"
        saved_sequences = self._get_saved_sequences()

        try:
            if self._store is not None:
                self._store.upsert_agent_heartbeat(
                    self.device_id,
                    status=status,
                    agent_version=self._agent_version,
                    saved_sequences=saved_sequences,
                    capabilities=self._capabilities,
                    current_command_id=active_cmd,
                    active_command_id=active_cmd,
                )
                return

            now_ms = self._now_ms()
            doc = {
                "device_id": self.device_id,
                "status": status,
                "last_seen_ms": now_ms,
                "last_heartbeat_ms": now_ms,
                "agent_version": self._agent_version,
                "saved_sequences": saved_sequences,
                "capabilities": copy.deepcopy(self._capabilities),
                "current_command_id": active_cmd,
                "active_command_id": active_cmd,
            }
            self._firestore_client.collection(self._agents_collection).document(self.device_id).set(
                doc, merge=True
            )
            if os.environ.get("GELP_FIRESTORE_V2_SYNC", "1").strip() != "0":
                try:
                    from google.cloud import firestore as gc_firestore

                    if isinstance(self._firestore_client, gc_firestore.Client):
                        from gelp.cloud.firestore.schema import (
                            DEFAULT_DEVICE_ID,
                            update_live_status,
                        )

                        canonical_id = (
                            os.environ.get("GELP_DEVICE_ID", DEFAULT_DEVICE_ID).strip()
                            or DEFAULT_DEVICE_ID
                        )
                        update_live_status(
                            self._firestore_client,
                            {
                                "online": True,
                                "state": status,
                                "last_heartbeat_ms": now_ms,
                                "active_command_id": active_cmd,
                                "hardware_id": self.device_id,
                            },
                            device_id=canonical_id,
                        )
                except Exception:
                    logger.debug(
                        "Skipped devices/%s live status mirror", self.device_id, exc_info=True
                    )
        except Exception:
            logger.exception("Failed to publish heartbeat for device '%s'", self.device_id)

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.wait(self._heartbeat_interval_s):
            self._publish_heartbeat()

    # -------------------------------------------------- Queued command stream
    def _on_queued_commands(self, queued_commands: list[dict[str, Any]]) -> None:
        if self._stop_event.is_set():
            return
        for cmd in queued_commands:
            cmd_id = cmd.get("command_id")
            if isinstance(cmd_id, str) and cmd_id:
                self._candidate_queue.put(cmd_id)

    def _attach_queued_listener(self) -> bool:
        try:
            if self._store is not None:
                unsub = self._store.subscribe_queued_commands(
                    self.device_id, self._on_queued_commands
                )
            else:
                query = self._build_firestore_queued_query()

                def _on_snapshot(doc_snaps, _changes, _read_time):
                    queued = []
                    for snap in doc_snaps:
                        if snap.exists:
                            data = snap.to_dict() or {}
                            data.setdefault("command_id", snap.id)
                            if (
                                data.get("status") == "queued"
                                and data.get("device_id") == self.device_id
                            ):
                                queued.append(copy.deepcopy(data))
                    queued.sort(key=lambda item: int(item.get("created_at_ms") or 0))
                    self._on_queued_commands(queued)

                watch = query.on_snapshot(_on_snapshot)
                unsub = watch.unsubscribe

            with self._state_lock:
                self._queued_unsubscribe = unsub
                self._snapshot_healthy = True
            return True
        except Exception as exc:
            logger.warning(
                "on_snapshot subscription failed for '%s' (%s); falling back to fast polling",
                self.device_id,
                exc,
            )
            with self._state_lock:
                self._snapshot_healthy = False
            return False

    def _build_firestore_queued_query(self) -> Any:
        col = self._firestore_client.collection(self._commands_collection)
        try:
            from google.cloud.firestore_v1.base_query import FieldFilter

            return col.where(filter=FieldFilter("device_id", "==", self.device_id)).where(
                filter=FieldFilter("status", "==", "queued")
            )
        except Exception:
            return col.where("device_id", "==", self.device_id).where("status", "==", "queued")

    def _list_queued_commands(self) -> list[dict[str, Any]]:
        if self._store is not None:
            return self._store.list_queued_commands(self.device_id)

        query = self._build_firestore_queued_query()
        items = []
        for snap in query.stream():
            data = snap.to_dict() or {}
            data.setdefault("command_id", snap.id)
            if data.get("status") == "queued" and data.get("device_id") == self.device_id:
                items.append(copy.deepcopy(data))
        items.sort(key=lambda item: int(item.get("created_at_ms") or 0))
        return items

    def _fallback_poll_loop(self) -> None:
        backoff_s = 1.0
        next_reconnect_at = time.monotonic() + backoff_s
        while not self._stop_event.wait(self._poll_interval_s):
            if self.active_command_id is not None:
                continue

            healthy = self._snapshot_healthy
            if not healthy:
                try:
                    queued = self._list_queued_commands()
                    if queued:
                        self._on_queued_commands(queued)
                except Exception:
                    logger.exception("Fast polling fallback failed for '%s'", self.device_id)

                now_mono = time.monotonic()
                if now_mono >= next_reconnect_at:
                    if self._attach_queued_listener():
                        backoff_s = 1.0
                    else:
                        backoff_s = min(30.0, backoff_s * 2.0)
                    next_reconnect_at = now_mono + backoff_s

    # ---------------------------------------------------------- Atomic claim
    def claim_command(self, command_id: str) -> dict[str, Any] | None:
        """Atomically claim a 'queued' command for this device."""
        if not command_id:
            return None

        if self._store is not None:
            return self._store.claim_command(command_id, self.device_id, claimed_by=self.device_id)

        now_ms = self._now_ms()
        doc_ref = self._firestore_client.collection(self._commands_collection).document(command_id)
        try:
            from google.cloud import firestore as gc_firestore

            @gc_firestore.transactional
            def _claim_in_tx(transaction, ref):
                snap = ref.get(transaction=transaction)
                if not snap.exists:
                    return None
                data = snap.to_dict() or {}
                data.setdefault("command_id", snap.id)
                if (
                    data.get("status") != "queued"
                    or data.get("device_id") != self.device_id
                    or not isinstance(data.get("origin_session_id"), str)
                    or not data.get("origin_session_id", "").strip()
                ):
                    return None
                data["status"] = "claimed"
                data["claimed_by"] = self.device_id
                data["claimed_at_ms"] = now_ms
                data["updated_at_ms"] = now_ms
                logs = list(data.get("logs") or [])
                logs.append(
                    {
                        "timestamp_ms": now_ms,
                        "level": "info",
                        "message": f"Claimed by device agent '{self.device_id}'",
                    }
                )
                data["logs"] = logs[-MAX_COMMAND_LOGS:]
                transaction.set(ref, data)
                return copy.deepcopy(data)

            tx = self._firestore_client.transaction()
            return _claim_in_tx(tx, doc_ref)
        except ImportError:
            snap = doc_ref.get()
            if not snap.exists:
                return None
            data = snap.to_dict() or {}
            data.setdefault("command_id", snap.id)
            if (
                data.get("status") != "queued"
                or data.get("device_id") != self.device_id
                or not isinstance(data.get("origin_session_id"), str)
                or not data.get("origin_session_id", "").strip()
            ):
                return None
            data["status"] = "claimed"
            data["claimed_by"] = self.device_id
            data["claimed_at_ms"] = now_ms
            data["updated_at_ms"] = now_ms
            doc_ref.set(data)
            return copy.deepcopy(data)

    # ---------------------------------------------- Progress & batched logs
    def report_progress(
        self,
        step: int,
        total: int,
        phase: str = "",
        message: str | None = None,
        *,
        command_id: str | None = None,
        upload: dict[str, Any] | None = None,
        verification: dict[str, Any] | None = None,
    ) -> None:
        target_id = command_id or self.active_command_id
        if not target_id:
            return

        safe_total = max(0, int(total))
        safe_step = max(0, int(step))
        pct = round((safe_step / safe_total) * 100.0, 1) if safe_total > 0 else 0.0
        pct = max(0.0, min(100.0, pct))
        progress: dict[str, Any] = {
            "current_block": safe_step,
            "total_blocks": safe_total,
            "phase": str(phase or ""),
            "percent": pct,
            "message": str(message) if message is not None else str(phase or ""),
        }
        if isinstance(upload, dict):
            progress["upload"] = copy.deepcopy(upload)
        if isinstance(verification, dict):
            progress["verification"] = copy.deepcopy(verification)
        self._update_command(target_id, progress=progress)

    def report_cloud_progress(
        self,
        *,
        upload: dict[str, Any] | None = None,
        verification: dict[str, Any] | None = None,
        command_id: str | None = None,
    ) -> None:
        target_id = command_id or self.active_command_id
        if not target_id:
            return
        progress: dict[str, Any] = {}
        if isinstance(upload, dict):
            progress["upload"] = copy.deepcopy(upload)
        if isinstance(verification, dict):
            progress["verification"] = copy.deepcopy(verification)
        if progress:
            self._update_command(target_id, progress=progress)

    def append_log(
        self,
        text: str,
        level: str = "info",
        *,
        command_id: str | None = None,
        flush: bool = False,
    ) -> None:
        target_id = command_id or self.active_command_id
        if not target_id:
            return

        entry = {
            "timestamp_ms": self._now_ms(),
            "level": str(level or "info"),
            "message": str(text),
        }
        immediate = flush or level in {"warning", "error"}
        with self._log_lock:
            buf = self._log_buffer.setdefault(target_id, [])
            buf.append(entry)
            if len(buf) >= self._log_batch_size:
                immediate = True

        if immediate:
            self.flush_logs(target_id)

    def flush_logs(self, command_id: str | None = None) -> None:
        with self._log_lock:
            if command_id is not None:
                items = {command_id: self._log_buffer.pop(command_id, [])}
            else:
                items = dict(self._log_buffer)
                self._log_buffer.clear()

        now_mono = time.monotonic()
        for cid, entries in items.items():
            if not entries:
                continue
            self._log_last_flush[cid] = now_mono
            try:
                if self._store is not None:
                    self._store.append_command_log(cid, entries=entries)
                else:
                    doc_ref = self._firestore_client.collection(self._commands_collection).document(
                        cid
                    )
                    snap = doc_ref.get()
                    if snap.exists:
                        data = snap.to_dict() or {}
                        logs = list(data.get("logs") or [])
                        logs.extend(entries)
                        doc_ref.set(
                            {
                                "logs": logs[-MAX_COMMAND_LOGS:],
                                "updated_at_ms": self._now_ms(),
                            },
                            merge=True,
                        )
            except Exception:
                logger.exception("Failed to flush logs for command '%s'", cid)

    def _log_flush_loop(self) -> None:
        while not self._stop_event.wait(self._log_flush_interval_s):
            now_mono = time.monotonic()
            due: list[str] = []
            with self._log_lock:
                for cid, entries in self._log_buffer.items():
                    if not entries:
                        continue
                    last = self._log_last_flush.get(cid, 0.0)
                    if (now_mono - last) >= self._log_flush_interval_s:
                        due.append(cid)
            for cid in due:
                self.flush_logs(cid)

    def _update_command(
        self,
        command_id: str,
        *,
        status: str | None = None,
        progress: dict[str, Any] | None = None,
        error: str | None = None,
        log_message: str | None = None,
        log_level: str = "info",
    ) -> None:
        if self._store is not None:
            self._store.update_command_state(
                command_id,
                status=status,
                progress=progress,
                error=error,
                log_message=log_message,
                log_level=log_level,
            )
            return

        now_ms = self._now_ms()
        doc_ref = self._firestore_client.collection(self._commands_collection).document(command_id)
        snap = doc_ref.get()
        if not snap.exists:
            return
        data = snap.to_dict() or {}
        if status is not None:
            if (
                status == "running"
                and data.get("abort_requested")
                and data.get("status") not in {"completed", "aborted", "failed"}
            ):
                data["status"] = "abort_requested"
            else:
                data["status"] = status
        if isinstance(progress, dict):
            merged = dict(data.get("progress") or {})
            merged.update(copy.deepcopy(progress))
            data["progress"] = merged
        if error is not None:
            data["error"] = str(error)
        if log_message is not None:
            logs = list(data.get("logs") or [])
            logs.append(
                {
                    "timestamp_ms": now_ms,
                    "level": log_level,
                    "message": str(log_message),
                }
            )
            data["logs"] = logs[-MAX_COMMAND_LOGS:]
        data["updated_at_ms"] = now_ms
        doc_ref.set(data)

    # ----------------------------------------------------- Command execution
    def _subscribe_command(
        self,
        command_id: str,
        callback: Callable[[dict[str, Any]], None],
    ) -> Callable[[], None]:
        if self._store is not None:
            return self._store.subscribe(command_id, callback)

        doc_ref = self._firestore_client.collection(self._commands_collection).document(command_id)

        def _on_snapshot(doc_snaps, _changes, _read_time):
            for snap in doc_snaps:
                if snap.exists:
                    data = snap.to_dict() or {}
                    data.setdefault("command_id", snap.id)
                    callback(copy.deepcopy(data))

        watch = doc_ref.on_snapshot(_on_snapshot)
        return watch.unsubscribe

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                command_id = self._candidate_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            if not command_id or self._stop_event.is_set():
                continue

            claimed = self.claim_command(command_id)
            if claimed is None:
                continue

            self._execute_claimed_command(claimed)

    def _execute_claimed_command(self, command: dict[str, Any]) -> None:
        command_id = str(command.get("command_id") or "").strip()
        cmd_device_id = command.get("device_id")
        origin_session_id = command.get("origin_session_id")

        if not command_id:
            logger.error("Refusing to execute claimed command without command_id")
            return
        if cmd_device_id != self.device_id:
            logger.error(
                "Refusing to execute command '%s': device_id '%s' does not match bridge '%s'",
                command_id,
                cmd_device_id,
                self.device_id,
            )
            return
        if not isinstance(origin_session_id, str) or not origin_session_id.strip():
            logger.error(
                "Refusing to execute command '%s': missing origin_session_id",
                command_id,
            )
            try:
                self._update_command(
                    command_id,
                    status="failed",
                    error="Missing origin_session_id",
                    log_message="Execution rejected: missing origin_session_id",
                    log_level="error",
                )
            except Exception:
                logger.exception("Failed to mark invalid command '%s' as failed", command_id)
            return
        origin_session_id = origin_session_id.strip()

        with self._state_lock:
            self._active_command_id = command_id
        self._publish_heartbeat()

        abort_event = threading.Event()
        abort_callback_fired = threading.Event()

        def _on_command_update(snapshot: dict[str, Any]) -> None:
            if snapshot.get("abort_requested") or snapshot.get("status") == "abort_requested":
                abort_event.set()
                if self._on_abort is not None and not abort_callback_fired.is_set():
                    abort_callback_fired.set()
                    try:
                        self._on_abort(copy.deepcopy(snapshot))
                    except Exception:
                        logger.exception("on_abort callback failed for '%s'", command_id)

        unsubscribe_abort = self._subscribe_command(command_id, _on_command_update)
        context = RemoteExecutionContext(
            command_id=command_id,
            origin_session_id=origin_session_id,
            device_id=self.device_id,
            prompt_bridge=self.prompt_bridge,
            abort_event=abort_event,
            _bridge=self,
        )

        try:
            self._update_command(
                command_id,
                status="running",
                log_message=f"Starting remote sequence '{command.get('sequence_name')}'",
            )

            with self.prompt_bridge.remote_execution_scope(
                command_id,
                origin_session_id,
                device_id=self.device_id,
            ):
                if self._on_execute is not None:
                    self._on_execute(copy.deepcopy(command), context)

            self.flush_logs(command_id)
            if abort_event.is_set():
                self._update_command(
                    command_id,
                    status="aborted",
                    log_message="Remote sequence aborted",
                    log_level="warning",
                )
            else:
                total_blocks = len(command.get("blocks") or [])
                self._update_command(
                    command_id,
                    status="completed",
                    progress={
                        "current_block": total_blocks,
                        "total_blocks": total_blocks,
                        "phase": "completed",
                        "percent": 100.0,
                        "message": "Sequence completed",
                    },
                    log_message="Remote sequence completed",
                )
        except Exception as exc:
            self.flush_logs(command_id)
            final_status = "aborted" if abort_event.is_set() else "failed"
            self._update_command(
                command_id,
                status=final_status,
                error=str(exc),
                log_message=f"Remote sequence {final_status}: {exc}",
                log_level="error" if final_status == "failed" else "warning",
            )
        finally:
            try:
                unsubscribe_abort()
            except Exception:
                pass
            with self._state_lock:
                self._active_command_id = None
            self._publish_heartbeat()
