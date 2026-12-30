"""Bounded, session-scoped retrieval of approved complete spectra."""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import threading
from urllib.parse import quote

import numpy as np
from flask import Blueprint, current_app, jsonify, request, session
from google.cloud import bigquery
from google.cloud.firestore_v1.base_query import FieldFilter
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from portal.auth import current_session_info
from portal.cloud import clients as cloud
from portal.cloud import firestore_schema as fs_schema
from portal.cloud.cache import TTLCache
from portal.experimental import routes as registry
from portal.position_scan.analysis import integrate_spectrum

bp = Blueprint("spectral_blocks", __name__)
# Keep each Cloud Run response bounded by points, while using larger pages for
# the common 2048-point spectra. Fetch BigQuery's underlying pages in smaller
# batches to avoid retaining eight unusually large spectra at once.
PAGE_SPECTRA = 128
BQ_PAGE_SPECTRA = 128
TOKEN_SECONDS = 3600
MAX_POINTS_PER_SPECTRUM = 65536
MAX_RESPONSE_POINTS = 262144
MAX_BAND_AREA_RANGES = 32
_PAGE_SLOTS = threading.BoundedSemaphore(4)
_BAND_AREAS_CACHE = TTLCache(ttl_seconds=300.0, max_entries=32)


def _authorize(mutating=False):
    info = current_session_info()
    if not info.get("authenticated"):
        return jsonify(error="Authentication required"), 401
    csrf = session.get("csrf_token")
    if not isinstance(csrf, str) or not csrf:
        return jsonify(error="Session unavailable; sign in again"), 401
    if mutating:
        supplied = request.headers.get("X-CSRF-Token", "")
        if not hmac.compare_digest(csrf, supplied):
            return jsonify(error="Invalid CSRF token"), 403
    return None


def _session_key():
    return hashlib.sha256(session["csrf_token"].encode()).hexdigest()


def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="spectral-blocks-v2")


def _parameters():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise ValueError("JSON object required")
    return payload


def _acquisition_filter(client, record, accepted):
    configuration_ids = sorted({item["configuration_id"] for item in accepted})
    if record.get("manifest_location") == "bigquery":
        source = cloud.sequence_manifest_source(client)
        params = [
            bigquery.ScalarQueryParameter("sequence_run_id", "STRING", record["sequence_run_id"]),
            bigquery.ArrayQueryParameter("configuration_ids", "STRING", configuration_ids),
        ]
    else:
        source = "UNNEST(@accepted)"
        params = registry._accepted_params(configuration_ids, accepted)
    predicate = f"""EXISTS (SELECT 1 FROM {source} AS entry
        WHERE entry.configuration_id = source.configuration_id
          AND entry.timestamp = source.timestamp)"""
    return predicate, params


def _start_job(client, record, accepted):
    table = cloud._measurements_table_id(client)
    if not re.fullmatch(r"`[A-Za-z0-9_.:-]+`", table):
        raise ValueError("Invalid measurement table")
    predicate, params = _acquisition_filter(client, record, accepted)
    sql = f"""SELECT
            source.timestamp,
            source.configuration_id,
            source.wavelengths,
            source.intensities
        FROM {table} AS source
        WHERE source.configuration_id IN UNNEST(@configuration_ids)
          AND {predicate}
        ORDER BY source.timestamp, source.configuration_id"""
    config = bigquery.QueryJobConfig(query_parameters=params)
    return client.query(sql, job_config=config)


def _record(device, run):
    return registry._get_registered(device, run, registry.SOURCE_SEQUENCES)


def _ordered(
    record,
    integration_time=None,
    configurations=None,
    reference_configuration_id=None,
    match_position=False,
):
    if type(match_position) is not bool:
        raise ValueError("match_position must be boolean")
    if reference_configuration_id is not None and (
        not isinstance(reference_configuration_id, str) or not reference_configuration_id
    ):
        raise ValueError("reference_configuration_id must be a non-empty string")
    if match_position and reference_configuration_id is None:
        raise ValueError("match_position requires reference_configuration_id")
    allowed = set(record["configuration_ids"])
    if reference_configuration_id is not None:
        if reference_configuration_id not in allowed or reference_configuration_id not in (
            configurations or {}
        ):
            raise ValueError("Reference configuration does not belong to this execution")
        # Share precisely the same spectrometer/time/XYZ semantics as the
        # chronogram endpoint. Blank configurations remain eligible even if
        # they do not have dark correction enabled.
        from portal.devices.routes import _matching_chronogram_configurations

        candidates = [
            {**config, "configuration_id": cid}
            for cid, config in (configurations or {}).items()
            if cid in allowed
        ]
        matched = _matching_chronogram_configurations(
            candidates,
            reference_configuration_id,
            match_position=match_position,
            require_dark=False,
        )
        allowed &= {c["configuration_id"] for c in matched}
    if integration_time is not None:
        if isinstance(integration_time, bool):
            raise ValueError("integration_time_ms must be positive")
        try:
            time = float(integration_time)
        except (ValueError, TypeError) as exc:
            raise ValueError("integration_time_ms must be positive") from exc
        if not math.isfinite(time) or time <= 0:
            raise ValueError("integration_time_ms must be positive")
        allowed &= {
            cid
            for cid, config in (configurations or {}).items()
            if isinstance(config.get("integration_time_ms"), (int, float))
            and not isinstance(config.get("integration_time_ms"), bool)
            and math.isclose(float(config["integration_time_ms"]), time, rel_tol=0, abs_tol=1e-9)
        }
    if not allowed:
        return []
    entries = record.get("verified_acquisitions") or []
    if record.get("manifest_location") == "bigquery":
        expected_count = (
            record.get("acquisition_count") if allowed == set(record["configuration_ids"]) else None
        )
        entries = cloud.load_sequence_manifest(
            cloud.get_bigquery_client(),
            record["sequence_run_id"],
            allowed,
            expected_count=expected_count,
        )
    return sorted(
        (entry for entry in entries if entry["configuration_id"] in allowed),
        key=lambda entry: (entry["timestamp"], entry["configuration_id"]),
    )


@bp.get("/api/spectral-blocks/available-periods")
def available_periods():
    auth = _authorize()
    if auth:
        return auth
    try:
        device = request.args.get("device_id", "").strip()
        kind = request.args.get("kind")
        registry._validate_device_id(device)
        if kind not in {"sample", "position"}:
            raise ValueError("Invalid execution type")
        fs = registry._client()
        use_v2 = fs_schema.is_v2_client(fs)
        canonical_id, allowed = (
            fs_schema.resolve_device_context(fs, device) if use_v2 else (device, {device})
        )
        query = (
            fs_schema.sequences_collection(fs, canonical_id)
            if use_v2
            else fs.collection("analysis_sequences").where(
                filter=FieldFilter("device_id", "==", device)
            )
        )
        starts = set()
        for snapshot in query.stream():
            try:
                if kind == "position":
                    from portal.position_scan.registry import _record

                    record = _record(
                        snapshot, canonical_id if use_v2 else device, allowed_devices=allowed
                    )
                else:
                    record = registry._registry_record(
                        snapshot,
                        canonical_id if use_v2 else device,
                        registry.ALLOWED_SAMPLE_SEQUENCES,
                        allowed_devices=allowed,
                    )
                starts.add(record["started_at_ms"])
            except (TypeError, ValueError):
                continue
        if kind == "sample":
            configs = (
                fs_schema.configurations_collection(fs, canonical_id)
                if use_v2
                else fs.collection(cloud.FIRESTORE_COLLECTION).where(
                    filter=FieldFilter("device_id", "==", device)
                )
            )
            cfg_stream = (
                configs.select(["device_id", "sequence_run_id", "metadata"])
                if hasattr(configs, "select")
                else configs
            )
            for doc in cfg_stream.stream():
                data = doc.to_dict() or {}
                metadata = data.get("metadata") or {}
                if (
                    data.get("device_id") not in allowed
                    or not isinstance(metadata, dict)
                    or metadata.get("measurement_type") not in {None, "", "chronogram"}
                ):
                    continue
                try:
                    _, started = registry._parse_run_identity(
                        device,
                        data.get("sequence_run_id"),
                        registry.ALLOWED_SAMPLE_SEQUENCES,
                        allowed_devices=allowed,
                    )
                    starts.add(started)
                except (TypeError, ValueError):
                    continue
        return jsonify(starts=sorted(starts))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except Exception:
        current_app.logger.exception("Execution period discovery failed")
        return jsonify(error="Execution periods unavailable"), 503


@bp.get("/api/spectral-blocks/sample-runs")
def sample_runs():
    auth = _authorize()
    if auth:
        return auth
    try:
        device = request.args.get("device_id", "").strip()
        registry._validate_device_id(device)
        fs = registry._client()
        use_v2 = fs_schema.is_v2_client(fs)
        canonical_id, allowed = (
            fs_schema.resolve_device_context(fs, device) if use_v2 else (device, {device})
        )
        query = (
            fs_schema.sequences_collection(fs, canonical_id)
            if use_v2
            else fs.collection("analysis_sequences").where(
                filter=FieldFilter("device_id", "==", device)
            )
        )
        start = request.args.get("start_ms")
        end = request.args.get("end_ms")
        if start is not None or end is not None:
            if (
                start is None
                or end is None
                or not start.isdigit()
                or not end.isdigit()
                or int(start) >= int(end)
            ):
                raise ValueError("start_ms and end_ms must define a valid half-open interval")
            query = query.where(filter=FieldFilter("started_at_ms", ">=", int(start)))
            query = query.where(filter=FieldFilter("started_at_ms", "<", int(end)))
        approved = []
        for snapshot in query.stream():
            try:
                approved.append(
                    registry._registry_record(
                        snapshot,
                        canonical_id if use_v2 else device,
                        registry.ALLOWED_SAMPLE_SEQUENCES,
                        allowed_devices=allowed,
                    )
                )
            except (ValueError, TypeError):
                continue
        # Batch all configuration lookups; validate ownership for every run.
        ids = sorted({cid for rec in approved for cid in rec["configuration_ids"]})
        docs = {}
        collection = (
            fs_schema.configurations_collection(fs, canonical_id)
            if use_v2
            else fs.collection(cloud.FIRESTORE_COLLECTION)
        )
        for offset in range(0, len(ids), 200):
            refs = [collection.document(cid) for cid in ids[offset : offset + 200]]
            for doc in fs.get_all(refs):
                if doc.exists:
                    docs[doc.id] = doc.to_dict() or {}
        records = []
        for rec in approved:
            configs = [docs.get(cid) for cid in rec["configuration_ids"]]
            if any(
                not isinstance(c, dict)
                or c.get("device_id") not in allowed
                or c.get("sequence_run_id") != rec["sequence_run_id"]
                for c in configs
            ):
                continue
            times = sorted(
                {
                    float(c["integration_time_ms"])
                    for c in configs
                    if isinstance(c.get("integration_time_ms"), (int, float))
                    and math.isfinite(c["integration_time_ms"])
                    and c["integration_time_ms"] > 0
                }
            )
            records.append(
                {
                    "sequence_run_id": rec["sequence_run_id"],
                    "started_at_ms": rec["started_at_ms"],
                    "status": rec["status"],
                    "completeness": rec["completeness"],
                    "registry_version": rec["registry_version"],
                    "acquisition_count": rec["acquisition_count"],
                    "integration_times_ms": times,
                }
            )
        # Do not downgrade an approved record with unavailable configs into a
        # provisional record. A repaired manifest can be shown on a later refresh.
        registered_ids = {item["sequence_run_id"] for item in approved}
        configs_query = (
            collection
            if use_v2
            else fs.collection(cloud.FIRESTORE_COLLECTION).where(
                filter=FieldFilter("device_id", "==", device)
            )
        )
        if start is not None and not use_v2:
            if not (10**12 <= int(start) < int(end) < 10**13):
                raise ValueError("Time bounds must be epoch milliseconds")
            prefix = f"{quote(device, safe='')}|SAMPLE_CHRONOGRAM|"
            configs_query = configs_query.where(
                filter=FieldFilter("sequence_run_id", ">=", f"{prefix}{start}|")
            )
            configs_query = configs_query.where(
                filter=FieldFilter("sequence_run_id", "<", f"{prefix}{end}|")
            )
        pending = {}
        cfg_stream = (
            configs_query.select(
                [
                    "device_id",
                    "sequence_run_id",
                    "metadata",
                    "integration_time_ms",
                    "dark_correction",
                ]
            )
            if hasattr(configs_query, "select")
            else configs_query
        )
        for doc in cfg_stream.stream():
            config = doc.to_dict() or {}
            run_id = config.get("sequence_run_id")
            meta = config.get("metadata") or {}
            if (
                config.get("device_id") not in allowed
                or run_id in registered_ids
                or not isinstance(meta, dict)
                or meta.get("measurement_type") not in {None, "", "chronogram"}
                or config.get("dark_correction") is False
            ):
                continue
            try:
                _, started = registry._parse_run_identity(
                    device, run_id, registry.ALLOWED_SAMPLE_SEQUENCES, allowed_devices=allowed
                )
            except (ValueError, TypeError):
                continue
            if start is not None and not (int(start) <= started < int(end)):
                continue
            item = pending.setdefault(
                run_id,
                {
                    "sequence_run_id": run_id,
                    "started_at_ms": started,
                    "status": "pending",
                    "completeness": "unknown",
                    "registry_version": None,
                    "acquisition_count": None,
                    "integration_times_ms": [],
                },
            )
            value = config.get("integration_time_ms")
            if (
                isinstance(value, (int, float))
                and math.isfinite(value)
                and value > 0
                and float(value) not in item["integration_times_ms"]
            ):
                item["integration_times_ms"].append(float(value))
        for item in pending.values():
            item["integration_times_ms"].sort()
        records.extend(pending.values())
        records.sort(key=lambda r: (r["started_at_ms"], r["sequence_run_id"]), reverse=True)
        return jsonify(device_id=device, runs=records)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except Exception:
        current_app.logger.exception("Sample discovery failed")
        return jsonify(error="Sample discovery unavailable"), 503


def _page(client, record, cursor, accepted):
    if not _PAGE_SLOTS.acquire(blocking=False):
        raise _CapacityError("Spectrum service is busy; retry shortly")
    try:
        return _read_page(client, record, cursor, accepted)
    finally:
        _PAGE_SLOTS.release()


class _CapacityError(Exception):
    pass


def _read_page(client, record, cursor, accepted):
    job = client.get_job(cursor["job"], project=cursor["project"], location=cursor.get("location"))
    offset = cursor["offset"]
    # QueryJob.result caches its first response. Prime it without rows only when
    # jumping to a non-zero offset so start_index is sent to BigQuery.
    if offset > 0:
        job.result(max_results=0, page_size=0, timeout=60)
    iterator = job.result(
        start_index=offset, max_results=PAGE_SPECTRA, page_size=BQ_PAGE_SPECTRA, timeout=60
    )
    if int(iterator.total_rows) != len(accepted):
        raise LookupError("Approved acquisition set is incomplete in BigQuery")
    raw_spectra = []
    point_count = 0
    budget_reached = False
    shared_wavelengths = None
    can_share_wavelengths = True
    for row in iterator:
        expected = accepted[offset + len(raw_spectra)]
        if (row["configuration_id"], int(row["timestamp"])) != (
            expected["configuration_id"],
            expected["timestamp"],
        ):
            raise LookupError("Acquisition order or identity changed")
        has_nested = False
        try:
            wls, ints = row["wavelengths"], row["intensities"]
            has_nested = wls is not None and ints is not None
        except (KeyError, TypeError, IndexError):
            wls, ints = None, None
        if has_nested:
            if not wls or len(wls) != len(ints) or len(wls) > MAX_POINTS_PER_SPECTRUM:
                raise LookupError("Spectrum is missing or exceeds safe point limit")
            if raw_spectra and point_count + len(wls) > MAX_RESPONSE_POINTS:
                budget_reached = True
                break
            xs = [float(v) for v in wls]
            ys = [float(v) for v in ints]
            if not (all(math.isfinite(x) for x in xs) and all(math.isfinite(y) for y in ys)):
                raise LookupError("Spectrum has invalid numerical values")
            if shared_wavelengths is None:
                shared_wavelengths = xs
            elif can_share_wavelengths and xs != shared_wavelengths:
                can_share_wavelengths = False
            raw_spectra.append((expected, xs, ys))
            point_count += len(xs)
        else:
            points = row["spectrum"] or []
            if not points or len(points) > MAX_POINTS_PER_SPECTRUM:
                raise LookupError("Spectrum is missing or exceeds safe point limit")
            # Do not split a spectrum across responses. The next cursor points at
            # the unconsumed row, even though it was read as lookahead here.
            if raw_spectra and point_count + len(points) > MAX_RESPONSE_POINTS:
                budget_reached = True
                break
            xs, ys = [], []
            for point in points:
                x, y = float(point["wavelength_nm"]), float(point["intensity"])
                if not math.isfinite(x) or not math.isfinite(y):
                    raise LookupError("Spectrum has invalid numerical values")
                xs.append(x)
                ys.append(y)
            if shared_wavelengths is None:
                shared_wavelengths = xs
            elif can_share_wavelengths and xs != shared_wavelengths:
                can_share_wavelengths = False
            raw_spectra.append((expected, xs, ys))
            point_count += len(xs)
    if not raw_spectra or (
        not budget_reached and len(raw_spectra) != min(PAGE_SPECTRA, len(accepted) - offset)
    ):
        raise LookupError("Incomplete result page")
    use_shared = bool(can_share_wavelengths and shared_wavelengths)
    if use_shared:
        spectra = [{**expected, "intensities": ys} for expected, _xs, ys in raw_spectra]
    else:
        spectra = [
            {**expected, "spectrum": [[x, y] for x, y in zip(xs, ys, strict=False)]}
            for expected, xs, ys in raw_spectra
        ]
    new_offset = offset + len(spectra)
    if _record(cursor["device"], cursor["run"])["registry_version"] != cursor["version"]:
        raise LookupError("Sequence changed while reading; reload")
    # A signed page cursor lets the browser reload an evicted block from this
    # same job without launching another billed BigQuery query. The cursor is
    # still tied to the session, registry version and TOKEN_SECONDS lifetime.
    page_cursor = _serializer().dumps(cursor)
    cursor["offset"] = new_offset
    next_cursor = _serializer().dumps(cursor) if new_offset < len(accepted) else None
    payload = {
        "spectra": spectra,
        "page_cursor": page_cursor,
        "next_cursor": next_cursor,
        "total_spectra": len(accepted),
        "status": record["status"],
        "completeness": record["completeness"],
        "missing_frames": record["missing_frames"],
        "registry_version": record["registry_version"],
    }
    if use_shared:
        payload["shared_wavelengths"] = shared_wavelengths
    response = jsonify(**payload)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/api/spectral-blocks/start")
def start():
    auth = _authorize(True)
    if auth:
        return auth
    try:
        payload = _parameters()
        device, run = payload.get("device_id"), payload.get("sequence_run_id")
        record = _record(device, run)
        configs = registry._load_configurations(device, run, record["configuration_ids"])
        selected_time = payload.get("integration_time_ms")
        reference = payload.get("reference_configuration_id")
        match_position = payload.get("match_position", False)
        accepted = _ordered(record, selected_time, configs, reference, match_position)
        if not accepted:
            raise LookupError("No acquisitions match the selected integration time")
        client = cloud.get_bigquery_client()
        if client is None:
            raise RuntimeError("BigQuery unavailable")
        if not _PAGE_SLOTS.acquire(blocking=False):
            raise _CapacityError("Spectrum service is busy; retry shortly")
        try:
            job = _start_job(client, record, accepted)
            cursor = {
                "device": device,
                "run": run,
                "version": record["registry_version"],
                "integration": selected_time,
                "reference": reference,
                "match_position": match_position,
                "job": job.job_id,
                "project": job.project,
                "location": job.location,
                "offset": 0,
                "session": _session_key(),
            }
            return _read_page(client, record, cursor, accepted)
        finally:
            _PAGE_SLOTS.release()
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except LookupError as exc:
        return jsonify(error=str(exc)), 409
    except _CapacityError as exc:
        return jsonify(error=str(exc)), 429
    except Exception:
        current_app.logger.exception("Spectrum retrieval failed")
        return jsonify(error="Spectrum retrieval unavailable"), 503


@bp.post("/api/spectral-blocks/next")
def next_page():
    auth = _authorize(True)
    if auth:
        return auth
    try:
        cursor = _serializer().loads(_parameters().get("cursor", ""), max_age=TOKEN_SECONDS)
        if not isinstance(cursor, dict) or cursor.get("session") != _session_key():
            raise ValueError("Cursor does not belong to this session")
        if type(cursor.get("offset")) is not int or cursor["offset"] < 0:
            raise ValueError("Invalid cursor offset")
        record = _record(cursor["device"], cursor["run"])
        if record["registry_version"] != cursor["version"]:
            raise LookupError("Sequence changed while reading; reload")
        configs = registry._load_configurations(
            cursor["device"], cursor["run"], record["configuration_ids"]
        )
        accepted = _ordered(
            record,
            cursor.get("integration"),
            configs,
            cursor.get("reference"),
            cursor.get("match_position", False),
        )
        if cursor["offset"] >= len(accepted):
            raise ValueError("Invalid cursor offset")
        client = cloud.get_bigquery_client()
        if client is None:
            raise RuntimeError("BigQuery unavailable")
        return _page(client, record, cursor, accepted)
    except (BadSignature, SignatureExpired, ValueError, KeyError, TypeError):
        return jsonify(error="Invalid or expired cursor"), 400
    except LookupError as exc:
        return jsonify(error=str(exc)), 409
    except _CapacityError as exc:
        return jsonify(error=str(exc)), 429
    except Exception:
        current_app.logger.exception("Spectrum page retrieval failed")
        return jsonify(error="Spectrum page unavailable"), 503


def _parse_band_ranges(raw_ranges):
    if not isinstance(raw_ranges, list) or not raw_ranges:
        raise ValueError("ranges must be a non-empty list of [wavelength_min, wavelength_max]")
    if len(raw_ranges) > MAX_BAND_AREA_RANGES:
        raise ValueError(f"At most {MAX_BAND_AREA_RANGES} spectral bands per request")
    parsed = []
    for item in raw_ranges:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("Each range must be [wavelength_min, wavelength_max]")
        lo, hi = float(item[0]), float(item[1])
        if not (math.isfinite(lo) and math.isfinite(hi)) or lo >= hi:
            raise ValueError("Each range requires finite wavelength_min < wavelength_max")
        parsed.append((lo, hi))
    return parsed


def _integrate_row_bands(row, ranges, linear_baseline):
    has_nested = False
    try:
        wls, ints = row["wavelengths"], row["intensities"]
        has_nested = wls is not None and ints is not None
    except (KeyError, TypeError, IndexError):
        wls, ints = None, None

    if has_nested:
        if not wls or len(wls) != len(ints) or len(wls) > MAX_POINTS_PER_SPECTRUM:
            raise LookupError("Spectrum is missing or exceeds safe point limit")
        xs = np.asarray(wls, dtype=np.float64)
        ys = np.asarray(ints, dtype=np.float64)
    else:
        pts = row["spectrum"] or []
        if not pts or len(pts) > MAX_POINTS_PER_SPECTRUM:
            raise LookupError("Spectrum is missing or exceeds safe point limit")
        xs = np.fromiter((float(p["wavelength_nm"]) for p in pts), dtype=np.float64, count=len(pts))
        ys = np.fromiter((float(p["intensity"]) for p in pts), dtype=np.float64, count=len(pts))

    if xs.size > 1 and np.any(xs[1:] < xs[:-1]):
        order = np.argsort(xs, kind="mergesort")
        xs, ys = xs[order], ys[order]

    areas = []
    for w_min, w_max in ranges:
        lo = int(np.searchsorted(xs, w_min, side="left"))
        hi = int(np.searchsorted(xs, w_max, side="right"))
        start = max(0, lo - 1) if lo > 0 and (lo >= xs.size or xs[lo] > w_min) else lo
        end = min(xs.size, hi + 1) if hi < xs.size and (hi == 0 or xs[hi - 1] < w_max) else hi
        if start >= end:
            areas.append(None)
            continue
        band = np.column_stack((xs[start:end], ys[start:end]))
        try:
            areas.append(integrate_spectrum(band, w_min, w_max, linear_baseline=linear_baseline))
        except (ValueError, TypeError, OverflowError):
            areas.append(None)
    return areas


def _start_band_areas_job(client, record, accepted, ranges):
    table = cloud._measurements_table_id(client)
    if not re.fullmatch(r"`[A-Za-z0-9_.:-]+`", table):
        raise ValueError("Invalid measurement table")
    margin_nm = 0.5
    predicate, params = _acquisition_filter(client, record, accepted)
    sql = f"""SELECT
            source.timestamp,
            source.configuration_id,
            ARRAY(
                SELECT w
                FROM UNNEST(source.wavelengths) AS w WITH OFFSET idx
                WHERE EXISTS (
                    SELECT 1 FROM UNNEST(@band_bounds) AS b
                    WHERE w >= b.w_min AND w <= b.w_max
                )
                ORDER BY idx
            ) AS wavelengths,
            ARRAY(
                SELECT source.intensities[OFFSET(idx)]
                FROM UNNEST(source.wavelengths) AS w WITH OFFSET idx
                WHERE EXISTS (
                    SELECT 1 FROM UNNEST(@band_bounds) AS b
                    WHERE w >= b.w_min AND w <= b.w_max
                )
                ORDER BY idx
            ) AS intensities
        FROM {table} AS source
        WHERE source.configuration_id IN UNNEST(@configuration_ids)
          AND {predicate}
        ORDER BY source.timestamp, source.configuration_id"""
    params.append(
        bigquery.ArrayQueryParameter(
            "band_bounds",
            "STRUCT",
            [
                bigquery.StructQueryParameter(
                    None,
                    bigquery.ScalarQueryParameter("w_min", "FLOAT64", lo - margin_nm),
                    bigquery.ScalarQueryParameter("w_max", "FLOAT64", hi + margin_nm),
                )
                for lo, hi in ranges
            ],
        )
    )
    return client.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params))


@bp.post("/api/spectral-blocks/band-areas")
def band_areas():
    """Compute integrated band areas server-side in one request without shipping full spectra."""
    auth = _authorize(True)
    if auth:
        return auth
    try:
        payload = _parameters()
        device, run = payload.get("device_id"), payload.get("sequence_run_id")
        ranges = _parse_band_ranges(payload.get("ranges"))
        linear_baseline = bool(payload.get("linear_baseline", True))
        record = _record(device, run)
        configs = registry._load_configurations(device, run, record["configuration_ids"])
        selected_time = payload.get("integration_time_ms")
        reference = payload.get("reference_configuration_id")
        match_position = payload.get("match_position", False)
        accepted = _ordered(record, selected_time, configs, reference, match_position)
        if not accepted:
            raise LookupError("No acquisitions match the selected integration time")
        client = cloud.get_bigquery_client()
        if client is None:
            raise RuntimeError("BigQuery unavailable")
        table = cloud._measurements_table_id(client)
        cache_key = (
            id(client),
            table,
            run,
            record["registry_version"],
            tuple(ranges),
            linear_baseline,
            selected_time,
            reference,
            bool(match_position),
        )
        hit, cached = _BAND_AREAS_CACHE.get(cache_key)
        if hit:
            response = jsonify(**cached)
            response.headers["Cache-Control"] = "no-store"
            return response

        if not _PAGE_SLOTS.acquire(blocking=False):
            raise _CapacityError("Spectrum service is busy; retry shortly")
        try:
            job = _start_band_areas_job(client, record, accepted, ranges)
            rows = list(job.result(timeout=60))
        finally:
            _PAGE_SLOTS.release()

        if len(rows) != len(accepted):
            raise LookupError("Approved acquisition set is incomplete in BigQuery")

        config_ids = []
        timestamps = []
        series = [[] for _ in ranges]
        for idx, row in enumerate(rows):
            expected = accepted[idx]
            cid = str(row["configuration_id"])
            ts = int(row["timestamp"])
            if (cid, ts) != (expected["configuration_id"], expected["timestamp"]):
                raise LookupError("Acquisition order or identity changed")
            row_areas = _integrate_row_bands(row, ranges, linear_baseline)
            config_ids.append(cid)
            timestamps.append(ts)
            for band_idx, val in enumerate(row_areas):
                series[band_idx].append(val)

        if _record(device, run)["registry_version"] != record["registry_version"]:
            raise LookupError("Sequence changed while reading; reload")

        result_payload = {
            "configuration_ids": config_ids,
            "timestamps": timestamps,
            "series": series,
            "total_spectra": len(accepted),
            "status": record["status"],
            "completeness": record["completeness"],
            "missing_frames": record["missing_frames"],
            "registry_version": record["registry_version"],
        }
        _BAND_AREAS_CACHE.set(cache_key, result_payload)
        response = jsonify(**result_payload)
        response.headers["Cache-Control"] = "no-store"
        return response
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except LookupError as exc:
        return jsonify(error=str(exc)), 409
    except _CapacityError as exc:
        return jsonify(error=str(exc)), 429
    except Exception:
        current_app.logger.exception("Band area retrieval failed")
        return jsonify(error="Spectrum retrieval unavailable"), 503
