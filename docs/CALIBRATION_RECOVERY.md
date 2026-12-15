# Interrupted calibration recovery

Related: [Device-side schedule recovery](SCHEDULE_RECOVERY.md).

The interface verifies the acquired spectra against BigQuery and creates one Firestore document in `devices/{device_id}/recovery_requests/{request_id}` (Firestore v2; previously root `calibration_recovery_requests`) per device run, block and attempt. The interface derives a new request ID for protocol version 2 so that a legacy restart decision cannot be reused. An immutable acquisition list identifies the verified timestamps and configurations. Partial runs stay outside the completed calibration registry.

A Firestore document-created Eventarc trigger (`calibration-recovery-v2`, targeting `devices/{device_id}/recovery_requests/{request_id}`) invokes a private Cloud Run worker. It loads the verified spectra in the Mn 403.08 nm window directly from the nested BigQuery v2 `measurements` table, including neighboring wavelength samples for boundary interpolation, and integrates with a linear baseline. The worker uses a five-frame median filter. The first 15 measured frames estimate baseline and noise using the median and scaled median absolute deviation. Protocol version 2 counts the measured patterns sequentially from the first observed rise in this attempt. Each rise requires three filtered frames above baseline plus six noise widths. Three subsequent frames within three noise widths of baseline confirm the onset of blank and close that pattern, even when the blank stage is interrupted. These are software detection settings. The classifier checks the observed stage progression and returns an undetermined result when evidence cannot support an assignment.

The worker writes `identified` and the zero-based index of the next original pattern stage, skipping the observed blank, or `undetermined` and NULL when evidence is insufficient, or `no_remaining_pattern` and NULL when the final pattern has been confirmed, to `calibration_recovery_results` in the measurements dataset. Only after the BigQuery job succeeds does it mark the request document `result_ready=true`. Event redelivery looks up the deterministic BigQuery job ID in the result table's region; a terminally failed job advances to a new generation. The interface watches that document and also reads it on restart. It queries BigQuery using the request, attempt, run and device IDs and validates the stage against its local acquisition record. The notification never starts the pumps.

Provision the worker separately from the interactive portal with `tools/configure_calibration_recovery.sh` using an image containing this revision. Set PROJECT, REGION, IMAGE, SERVICE_ACCOUNT and FIRESTORE_LOCATION. The trigger identity needs permission to receive Eventarc events and invoke the worker. The worker needs access to the Firestore request and configuration records, BigQuery query jobs, the measurements table and the result table. The interface identity needs Firestore access and BigQuery result reads. Check service and trigger locations against the actual Firestore database and use an authenticated worker. The configuration script is an explicit deployment action.

Cloud Run logs record request processing, BigQuery confirmation, Firestore notification and errors. The interface logs receipt and validation of the result. A successful notification only confirms the service steps completed, not hydraulic operation. Isolation and scaling across multiple devices will be reviewed in future work.


If processing or result notification fails, the worker logs the exception and
tries to set `worker_error=processing_failed` on the same request. The device
can log this generic signal after checking the request identity; no exception
text is sent. The worker still returns HTTP 500 for Eventarc retry. Failure to
write the signal is logged separately, so a Firestore outage can prevent delivery.
A later `result_ready=true` takes precedence over any earlier error signal; the
device must still validate the BigQuery result before continuing. This behavior
requires both the updated worker and updated interface to be deployed.
