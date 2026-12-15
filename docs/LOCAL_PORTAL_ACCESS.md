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
OneDrive. See [portal technical notes](../PORTAL.md) for credential variables.

Cloud Run continues running `app:app` through Gunicorn. Its Dockerfile does not copy
`local_portal.py`, the local launcher or developer credentials. The existing
`service_account.json` remains excluded from Git and the Docker build context.
The local process must be trusted: it can read the developer key even though its
database clients use the portal identity.

The relevant implementation is in [`local_portal.py`](../local_portal.py),
[`lanzar_portal.sh`](../lanzar_portal.sh), and
[`portal/cloud/clients.py`](../portal/cloud/clients.py). Return to the
[portal technical notes](../PORTAL.md) for portal details, [development](DEVELOPMENT.md) for verification, and [deployment](DEPLOYMENT.md) for the remote branch deployment flow.
