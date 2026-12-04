"""Simulated partial calibration recovery workflow (GCP-free demo)."""

import hashlib
import json
import re

from gelp.cloud.firestore.sequence_run import parse_sequence_run_id

PROTOCOL_VERSION = 2


def interrupted_attempt(data):
    """Return the active interrupted calibration attempt, if any."""
    if data.get("status") in {"completed", "abandoned"}:
        return None
    identity = parse_sequence_run_id(data["sequence_run_id"])
    if identity["sequence_name"] != "CALIBRATION_CHRONOGRAM":
        return None
    index = next(
        (
            idx
            for idx, block in enumerate(data.get("blocks", ()))
            if str(block.get("type", "")).casefold() == "chronogram"
        ),
        None,
    )
    if index is None or data.get("next_index") != index:
        return None
    step = data.get("steps", {}).get(str(index), {})
    attempt = step.get("attempts")
    if step.get("completed") or type(attempt) is not int or attempt < 1:
        return None
    captures = [
        item for item in step.get("cloud_spectra", []) if item.get("attempt") == attempt
    ]
    if not captures:
        return None
    plan = data["blocks"][index].get("chronogram_plan")
    if isinstance(plan, str):
        plan = json.loads(plan)
    if not isinstance(plan, list) or not plan or "duration_s" not in plan[0]:
        return None
    run_id = data["sequence_run_id"]
    request_id = hashlib.sha256(
        f"v{PROTOCOL_VERSION}\0{run_id}\0{index}\0{attempt}".encode()
    ).hexdigest()
    return {
        "request_id": request_id,
        "block_index": index,
        "attempt": attempt,
        "protocol_version": PROTOCOL_VERSION,
    }


def select_partial(recovery):
    data = recovery.data
    identity = parse_sequence_run_id(data["sequence_run_id"])
    attempt = interrupted_attempt(data)
    if attempt is None:
        raise ValueError("No interrupted calibration with recorded spectra")
    index = attempt["block_index"]
    plan = data["blocks"][index]["chronogram_plan"]
    if isinstance(plan, str):
        plan = json.loads(plan)
    step = data["steps"][str(index)]
    captures = [
        item
        for item in step["cloud_spectra"]
        if item.get("attempt") == attempt["attempt"]
    ]
    timestamps = set()
    previous_stage = -1
    first_frame = captures[0].get("frame_index")
    if type(first_frame) is not int or first_frame < 1:
        raise ValueError("Missing initial frame number")
    for number, item in enumerate(captures, first_frame):
        stage = item.get("stage_index")
        key = (item.get("configuration_id"), item.get("timestamp"))
        if (
            type(stage) is not int
            or not previous_stage <= stage < len(plan)
            or stage < 0
            or item.get("frame_index") != number
            or not isinstance(key[0], str)
            or not key[0]
            or type(key[1]) is not int
            or key in timestamps
            or type(item.get("point_count")) is not int
            or item["point_count"] < 1
            or not re.fullmatch(r"[a-f0-9]{64}", str(item.get("point_digest", "")))
        ):
            raise ValueError("Ambiguous frame evidence in interrupted calibration")
        previous_stage = stage
        timestamps.add(key)
    return identity, [(index, item) for item in captures], set()


def publish(recovery, client, identity, captures):
    data = recovery.data
    attempt = interrupted_attempt(data)
    index = attempt["block_index"]
    plan = data["blocks"][index]["chronogram_plan"]
    plan = json.loads(plan) if isinstance(plan, str) else plan
    entries = [
        {
            field: item[field]
            for field in ("configuration_id", "timestamp", "frame_index", "stage_index")
        }
        for _, item in captures
    ]
    patterns = [idx for idx, item in enumerate(plan) if item.get("role") == "pattern"]
    observed = {entry["stage_index"] for entry in entries}
    remaining = [idx for idx in patterns[1:] if idx not in observed]
    resume_stage = remaining[0] if remaining else None
    result_status = "identified" if resume_stage is not None else "no_remaining_pattern"

    payload = dict(
        attempt,
        device_id=identity["device_id"],
        sequence_run_id=data["sequence_run_id"],
        status="partial",
        spectral_line="Mn_403.08",
        configuration_ids=sorted({item["configuration_id"] for item in entries}),
        first_stage_index=entries[0]["stage_index"],
        last_stage_index=entries[-1]["stage_index"],
        chronogram_plan=plan,
        verified_acquisitions=entries,
        result_ready=True,
        simulated_status=result_status,
        simulated_resume_stage_index=resume_stage,
    )
    ref = client.collection("calibration_recovery_requests").document(
        attempt["request_id"]
    )
    ref.set(payload)
    data["partial_calibration"] = dict(attempt, status="awaiting_result")
    recovery.save()


def receive(recovery, fs, bq, spectra_table, logger=None):
    data = recovery.data
    attempt = interrupted_attempt(data)
    local = data.get("partial_calibration", {})
    if not attempt or any(local.get(key) != value for key, value in attempt.items()):
        raise ValueError("Stale calibration recovery request")
    ref = fs.collection("calibration_recovery_requests").document(
        attempt["request_id"]
    )
    signal = ref.get().to_dict() or {}
    if signal.get("result_ready") is not True:
        return False

    _, captures, _ = select_partial(recovery)
    plan = data["blocks"][attempt["block_index"]]["chronogram_plan"]
    plan = json.loads(plan) if isinstance(plan, str) else plan
    patterns = [idx for idx, item in enumerate(plan) if item.get("role") == "pattern"]
    observed = {capture["stage_index"] for _, capture in captures}
    status = signal.get("simulated_status", "identified")
    stage = signal.get("simulated_resume_stage_index")

    if status == "identified" and (
        type(stage) is not int or stage not in patterns[1:]
    ):
        status = "no_remaining_pattern" if patterns and patterns[-1] in observed else "undetermined"
        stage = None

    data["partial_calibration"] = dict(
        attempt, status=status, resume_stage_index=stage
    )
    recovery.save()
    return True


def _process_once(recovery, *, logger, watches, wake):
    from gelp.cloud.bigquery.sequence_reconciliation import reconcile
    from gelp.cloud.firestore.device_configuration import get_firestore_client

    attempt = interrupted_attempt(recovery.data)
    request_id = attempt["request_id"]
    local = recovery.data.get("partial_calibration", {})
    if local.get("request_id") != request_id or local.get("status") == "verification_pending":
        logger(f"-> Calibration recovery {request_id}: verifying spectra (simulated cloud)")
        if not reconcile(recovery, logger=logger, partial=True):
            return True
        local = recovery.data["partial_calibration"]
    if local.get("status") in {"identified", "undetermined", "no_remaining_pattern"}:
        return False

    fs = get_firestore_client()
    if request_id not in watches:
        ref = fs.collection("calibration_recovery_requests").document(request_id)
        watches[request_id] = ref.on_snapshot(lambda _snaps, _chg, _t: wake.set())
    if receive(recovery, fs, None, None, logger=logger):
        status = recovery.data["partial_calibration"]["status"]
        stage = recovery.data["partial_calibration"].get("resume_stage_index")
        logger(f"-> Calibration recovery {request_id}: result received ({status}, resume_stage={stage})")
        return False
    return True


MAX_RECOVERY_CHECKS = 3


def process(recovery, *, logger, watches, wake):
    for _ in range(MAX_RECOVERY_CHECKS):
        if not _process_once(recovery, logger=logger, watches=watches, wake=wake):
            return False
    return True
