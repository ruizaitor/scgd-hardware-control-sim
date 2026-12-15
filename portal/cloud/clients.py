"""Shared Cloud clients and measurement table settings."""

import os

from google.cloud import bigquery, firestore

BIGQUERY_PROJECT = os.environ.get("BIGQUERY_PROJECT")
BIGQUERY_DATASET = os.environ.get("BIGQUERY_DATASET", "gelp_lab")
MEASUREMENTS_TABLE = os.environ.get("MEASUREMENTS_TABLE", "measurements")
FIRESTORE_COLLECTION = os.environ.get("FIRESTORE_COLLECTION", "device_configuration")
DEFAULT_SPECTRUM_DATA_LIMIT = "25"
MAX_SPECTRUM_DATA_LIMIT = 25
_bigquery_client = None
_firestore_client = None
_guest_bigquery_client = None
_guest_firestore_client = None
# Read-only identity used for non-admin HTTP requests (Guest or anonymous).
GUEST_SERVICE_ACCOUNT = os.environ.get("PORTAL_VIEWER_SERVICE_ACCOUNT")
_GUEST_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]


def _viewer_service_account():
    return GUEST_SERVICE_ACCOUNT or os.environ.get("PORTAL_VIEWER_SERVICE_ACCOUNT")


def _use_read_only_client():
    """In any HTTP request context, only an authenticated admin gets the write identity."""
    from flask import has_request_context

    from portal.auth import is_admin_session

    if not has_request_context():
        return False
    return not is_admin_session()


def _guest_credentials(target_principal):
    """Impersonate the read-only service account from the runtime identity."""
    import google.auth
    from google.auth import impersonated_credentials

    source, _ = google.auth.default()
    return impersonated_credentials.Credentials(
        source_credentials=source,
        target_principal=target_principal,
        target_scopes=_GUEST_SCOPES,
    )


def _google_credentials_missing(exc):
    message = str(exc).lower()
    return (
        "default credentials were not found" in message
        or "could not automatically determine credentials" in message
        or "application default credentials" in message
        or "adc" in message
    )


def _resolve_read_only_target():
    viewer_sa = _viewer_service_account()
    if viewer_sa:
        return viewer_sa
    if os.environ.get("K_SERVICE"):
        raise RuntimeError(
            "PORTAL_VIEWER_SERVICE_ACCOUNT must be configured in Cloud Run for non-admin requests"
        )
    return None


def get_bigquery_client():
    """Use the Cloud Run runtime service account through ADC."""
    global _bigquery_client, _guest_bigquery_client
    if BIGQUERY_PROJECT is None:
        return None
    if _use_read_only_client():
        viewer_sa = _resolve_read_only_target()
        if viewer_sa:
            if _guest_bigquery_client is None:
                try:
                    _guest_bigquery_client = bigquery.Client(
                        project=BIGQUERY_PROJECT,
                        credentials=_guest_credentials(viewer_sa),
                    )
                except Exception as exc:
                    if _google_credentials_missing(exc):
                        return None
                    raise
            return _guest_bigquery_client
    if _bigquery_client is None:
        try:
            _bigquery_client = bigquery.Client(project=BIGQUERY_PROJECT)
        except Exception as exc:
            if _google_credentials_missing(exc):
                return None
            raise
    return _bigquery_client


def get_firestore_client():
    """Use the same Cloud Run identity to read Firestore."""
    global _firestore_client, _guest_firestore_client
    if BIGQUERY_PROJECT is None:
        return None
    if _use_read_only_client():
        viewer_sa = _resolve_read_only_target()
        if viewer_sa:
            if _guest_firestore_client is None:
                try:
                    _guest_firestore_client = firestore.Client(
                        project=BIGQUERY_PROJECT,
                        credentials=_guest_credentials(viewer_sa),
                    )
                except Exception as exc:
                    if _google_credentials_missing(exc):
                        return None
                    raise
            return _guest_firestore_client
    if _firestore_client is None:
        try:
            _firestore_client = firestore.Client(project=BIGQUERY_PROJECT)
        except Exception as exc:
            if _google_credentials_missing(exc):
                return None
            raise
    return _firestore_client


def _measurements_table_id(client):
    return f"`{client.project}.{BIGQUERY_DATASET}.{MEASUREMENTS_TABLE}`"
