# Portal deployment and source branch

[Home](../README.md) · [Portal guide](GUIDE.md) ·
[Authentication](DEPLOYMENT.md)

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

---

# Local portal access and Google Cloud identity

## How local access works

`local_portal.py` reads the developer credential only to request a short-lived token
for the existing Cloud Run service account (service-account impersonation). The
Firestore and BigQuery clients explicitly receive the target identity, not the
developer identity. Tokens last 15 minutes and refresh automatically in memory.
The developer credential already permitted this operation when it was checked on
2026-11-03; no new IAM grant was needed then.

The launcher does not edit the credential file, create service-account keys, change
IAM, deploy revisions or update Cloud Run configuration. If obtaining the target
token fails, startup stops rather than using another identity. Flask `.env` loading
is disabled to prevent old environment files from changing credential selection.

On Windows, `local_portal.py` also loads missing portal authentication variables
(`PORTAL_SECRET_KEY`, `PORTAL_ADMIN_USER`, `PORTAL_ADMIN_PASSWORD_HASH`,
`PORTAL_ADMIN_PASSWORD`, `PORTAL_AUTH_USERS_JSON`) from the current Windows user
environment (`HKCU\Environment`) so admin credentials can stay outside Git and
OneDrive. See [portal technical notes](TECHNICAL.md) for credential variables.

Cloud Run continues running `app:app` through Gunicorn. Its Dockerfile does not copy
`local_portal.py`, the local launcher or developer credentials. The existing
`service_account.json` remains excluded from Git and the Docker build context.
The local process must be trusted: it can read the developer key even though its
database clients use the portal identity.

The relevant implementation is in [`local_portal.py`](../../local_portal.py),
[`lanzar_portal.sh`](../../lanzar_portal.sh), and
[`portal/cloud/clients.py`](../../portal/cloud/clients.py). Return to the
[portal technical notes](TECHNICAL.md) for portal details, [development](../analysis/DEVELOPMENT.md) for verification, and [deployment](DEPLOYMENT.md) for the remote branch deployment flow.
