# BigQuery measurements and query costs

[Home](../README.md) · [Architecture](ARCHITECTURE.md) ·
[Firestore](FIRESTORE_GUIDE.md) · [Portal guide](../PORTAL_GUIDE.md)

BigQuery stores the spectra written by the instrument in `gelp_lab.measurements`
using the **nested v2 schema** (1 row per complete spectrum):

- `configuration_id` (`STRING`), `timestamp` (`INT64`, epoch ms), `captured_at` (`TIMESTAMP`)
- `wavelengths` (`ARRAY<FLOAT64>`, ascending) and `intensities` (`ARRAY<FLOAT64>`)
- **`CLUSTER BY configuration_id, timestamp`**

Firestore (`devices/{device_id}/...`) supplies the associated configuration and
run metadata. Local CSV/backup files and recovery snapshots provide separate
evidence and are always preserved during parallel background upload and
reconciliation. See [Cloud Data Architecture](CLOUD_DATA_ARCHITECTURE.md) for
the full v2 specification and measured savings (−81.2% logical storage,
2,048× fewer rows, direct band extraction without `GROUP BY`/`ARRAY_AGG`).

```mermaid
flowchart LR
    Spectrometer --> UI[Desktop acquisition and upload queue]
    UI --> Local[Local spectra and recovery evidence]
    UI --> Measurements[measurements table]
    UI --> Verify[Reconciliation and verification]
    Measurements --> Verify
    Verify --> Registry[Firestore run registry]
    Measurements --> Portal[Portal queries and analysis]
    Registry --> Portal
    Measurements --> Worker[Private calibration recovery worker]
    Worker --> Results[calibration_recovery_results]
    Results --> UI
```

## Portal queries and refresh

Overview loads the latest measurement and chronograms for the selected device.
The implementation on the integrated branch keeps the small graphs in each
browser's memory, uses a two-hour window, merges a five-minute overlapping
increment when a new acquisition is found and groups compatible spectral bands
into one query. Every six hours it reconciles the complete window, and a
truncated increment triggers a rebuild. A measurement inserted more than five
minutes late can be absent until that reconciliation. The expanded dialog can
query a broader window. The cached entries are calculated areas and measurement identities, not full spectra.
Page reloads and filter changes invalidate cached data.
The browser still checks for a latest measurement, and other workspaces and
users issue their own queries.

## Migration to Nested v2 Schema (14 December 2026)

On 14 December 2026, `gelp_lab.measurements` in `gelp-dev` was migrated from
37,096,512 flat rows (3.02 GB logical, unclustered) to **18,115 nested rows**
(567.39 MB logical, clustered by `configuration_id, timestamp`) with 0 point
discrepancies. Both the portable instrument (`gelp/cloud/bigquery/measurements.py`,
`sequence_reconciliation.py`) and the web portal (`portal/measurements/spectra.py`
using NumPy `np.searchsorted`, plus shared `VERIFIED_SPECTRA_CACHE` across
Calibrations and Experimental) now read and write the nested v2 schema directly.
A temporary backup table (`gelp_lab.measurements_flat_backup_20261214`) is
retained until live instrument uploads are verified.

### Historical note (pre-migration baseline, 10 December 2026)

On 10 December 2026, read-only table metadata showed the legacy flat `gelp_lab.measurements`
had 3,169,368,960 logical bytes and no physical partitioning or clustering. A
BigQuery dry-run of the grouped query estimated a full-table scan. Therefore,
on that table a shorter time filter or `LIMIT` did not by itself guarantee
fewer billed bytes: the reliable improvement was fewer query jobs, subject to
BigQuery cache hits and actual billing.

The December report supplied on that date recorded 11.86 TiB of BigQuery
Analysis and €74.19 for that SKU, which motivated the migration to the nested
clustered v2 schema and server-side caching (`portal/cloud/cache.py`).

See [sequence recovery](SCHEDULE_RECOVERY.md), [analysis registry review](ANALYSIS_SEQUENCE_REVIEW.md)
and [development](DEVELOPMENT.md) for verification and maintenance details.

See the [query and upload review](QUERY_OPTIMIZATION.md) for pagination, refresh and verification costs.
