"""Simulated atomic invalidation of an analysis entry before a run is repeated."""

from copy import deepcopy
import hashlib

from gelp.cloud.firestore.optimal_positions import COLLECTION_NAME, _portal_document_id
from gelp.cloud.firestore.sequence_run import parse_sequence_run_id


def invalidate_for_resume(run_id, *, client=None):
    """Hide an existing entry in the simulated store; return False if absent."""
    identity = parse_sequence_run_id(run_id)
    if identity["sequence_name"] not in {"XY_SCAN", "CALIBRATION_CHRONOGRAM"}:
        raise ValueError("Unsupported analysis sequence")
    if client is None:
        from gelp.cloud.firestore.device_configuration import get_firestore_client

        client = get_firestore_client()

    ref = client.collection("analysis_sequences").document(
        hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    )
    optimal_ref = (
        client.collection(COLLECTION_NAME).document(
            _portal_document_id(identity["device_id"])
        )
        if identity["sequence_name"] == "XY_SCAN"
        else None
    )

    snapshot = ref.get()
    optimal_snapshot = optimal_ref.get() if optimal_ref is not None else None
    if snapshot.exists:
        data = snapshot.to_dict() or {}
        if data.get("sequence_run_id") != run_id or data.get("device_id") != identity["device_id"]:
            raise ValueError("Analysis registry identity does not match this execution")

    updates = None
    if optimal_snapshot is not None and optimal_snapshot.exists:
        data = optimal_snapshot.to_dict() or {}
        if data.get("device_id") != identity["device_id"] or data.get("record_type") != "optimal_positions":
            raise ValueError("Optimal-position registry identity does not match this device")
        histories = data.get("optimal_positions")
        if not isinstance(histories, dict) or any(not isinstance(v, list) for v in histories.values()):
            raise ValueError("Invalid optimal-position history; cannot invalidate safely")
        histories = deepcopy(histories)
        changed = False
        for history in histories.values():
            for entry in history:
                if not isinstance(entry, dict):
                    raise ValueError("Invalid optimal-position entry")
                if entry.get("sequence_run_id") == run_id:
                    entry["stale"] = True
                    changed = True
        if changed:
            updates = histories

    if updates is not None and optimal_ref is not None:
        optimal_ref.update({"optimal_positions": updates})
    if not snapshot.exists:
        return bool(updates)
    ref.set({"status": "invalidated_for_resume"}, merge=True)
    return True
