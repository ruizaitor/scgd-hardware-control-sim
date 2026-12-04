"""Simulated BigQuery reconciliation and cloud verification (GCP-free demo)."""

from __future__ import annotations

from collections import Counter
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import threading
import uuid

from gelp.cloud.bigquery.measurements import get_bigquery_client, table_path
from gelp.cloud.firestore.device_configuration import get_firestore_client
from gelp.cloud.firestore.sequence_run import parse_sequence_run_id

REGISTRY_COLLECTION = "analysis_sequences"
SUPPORTED_SEQUENCES = frozenset({"XY_SCAN", "TUNNING", "CALIBRATION_CHRONOGRAM"})
_preverified = {}
_preverified_lock = threading.Lock()


def _capture_fingerprint(captures):
    return tuple(
        (
            index,
            c.get("configuration_id"),
            c.get("timestamp"),
            c.get("measurement_id"),
            c.get("point_count"),
            c.get("point_digest"),
        )
        for index, c in captures
    )


def register_preverification(run_id):
    token = uuid.uuid4().hex
    with _preverified_lock:
        _preverified[run_id] = (token, None)
    return token


def preverify_xy_scan(
    data, *, token=None, fs_client=None, bq_client=None, table=None, logger=None, progress=None
):
    """Simulate XY_SCAN cloud preverification before hardware shutdown."""
    try:
        snapshot = dict(data, status="completed")

        class _Snap:
            def __init__(self, payload):
                self.data = payload

        identity, captures, missing = _select_captures(_Snap(snapshot))
        if identity["sequence_name"] != "XY_SCAN" or missing or not captures:
            return False
        if progress:
            progress(len(captures), len(captures))
        fingerprint = _capture_fingerprint(captures)
        with _preverified_lock:
            current = _preverified.get(data["sequence_run_id"])
            if current is None or current[0] == token:
                _preverified[data["sequence_run_id"]] = (token, fingerprint)
        if logger:
            logger(
                f"-> XY_SCAN preverified {len(captures)} spectra in simulated cloud"
            )
        return True
    except Exception as exc:
        if logger:
            logger(f"-> XY_SCAN pre-shutdown cloud verification deferred: {exc}")
        return False


def spectrum_digest(points):
    normalized = []
    for wavelength, intensity in points:
        pair = (float(wavelength), float(intensity))
        if not all(math.isfinite(v) for v in pair):
            raise ValueError("Spectrum contains a non-finite point")
        normalized.append(pair)
    if not normalized:
        raise ValueError("Spectrum has no points")
    digest = hashlib.sha256()
    for wavelength, intensity in sorted(normalized):
        digest.update(struct.pack("!dd", wavelength or 0.0, intensity or 0.0))
    return len(normalized), digest.hexdigest()


def read_spectrum(path):
    with Path(path).open(newline="", encoding="utf-8") as stream:
        reader = csv.reader(stream)
        if next(reader, None) != ["0", "1"]:
            raise ValueError("Unexpected spectrum CSV header")
        points = []
        for row in reader:
            if len(row) != 2:
                raise ValueError("Invalid spectrum CSV row")
            points.append((float(row[0]), float(row[1])))
    spectrum_digest(points)
    return points


def consecutive_frame_ranges(indexes):
    """Return inclusive ranges for known, one-based missing frame indexes."""
    values = sorted(indexes)
    if any(type(value) is not int or value < 1 for value in values) or len(values) != len(
        set(values)
    ):
        raise ValueError("Invalid or duplicate missing frame indexes")
    ranges = []
    for value in values:
        if ranges and value == ranges[-1][1] + 1:
            ranges[-1][1] = value
        else:
            ranges.append([value, value])
    return ranges


def _pending(recovery, affected, message, resume_steps=(), verified_steps=()):
    recovery.data["cloud_reconciliation"] = {
        "status": "pending",
        "affected_steps": sorted(affected),
        "resume_steps": sorted(resume_steps),
        "verified_steps": sorted(verified_steps),
        "message": message,
    }
    recovery.save()
    return False


def _is_dark(block):
    role = str(block.get("measurement_role") or "").strip().casefold()
    if role:
        return role in {
            "dark",
            "dark-reference",
            "dark_reference",
            "referencia-oscura",
            "referencia_oscura",
        }
    name = str(block.get("name") or "").casefold()
    return any(token in name for token in ("dark", "oscura", "oscuro"))


def _select_captures(recovery):
    data = recovery.data
    identity = parse_sequence_run_id(data["sequence_run_id"])
    if identity["sequence_name"] not in SUPPORTED_SEQUENCES:
        raise ValueError("Unsupported analysis sequence")
    blocks = data["blocks"]
    if data.get("status") != "completed" or data.get("next_index") != len(blocks):
        raise ValueError("Sequence is not complete")
    captures, seen, missing = [], set(), set()
    chronogram_count = 0
    for index, block in enumerate(blocks):
        step = data.get("steps", {}).get(str(index), {})
        if not step.get("completed"):
            missing.add(index)
            continue
        block_type = str(block.get("type", "")).casefold()
        is_chronogram = (
            identity["sequence_name"] == "CALIBRATION_CHRONOGRAM"
            and block_type == "chronogram"
        )
        if (block_type != "measurement" and not is_chronogram) or _is_dark(block):
            continue
        repetitions = max(1, int(block.get("repetitions") or 1))
        timed = False
        if is_chronogram:
            chronogram_count += 1
            plan = block.get("chronogram_plan")
            if isinstance(plan, str):
                plan = json.loads(plan)
            if (
                not isinstance(plan, list)
                or not plan
                or any(not isinstance(stage, dict) for stage in plan)
            ):
                raise ValueError("Invalid chronogram plan")
            timed = "duration_s" in plan[0]
            if timed:
                if any(
                    not isinstance(stage.get("duration_s"), (int, float))
                    or not math.isfinite(stage["duration_s"])
                    or stage["duration_s"] <= 0
                    for stage in plan
                ):
                    raise ValueError("Invalid chronogram durations")
                counts = step.get("timed_stage_counts")
                if (
                    not isinstance(counts, list)
                    or len(counts) != len(plan)
                    or any(type(count) is not int or count < 1 for count in counts)
                ):
                    raise ValueError("Timed chronogram stage evidence is incomplete")
                repetitions = sum(counts)
            elif (
                any(
                    type(stage.get("frames")) is not int or stage["frames"] < 1
                    for stage in plan
                )
                or sum(stage["frames"] for stage in plan) != repetitions
            ):
                raise ValueError("Chronogram stage frames do not match repetitions")
        current_attempt = step.get("attempts")
        items = [
            item
            for item in step.get("cloud_spectra", [])
            if isinstance(item, dict) and item.get("attempt") == current_attempt
        ]
        if timed and data.get("segment_starts"):
            from gelp.workflows.calibration_continuation import accepted_segment_frames

            items = accepted_segment_frames(step, data["segment_starts"])
        if len(items) < repetitions:
            missing.add(index)
            continue
        if timed:
            if len(items) != repetitions or Counter(
                item.get("stage_index") for item in items
            ) != Counter(dict(enumerate(counts))):
                raise ValueError(
                    "Timed chronogram stage assignments do not match recorded counts"
                )
        for capture in items[-repetitions:]:
            if not isinstance(capture, dict):
                missing.add(index)
                continue
            cid, ts = capture.get("configuration_id"), capture.get("timestamp")
            point_count, digest = capture.get("point_count"), capture.get("point_digest")
            if (
                not isinstance(cid, str)
                or not cid
                or type(ts) is not int
                or ts < 1_000_000_000_000
                or ts > 9_999_999_999_999
                or type(point_count) is not int
                or point_count <= 0
                or not isinstance(digest, str)
                or len(digest) != 64
            ):
                missing.add(index)
                continue
            key = (cid, ts)
            if key in seen:
                raise ValueError("Two selected spectra share a configuration and timestamp")
            seen.add(key)
            captures.append((index, capture))
    if identity["sequence_name"] == "CALIBRATION_CHRONOGRAM" and not chronogram_count:
        raise ValueError("Calibration has no completed chronogram block")
    return identity, captures, missing


def _query_points(client, table, captures):
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", table):
        raise ValueError("Invalid BigQuery table")
    if not captures:
        return {}
    store = getattr(client, "_store", None)
    if store is None:
        return {}
    with store.lock:
        table_rows = store.bq_points.get(table, {})
        return {
            (item["configuration_id"], item["timestamp"]): list(
                table_rows.get((item["configuration_id"], item["timestamp"]), [])
            )
            for _, item in captures
            if (item["configuration_id"], item["timestamp"]) in table_rows
        }


def reconcile(
    recovery,
    *,
    fs_client=None,
    bq_client=None,
    table=None,
    logger=None,
    progress=None,
    partial=False,
):
    """Simulate cloud upload verification and registry publication cleanly."""
    logger = logger or (lambda _message: None)
    try:
        fs_client = fs_client or get_firestore_client()
        bq_client = bq_client or get_bigquery_client()
        table = table or table_path(bq_client)

        if partial:
            from gelp.cloud.bigquery.partial_calibration import publish, select_partial

            identity, captures, _ = select_partial(recovery)
            if progress:
                progress(len(captures), len(captures))
            publish(recovery, fs_client, identity, captures)
            logger(
                f"-> {identity['sequence_name']} partial calibration verified in simulated cloud"
            )
            return True

        identity, captures, missing_steps = _select_captures(recovery)
        if missing_steps:
            return _pending(
                recovery,
                missing_steps,
                "Capture evidence is incomplete; manual review is required before recovery.",
            )

        with _preverified_lock:
            _preverified.pop(recovery.data["sequence_run_id"], None)

        total = len(captures)
        verified_steps = sorted({index for index, _ in captures})
        if progress:
            progress(total, total)

        accepted = []
        available_ids = sorted({item["configuration_id"] for _, item in captures})
        for index, item in captures:
            entry = {
                "step_index": index,
                "configuration_id": item["configuration_id"],
                "timestamp": item["timestamp"],
            }
            if "stage_index" in item:
                entry["stage_index"] = item["stage_index"]
            accepted.append(entry)

        run_id = recovery.data["sequence_run_id"]
        fs_client.collection(REGISTRY_COLLECTION).document(
            hashlib.sha256(run_id.encode("utf-8")).hexdigest()
        ).set(
            {
                "sequence_run_id": run_id,
                "device_id": identity["device_id"],
                "sequence_name": identity["sequence_name"],
                "configuration_ids": available_ids,
                "status": "verified",
                "verified_acquisitions": accepted,
            }
        )
        recovery.data["cloud_reconciliation"] = {
            "status": "verified",
            "affected_steps": [],
            "resume_steps": [],
            "verified_steps": verified_steps,
            "message": "All spectra uploaded and verified (simulated cloud).",
        }
        recovery.save()
        logger(
            f"-> {identity['sequence_name']} complete: all spectra uploaded and verified (simulated cloud)"
        )
        return True
    except Exception as exc:
        logger(f"-> Cloud reconciliation failed (simulated): {exc}")
        return _pending(
            recovery,
            set(),
            f"Cloud verification pending: {exc}",
        )
