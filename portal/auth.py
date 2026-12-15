"""Session authentication, role separation (Admin vs Guest), and CSRF protection."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from datetime import timedelta
from functools import wraps
from typing import Any

from flask import Blueprint, current_app, jsonify, request, session
from werkzeug.security import check_password_hash, generate_password_hash

logger = logging.getLogger(__name__)

AUTH_CONFIG_KEY = "PORTAL_AUTH_CONFIG"
_HASH_PREFIXES = ("scrypt:", "pbkdf2:", "argon2:")
_DUMMY_PASSWORD_HASH = generate_password_hash("gelp-portal-timing-shield-placeholder")
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

auth_bp = Blueprint("portal_auth", __name__)


class _LoginRateLimiter:
    """Thread-safe sliding-window rate limiter keyed by client IP."""

    def __init__(
        self,
        max_attempts: int = 5,
        window_seconds: int = 300,
        max_keys: int = 10_000,
    ) -> None:
        self._max_attempts = max(1, int(max_attempts))
        self._window_seconds = max(1, int(window_seconds))
        self._max_keys = max(100, int(max_keys))
        self._attempts: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def configure(self, max_attempts: int, window_seconds: int) -> None:
        with self._lock:
            self._max_attempts = max(1, int(max_attempts))
            self._window_seconds = max(1, int(window_seconds))

    def _prune(self, bucket: deque[float], now: float) -> None:
        cutoff = now - self._window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def check(self, key: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        with self._lock:
            bucket = self._attempts.get(key)
            if not bucket:
                return True, 0
            self._prune(bucket, now)
            if not bucket:
                self._attempts.pop(key, None)
                return True, 0
            if len(bucket) >= self._max_attempts:
                retry_after = max(1, int(self._window_seconds - (now - bucket[0])) + 1)
                return False, retry_after
            return True, 0

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            if key not in self._attempts and len(self._attempts) >= self._max_keys:
                stale = [
                    k
                    for k, b in self._attempts.items()
                    if not b or b[-1] <= now - self._window_seconds
                ]
                for k in stale:
                    self._attempts.pop(k, None)
                if len(self._attempts) >= self._max_keys:
                    oldest_key = next(iter(self._attempts))
                    self._attempts.pop(oldest_key, None)
            bucket = self._attempts.setdefault(key, deque())
            self._prune(bucket, now)
            bucket.append(now)

    def clear(self, key: str) -> None:
        with self._lock:
            self._attempts.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._attempts.clear()


_rate_limiter = _LoginRateLimiter()


def reset_rate_limiter() -> None:
    """Reset all tracked login failures (intended for unit tests)."""
    _rate_limiter.reset()


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _ensure_password_hash(secret_value: str) -> str:
    if not isinstance(secret_value, str) or not secret_value:
        raise ValueError("Password value must be a non-empty string")
    if secret_value.startswith(_HASH_PREFIXES):
        return secret_value
    return generate_password_hash(secret_value)


def _normalize_users_map(raw_users: dict[str, Any]) -> dict[str, dict[str, str]]:
    users: dict[str, dict[str, str]] = {}
    for username, entry in raw_users.items():
        if not isinstance(username, str) or not username.strip():
            continue
        clean_user = username.strip()
        if isinstance(entry, str) and entry:
            users[clean_user] = {
                "password_hash": _ensure_password_hash(entry),
                "role": "admin",
            }
        elif isinstance(entry, dict):
            pw = entry.get("password_hash") or entry.get("password")
            if isinstance(pw, str) and pw:
                role = str(entry.get("role") or "admin").strip().lower()
                if role not in {"admin", "guest"}:
                    role = "admin"
                users[clean_user] = {
                    "password_hash": _ensure_password_hash(pw),
                    "role": role,
                }
    return users


def _load_users_from_env() -> dict[str, dict[str, str]]:
    raw_users: dict[str, Any] = {}

    users_json = os.environ.get("PORTAL_AUTH_USERS_JSON", "").strip()
    if users_json:
        try:
            parsed = json.loads(users_json)
            if isinstance(parsed, dict):
                raw_users.update(parsed)
            else:
                logger.warning("PORTAL_AUTH_USERS_JSON must be a JSON object; ignoring")
        except json.JSONDecodeError:
            logger.warning("Failed to parse PORTAL_AUTH_USERS_JSON; ignoring")

    admin_user = os.environ.get("PORTAL_ADMIN_USER", "").strip()
    admin_pw_hash = os.environ.get("PORTAL_ADMIN_PASSWORD_HASH", "").strip()
    admin_pw = os.environ.get("PORTAL_ADMIN_PASSWORD", "")
    if admin_user and (admin_pw_hash or admin_pw):
        raw_users[admin_user] = {
            "password_hash": admin_pw_hash or admin_pw,
            "role": "admin",
        }

    return _normalize_users_map(raw_users)


def configure_app_auth(
    app,
    *,
    users: dict[str, Any] | None = None,
    secret_key: str | None = None,
    guest_enabled: bool | None = None,
    max_attempts: int | None = None,
    window_seconds: int | None = None,
) -> dict[str, Any]:
    """Configure Flask session security and portal auth credentials."""
    resolved_secret = secret_key or os.environ.get("PORTAL_SECRET_KEY", "").strip()
    if not resolved_secret:
        resolved_secret = secrets.token_hex(32)
        logger.warning(
            "PORTAL_SECRET_KEY is not set; using an ephemeral secret key. "
            "Sessions will not persist across restarts."
        )

    app.secret_key = resolved_secret
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = bool(os.environ.get("K_SERVICE")) or _parse_bool_env(
        "PORTAL_COOKIE_SECURE", False
    )
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=12)

    resolved_users = _normalize_users_map(users) if users is not None else _load_users_from_env()
    resolved_guest = (
        bool(guest_enabled)
        if guest_enabled is not None
        else _parse_bool_env("PORTAL_GUEST_ENABLED", True)
    )
    resolved_max_attempts = (
        int(max_attempts)
        if max_attempts is not None
        else int(os.environ.get("PORTAL_AUTH_MAX_ATTEMPTS", "5"))
    )
    resolved_window = (
        int(window_seconds)
        if window_seconds is not None
        else int(os.environ.get("PORTAL_AUTH_WINDOW_SECONDS", "300"))
    )
    _rate_limiter.configure(resolved_max_attempts, resolved_window)

    config = {
        "users": resolved_users,
        "guest_enabled": resolved_guest,
        "max_attempts": resolved_max_attempts,
        "window_seconds": resolved_window,
    }
    app.config[AUTH_CONFIG_KEY] = config
    return config


def _auth_config() -> dict[str, Any]:
    cfg = current_app.config.get(AUTH_CONFIG_KEY)
    if cfg is None:
        cfg = configure_app_auth(current_app)
    return cfg


def _client_ip() -> str:
    """Return client IP safely, trusting X-Forwarded-For only behind a configured proxy."""
    trust_proxy = bool(os.environ.get("K_SERVICE")) or _parse_bool_env("PORTAL_TRUST_PROXY", False)
    if trust_proxy:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            parts = [part.strip() for part in forwarded.split(",") if part.strip()]
            if parts:
                try:
                    hops = max(1, int(os.environ.get("PORTAL_TRUSTED_PROXY_HOPS", "1")))
                except ValueError:
                    hops = 1
                idx = -hops if len(parts) >= hops else 0
                return parts[idx]
    return request.remote_addr or "unknown"


def _find_user_constant_time(
    users: dict[str, dict[str, str]], candidate_username: str
) -> tuple[str | None, dict[str, str] | None]:
    matched_name: str | None = None
    matched_record: dict[str, str] | None = None
    candidate_bytes = candidate_username.encode("utf-8")
    for stored_name, record in users.items():
        if hmac.compare_digest(stored_name.encode("utf-8"), candidate_bytes):
            matched_name = stored_name
            matched_record = record
    return matched_name, matched_record


def verify_admin_credentials(username: str, password: str) -> tuple[bool, str | None]:
    """Verify administrator credentials with constant-time comparison and timing shield."""
    if not isinstance(username, str) or not isinstance(password, str):
        check_password_hash(_DUMMY_PASSWORD_HASH, "invalid")
        return False, None

    clean_user = username.strip()
    users = _auth_config().get("users", {})
    matched_name, record = _find_user_constant_time(users, clean_user)

    if not clean_user or not password or record is None:
        check_password_hash(_DUMMY_PASSWORD_HASH, password or "invalid")
        return False, None

    password_ok = check_password_hash(record["password_hash"], password)
    is_admin_role = hmac.compare_digest(record.get("role", ""), "admin")
    if password_ok and is_admin_role and matched_name is not None:
        return True, matched_name
    return False, None


def is_admin_session() -> bool:
    return bool(
        session.get("role") == "admin"
        and session.get("username")
        and session.get("remote_session_id")
    )


def current_session_info() -> dict[str, Any]:
    """Serialize current session metadata safely (never exposing raw remote_session_id)."""
    cfg = _auth_config()
    role = session.get("role")
    username = session.get("username")
    remote_sid = session.get("remote_session_id")
    csrf_token = session.get("csrf_token")

    is_admin = bool(role == "admin" and username and remote_sid)
    is_guest = bool(role == "guest")
    authenticated = is_admin or is_guest

    if not authenticated:
        role = None
        username = None
        csrf_token = None

    preview = (
        f"{hashlib.sha256(str(remote_sid).encode('utf-8')).hexdigest()[:8]}…" if is_admin else None
    )
    return {
        "authenticated": authenticated,
        "role": role,
        "username": username,
        "is_admin": is_admin,
        "guest_enabled": bool(cfg.get("guest_enabled", True)),
        "csrf_token": csrf_token,
        "has_remote_session": is_admin,
        "remote_session_preview": preview,
    }


def admin_required(view_func):
    """Require an authenticated administrator session with a valid remote_session_id."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if is_admin_session():
            return view_func(*args, **kwargs)
        if session.get("role") == "guest":
            return jsonify({"error": "Administrator privileges required"}), 403
        return jsonify({"error": "Authentication required"}), 401

    return wrapped


def csrf_required(view_func):
    """Validate X-CSRF-Token header against session csrf_token on mutating requests."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if request.method in _MUTATING_METHODS:
            expected = session.get("csrf_token")
            provided = request.headers.get("X-CSRF-Token", "")
            if (
                not isinstance(expected, str)
                or not expected
                or not isinstance(provided, str)
                or not provided
                or not hmac.compare_digest(expected, provided)
            ):
                return jsonify({"error": "Invalid or missing CSRF token"}), 403
        return view_func(*args, **kwargs)

    return wrapped


@auth_bp.get("/api/auth/session")
def get_auth_session():
    return jsonify(current_session_info())


@auth_bp.post("/api/auth/login")
def post_auth_login():
    client_ip = _client_ip()
    allowed, retry_after = _rate_limiter.check(client_ip)
    if not allowed:
        response = jsonify(
            {
                "error": "Too many failed login attempts. Try again later.",
                "retry_after_seconds": retry_after,
            }
        )
        response.headers["Retry-After"] = str(retry_after)
        return response, 429

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "JSON body with username and password is required"}), 400

    username = payload.get("username")
    if username is None:
        username = payload.get("email", "")
    password = payload.get("password", "")

    if not isinstance(username, str) or not isinstance(password, str):
        return jsonify({"error": "Username and password must be strings"}), 400

    ok, matched_username = verify_admin_credentials(username, password)
    if not ok or matched_username is None:
        _rate_limiter.record_failure(client_ip)
        return jsonify({"error": "Invalid administrator credentials"}), 401

    _rate_limiter.clear(client_ip)
    session.clear()
    session.permanent = True
    session["role"] = "admin"
    session["username"] = matched_username
    session["remote_session_id"] = secrets.token_urlsafe(32)
    session["csrf_token"] = secrets.token_urlsafe(32)

    return jsonify(current_session_info()), 200


@auth_bp.post("/api/auth/guest")
def post_auth_guest():
    cfg = _auth_config()
    if not cfg.get("guest_enabled", True):
        return jsonify({"error": "Guest access is disabled"}), 403

    session.clear()
    session.permanent = True
    session["role"] = "guest"
    session["username"] = "Guest"
    session["remote_session_id"] = None
    session["csrf_token"] = secrets.token_urlsafe(32)

    return jsonify(current_session_info()), 200


@auth_bp.post("/api/auth/logout")
def post_auth_logout():
    # Reject cross-site logout attempts (CSRF defense-in-depth).
    sec_fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        return jsonify({"error": "Cross-site logout request rejected"}), 403

    origin = request.headers.get("Origin", "").strip()
    if origin:
        trust_proxy = bool(os.environ.get("K_SERVICE")) or _parse_bool_env(
            "PORTAL_TRUST_PROXY", False
        )
        forwarded_proto = (
            request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
            if trust_proxy
            else ""
        )
        scheme = forwarded_proto if forwarded_proto in {"http", "https"} else request.scheme
        expected_origin = f"{scheme}://{request.host}"
        if not hmac.compare_digest(origin.rstrip("/"), expected_origin.rstrip("/")):
            return jsonify({"error": "Invalid request origin"}), 403

    provided_csrf = request.headers.get("X-CSRF-Token")
    if provided_csrf is not None:
        expected_csrf = session.get("csrf_token")
        if (
            not isinstance(expected_csrf, str)
            or not expected_csrf
            or not hmac.compare_digest(expected_csrf, provided_csrf)
        ):
            return jsonify({"error": "Invalid CSRF token"}), 403

    session.clear()
    return jsonify({"ok": True, **current_session_info()}), 200
