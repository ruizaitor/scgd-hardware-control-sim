# Data management and cache plan

[Home](../README.md) · [Query and upload review](QUERY_OPTIMIZATION.md) ·
[BigQuery](BIGQUERY_GUIDE.md) · [Firestore](FIRESTORE_GUIDE.md)

This document records the data-management plan and the parts already implemented
locally. It does not claim that the current Cloud Run revision contains these
changes: deployment still requires a push to the remote `main` branch and a
successful Cloud Build run. No production database migration has been performed.

## Implemented in the current repository

- Overview keeps its area series in a browser-local cache, requests incremental
  updates during refresh and performs a bounded reconciliation instead of
  rebuilding every chart for each update.
- Overview and calibration calculations can retrieve complete spectra through
  `/api/spectral-blocks/start` and `/api/spectral-blocks/next`. The server
  returns bounded pages and signs continuation cursors; the browser stores raw
  blocks and derived area series independently.
- Raw spectra use an LRU cache with a configurable byte budget (64 MiB by
  default); derived series use a separate budget (8 MiB by default). Eviction
  removes only disposable browser data. An evicted block can be restored using
  its signed page cursor without starting a new BigQuery query.
- The server limits concurrent block reads, validates acquisition identity and
  registry version, rejects incomplete or non-finite spectra, and never treats
  browser-calculated values as cloud verification.
- Sample-run discovery and the staged device/year/month selectors apply their
  filters before reading the relevant data. Incomplete and manually reviewed
  executions remain distinguishable.

The implementation is covered by focused cache, spectral-block, Overview,
month-filter and partition-review tests. These are offline or mocked checks;
they do not measure production bytes billed, browser heap use or Cloud Run
deployment behavior.

## Goals and agreed behavior

- Overview loads neither the latest spectrum nor chronograms until the user
  selects a device and requests **Refresh**. Show only `SAMPLE_CHRONOGRAM`
  executions, including both sample and blank stages. Mark and prioritize the
  relevant integration time with a star and explanatory tooltip. Identify the
  type and execution explicitly, rather than inferring them only from the
  integration time; handle multiple applicable times.
- Preload the device list only. Other discovery proceeds by device, year and
  one or more months (the current month selected initially), followed by an
  execution and its data. Apply time filters in the database, not just in the
  browser; preserve incomplete/provisional versus verified distinctions.
- Support future calibrations larger than 1,800 spectra. There is **no maximum
  spectrum count**: bound working memory by bytes and evict reusable cached data,
  without silently omitting acquisitions or discarding authoritative data.
- Cache complete spectra in the browser so other spectral lines can be computed
  without repeated queries while their blocks remain cached. Preserve the exact
  wavelength axis and intensity values, calibration boundaries, neighboring
  point interpolation, baseline and acquisition order. Share an axis only after
  proving it is identical. A browser cache is disposable; cloud and local
  acquisition evidence remain authoritative.
- Retain the derived per-acquisition area chronogram independently of raw
  spectrum blocks. Recompute time-window and pulse adjustments from this series
  without reloading raw spectra, as long as its input identity, spectral
  integration limits, baseline and processing parameters remain unchanged.
  Changing spectral bounds or the underlying data invalidates the affected
  derived values; retain gaps and verification state.
- Preserve 64-bit values as the reference for source data and scientific
  calculations. Evaluate lower precision only through a documented comparison
  on representative real data and with agreed analytical tolerances; never
  alter cloud or local acquisition evidence for a cache optimization.

## Stages

1. **Establish a baseline.** Inventory the live table and Firestore metadata,
   query shapes, billing, current client and Cloud Run memory, and actual
   acquisition sizes. Capture representative calibration and sample data.
2. **Agree the block contract before implementation.** Specify block identity,
   exact numerical encoding, stable ordering, continuation, integrity, cache
   invalidation, late arrival and retry semantics. Compare transfer, parsing,
   peak memory and billed bytes on real representative data. Decide how to
   handle a block that exceeds the browser's budget and incomplete sequences.
3. **Implement and test the bounded browser cache.** **Implemented locally.**
   Use a configurable byte
   budget and an eviction policy; free old blocks when needed, reload evicted
   data on demand and prevent stale data crossing devices or executions. No
   fixed byte threshold is selected until measurements support it. Avoid
   retaining complete per-user runs in Cloud Run; use bounded incremental
   transfer and limit concurrent requests as needed.
4. **Update discovery and Overview.** **Implemented locally.** Apply staged filters, explicit Refresh,
   sample-run identification and the integration-time marker consistently in
   UI and server endpoints. Preserve both blank and sample stages. Test empty,
   historical, multi-month, delayed and incomplete data and timezone boundaries.
5. **Evaluate storage layout in isolation.** Compare current storage with a
   test table partitioned by measurement time at daily and monthly granularity
   and appropriate clustering. Test recent streaming data, late uploads,
   multi-month selections, capture verification and query pruning. A UI month
   selection does not predetermine physical partition granularity.
6. **Design coordinated migration.** Inventory and update writers, portal
   readers, verification, repair, recovery worker and indexes together. Compare
   old and new results, point digests and billed bytes, preserve recoverable
   local data and provide rollback. Do not silently drop records or weaken
   recovery. Production migration requires a separately reviewed cutover.

## Acceptance checks

Use representative real data, simulated failure cases and bounded-memory tests.
Compare local calculations with existing interpolation and calibration results;
verify duplicate, late and missing data, cancellation and repeated selection;
measure peak browser and server memory, request count, transferred bytes and
BigQuery billed bytes. Distinguish offline tests, read-only cloud checks and
live deployment. A successful dry-run alone does not demonstrate savings or
correct results.
