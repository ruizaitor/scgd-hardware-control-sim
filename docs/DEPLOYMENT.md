# Portal deployment and source branch

[Home](../README.md) · [Portal guide](../PORTAL_GUIDE.md) ·
[Authentication](../AUTENTIFICACION.md)

The portal's source is the remote repository's `main` branch. A local change
or commit does not update the cloud portal. Push the reviewed commit to `main`
on the repository remote (`origin`, or the configured upstream remote). The
Cloud Build trigger detects that push, builds the portal image from
`cloudbuild.yaml`, publishes it to Artifact Registry and updates Cloud Run.

On 10 December 2026, read-only inspection confirmed that the enabled
`lab-portal-cloud-run` trigger in `europe-west1` listens for `^main$`. A push
starts the deployment process; it does not guarantee success. Check the build
result and active Cloud Run revision before assuming the new code is live.
The private calibration recovery worker has its own lifecycle (Eventarc trigger
`calibration-recovery-v2` on `devices/{device_id}/recovery_requests/{request_id}`).

## Runtime & Service Account Configuration (v2)

- **Cloud Run (`cloudbuild.yaml` / `Dockerfile`)**: runs `gunicorn --workers 1 --threads 8 --timeout 180` with `--cpu 1`, `--memory 512Mi`, `--concurrency 16`, `--min-instances 0`, `--max-instances 10`, and `BIGQUERY_PROJECT=gelp-dev`.
- **Dedicated runtime service account**: `lab-portal-sa@gelp-dev.iam.gserviceaccount.com` (`roles/bigquery.jobUser`, conditional `roles/bigquery.dataEditor` restricted to `gelp_lab`, `roles/datastore.user`, per-secret `roles/secretmanager.secretAccessor` on the 3 portal secrets, and `roles/iam.serviceAccountTokenCreator` to impersonate `lab-portal-viewer`).
- **Guest / non-admin read-only service account**: `lab-portal-viewer@gelp-dev.iam.gserviceaccount.com` (`roles/bigquery.jobUser`, conditional `roles/bigquery.dataViewer` on `gelp_lab`, `roles/datastore.viewer`), selected automatically via `PORTAL_VIEWER_SERVICE_ACCOUNT` in `portal/cloud/clients.py` (fail-closed in Cloud Run).
- **Deploy & instrument service account**: `firebase-adminsdk-fbsvc@gelp-dev.iam.gserviceaccount.com` holds `roles/iam.serviceAccountUser`, `roles/run.admin`, `roles/artifactregistry.writer`, `roles/logging.logWriter`, `roles/firebaserules.admin` (to publish `firestore.rules` automatically via `firebase-tools` in `cloudbuild.yaml`), `roles/bigquery.jobUser`, conditional `roles/bigquery.dataEditor` on `gelp_lab`, and `roles/iam.serviceAccountTokenCreator` (`secretmanager.admin`, `cloudfunctions.developer`, and `bigquery.admin` removed).
- **Portable instrument sync**: after pushing and deploying a v2 schema update, pull the latest commit on the portable Raspberry Pi / laptop so both sides share the BigQuery v2 nested schema, Firestore `devices/{device_id}` hierarchy, `schedule_sequences.json` sync, and Remote Connect/Disconnect toggle.
