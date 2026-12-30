"""Read the verified analysis sequence index without scanning acquisitions."""

import hashlib
from datetime import UTC, datetime

from google.cloud.firestore_v1.base_query import FieldFilter

from portal.cloud import firestore_schema as fs_schema
from portal.measurements.months import selected_snapshots
from portal.position_scan.acquisitions import POSITION_SCAN_SEQUENCES, _device, _run_start

COLLECTION = "analysis_sequences"
ELIGIBLE_STATUSES = {"verified", "reviewed"}


def registry_id(run_id):
    return hashlib.sha256(run_id.encode("utf-8")).hexdigest()


def _version(snapshot):
    stamp = getattr(snapshot, "update_time", None)
    if stamp is None:
        raise ValueError("Sequence registry version is unavailable")
    if hasattr(stamp, "timestamp_pb"):
        stamp = stamp.timestamp_pb()
        return f"{stamp.seconds}:{stamp.nanos}"
    return stamp.isoformat()


def _record(snapshot, device_id, allowed_devices=None):
    data = snapshot.to_dict() or {}
    run_id = data.get("sequence_run_id")
    allowed = allowed_devices or {device_id}
    started = _run_start(run_id, device_id, allowed_devices=allowed)
    ids = data.get("configuration_ids")
    acquisitions = data.get("verified_acquisitions")
    manifest_in_bq = data.get("manifest_location") == "bigquery"
    acq_count = data.get("acquisition_count")
    verification = data.get("verification")
    status = data.get("status")
    if manifest_in_bq:
        acquisitions = []
    has_manifest = (
        type(acq_count) is int and acq_count > 0
        if manifest_in_bq
        else isinstance(acquisitions, list) and bool(acquisitions)
    )
    if (
        snapshot.id != registry_id(run_id)
        or data.get("device_id") not in allowed
        or data.get("sequence_name") not in POSITION_SCAN_SEQUENCES
        or status not in ELIGIBLE_STATUSES
        or (status == "verified" and verification != "complete_points_sha256")
        or (
            status == "reviewed"
            and not (
                isinstance(verification, dict)
                and verification.get("method") == "manual_historical_review"
            )
        )
        or type(data.get("started_at_ms")) is not int
        or data["started_at_ms"] != started
        or not isinstance(ids, list)
        or not ids
        or any(
            not isinstance(cid, str) or not cid.strip() or cid != cid.strip() or "/" in cid
            for cid in ids
        )
        or len(ids) != len(set(ids))
        or not has_manifest
    ):
        raise ValueError("Invalid or unapproved sequence registry entry")
    pairs = set()
    if isinstance(acquisitions, list) and acquisitions:
        for entry in acquisitions:
            if not isinstance(entry, dict):
                raise ValueError("Invalid verified acquisition")
            cid, timestamp = entry.get("configuration_id"), entry.get("timestamp")
            if cid not in ids or type(timestamp) is not int or not 0 < timestamp < 10**13:
                raise ValueError("Invalid verified acquisition")
            if (cid, timestamp) in pairs:
                raise ValueError("Duplicate verified acquisition")
            pairs.add((cid, timestamp))
    return {
        "sequence_run_id": run_id,
        "sequence_name": data["sequence_name"],
        "device_id": device_id,
        "started_at_ms": started,
        "started_at": datetime.fromtimestamp(started / 1000, UTC).isoformat(),
        "configuration_ids": ids,
        "verified_acquisitions": acquisitions or [],
        "acquisition_count": acq_count if type(acq_count) is int else len(acquisitions or ()),
        "configuration_count": len(ids),
        "status": data["status"],
        "manifest_location": data.get("manifest_location"),
        "registry_version": _version(snapshot),
    }


def list_scans(fs_client, device_id, ranges=None):
    _device(device_id)
    if fs_client is None:
        raise RuntimeError("Firestore client is unavailable")
    use_v2 = fs_schema.is_v2_client(fs_client)
    canonical_id, allowed = (
        fs_schema.resolve_device_context(fs_client, device_id)
        if use_v2
        else (device_id, {device_id})
    )
    query = (
        fs_schema.sequences_collection(fs_client, canonical_id)
        if use_v2
        else fs_client.collection(COLLECTION).where(
            filter=FieldFilter("device_id", "==", device_id)
        )
    )
    results = []
    for snapshot in selected_snapshots(query, ranges):
        try:
            record = _record(
                snapshot, canonical_id if use_v2 else device_id, allowed_devices=allowed
            )
        except (ValueError, TypeError):
            continue
        results.append(
            {
                key: value
                for key, value in record.items()
                if key not in {"configuration_ids", "verified_acquisitions", "registry_version"}
            }
        )
    return sorted(
        results,
        key=lambda record: (record["started_at_ms"], record["sequence_run_id"]),
        reverse=True,
    )


def get_scan(fs_client, device_id, run_id, transaction=None):
    _device(device_id)
    if fs_client is None:
        raise RuntimeError("Firestore client is unavailable")
    use_v2 = fs_schema.is_v2_client(fs_client)
    canonical_id, allowed = (
        fs_schema.resolve_device_context(fs_client, device_id)
        if use_v2
        else (device_id, {device_id})
    )
    _run_start(run_id, device_id, allowed_devices=allowed)
    reference = (
        fs_schema.sequences_collection(fs_client, canonical_id).document(registry_id(run_id))
        if use_v2
        else fs_client.collection(COLLECTION).document(registry_id(run_id))
    )
    snapshot = (
        reference.get(transaction=transaction) if transaction is not None else reference.get()
    )
    if not snapshot.exists:
        raise LookupError("Approved XY_SCAN execution not found for this device")
    try:
        record = _record(snapshot, canonical_id if use_v2 else device_id, allowed_devices=allowed)
    except (ValueError, TypeError) as exc:
        raise LookupError("XY_SCAN execution is invalid or not approved") from exc
    if record["sequence_run_id"] != run_id:
        raise LookupError("XY_SCAN execution does not match its registry entry")
    return record
