"""Thread-safe, memory-bounded server-side caches for Cloud Run portal workers."""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(0.0, value)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(0, value)


class TTLCache:
    """Bounded LRU cache with monotonic TTL expiration for mutable metadata (e.g. Firestore)."""

    def __init__(self, *, ttl_seconds: float = 45.0, max_entries: int = 128) -> None:
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.RLock()
        self._entries: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._hits = 0
        self._misses = 0

    @property
    def ttl_seconds(self) -> float:
        return self._ttl_seconds

    def get(self, key: Any, *, now: float | None = None) -> tuple[bool, Any]:
        if self._ttl_seconds <= 0:
            return False, None
        current = time.monotonic() if now is None else now
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return False, None
            expires_at, value = entry
            if current >= expires_at:
                self._entries.pop(key, None)
                self._misses += 1
                return False, None
            self._entries.move_to_end(key)
            self._hits += 1
            return True, value

    def set(self, key: Any, value: Any, *, now: float | None = None) -> None:
        if self._ttl_seconds <= 0:
            return
        current = time.monotonic() if now is None else now
        with self._lock:
            self._entries[key] = (current + self._ttl_seconds, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def invalidate(self, predicate: Callable[[Any], bool] | None = None) -> None:
        with self._lock:
            if predicate is None:
                self._entries.clear()
                return
            for key in [k for k in self._entries if predicate(k)]:
                self._entries.pop(key, None)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._entries),
                "hits": self._hits,
                "misses": self._misses,
            }


class BoundedByteCache:
    """Thread-safe LRU cache capped by both total bytes and entry count for immutable data."""

    def __init__(self, *, max_bytes: int = 24 * 1024 * 1024, max_entries: int = 64) -> None:
        self._max_bytes = max(0, int(max_bytes))
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.RLock()
        self._entries: OrderedDict[Any, tuple[int, Any]] = OrderedDict()
        self._total_bytes = 0
        self._hits = 0
        self._misses = 0

    def get(self, key: Any) -> tuple[bool, Any]:
        if self._max_bytes <= 0:
            return False, None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return False, None
            self._entries.move_to_end(key)
            self._hits += 1
            return True, entry[1]

    def set(self, key: Any, value: Any, size_bytes: int) -> None:
        if self._max_bytes <= 0 or size_bytes < 0 or size_bytes > self._max_bytes:
            return
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._total_bytes -= previous[0]
            while self._entries and (
                len(self._entries) >= self._max_entries
                or self._total_bytes + size_bytes > self._max_bytes
            ):
                _, (evicted_bytes, _) = self._entries.popitem(last=False)
                self._total_bytes -= evicted_bytes
            self._entries[key] = (size_bytes, value)
            self._total_bytes += size_bytes

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._entries),
                "bytes": self._total_bytes,
                "max_bytes": self._max_bytes,
                "hits": self._hits,
                "misses": self._misses,
            }


# Shared worker-level caches (sized conservatively for 512Mi Cloud Run containers).
FIRESTORE_CONFIG_CACHE = TTLCache(
    ttl_seconds=_env_float("PORTAL_FIRESTORE_CACHE_TTL_SECONDS", 45.0),
    max_entries=_env_int("PORTAL_FIRESTORE_CACHE_MAX_ENTRIES", 64),
)

VERIFIED_SPECTRA_CACHE = BoundedByteCache(
    max_bytes=_env_int("PORTAL_SPECTRA_CACHE_MAX_BYTES", 24 * 1024 * 1024),
    max_entries=_env_int("PORTAL_SPECTRA_CACHE_MAX_ENTRIES", 32),
)


def verified_spectra_cache_key(
    bq_client: Any,
    table: str,
    config_ids: Any,
    accepted: Any,
    w_min: float,
    w_max: float,
    *,
    registry_version: Any = None,
    sequence_run_id: str | None = None,
) -> tuple[Any, ...]:
    """Canonical cache key shared across Calibrations and Experimental for the same verified run."""
    timestamps = [int(item["timestamp"]) for item in accepted]
    return (
        id(bq_client),
        str(table),
        tuple(sorted(str(cid) for cid in config_ids)),
        min(timestamps) if timestamps else None,
        max(timestamps) if timestamps else None,
        len(timestamps),
        round(float(w_min), 6),
        round(float(w_max), 6),
        registry_version,
        sequence_run_id,
    )
