"""Private Eventarc worker for interrupted calibration uploads."""

import re
from datetime import UTC, datetime, timedelta

import numpy as np
from flask import Flask, request
from google.api_core.exceptions import Conflict
from google.cloud import bigquery

from portal.calibrations.analysis import (
    _median_filter_1d,
)
from portal.calibrations.routes import (
    _client,
    _identity,
    _load_configurations,
    _load_verified_measurements,
)
from portal.cloud import clients as cloud
from portal.cloud import firestore_schema as fs_schema
from portal.measurements.elements import resolve_spectral_line
from portal.position_scan.analysis import integrate_spectrum

app = Flask(__name__)


def identify_pattern(measurements, manifest, lower, upper):
    """Match measured pattern/blank pairs in the contiguous prefix to original stages."""
    plan = manifest["chronogram_plan"]
    first = manifest["first_stage_index"]
    last = manifest["last_stage_index"]
    if not (type(first) is int and type(last) is int and 0 <= first <= last < len(plan)):
        raise ValueError("Invalid original stage range")
    if any(
        s.get("role") != ("pattern" if i % 2 == 0 else "blank")
        or not 0 < float(s["duration_s"]) < float("inf")
        for i, s in enumerate(plan[first : last + 1])
    ):
        return None
    acquisitions = {
        (a["configuration_id"], a["timestamp"]): a for a in manifest["verified_acquisitions"]
    }
    previous_stage = first
    points = []
    for frame, measurement in enumerate(measurements, 1):
        timestamp = measurement["timestamp"]
        capture = acquisitions[(measurement["configuration_id"], timestamp)]
        stage = capture["stage_index"]
        if (
            capture["frame_index"] != frame
            or not previous_stage <= stage <= min(last, previous_stage + 1)
            or (frame == 1 and stage != first)
        ):
            return None
        if points and not 0 < timestamp - points[-1]["timestamp"] < 1000 * min(
            float(plan[i]["duration_s"]) for i in {previous_stage, stage}
        ):
            return None
        area = integrate_spectrum(measurement["spectrum"], lower, upper, linear_baseline=True)
        if not np.isfinite(area):
            return None
        points.append(
            dict(
                timestamp=timestamp,
                time_s=(timestamp - measurements[0]["timestamp"]) / 1000,
                auc=area,
                configuration_id=measurement["configuration_id"],
                stage_index=stage,
            )
        )
        previous_stage = stage
    if not points or previous_stage != last:
        return None
    values = _median_filter_1d([p["auc"] for p in points])
    # Estimate the blank noise from the initial measured baseline. Require
    # sustained Mn signal and a measured return to the same blank envelope.
    if len(points) < 15:
        return None
    raw = np.asarray([p["auc"] for p in points])
    initial = raw[:15]
    baseline = float(np.median(initial))
    sigma = max(1e-9, 1.4826 * np.median(np.abs(initial - baseline)))
    y = np.asarray(values)
    times = np.asarray([p["time_s"] for p in points])
    stage_ids = np.asarray([p["stage_index"] for p in points])
    cadence = np.median(np.diff(times))
    if np.any((np.diff(times) > 4 * cadence) & (np.diff(stage_ids) == 0)):
        return None
    # Number each observed rise and subsequent return, starting with the
    # first pattern of this attempt. Transport delay can vary between levels.
    index = first
    result = None
    in_pattern = False
    high_count = blank_count = 0
    for value, observed_stage in zip(y, stage_ids, strict=True):
        if in_pattern:
            blank_count = blank_count + 1 if abs(value - baseline) <= 3 * sigma else 0
            if blank_count >= 3:
                if index + 1 > observed_stage:
                    return None
                result = index
                index += 2
                in_pattern = False
                high_count = blank_count = 0
        else:
            high_count = high_count + 1 if value > baseline + 6 * sigma else 0
            if high_count >= 3:
                if index >= len(plan) or index > observed_stage:
                    return None
                in_pattern = True
                blank_count = 0
    return result


def process_request(key, *, device_doc_id=None):
    fs = _client()
    ref = (
        fs_schema.recovery_requests_collection(fs, device_doc_id).document(key)
        if device_doc_id
        else fs.collection("calibration_recovery_requests").document(key)
    )
    app.logger.info("Calibration recovery %s: reading Firestore request", key)
    snapshot = ref.get()
    if not snapshot.exists:
        raise LookupError("Missing recovery manifest")
    manifest = snapshot.to_dict()
    if manifest.get("protocol_version") != 2:
        # Legacy events carry a different meaning for the result index.
        return
    if manifest.get("result_ready") is True:
        return
    if manifest.get("request_id") != key or manifest.get("status") != "partial":
        raise ValueError("Invalid interrupted calibration manifest")
    device, run = manifest["device_id"], manifest["sequence_run_id"]
    use_v2 = fs_schema.is_v2_client(fs)
    _, allowed = fs_schema.resolve_device_context(fs, device) if use_v2 else (device, {device})
    _identity(device, run, allowed_devices=allowed)
    accepted = manifest["verified_acquisitions"]
    configs = _load_configurations(device, run, manifest["configuration_ids"])
    if not accepted or {a["configuration_id"] for a in accepted} != set(configs):
        raise ValueError("Invalid manifest configuration IDs")
    client = cloud.get_bigquery_client()
    if client is None:
        raise RuntimeError("BigQuery unavailable")
    _, line = resolve_spectral_line(manifest["spectral_line"])
    lower, upper = line["wavelength_min"], line["wavelength_max"]
    app.logger.info("Calibration recovery %s: loading verified spectra from BigQuery", key)
    measurements = _load_verified_measurements(client, configs, accepted, lower, upper)
    completed = identify_pattern(measurements, manifest, lower, upper)
    index = None
    status = "undetermined"
    if completed is not None:
        plan = manifest["chronogram_plan"]
        index = next(
            (i for i in range(completed + 1, len(plan)) if plan[i].get("role") == "pattern"), None
        )
        status = "identified" if index is not None else "no_remaining_pattern"
    table = f"{client.project}.{cloud.BIGQUERY_DATASET}.calibration_recovery_results"
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", table):
        raise ValueError("Invalid BigQuery result table")
    fields = [
        ("request_id", "STRING", key),
        ("device_id", "STRING", device),
        ("sequence_run_id", "STRING", run),
        ("attempt", "INT64", manifest["attempt"]),
        ("status", "STRING", status),
        ("resume_stage_index", "INT64", index),
    ]
    params = [bigquery.ScalarQueryParameter(name, kind, value) for name, kind, value in fields]
    columns = ", ".join(name for name, _, _ in fields)
    values = ", ".join("@" + name for name, _, _ in fields)
    sql = (
        f"INSERT INTO `{table}` ({columns}) SELECT {values} FROM UNNEST([1]) "
        f"WHERE NOT EXISTS (SELECT 1 FROM `{table}` WHERE request_id=@request_id)"
    )
    location = client.get_table(table).location
    # Reuse the same job across duplicated events. Allocate the next generation
    # only after BigQuery has recorded a terminal failure for the previous one.
    generation = 0
    while True:
        job_id = f"calibration_recovery_{key}_{generation}"
        try:
            job = client.query(
                sql,
                job_id=job_id,
                location=location,
                job_config=bigquery.QueryJobConfig(query_parameters=params),
            )
        except Conflict:
            job = client.get_job(job_id, location=location)
            if job.state == "DONE" and job.error_result:
                generation += 1
                continue
        job.result()
        break
    app.logger.info(
        "Calibration recovery %s: BigQuery result confirmed, status=%s stage=%s", key, status, index
    )
    ref.update({"result_ready": True, "expire_at": datetime.now(UTC) + timedelta(days=60)})
    app.logger.info("Calibration recovery %s: Firestore notification published", key)


@app.post("/")
def receive_event():
    if request.headers.get("ce-type") != "google.cloud.firestore.document.v1.created":
        return "", 400
    subject = request.headers.get("ce-subject", "")
    v2_match = re.fullmatch(r"documents/devices/([^/]+)/recovery_requests/([a-f0-9]{64})", subject)
    legacy_match = re.fullmatch(r"documents/calibration_recovery_requests/([a-f0-9]{64})", subject)
    if v2_match:
        device_doc_id, req_key = v2_match[1], v2_match[2]
    elif legacy_match:
        device_doc_id, req_key = None, legacy_match[1]
    else:
        return "", 400
    try:
        process_request(req_key, device_doc_id=device_doc_id)
    except Exception:
        app.logger.exception("Calibration recovery %s: processing or notification failed", req_key)
        # Preserve the original failure response so Eventarc can retry.
        try:
            fs = _client()
            err_ref = (
                fs_schema.recovery_requests_collection(fs, device_doc_id).document(req_key)
                if device_doc_id
                else fs.collection("calibration_recovery_requests").document(req_key)
            )
            err_ref.update({"worker_error": "processing_failed"})
            app.logger.info("Calibration recovery %s: failure notification published", req_key)
        except Exception:
            app.logger.exception(
                "Calibration recovery %s: failure notification could not be published", req_key
            )
        raise
    return "", 204
