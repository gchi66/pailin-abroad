"""Account-bound notification installations; no notification sending here."""
from hashlib import sha256
import re
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Blueprint, jsonify, request, current_app

from app.supabase_client import create_auth_client, supabase_admin

notification_devices = Blueprint("notification_devices", __name__)
TOKEN_RE = re.compile(r"^(?:ExponentPushToken|ExpoPushToken)\[[A-Za-z0-9_-]{10,200}\]$")
SECRET_RE = re.compile(r"^[0-9a-f]{64}$")


def authenticated_user():
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    try:
        response = create_auth_client().auth.get_user(token.strip())
        return str(response.user.id) if response.user else None
    except Exception:
        return None


def payload(required, optional=()):
    if request.content_length is not None and request.content_length > 4096:
        raise ValueError("Registration payload is too large")
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) - set(required) - set(optional) or set(required) - set(data):
        raise ValueError("Invalid registration fields")
    try:
        data["installation_id"] = str(UUID(data["installation_id"]))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid installation_id") from None
    secret = data.pop("installation_secret")
    if not isinstance(secret, str) or not SECRET_RE.fullmatch(secret):
        raise ValueError("Invalid installation credentials")
    data["secret_hash"] = sha256(secret.encode()).hexdigest()
    version = data["binding_version"]
    if type(version) is not int or not 1 <= version <= 9_007_199_254_740_991:
        raise ValueError("Invalid binding_version")
    return data


def server_failure(exc):
    code = str(getattr(exc, "code", ""))
    if code == "40001":
        return jsonify({"error": "Device association changed; refresh registration", "code": "stale_device_binding"}), 409
    if code == "28000":
        return jsonify({"error": "Invalid installation credentials"}), 403
    # Do not log exception details: RPC arguments contain tokens and secret hashes.
    current_app.logger.warning("Notification device operation failed (%s)", type(exc).__name__)
    return jsonify({"error": "Device registration is temporarily unavailable"}), 503


@notification_devices.post("/api/app/notifications/devices/register")
def register_device():
    user_id = authenticated_user()
    if not user_id:
        return jsonify({"error": "Sign in to register this device"}), 401
    try:
        data = payload({"installation_id", "installation_secret", "binding_version", "platform",
                        "permission_status", "language", "timezone"}, {"expo_push_token"})
        if data["platform"] not in ("ios", "android"):
            raise ValueError("Unsupported platform")
        if data["permission_status"] not in ("granted", "provisional", "denied"):
            raise ValueError("Invalid permission_status")
        token = data.get("expo_push_token")
        if token is not None and (not isinstance(token, str) or not TOKEN_RE.fullmatch(token)):
            raise ValueError("Invalid Expo push token")
        if data["permission_status"] != "denied" and not token:
            raise ValueError("An Expo push token is required when notifications are allowed")
        if data["language"] not in ("en", "th"):
            raise ValueError("Unsupported language")
        name = data["timezone"]
        if not isinstance(name, str) or not (name == "UTC" or re.fullmatch(r"[A-Za-z_+-]+/[A-Za-z0-9_+/-]+", name)):
            raise ValueError("An IANA timezone name is required")
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Invalid timezone") from None
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid device registration; check identifiers, permission, language and timezone"}), 400
    try:
        result = supabase_admin.rpc("register_notification_device", {
            "p_user_id": user_id, "p_installation_id": data["installation_id"],
            "p_secret_hash": data["secret_hash"], "p_binding_version": data["binding_version"],
            "p_token": token, "p_platform": data["platform"], "p_permission": data["permission_status"],
            "p_timezone": name, "p_language": data["language"],
        }).execute()
        return jsonify(result.data), 200
    except Exception as exc:
        return server_failure(exc)


@notification_devices.post("/api/app/notifications/devices/deactivate")
def deactivate_device():
    try:
        data = payload({"installation_id", "installation_secret", "binding_version", "platform"})
        if data["platform"] not in ("ios", "android"):
            raise ValueError("Unsupported platform")
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid device deactivation"}), 400
    try:
        supabase_admin.rpc("deactivate_notification_device", {
            "p_installation_id": data["installation_id"], "p_secret_hash": data["secret_hash"],
            "p_binding_version": data["binding_version"],
            "p_platform": data["platform"],
        }).execute()
        # Same response for stale/unknown installations and mismatched secrets.
        return jsonify({"deactivated": True}), 200
    except Exception as exc:
        return server_failure(exc)
