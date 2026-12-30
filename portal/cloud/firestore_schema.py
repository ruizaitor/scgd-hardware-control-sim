"""Unified Firestore v2 schema helpers rooted at devices/{device_id}/...

All device-scoped data hangs cleanly off ``devices/{device_id}``:
  - devices/{device_id}                     (metadata, hardware_id, optimal_positions, live)
  - devices/{device_id}/configurations/{id} (config snapshots -> BigQuery configuration_id)
  - devices/{device_id}/sequences/{hash}    (analysis sequences + adjustments + wasted flag)
  - devices/{device_id}/recovery_requests/{id}
  - devices/{device_id}/saved_sequences/{id}
  - devices/{device_id}/commands/{id}       (real-time remote schedule commands)
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

from portal.cloud.cache import FIRESTORE_CONFIG_CACHE

DEVICES_COLLECTION = os.environ.get("FIRESTORE_DEVICES_COLLECTION", "devices")
CONFIGURATIONS_SUBCOLLECTION = "configurations"
SEQUENCES_SUBCOLLECTION = "sequences"
RECOVERY_REQUESTS_SUBCOLLECTION = "recovery_requests"
COMMANDS_SUBCOLLECTION = "commands"
SAVED_SEQUENCES_SUBCOLLECTION = "saved_sequences"
PULSE_SUMMARIES_SUBCOLLECTION = "pulse_summaries"


def is_v2_client(fs_client: Any) -> bool:
    """Return True for real Firestore clients (unless explicitly disabled) or when v2 is forced."""
    if fs_client is None:
        return False
    flag = os.environ.get("PORTAL_FIRESTORE_SCHEMA_V2", "").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return False
    if flag in {"1", "true", "yes", "on"}:
        return True
    try:
        from google.cloud import firestore as gc_firestore

        return isinstance(fs_client, gc_firestore.Client)
    except ImportError:
        return False


def sequence_doc_id(sequence_run_id: str) -> str:
    return hashlib.sha256(sequence_run_id.encode("utf-8")).hexdigest()


def device_ref(fs_client: Any, device_id: str) -> Any:
    return fs_client.collection(DEVICES_COLLECTION).document(device_id)


def configurations_collection(fs_client: Any, device_id: str) -> Any:
    return device_ref(fs_client, device_id).collection(CONFIGURATIONS_SUBCOLLECTION)


def sequences_collection(fs_client: Any, device_id: str) -> Any:
    return device_ref(fs_client, device_id).collection(SEQUENCES_SUBCOLLECTION)


def recovery_requests_collection(fs_client: Any, device_id: str) -> Any:
    return device_ref(fs_client, device_id).collection(RECOVERY_REQUESTS_SUBCOLLECTION)


def commands_collection(fs_client: Any, device_id: str) -> Any:
    return device_ref(fs_client, device_id).collection(COMMANDS_SUBCOLLECTION)


def saved_sequences_collection(fs_client: Any, device_id: str) -> Any:
    return device_ref(fs_client, device_id).collection(SAVED_SEQUENCES_SUBCOLLECTION)


def pulse_summaries_collection(fs_client: Any, device_id: str, sequence_run_id: str) -> Any:
    return (
        sequences_collection(fs_client, device_id)
        .document(sequence_doc_id(sequence_run_id))
        .collection(PULSE_SUMMARIES_SUBCOLLECTION)
    )


def list_device_docs(fs_client: Any) -> list[dict[str, Any]]:
    """Return all device documents from ``devices`` (cached with 45s TTL)."""
    cache_key = ("v2_devices_list", id(fs_client), DEVICES_COLLECTION)
    hit, cached = FIRESTORE_CONFIG_CACHE.get(cache_key)
    if hit:
        return [dict(item) for item in cached]
    docs: list[dict[str, Any]] = []
    for snap in fs_client.collection(DEVICES_COLLECTION).stream():
        data = snap.to_dict() or {}
        data["device_id"] = snap.id
        docs.append(data)
    FIRESTORE_CONFIG_CACHE.set(cache_key, [dict(item) for item in docs])
    return docs


def resolve_device_context(fs_client: Any, device_or_hardware_id: str) -> tuple[str, set[str]]:
    """Resolve ``device_id`` or ``hardware_id`` to ``(canonical_device_id, valid_identity_set)``."""
    candidate = str(device_or_hardware_id or "").strip()
    if not candidate:
        return candidate, set()
    cache_key = ("v2_device_ctx", id(fs_client), DEVICES_COLLECTION, candidate)
    hit, cached = FIRESTORE_CONFIG_CACHE.get(cache_key)
    if hit:
        return cached[0], set(cached[1])
    for doc in list_device_docs(fs_client):
        cid = str(doc.get("device_id") or "").strip()
        hid = str(doc.get("hardware_id") or "").strip()
        if candidate == cid or (hid and candidate == hid):
            identities = {cid}
            if hid:
                identities.add(hid)
            FIRESTORE_CONFIG_CACHE.set(cache_key, (cid, tuple(sorted(identities))))
            return cid, identities
    FIRESTORE_CONFIG_CACHE.set(cache_key, (candidate, (candidate,)))
    return candidate, {candidate}


def resolve_device_id(fs_client: Any, device_or_hardware_id: str) -> str:
    canonical_id, _ = resolve_device_context(fs_client, device_or_hardware_id)
    return canonical_id


def device_matches(fs_client: Any, requested_device_id: str, observed_device_id: Any) -> bool:
    """Return True if ``observed_device_id`` matches canonical ID or hardware_id."""
    observed = str(observed_device_id or "").strip()
    if not observed:
        return False
    if observed == str(requested_device_id or "").strip():
        return True
    _, identities = resolve_device_context(fs_client, requested_device_id)
    return observed in identities
