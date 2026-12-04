"""Thread-safe local in-memory Firestore & BigQuery store for the simulated cloud layer."""

from copy import deepcopy
import hashlib
import os
import threading

from gelp.cloud.firestore.sequence_run import create_sequence_run_id


def _portal_doc_id(device_id: str) -> str:
    digest = hashlib.sha256(device_id.encode("utf-8")).hexdigest()
    return f"optimal_positions_{digest}"


def _default_optimal_positions(device_id: str) -> dict:
    run_id = f"{device_id}|XY_SCAN|1735689600000|{'0' * 32}"
    try:
        # Validate against canonical sequence_run format
        run_id = create_sequence_run_id(device_id, "XY_SCAN", started_at_ms=1735689600000)
    except Exception:
        pass
    return {
        "device_id": device_id,
        "record_type": "optimal_positions",
        "optimal_positions": {
            "General": [
                {
                    "sequence_run_id": run_id,
                    "position": {"X": 12.500, "Y": 8.000, "Z": 15.000},
                    "snr": 42.8,
                    "date": "2026-01-01",
                    "stale": False,
                }
            ],
            "Mn": [
                {
                    "sequence_run_id": run_id,
                    "position": {"X": 12.650, "Y": 8.150, "Z": 15.000},
                    "snr": 46.2,
                    "date": "2026-01-01",
                    "stale": False,
                }
            ],
            "Cu": [
                {
                    "sequence_run_id": run_id,
                    "position": {"X": 12.400, "Y": 7.900, "Z": 14.850},
                    "snr": 44.1,
                    "date": "2026-01-01",
                    "stale": False,
                }
            ],
            "Cd": [
                {
                    "sequence_run_id": run_id,
                    "position": {"X": 12.550, "Y": 8.050, "Z": 15.100},
                    "snr": 39.5,
                    "date": "2026-01-01",
                    "stale": False,
                }
            ],
            "Li": [
                {
                    "sequence_run_id": run_id,
                    "position": {"X": 12.300, "Y": 8.200, "Z": 15.050},
                    "snr": 38.0,
                    "date": "2026-01-01",
                    "stale": False,
                }
            ],
            "Mg": [
                {
                    "sequence_run_id": run_id,
                    "position": {"X": 12.600, "Y": 7.850, "Z": 14.950},
                    "snr": 41.7,
                    "date": "2026-01-01",
                    "stale": False,
                }
            ],
        },
    }


class SimulatedSnapshot:
    def __init__(self, doc_id: str, data: dict | None):
        self.id = doc_id
        self._data = deepcopy(data)
        self.exists = data is not None

    def to_dict(self):
        return deepcopy(self._data) if self._data is not None else None


class _WatchHandle:
    def unsubscribe(self):
        return None


class SimulatedDocumentRef:
    def __init__(self, store: "SimCloudStore", collection_name: str, doc_id: str):
        self._store = store
        self._collection_name = collection_name
        self.id = doc_id

    def get(self, transaction=None):
        with self._store.lock:
            col = self._store.collections.get(self._collection_name, {})
            return SimulatedSnapshot(self.id, col.get(self.id))

    def create(self, payload: dict):
        with self._store.lock:
            col = self._store.collections.setdefault(self._collection_name, {})
            if self.id in col:
                raise RuntimeError(f"Document already exists: {self._collection_name}/{self.id}")
            col[self.id] = deepcopy(payload)

    def set(self, payload: dict, merge: bool = False):
        with self._store.lock:
            col = self._store.collections.setdefault(self._collection_name, {})
            if merge and isinstance(col.get(self.id), dict):
                merged = deepcopy(col[self.id])
                merged.update(deepcopy(payload))
                col[self.id] = merged
            else:
                col[self.id] = deepcopy(payload)

    def update(self, updates: dict):
        with self._store.lock:
            col = self._store.collections.setdefault(self._collection_name, {})
            existing = col.setdefault(self.id, {})
            existing.update(deepcopy(updates))

    def on_snapshot(self, callback):
        snap = self.get()
        try:
            callback([snap], [], None)
        except Exception:
            pass
        return _WatchHandle()


class SimulatedQuery:
    def __init__(self, store: "SimCloudStore", collection_name: str, filters: list):
        self._store = store
        self._collection_name = collection_name
        self._filters = filters

    def where(self, field=None, op=None, value=None, *, filter=None):
        if filter is not None:
            field = getattr(filter, "field_path", field)
            op = getattr(filter, "op_string", op)
            value = getattr(filter, "value", value)
        return SimulatedQuery(
            self._store,
            self._collection_name,
            [*self._filters, (field, op, value)],
        )

    def stream(self):
        with self._store.lock:
            col = self._store.collections.get(self._collection_name, {})
            results = []
            for doc_id, data in col.items():
                matched = True
                for field, op, value in self._filters:
                    actual = data.get(field)
                    if op == "==" and actual != value:
                        matched = False
                        break
                if matched:
                    results.append(SimulatedSnapshot(doc_id, data))
            return results


class SimulatedCollection:
    def __init__(self, store: "SimCloudStore", name: str):
        self._store = store
        self._name = name

    def document(self, doc_id: str) -> SimulatedDocumentRef:
        return SimulatedDocumentRef(self._store, self._name, doc_id)

    def where(self, field=None, op=None, value=None, *, filter=None) -> SimulatedQuery:
        return SimulatedQuery(self._store, self._name, []).where(
            field=field, op=op, value=value, filter=filter
        )

    def stream(self):
        return SimulatedQuery(self._store, self._name, []).stream()


class SimulatedTransaction:
    def set(self, doc_ref: SimulatedDocumentRef, payload: dict, merge: bool = False):
        doc_ref.set(payload, merge=merge)

    def update(self, doc_ref: SimulatedDocumentRef, updates: dict):
        doc_ref.update(updates)


class SimulatedFirestoreClient:
    def __init__(self, store: "SimCloudStore"):
        self._store = store
        self.project = "sim-demo"

    def collection(self, name: str) -> SimulatedCollection:
        return SimulatedCollection(self._store, name)

    def transaction(self) -> SimulatedTransaction:
        return SimulatedTransaction()


class SimulatedBigQueryClient:
    def __init__(self, store: "SimCloudStore", project: str = "sim-demo"):
        self._store = store
        self.project = project

    def insert_rows_json(self, table_id: str, rows: list, row_ids=None):
        with self._store.lock:
            table_rows = self._store.bq_points.setdefault(table_id, {})
            seen_ids = self._store.bq_row_ids.setdefault(table_id, set())
            for idx, row in enumerate(rows):
                rid = row_ids[idx] if row_ids is not None and idx < len(row_ids) else None
                if rid is not None and rid in seen_ids:
                    continue
                if rid is not None:
                    seen_ids.add(rid)
                key = (str(row["configuration_id"]), int(row["timestamp"]))
                table_rows.setdefault(key, []).append(
                    (float(row["wavelength"]), float(row["intensity"]))
                )
        return []


class SimCloudStore:
    def __init__(self):
        self.lock = threading.RLock()
        self.collections = {}
        self.bq_points = {}
        self.bq_row_ids = {}
        self._seed_defaults()

    def _seed_defaults(self):
        device_id = (
            os.environ.get("GELP_DEMO_DEVICE_ID", "").strip()
            or os.environ.get("GELP_DEVICE_ID", "").strip()
            or "sim-scgd-demo-01"
        )
        col = self.collections.setdefault("device_configuration", {})
        for dev in {device_id, "sim-scgd-demo-01"}:
            doc_id = _portal_doc_id(dev)
            col[doc_id] = _default_optimal_positions(dev)

    def reset(self):
        with self.lock:
            self.collections.clear()
            self.bq_points.clear()
            self.bq_row_ids.clear()
            self._seed_defaults()


_store = SimCloudStore()


def get_sim_store() -> SimCloudStore:
    return _store


def reset_sim_cloud():
    _store.reset()
