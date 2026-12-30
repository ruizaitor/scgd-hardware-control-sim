"""Device and measurement endpoints for the general portal views."""

import json
import math
from datetime import UTC, datetime

from flask import Blueprint, jsonify, request
from google.cloud import bigquery
from google.cloud.firestore_v1.base_query import FieldFilter

from portal.cloud import clients as cloud
from portal.cloud import firestore_schema as fs_schema
from portal.cloud.cache import FIRESTORE_CONFIG_CACHE
from portal.measurements.months import selected_month_ranges
from portal.measurements.spectra import _area_under_curve as area_under_curve
from portal.measurements.spectra import _spectrum_points as spectrum_points
from portal.measurements.spectra import extract_spectrum_band
from portal.position_scan.analysis import integrate_spectrum

bp = Blueprint("devices", __name__)


def _epoch_ms(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return int(value if value >= 1_000_000_000_000 else value * 1000)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp() * 1000)


def _iso_from_epoch_ms(value):
    return datetime.fromtimestamp(int(value) / 1000, UTC).isoformat()


def _time_window_from_request():
    now = datetime.now(UTC)
    end_ms = _epoch_ms(request.args.get("end_time")) or int(now.timestamp() * 1000)
    start_ms = _epoch_ms(request.args.get("start_time")) or end_ms - 86_400_000
    if start_ms > end_ms:
        raise ValueError("start_time must be before end_time")
    return start_ms, end_ms


def _page_parameters():
    try:
        requested_page = max(1, int(request.args.get("page", "1")))
        limit = int(request.args.get("limit", cloud.DEFAULT_SPECTRUM_DATA_LIMIT))
    except ValueError as exc:
        raise ValueError("page and limit must be integers") from exc
    return requested_page, max(1, min(limit, cloud.MAX_SPECTRUM_DATA_LIMIT))


def _requested_sample_record(device_id):
    """Resolve an explicitly selected approved sample run; never infer type from time."""
    run_id = request.args.get("sample_run_id", "").strip()
    if not run_id:
        return None
    from portal.experimental.routes import (
        ALLOWED_SAMPLE_SEQUENCES,
        _get_registered,
        _parse_run_identity,
    )

    if request.args.get("sample_provisional") == "1":
        client = cloud.get_firestore_client()
        if client is None:
            raise RuntimeError("Firestore is unavailable")
        use_v2 = fs_schema.is_v2_client(client)
        canonical_id, allowed = (
            fs_schema.resolve_device_context(client, device_id)
            if use_v2
            else (device_id, {device_id})
        )
        _parse_run_identity(device_id, run_id, ALLOWED_SAMPLE_SEQUENCES, allowed_devices=allowed)
        query = (
            fs_schema.configurations_collection(client, canonical_id).where(
                filter=FieldFilter("sequence_run_id", "==", run_id)
            )
            if use_v2
            else client.collection(cloud.FIRESTORE_COLLECTION)
            .where(filter=FieldFilter("device_id", "==", device_id))
            .where(filter=FieldFilter("sequence_run_id", "==", run_id))
        )
        config_ids = []
        for doc in query.stream():
            value = doc.to_dict() or {}
            metadata = value.get("metadata") or {}
            if (
                value.get("device_id") in allowed
                and value.get("sequence_run_id") == run_id
                and isinstance(metadata, dict)
                and metadata.get("measurement_type") == "chronogram"
            ):
                config_ids.append(doc.id)
        if not config_ids:
            raise LookupError("Sample execution is unavailable")
        return {
            "sequence_run_id": run_id,
            "configuration_ids": config_ids,
            "verified_acquisitions": None,
            "status": "pending_verification",
        }
    return _get_registered(device_id, run_id, ALLOWED_SAMPLE_SEQUENCES)


def _sample_pairs_parameter(record):
    pairs = [
        bigquery.StructQueryParameter(
            None,
            bigquery.ScalarQueryParameter("cid", "STRING", item["configuration_id"]),
            bigquery.ScalarQueryParameter("ts", "INT64", item["timestamp"]),
        )
        for item in record["verified_acquisitions"]
    ]
    return bigquery.ArrayQueryParameter("sample_pairs", "STRUCT", pairs)


def _restrict_to_sample(configurations, record):
    if record is None:
        return configurations
    allowed = set(record["configuration_ids"])
    return [config for config in configurations if config["configuration_id"] in allowed]


def _sample_predicate(record, client):
    if record is None:
        return ""
    if record.get("manifest_location") == "bigquery":
        manifest_table = cloud._manifest_table_id(client)
        return f"""AND EXISTS (SELECT 1 FROM {manifest_table} AS m
                WHERE m.sequence_run_id = @sample_run_id
                  AND m.configuration_id = measurement.configuration_id
                  AND m.timestamp = measurement.timestamp)"""
    if record.get("verified_acquisitions") is None:
        return ""
    return """AND EXISTS (SELECT 1 FROM UNNEST(@sample_pairs) AS sample
                WHERE sample.cid = measurement.configuration_id
                  AND sample.ts = measurement.timestamp)"""


def _add_sample_parameter(config, record):
    if record is None:
        return config
    if record.get("manifest_location") == "bigquery":
        config.query_parameters = [
            *config.query_parameters,
            bigquery.ScalarQueryParameter("sample_run_id", "STRING", record["sequence_run_id"]),
        ]
    elif record.get("verified_acquisitions") is not None:
        config.query_parameters = [*config.query_parameters, _sample_pairs_parameter(record)]
    return config


def _month_predicate(ranges):
    if ranges is None:
        return ""
    return (
        "AND EXISTS (SELECT 1 FROM UNNEST(@month_ranges) AS r "
        "WHERE timestamp >= r.start_ms AND timestamp < r.end_ms)"
    )


def _add_month_parameter(config, ranges):
    if ranges is not None:
        values = [
            bigquery.StructQueryParameter(
                None,
                bigquery.ScalarQueryParameter("start_ms", "INT64", start),
                bigquery.ScalarQueryParameter("end_ms", "INT64", end),
            )
            for start, end in ranges
        ]
        config.query_parameters = [
            *config.query_parameters,
            bigquery.ArrayQueryParameter("month_ranges", "STRUCT", values),
        ]
    return config


def _configuration_snapshots(device_id=None, *, start_ms=None, end_ms=None):
    client = cloud.get_firestore_client()
    if client is None:
        return []
    use_v2 = fs_schema.is_v2_client(client)
    bounded_start = (
        max(0, int(start_ms) - 86_400_000)
        if isinstance(start_ms, (int, float)) and not isinstance(start_ms, bool)
        else None
    )
    bounded_end = (
        int(end_ms) if isinstance(end_ms, (int, float)) and not isinstance(end_ms, bool) else None
    )
    cache_key = (
        id(client),
        "v2" if use_v2 else cloud.FIRESTORE_COLLECTION,
        device_id or "",
        bounded_start,
        bounded_end,
    )
    hit, cached = FIRESTORE_CONFIG_CACHE.get(cache_key)
    if hit:
        return [dict(item) for item in cached]
    snapshots = []
    if use_v2:
        if device_id:
            canonical_id = fs_schema.resolve_device_id(client, device_id)
            query = fs_schema.configurations_collection(client, canonical_id)
            if bounded_start is not None and bounded_end is not None and hasattr(query, "where"):
                try:
                    query = query.where(filter=FieldFilter("timestamp", ">=", bounded_start)).where(
                        filter=FieldFilter("timestamp", "<=", bounded_end)
                    )
                except Exception:
                    query = fs_schema.configurations_collection(client, canonical_id)
            for document in query.stream():
                data = document.to_dict() or {}
                data["configuration_id"] = document.id
                data["device_id"] = canonical_id
                snapshots.append(data)
        else:
            for dev in fs_schema.list_device_docs(client):
                cid = dev["device_id"]
                for document in fs_schema.configurations_collection(client, cid).stream():
                    data = document.to_dict() or {}
                    data["configuration_id"] = document.id
                    data["device_id"] = cid
                    snapshots.append(data)
    else:
        collection = client.collection(cloud.FIRESTORE_COLLECTION)
        query = (
            collection.where(filter=FieldFilter("device_id", "==", device_id))
            if device_id
            else collection
        )
        for document in query.stream():
            data = document.to_dict() or {}
            data["configuration_id"] = document.id
            snapshots.append(data)
    FIRESTORE_CONFIG_CACHE.set(cache_key, [dict(item) for item in snapshots])
    return snapshots


def _latest_configuration_for_device(client, device_id):
    """Fetch only the single newest configuration document for a device (1 Firestore read)."""
    canonical_id = fs_schema.resolve_device_id(client, device_id)
    cache_key = (id(client), "v2_latest_cfg", canonical_id)
    hit, cached = FIRESTORE_CONFIG_CACHE.get(cache_key)
    if hit:
        return dict(cached) if cached is not None else None
    col = fs_schema.configurations_collection(client, canonical_id)
    latest = None
    try:
        from google.cloud import firestore as gc_firestore

        if hasattr(col, "order_by"):
            for document in (
                col.order_by("timestamp", direction=gc_firestore.Query.DESCENDING).limit(1).stream()
            ):
                data = document.to_dict() or {}
                data["configuration_id"] = document.id
                data["device_id"] = canonical_id
                latest = data
                break
    except Exception:
        latest = None
    if latest is None:
        snaps = _configuration_snapshots(canonical_id)
        latest = max(snaps, key=lambda item: int(item.get("timestamp", 0))) if snaps else None
    FIRESTORE_CONFIG_CACHE.set(cache_key, dict(latest) if latest is not None else None)
    return dict(latest) if latest is not None else None


def _configuration_snapshot(client, device_id, configuration_id):
    if fs_schema.is_v2_client(client):
        canonical_id = fs_schema.resolve_device_id(client, device_id)
        document = (
            fs_schema.configurations_collection(client, canonical_id)
            .document(configuration_id)
            .get()
        )
        if not getattr(document, "exists", False):
            return None
        data = document.to_dict() or {}
        data["configuration_id"] = document.id
        data["device_id"] = canonical_id
        return data
    document = client.collection(cloud.FIRESTORE_COLLECTION).document(configuration_id).get()
    if not getattr(document, "exists", False):
        return None
    data = document.to_dict() or {}
    if str(data.get("device_id") or "").strip() != device_id:
        return None
    data["configuration_id"] = document.id
    return data


def _latest_configurations_by_device(configurations):
    latest = {}
    for configuration in configurations:
        device_id = str(configuration.get("device_id") or "").strip()
        if not device_id:
            continue
        current = latest.get(device_id)
        if current is None or int(configuration.get("timestamp", 0)) > int(
            current.get("timestamp", 0)
        ):
            latest[device_id] = configuration
    return latest


def _query_parameters(configuration_ids, start_ms, end_ms, **extra):
    parameters = [
        bigquery.ArrayQueryParameter("configuration_ids", "STRING", list(configuration_ids)),
        bigquery.ScalarQueryParameter("start_ms", "INT64", start_ms),
        bigquery.ScalarQueryParameter("end_ms", "INT64", end_ms),
    ]
    for name, (kind, value) in extra.items():
        parameters.append(bigquery.ScalarQueryParameter(name, kind, value))
    return bigquery.QueryJobConfig(query_parameters=parameters)


def _configuration_for_response(configuration):
    return {
        key: value
        for key, value in configuration.items()
        if key not in {"configuration_id", "timestamp"}
    }


def _configuration_position(configuration):
    """Read device coordinates from the common Firestore config shapes."""
    nested = configuration.get("position") or {}
    if not isinstance(nested, dict):
        nested = {}
    position = {}
    for axis in ("x", "y", "z"):
        value = None
        for key in (f"position_{axis}", f"{axis}_position", axis, axis.upper()):
            if key in configuration:
                value = configuration[key]
                break
        if value is None:
            for key in (axis, axis.upper()):
                if key in nested:
                    value = nested[key]
                    break
        try:
            position[axis] = float(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            position[axis] = None
    return position


def _requested_position_filter():
    position = {}
    for axis in ("x", "y", "z"):
        raw = request.args.get(f"position_{axis}", "").strip()
        if not raw:
            continue
        try:
            value = float(raw)
        except ValueError as exc:
            raise ValueError(f"position_{axis} must be numeric") from exc
        if not math.isfinite(value):
            raise ValueError(f"position_{axis} must be finite")
        position[axis] = value
    return position


def _configuration_matches_position(configuration, position_filter):
    position = _configuration_position(configuration)
    return all(
        position[axis] is not None and abs(position[axis] - value) <= 1e-6
        for axis, value in position_filter.items()
    )


def _is_dark_on(config):
    dark = config.get("dark_correction")
    return dark is True or (isinstance(dark, str) and dark.strip().lower() in {"true", "on", "1"})


def _requested_integration_time_ms():
    raw = request.args.get("integration_time_ms", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError("integration_time_ms must be a positive number") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError("integration_time_ms must be a positive number")
    return value


def _matching_chronogram_configurations(
    configurations, reference_id, match_position=False, require_dark=True
):
    reference = next((c for c in configurations if c.get("configuration_id") == reference_id), None)
    if reference is None:
        raise ValueError("Reference measurement configuration is unavailable")
    position = _configuration_position(reference) if match_position else None
    spectrometer = str(reference.get("spectrometer") or "").strip()
    try:
        integration = float(reference["integration_time_ms"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Reference measurement has no valid integration time") from exc
    if not math.isfinite(integration) or not spectrometer:
        raise ValueError("Reference measurement needs valid integration time and spectrometer")
    if match_position and any(
        value is None or not math.isfinite(value) for value in position.values()
    ):
        raise ValueError(
            "Reference measurement needs valid XYZ position, integration time and spectrometer"
        )

    def compatible(config):
        dark_on = _is_dark_on(config)
        try:
            same_time = math.isclose(
                float(config["integration_time_ms"]), integration, rel_tol=0, abs_tol=1e-9
            )
        except (KeyError, TypeError, ValueError):
            return False
        return (
            (dark_on or not require_dark)
            and same_time
            and str(config.get("spectrometer") or "").strip() == spectrometer
            and (not match_position or _configuration_matches_position(config, position))
        )

    return [config for config in configurations if compatible(config)]


def _empty_device_data(device_id, start_ms, end_ms, page=1):
    return {
        "device_id": device_id,
        "device": None,
        "start_time": _iso_from_epoch_ms(start_ms),
        "end_time": _iso_from_epoch_ms(end_ms),
        "measurement_count": 0,
        "total_measurements": 0,
        "page_measurement_count": 0,
        "page": page,
        "page_size": cloud.MAX_SPECTRUM_DATA_LIMIT,
        "total_pages": 0,
        "page_start": 0,
        "page_end": 0,
        "has_previous": False,
        "has_next": False,
        "measurements": [],
    }


def _device_payload(configuration):
    timestamp = int(configuration.get("timestamp", 0))
    return {
        "device_id": configuration.get("device_id"),
        "device_name": configuration.get("device_id"),
        "current_state": "idle",
        "last_seen_at": _iso_from_epoch_ms(timestamp) if timestamp else None,
        "updated_at": _iso_from_epoch_ms(timestamp) if timestamp else None,
        "configuration_id": configuration.get("configuration_id"),
    }


def _measurement_payload(row, configurations):
    row = dict(row)
    timestamp = int(row["timestamp"])
    configuration_id = str(row["configuration_id"])
    configuration = configurations.get(configuration_id, {})
    captured_at = _iso_from_epoch_ms(timestamp)
    position = _configuration_position(configuration)
    return {
        "measurement_id": f"{configuration_id}:{timestamp}",
        "configuration_id": configuration_id,
        "timestamp": timestamp,
        "captured_at": captured_at,
        "received_at": captured_at,
        **_configuration_for_response(configuration),
        "position_x": position["x"],
        "position_y": position["y"],
        "position_z": position["z"],
        "spectrum": spectrum_points(
            row
            if ("wavelengths" in row.keys() and "intensities" in row.keys())
            else row.get("spectrum")
        ),
    }


@bp.get("/api/devices")
def devices():
    try:
        client = cloud.get_firestore_client()
        if fs_schema.is_v2_client(client):
            device_docs = [
                d for d in fs_schema.list_device_docs(client) if d.get("status") != "reserved"
            ]
            payloads = []
            for dev in device_docs:
                cid = dev["device_id"]
                live = dev.get("live") if isinstance(dev.get("live"), dict) else {}
                latest_cfg = _latest_configuration_for_device(client, cid) or {
                    "device_id": cid,
                    "timestamp": 0,
                }
                item = _device_payload(latest_cfg)
                item["device_id"] = cid
                if dev.get("display_name"):
                    item["display_name"] = dev["display_name"]
                if dev.get("hardware_id"):
                    item["hardware_id"] = dev["hardware_id"]
                if live.get("last_heartbeat_ms"):
                    item["last_seen_at"] = _iso_from_epoch_ms(int(live["last_heartbeat_ms"]))
                if live.get("state"):
                    item["current_state"] = live["state"]
                payloads.append(item)
            return jsonify({"devices": payloads})
        latest = _latest_configurations_by_device(_configuration_snapshots())
        ordered = sorted(
            latest.values(),
            key=lambda item: int(item.get("timestamp", 0)),
            reverse=True,
        )
        return jsonify({"devices": [_device_payload(item) for item in ordered]})
    except Exception as exc:
        return jsonify({"error": f"Firestore retrieval failed: {exc}"}), 500


@bp.get("/api/device-data")
def device_data():
    device_id = request.args.get("device_id", "").strip()
    if not device_id:
        return jsonify({"error": "Missing required query parameter: device_id"}), 400
    try:
        start_ms, end_ms = _time_window_from_request()
        month_ranges = selected_month_ranges(request.args)
        requested_page, limit = _page_parameters()
        position_filter = _requested_position_filter()
        configurations = _configuration_snapshots(device_id, start_ms=start_ms, end_ms=end_ms)
        if position_filter:
            configurations = [
                configuration
                for configuration in configurations
                if _configuration_matches_position(configuration, position_filter)
            ]
        if not configurations:
            return jsonify(_empty_device_data(device_id, start_ms, end_ms))

        configuration_map = {item["configuration_id"]: item for item in configurations}
        configuration_ids = list(configuration_map)
        client = cloud.get_bigquery_client()
        if client is None:
            return jsonify(_empty_device_data(device_id, start_ms, end_ms))
        table = cloud._measurements_table_id(client)
        count_query = f"""
            SELECT COUNT(*) AS total_measurements
            FROM {table}
            WHERE configuration_id IN UNNEST(@configuration_ids)
              AND timestamp BETWEEN @start_ms AND @end_ms
              {_month_predicate(month_ranges)}
        """
        common_config = _add_month_parameter(
            _query_parameters(configuration_ids, start_ms, end_ms), month_ranges
        )
        count_rows = list(client.query(count_query, job_config=common_config).result())
        total = int(count_rows[0]["total_measurements"]) if count_rows else 0
        total_pages = (total + limit - 1) // limit
        page = min(requested_page, total_pages) if total_pages else 1
        offset = (page - 1) * limit
        query = f"""
            SELECT
              timestamp,
              configuration_id,
              wavelengths,
              intensities
            FROM {table}
            WHERE configuration_id IN UNNEST(@configuration_ids)
              AND timestamp BETWEEN @start_ms AND @end_ms
              {_month_predicate(month_ranges)}
            ORDER BY timestamp ASC, configuration_id ASC
            LIMIT @limit OFFSET @offset
        """
        job_config = _query_parameters(
            configuration_ids,
            start_ms,
            end_ms,
            limit=("INT64", limit),
            offset=("INT64", offset),
        )
        _add_month_parameter(job_config, month_ranges)
        rows = list(client.query(query, job_config=job_config).result())
        measurements = [_measurement_payload(row, configuration_map) for row in rows]
        latest_configuration = max(configurations, key=lambda item: int(item.get("timestamp", 0)))
        page_start = offset + 1 if measurements else 0
        page_end = offset + len(measurements)
        return jsonify(
            {
                "device_id": device_id,
                "device": _device_payload(latest_configuration),
                "start_time": _iso_from_epoch_ms(start_ms),
                "end_time": _iso_from_epoch_ms(end_ms),
                "measurement_count": total,
                "total_measurements": total,
                "page_measurement_count": len(measurements),
                "page": page,
                "page_size": limit,
                "total_pages": total_pages,
                "page_start": page_start,
                "page_end": page_end,
                "has_previous": page > 1,
                "has_next": page < total_pages,
                "measurements": measurements,
            }
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Direct data retrieval failed: {exc}"}), 500


def _config_integration_time_ms(config):
    raw = config.get("integration_time_ms")
    if isinstance(raw, bool) or raw in (None, ""):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


@bp.get("/api/device-integration-times")
def device_integration_times():
    """Return distinct integration times measured for a device over the lookback window."""
    device_id = request.args.get("device_id", "").strip()
    if not device_id:
        return jsonify({"error": "Missing required query parameter: device_id"}), 400
    raw_days = request.args.get("days", "30").strip()
    try:
        days = int(raw_days)
    except ValueError:
        return jsonify({"error": "days must be an integer between 1 and 3650"}), 400
    if not 1 <= days <= 3650:
        return jsonify({"error": "days must be an integer between 1 and 3650"}), 400

    try:
        configurations = _configuration_snapshots(device_id)
        if not configurations:
            return jsonify({"device_id": device_id, "days": days, "integration_times": []})
        valid_configs = {
            cfg["configuration_id"]: cfg
            for cfg in configurations
            if _config_integration_time_ms(cfg) is not None
        }
        if not valid_configs:
            return jsonify({"device_id": device_id, "days": days, "integration_times": []})
        client = cloud.get_bigquery_client()
        if client is None:
            return jsonify({"device_id": device_id, "days": days, "integration_times": []})

        end_ms = int(datetime.now(UTC).timestamp() * 1000)
        start_ms = end_ms - days * 86_400_000
        query = f"""
            SELECT
              configuration_id,
              MAX(timestamp) AS latest_timestamp,
              COUNT(DISTINCT timestamp) AS measurement_count
            FROM {cloud._measurements_table_id(client)}
            WHERE configuration_id IN UNNEST(@configuration_ids)
              AND timestamp BETWEEN @start_ms AND @end_ms
            GROUP BY configuration_id
        """
        job_config = _query_parameters(list(valid_configs), start_ms, end_ms)
        rows = list(client.query(query, job_config=job_config).result())
        if not rows:
            return jsonify({"device_id": device_id, "days": days, "integration_times": []})

        dark_rows = [
            row
            for row in rows
            if row["configuration_id"] in valid_configs
            and _is_dark_on(valid_configs[row["configuration_id"]])
        ]
        selected_rows = (
            dark_rows
            if dark_rows
            else [row for row in rows if row["configuration_id"] in valid_configs]
        )

        grouped = {}
        for row in selected_rows:
            cfg = valid_configs[row["configuration_id"]]
            it_ms = _config_integration_time_ms(cfg)
            key = round(it_ms, 6)
            entry = grouped.setdefault(
                key,
                {
                    "integration_time_ms": float(key),
                    "measurement_count": 0,
                    "latest_timestamp": 0,
                },
            )
            entry["measurement_count"] += int(row["measurement_count"] or 0)
            entry["latest_timestamp"] = max(
                entry["latest_timestamp"], int(row["latest_timestamp"] or 0)
            )

        ordered = sorted(grouped.values(), key=lambda item: item["integration_time_ms"])
        return jsonify({"device_id": device_id, "days": days, "integration_times": ordered})
    except Exception as exc:
        return jsonify({"error": f"Integration times retrieval failed: {exc}"}), 500


@bp.get("/api/device-latest")
def device_latest():
    """Return the newest spectrum independently of the selected time window."""
    device_id = request.args.get("device_id", "").strip()
    if not device_id:
        return jsonify({"error": "Missing required query parameter: device_id"}), 400
    try:
        requested_integration = _requested_integration_time_ms()
        sample_record = _requested_sample_record(device_id)
        configurations = _restrict_to_sample(_configuration_snapshots(device_id), sample_record)
        if requested_integration is not None:
            matching = [
                cfg
                for cfg in configurations
                if (it := _config_integration_time_ms(cfg)) is not None
                and math.isclose(it, requested_integration, rel_tol=0, abs_tol=1e-9)
            ]
            dark_matching = [cfg for cfg in matching if _is_dark_on(cfg)]
            configurations = (
                (dark_matching if dark_matching else matching)
                if sample_record is None
                else matching
            )
        if not configurations:
            return jsonify({"device_id": device_id, "measurement": None})
        client = cloud.get_bigquery_client()
        if client is None:
            return jsonify({"error": "BigQuery is unavailable"}), 503
        configuration_map = {item["configuration_id"]: item for item in configurations}
        table_id = cloud._measurements_table_id(client)
        query = f"""
            SELECT timestamp, configuration_id, wavelengths, intensities
            FROM {table_id} AS measurement
            WHERE configuration_id IN UNNEST(@configuration_ids)
              {_sample_predicate(sample_record, client)}
            ORDER BY timestamp DESC, configuration_id DESC
            LIMIT 1
        """
        config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ArrayQueryParameter("configuration_ids", "STRING", list(configuration_map))
            ]
        )
        _add_sample_parameter(config, sample_record)
        rows = list(client.query(query, job_config=config).result())
        return jsonify(
            {
                "device_id": device_id,
                "measurement": _measurement_payload(rows[0], configuration_map) if rows else None,
            }
        )
    except (ValueError, LookupError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Latest measurement retrieval failed: {exc}"}), 500


@bp.get("/api/device-spectrum")
def device_spectrum():
    """Return one specific spectrum identified by configuration_id and timestamp."""
    device_id = request.args.get("device_id", "").strip()
    configuration_id = request.args.get("configuration_id", "").strip()
    raw_timestamp = request.args.get("timestamp", "").strip()
    if not device_id or not configuration_id or not raw_timestamp:
        return jsonify(
            {"error": "Missing required query parameters: device_id, configuration_id, timestamp"}
        ), 400
    try:
        timestamp_ms = int(raw_timestamp)
    except ValueError:
        return jsonify({"error": "timestamp must be an integer"}), 400
    if timestamp_ms <= 0:
        return jsonify({"error": "timestamp must be positive"}), 400
    try:
        fs_client = cloud.get_firestore_client()
        if fs_client is None:
            return jsonify({"error": "Firestore is unavailable"}), 503
        configuration = _configuration_snapshot(fs_client, device_id, configuration_id)
        if configuration is None:
            return jsonify({"error": "Measurement configuration not found for this device"}), 404
        bq_client = cloud.get_bigquery_client()
        if bq_client is None:
            return jsonify({"error": "BigQuery is unavailable"}), 503
        query = f"""
            SELECT timestamp, configuration_id, wavelengths, intensities
            FROM {cloud._measurements_table_id(bq_client)}
            WHERE configuration_id = @configuration_id
              AND timestamp = @timestamp
            LIMIT 1
        """
        config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("configuration_id", "STRING", configuration_id),
                bigquery.ScalarQueryParameter("timestamp", "INT64", timestamp_ms),
            ]
        )
        rows = list(bq_client.query(query, job_config=config).result())
        if not rows:
            return jsonify({"error": "Spectrum not found"}), 404
        return jsonify(
            {
                "device_id": device_id,
                "measurement": _measurement_payload(rows[0], {configuration_id: configuration}),
            }
        )
    except Exception as exc:
        return jsonify({"error": f"Spectrum retrieval failed: {exc}"}), 500


@bp.get("/api/device-timeseries")
def device_timeseries():
    device_id = request.args.get("device_id", "").strip()
    if not device_id:
        return jsonify({"error": "Missing required query parameter: device_id"}), 400
    try:
        start_ms, end_ms = _time_window_from_request()
        month_ranges = selected_month_ranges(request.args)
        sample_record = _requested_sample_record(device_id)
        wavelength_min = float(request.args.get("wavelength_min", ""))
        wavelength_max = float(request.args.get("wavelength_max", ""))
        position_filter = _requested_position_filter()
        if wavelength_min > wavelength_max:
            raise ValueError("wavelength_min must not exceed wavelength_max")
        limit = max(1, min(int(request.args.get("limit", "2000")), 2000))
        configurations = _restrict_to_sample(
            _configuration_snapshots(
                device_id,
                start_ms=start_ms if sample_record is None else None,
                end_ms=end_ms if sample_record is None else None,
            ),
            sample_record,
        )
        reference_id = request.args.get("match_configuration", "").strip()
        if reference_id:
            match_position = request.args.get("match_position", "").strip().lower() in {
                "1",
                "true",
                "on",
            }
            configurations = _matching_chronogram_configurations(
                configurations,
                reference_id,
                match_position=match_position,
                require_dark=sample_record is None,
            )
        if position_filter:
            configurations = [
                configuration
                for configuration in configurations
                if _configuration_matches_position(configuration, position_filter)
            ]
        configuration_ids = [item["configuration_id"] for item in configurations]
        if not configuration_ids:
            return jsonify({"device_id": device_id, "points": [], "truncated": False})

        client = cloud.get_bigquery_client()
        if client is None:
            return jsonify({"device_id": device_id, "points": [], "truncated": False})
        order = "DESC" if reference_id else "ASC"
        require_coverage = request.args.get("require_coverage") == "1"
        if require_coverage:
            wl_pad = 2.0
            query = f"""
                SELECT
                  timestamp,
                  configuration_id,
                  ARRAY(
                    SELECT w
                    FROM UNNEST(wavelengths) AS w WITH OFFSET AS idx
                    WHERE w BETWEEN @wl_min_pad AND @wl_max_pad
                    ORDER BY idx
                  ) AS wavelengths,
                  ARRAY(
                    SELECT intensities[SAFE_OFFSET(idx)]
                    FROM UNNEST(wavelengths) AS w WITH OFFSET AS idx
                    WHERE w BETWEEN @wl_min_pad AND @wl_max_pad
                    ORDER BY idx
                  ) AS intensities
                FROM {cloud._measurements_table_id(client)} AS measurement
                WHERE configuration_id IN UNNEST(@configuration_ids)
                  AND timestamp BETWEEN @start_ms AND @end_ms
                  {_sample_predicate(sample_record, client)}
                  {_month_predicate(month_ranges)}
                ORDER BY timestamp {order}, configuration_id {order}
                LIMIT @limit_plus_one
            """
            job_config = _query_parameters(
                configuration_ids,
                start_ms,
                end_ms,
                limit_plus_one=("INT64", limit + 1),
                wl_min_pad=("FLOAT64", wavelength_min - wl_pad),
                wl_max_pad=("FLOAT64", wavelength_max + wl_pad),
            )
        else:
            query = f"""
                SELECT
                  timestamp,
                  configuration_id,
                  (
                    SELECT
                      CASE
                        WHEN COUNT(*) < 2 THEN 0.0
                        ELSE
                          COALESCE(
                            SUM(
                              CASE
                                WHEN next_w IS NOT NULL THEN 0.5 * (y + next_y) * (next_w - w)
                                ELSE 0.0
                              END
                            ),
                            0.0
                          )
                          - 0.5 * (
                            ARRAY_AGG(y ORDER BY w ASC LIMIT 1)[OFFSET(0)]
                            + ARRAY_AGG(y ORDER BY w DESC LIMIT 1)[OFFSET(0)]
                          ) * (MAX(w) - MIN(w))
                      END
                    FROM (
                      SELECT
                        w,
                        intensities[SAFE_OFFSET(idx)] AS y,
                        LEAD(w) OVER (ORDER BY w) AS next_w,
                        LEAD(intensities[SAFE_OFFSET(idx)]) OVER (ORDER BY w) AS next_y
                      FROM UNNEST(wavelengths) AS w WITH OFFSET AS idx
                      WHERE w BETWEEN @wl_min AND @wl_max
                    )
                  ) AS area_under_curve
                FROM {cloud._measurements_table_id(client)} AS measurement
                WHERE configuration_id IN UNNEST(@configuration_ids)
                  AND timestamp BETWEEN @start_ms AND @end_ms
                  {_sample_predicate(sample_record, client)}
                  {_month_predicate(month_ranges)}
                ORDER BY timestamp {order}, configuration_id {order}
                LIMIT @limit_plus_one
            """
            job_config = _query_parameters(
                configuration_ids,
                start_ms,
                end_ms,
                limit_plus_one=("INT64", limit + 1),
                wl_min=("FLOAT64", wavelength_min),
                wl_max=("FLOAT64", wavelength_max),
            )
        _add_sample_parameter(job_config, sample_record)
        _add_month_parameter(job_config, month_ranges)
        rows = list(client.query(query, job_config=job_config).result(page_size=250))
        truncated = len(rows) > limit

        def row_area(row):
            if require_coverage:
                try:
                    band = extract_spectrum_band(row, wavelength_min, wavelength_max)
                    return integrate_spectrum(
                        band,
                        wavelength_min,
                        wavelength_max,
                        linear_baseline=True,
                    )
                except (ValueError, TypeError, KeyError, LookupError, OverflowError):
                    return None
            if "area_under_curve" in row.keys() and row["area_under_curve"] is not None:
                return float(row["area_under_curve"])
            pts = spectrum_points(
                row
                if ("wavelengths" in row.keys() and "intensities" in row.keys())
                else row.get("spectrum")
            )
            if pts:
                return area_under_curve(pts, wavelength_min, wavelength_max)
            return float(row.get("average_intensity") or 0.0)

        points = [
            {
                "timestamp": int(row["timestamp"]),
                "captured_at": _iso_from_epoch_ms(row["timestamp"]),
                "configuration_id": row["configuration_id"],
                "area_under_curve": row_area(row),
            }
            for row in rows[:limit]
        ]
        if reference_id:
            points.reverse()
        for point in points:
            # Keep the old field for clients that still consume the legacy API.
            point["average_intensity"] = point["area_under_curve"]
        return jsonify({"device_id": device_id, "points": points, "truncated": truncated})
    except (TypeError, ValueError) as exc:
        return jsonify({"error": f"Invalid query parameters: {exc}"}), 400
    except Exception as exc:
        return jsonify({"error": f"Direct timeseries retrieval failed: {exc}"}), 500


@bp.get("/api/device-timeseries-batch")
def device_timeseries_batch():
    """Fetch multiple strict-coverage chronograms with one BigQuery job."""
    device_id = request.args.get("device_id", "").strip()
    try:
        if not device_id:
            raise ValueError("device_id is required")
        raw_ranges = json.loads(request.args.get("ranges", "[]"))
        if not isinstance(raw_ranges, list) or not 1 <= len(raw_ranges) <= 100:
            raise ValueError("ranges must contain between 1 and 100 wavelength pairs")
        ranges = []
        for pair in raw_ranges:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("each range must contain two wavelengths")
            lower, upper = map(float, pair)
            if not math.isfinite(lower) or not math.isfinite(upper) or lower >= upper:
                raise ValueError("wavelength bounds must be finite and increasing")
            ranges.append((lower, upper))
        start_ms, end_ms = _time_window_from_request()
        sample_record = _requested_sample_record(device_id)
        reference_id = request.args.get("match_configuration", "").strip()
        configs = _restrict_to_sample(_configuration_snapshots(device_id), sample_record)
        if reference_id:
            configs = _matching_chronogram_configurations(
                configs,
                reference_id,
                match_position=request.args.get("match_position", "").lower()
                in {"1", "true", "on"},
                require_dark=sample_record is None,
            )
        position_filter = _requested_position_filter()
        if position_filter:
            configs = [c for c in configs if _configuration_matches_position(c, position_filter)]
        output = [{"points": [], "truncated": False} for _ in ranges]
        if not configs:
            return jsonify({"device_id": device_id, "series": output})
        client = cloud.get_bigquery_client()
        if client is None:
            return jsonify({"error": "BigQuery is unavailable"}), 503
        limit = max(1, min(int(request.args.get("limit", "2000")), 2000))
        order = "DESC" if reference_id else "ASC"
        query = f"""
            SELECT timestamp, configuration_id, wavelengths, intensities
            FROM {cloud._measurements_table_id(client)} AS measurement
            WHERE configuration_id IN UNNEST(@configuration_ids)
              AND timestamp BETWEEN @start_ms AND @end_ms
              {_sample_predicate(sample_record, client)}
            ORDER BY timestamp {order}, configuration_id {order}
            LIMIT @limit_plus_one
        """
        config = _query_parameters(
            [c["configuration_id"] for c in configs],
            start_ms,
            end_ms,
            limit_plus_one=("INT64", limit + 1),
        )
        _add_sample_parameter(config, sample_record)
        fetched_rows = list(client.query(query, job_config=config).result(page_size=250))
        truncated_batch = len(fetched_rows) > limit
        for series in output:
            series["truncated"] = truncated_batch
        for row in fetched_rows[:limit]:
            ts = int(row["timestamp"])
            captured_at = _iso_from_epoch_ms(ts)
            cid = row["configuration_id"]
            for idx, bounds in enumerate(ranges):
                try:
                    band = extract_spectrum_band(row, bounds[0], bounds[1])
                    value = integrate_spectrum(band, *bounds, linear_baseline=True)
                except (ValueError, TypeError, KeyError, LookupError, OverflowError):
                    value = None
                output[idx]["points"].append(
                    {
                        "timestamp": ts,
                        "captured_at": captured_at,
                        "configuration_id": cid,
                        "area_under_curve": value,
                        "average_intensity": value,
                    }
                )
        if reference_id:
            for series in output:
                series["points"].reverse()
        return jsonify({"device_id": device_id, "series": output})
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return jsonify({"error": f"Invalid query parameters: {exc}"}), 400
    except Exception as exc:
        return jsonify({"error": f"Batch timeseries retrieval failed: {exc}"}), 500


@bp.get("/api/sessions")
@bp.get("/api/session-data")
@bp.get("/api/session-timeseries")
def removed_session_api():
    return jsonify({"error": "Sessions are not part of the current architecture"}), 410


@bp.delete("/api/sessions/<session_id>")
def removed_session_delete(session_id):
    return jsonify(
        {
            "error": "Sessions are not part of the current architecture",
            "session_id": session_id,
        }
    ), 410
