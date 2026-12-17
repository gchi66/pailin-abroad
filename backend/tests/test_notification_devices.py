from hashlib import sha256
from importlib import import_module
from types import SimpleNamespace

from flask import Flask
import pytest

devices = import_module("app.notification_devices")
USER = "00000000-0000-0000-0000-000000000001"
INSTALL = "10000000-0000-0000-0000-000000000001"
SECRET = "a" * 64
BASE = {"installation_id": INSTALL, "installation_secret": SECRET, "binding_version": 1,
        "platform": "ios", "permission_status": "granted", "expo_push_token": "ExponentPushToken[test-device-token]",
        "language": "th", "timezone": "Asia/Bangkok"}


def client(monkeypatch, *, user=USER, failure=None):
    calls = []
    class DB:
        def rpc(self, name, params):
            calls.append((name, params))
            def execute():
                if failure:
                    raise failure
                return SimpleNamespace(data={"device_id": "saved-device", "active": True, "binding_version": 1})
            return SimpleNamespace(execute=execute)
    monkeypatch.setattr(devices, "supabase_admin", DB())
    def get_user(token):
        if token != "valid-login":
            raise ValueError("invalid JWT")
        return SimpleNamespace(user=SimpleNamespace(id=user) if user else None)
    monkeypatch.setattr(devices, "create_auth_client", lambda: SimpleNamespace(auth=SimpleNamespace(get_user=get_user)))
    app = Flask(__name__)
    app.register_blueprint(devices.notification_devices)
    return app.test_client(), calls


def register(c, payload=BASE, token="valid-login"):
    return c.post("/api/app/notifications/devices/register", json=payload,
                  headers={"Authorization": f"Bearer {token}"} if token else {})


def test_registration_uses_verified_user_and_hashes_installation_secret(monkeypatch):
    c, calls = client(monkeypatch)
    result = register(c)
    assert result.status_code == 200
    name, params = calls[0]
    assert name == "register_notification_device"
    assert params["p_user_id"] == USER
    assert params["p_secret_hash"] == sha256(SECRET.encode()).hexdigest()
    assert "installation_secret" not in params
    assert params["p_token"] == BASE["expo_push_token"]
    assert SECRET not in result.get_data(as_text=True)


@pytest.mark.parametrize("token", [None, "expired-login"])
def test_missing_or_invalid_login_never_writes(monkeypatch, token):
    c, calls = client(monkeypatch)
    assert register(c, token=token).status_code == 401
    assert not calls


@pytest.mark.parametrize("change", [
    {"user_id": "another-user"}, {"platform": "web"}, {"permission_status": "unknown"},
    {"expo_push_token": "not-an-expo-token"}, {"expo_push_token": None},
    {"language": "fr"}, {"timezone": "+07:00"}, {"timezone": "Asia/Missing"},
    {"binding_version": True}, {"binding_version": 0}, {"binding_version": 1.5},
    {"installation_id": "not-a-uuid"}, {"installation_secret": "short"},
])
def test_invalid_or_spoofed_payload_is_rejected_before_rpc(monkeypatch, change):
    c, calls = client(monkeypatch)
    assert register(c, {**BASE, **change}).status_code == 400
    assert not calls


def test_revoked_permission_can_deactivate_without_a_token(monkeypatch):
    c, calls = client(monkeypatch)
    assert register(c, {**BASE, "expo_push_token": None, "permission_status": "denied"}).status_code == 200
    assert calls[0][1]["p_permission"] == "denied"


def test_deactivation_can_retry_after_login_token_has_been_cleared(monkeypatch):
    c, calls = client(monkeypatch)
    body = {key: BASE[key] for key in ("installation_id", "installation_secret", "platform")}
    body["binding_version"] = 2
    result = c.post("/api/app/notifications/devices/deactivate", json=body)
    assert result.status_code == 200
    assert result.json == {"deactivated": True}
    assert calls[0][0] == "deactivate_notification_device"
    assert "p_user_id" not in calls[0][1]
    assert calls[0][1]["p_binding_version"] == 2


def test_invalid_capability_never_reaches_deactivation_rpc(monkeypatch):
    c, calls = client(monkeypatch)
    assert c.post("/api/app/notifications/devices/deactivate", json={"installation_id": INSTALL}).status_code == 400
    assert not calls


@pytest.mark.parametrize("code,status", [("40001", 409), ("28000", 403), ("PGRST202", 503)])
def test_provider_errors_are_safe_and_actionable(monkeypatch, caplog, code, status):
    class Failure(Exception):
        pass
    failure = Failure(f"provider leaked {SECRET} and {BASE['expo_push_token']}")
    failure.code = code
    c, _ = client(monkeypatch, failure=failure)
    result = register(c)
    assert result.status_code == status
    assert SECRET not in result.get_data(as_text=True) + caplog.text
    assert BASE["expo_push_token"] not in result.get_data(as_text=True) + caplog.text
