# Query and upload review

[Home](../README.md) · [Cloud Data v2](CLOUD_DATA_ARCHITECTURE.md) · [BigQuery guide](BIGQUERY_GUIDE.md) ·
[Portal guide](../PORTAL_GUIDE.md) · [Sequence recovery](SCHEDULE_RECOVERY.md)

> **Update (14 December 2026):** `gelp_lab.measurements` has been migrated to the nested v2 schema (1 row per spectrum with `ARRAY<FLOAT64>`, `CLUSTER BY configuration_id, timestamp`, reducing logical size by 81.2% and eliminating `GROUP BY`/`ARRAY_AGG` scans), `portal/cloud/cache.py` adds server-side `FIRESTORE_CONFIG_CACHE` (45s TTL) and shared `VERIFIED_SPECTRA_CACHE` (24 MiB bounded, shared across Calibrations and Experimental), and verification batches now read up to `VERIFY_BATCH_MAX_SPECTRA = 128` nested rows directly. See [Cloud Data Architecture](CLOUD_DATA_ARCHITECTURE.md) for current metrics. The table below preserves the 10 December 2026 baseline analysis.

For agreed next steps see the [data management plan](DATA_MANAGEMENT_PLAN.md).

This review describes the integrated code, not necessarily the currently deployed
revision. Measure billed bytes and job counts after deploying before estimating
actual savings.

| Operation | Current behavior | Main cost consideration |
| --- | --- | --- |
| Overview latest spectrum | Loaded only when the user requests the relevant view or refresh. Auto-refresh keeps the area series in browser memory and requests an incremental overlap before a bounded reconciliation. | Each job can still scan the unpartitioned table. A full two-hour refresh about every six hours is an extra job while active, not a second copy of the complete spectrum. |
| Overview and calibration spectral blocks | `/api/spectral-blocks/start` launches one bounded BigQuery job for the selected execution. `/next` reads signed continuation pages. The browser caches complete raw spectra and independent derived area series with byte budgets and LRU eviction. | Fewer repeated line queries and bounded responses, but the initial job can still scan the unpartitioned table. Evicted blocks may require another page read; this is intentional and does not lose source data. |
| Spectrum Analysis | Up to 25 complete spectra are returned per page, oldest first; the count and selected page use separate queries, and the general time series is another query. | Pagination bounds the response, not necessarily BigQuery bytes scanned. Auto-refresh in this workspace still repeats queries. |
| Position Scan, Calibrations, Experimental, Tunning | Each has its own device/run discovery and analysis requests, primarily initiated when its workspace is opened or an analysis is requested. | Analysis may read many spectra; time windows and selector behavior differ. |
| Remote Schedule | Event stream with a polling fallback. | Firestore/Cloud Run usage is separate from spectral BigQuery scans. |
| Device cloud upload | Streaming inserts carry the original spectrum points, in bounded chunks with local retry evidence. | Streaming insertion cost and transfer scale with points; do not discard recoverable local data. |
| Completed-run verification | The device independently verifies spectra against local digests in bounded batches (up to 32 captures and 65,536 expected points). | A batch can issue another table scan; a large run can have many verification jobs. Verification supports safe recovery and must not be disabled merely to save cost. |

## What the area cache and spectral-block cache contain

The grouped query selects the points inside each requested wavelength band,
plus the nearest points outside its boundaries where needed for interpolation.
The server integrates each band's selected points and returns per-acquisition
areas. The browser caches those area values and their measurement identities.

For Overview and calibration calculations, the spectral-block endpoint instead
returns complete spectra in bounded pages (normally eight spectra per response,
with a 65,536-point response budget). The browser stores wavelength and
intensity arrays as 64-bit values, keyed by device, execution, registry
revision and acquisition identity. A separate derived cache stores only the
calculated areas and their processing key. Changing the execution, registry
revision, selected acquisitions, wavelength limits, baseline or calculation
version invalidates the affected cache.

The separate Spectrum Analysis table retains its own pagination behavior and
is not silently converted into a full-run preload. The cache is disposable,
per browser and not shared between Cloud Run instances.

The full-window visual refresh every six hours and device-side verification of
uploaded spectra are different operations. With the table size observed on
10 December 2026 (3.17 GB), four full visual reconciliations per day would be
about 12.68 GB scanned if each job scans the full table and none hits a query
cache. At the report's approximate analysis rate this is roughly €0.07 per
continuously active browser-day, before allowances and other billing effects.
Actual billing may differ. The periodic latest-spectrum check and repeated
workspace queries may be much more significant.

A read-only check of BigQuery job metadata for December 2026 found 414 completed
queries matching the `timestamp IN UNNEST(@timestamps)` pattern, with
1,154,641,559,552 billed bytes and seven cache hits at the time of inspection.
This pattern is used by verification but could also match other queries, so it
is an indicator rather than exact attribution to one workflow.

## Follow-up options requiring design and measurement

1. Keep a trusted latest-acquisition index updated by the writer, with an
   explicit protocol for upload completion, retries, delayed data and missing
   or stale indexes. This could avoid repeatedly scanning BigQuery to detect
   change; do not assume a Firestore configuration timestamp proves a spectrum
   is available.
2. Evaluate a physically partitioned and clustered replacement table, including
   streaming-buffer behavior, late arrivals, migration, historical queries and
   rollback. Test actual bytes billed and query results before moving data.
3. Consolidate verification reads while streaming results in bounded memory,
   preserving point-level digests, duplicate detection, safe repair, progress,
   and recovery after partial failure. The current bounded batches deliberately
   trade query count for memory and correctness.
4. Review count and page queries, page size and repeated auto-refresh in
   Spectrum Analysis. Reducing the number of returned spectra can save transfer
   and browser memory, but it does not by itself establish lower scanned bytes.

No table migration or change to verification guarantees is made by this review.
The repository changes also do not deploy the portal automatically: the cloud
revision changes only after the commit is pushed to remote `main` and its
configured Cloud Build trigger completes successfully.
