"""Flask entry point for the GELP laboratory portal."""

import gzip
import os

from flask import Flask, jsonify, request, send_from_directory

from portal.auth import auth_bp, configure_app_auth
from portal.calibrations.routes import bp as calibrations
from portal.cloud import clients as cloud
from portal.devices import routes as devices
from portal.experimental.routes import bp as experimental
from portal.position_scan.routes import init_app as init_position_scan
from portal.remote_schedule.routes import bp as remote_schedule
from portal.spectral_blocks.routes import bp as spectral_blocks
from portal.tuning.routes import bp as tuning

PORTAL_PUBLIC_URL = "https://lab-portal-474692018619.europe-west1.run.app/"

app = Flask(__name__)
configure_app_auth(app)
app.register_blueprint(auth_bp)
app.register_blueprint(devices.bp)
app.register_blueprint(spectral_blocks)
app.register_blueprint(calibrations)
app.register_blueprint(experimental)
app.register_blueprint(tuning)
app.register_blueprint(remote_schedule)


_COMPRESSIBLE_PREFIXES = (
    "application/json",
    "text/",
    "application/javascript",
    "image/svg+xml",
)


@app.after_request
def apply_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.path.startswith("/api/auth/") or request.path.startswith("/api/remote-schedule/"):
        response.headers.setdefault("Cache-Control", "no-store")
    elif request.path.startswith("/static/") or request.path == "/logo.png":
        response.headers.setdefault("Cache-Control", "public, max-age=3600")
    if (
        not response.direct_passthrough
        and not response.is_streamed
        and (response.mimetype or "") != "text/event-stream"
        and "Content-Encoding" not in response.headers
        and 200 <= response.status_code < 300
        and "gzip" in request.headers.get("Accept-Encoding", "").lower()
        and (response.mimetype or "").startswith(_COMPRESSIBLE_PREFIXES)
    ):
        body = response.get_data()
        if len(body) >= 500:
            compressed = gzip.compress(body, compresslevel=5)
            if len(compressed) < len(body):
                response.set_data(compressed)
                response.headers["Content-Encoding"] = "gzip"
                response.headers["Content-Length"] = str(len(compressed))
                response.vary.add("Accept-Encoding")
    return response


@app.get("/")
def index():
    return jsonify(
        {
            "service": "gelp-lab-portal-backend",
            "status": "ok",
            "web_portal": PORTAL_PUBLIC_URL,
            "health": "/health",
        }
    )


@app.get("/logo.png")
def logo():
    return send_from_directory(".", "logo.png")


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


init_position_scan(
    app,
    bigquery_client=cloud.get_bigquery_client,
    firestore_client=cloud.get_firestore_client,
    table_id=cloud._measurements_table_id,
    time_window=devices._time_window_from_request,
    collection=cloud.FIRESTORE_COLLECTION,
)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)
