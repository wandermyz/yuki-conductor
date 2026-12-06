"""APNs: device registration, provider token, payload and the send loop."""

import base64
import json

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from fastapi.testclient import TestClient

from yuki_conductor import apns, web_push

TOKEN = "ab" * 32
IOS = "com.example.app-ios"
TARGET = {"kind": "task", "id": 5}


def _b64decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


@pytest.fixture
def key_file(tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    path = tmp_path / "AuthKey.p8"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return key, path


def _settings(path):
    return apns.Settings(key_path=path, key_id="KEYID", team_id="TEAMID", topics=(IOS,))


def _device(**kw):
    base = {"token": TOKEN, "environment": "development", "bundle_id": IOS}
    return apns.Device(**{**base, **kw})


class Recorder:
    """An httpx transport answering from a list of (status, reason)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, reason = self.answers.pop(0) if self.answers else (200, None)
        return httpx.Response(status, json={"reason": reason} if reason else None)


def _sender(key_file, recorder, clock=lambda: 1_000_000.0):
    return apns.Sender(
        _settings(key_file[1]), apns.devices, transport=httpx.MockTransport(recorder), clock=clock
    )


# ── Registration ────────────────────────────────────────────────────────────


def test_register_stores_device_with_backend():
    apns.register(
        {
            "token": TOKEN.upper(),
            "environment": "production",
            "bundleId": IOS,
            "deviceName": " Phone ",
            "backend": {"readmePath": "docs/wsl.md", "tunnelId": "yuki-wsl.usw2"},
        },
        (IOS,),
    )
    assert apns.devices.list_all() == [
        apns.Device(TOKEN, "production", IOS, "Phone", "docs/wsl.md", "yuki-wsl.usw2")
    ]


def test_register_is_idempotent_and_refreshes():
    body = {"token": TOKEN, "environment": "development", "bundleId": IOS}
    assert apns.devices.upsert(_device()) is True
    apns.register({**body, "backend": {"readmePath": "docs/a.md"}}, (IOS,))
    assert [d.readme_path for d in apns.devices.list_all()] == ["docs/a.md"]


@pytest.mark.parametrize(
    "body, message",
    [
        ({"token": "xyz", "environment": "development", "bundleId": IOS}, "hex"),
        ({"token": TOKEN, "environment": "staging", "bundleId": IOS}, "environment"),
        ({"token": TOKEN, "environment": "development", "bundleId": "other"}, IOS),
    ],
)
def test_register_rejects_bad_input(body, message):
    with pytest.raises(ValueError, match=message):
        apns.register(body, (IOS,))
    assert apns.devices.list_all() == []


def test_api_registers_and_unregisters(monkeypatch):
    from yuki_conductor.web_server import create_api

    monkeypatch.setenv("APNS_TOPICS", f"{IOS}, com.example.app-mac")
    client = TestClient(create_api())
    body = {"token": TOKEN, "environment": "development", "bundleId": IOS}
    assert client.post("/api/apns/devices", json=body).status_code == 204
    assert len(apns.devices.list_all()) == 1
    bad = client.post("/api/apns/devices", json={**body, "bundleId": "nope"})
    assert bad.status_code == 400 and "com.example.app-mac" in bad.json()["detail"]
    assert client.post("/api/apns/devices", content=b"not json").status_code == 400
    assert client.request("DELETE", "/api/apns/devices", json={"token": TOKEN}).status_code == 204
    assert apns.devices.list_all() == []
    # Unknown devices delete fine too.
    assert client.request("DELETE", "/api/apns/devices", json={"token": TOKEN}).status_code == 204


# ── Token and payload ───────────────────────────────────────────────────────


def test_jwt_is_a_valid_es256_token(key_file):
    key, _ = key_file
    jwt = apns.create_jwt(key, "KEYID", "TEAMID", 1234)
    header, claims, signature = jwt.split(".")
    assert json.loads(_b64decode(header)) == {"alg": "ES256", "kid": "KEYID"}
    assert json.loads(_b64decode(claims)) == {"iss": "TEAMID", "iat": 1234}
    raw = _b64decode(signature)
    assert len(raw) == 64
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    key.public_key().verify(der, f"{header}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))


def test_jwt_is_cached_and_reminted(key_file):
    now = [1_000_000.0]
    sender = _sender(key_file, Recorder(), clock=lambda: now[0])
    first = sender.jwt()
    now[0] += 60
    assert sender.jwt() == first
    assert sender.jwt(rejected="something else") == first
    second = sender.jwt(rejected=first)
    assert second != first
    now[0] += apns.JWT_LIFETIME_S
    assert sender.jwt() != second


def test_payload_carries_target_and_backend():
    device = _device(readme_path="docs/README.md", tunnel_id="yuki-watcher.usw2")
    payload = apns.build_payload(device, TARGET, "Task #5", "Moved to Needs Input")
    assert payload == {
        "aps": {
            "alert": {"title": "Task #5", "body": "Moved to Needs Input"},
            "sound": "default",
            # Same hash prefix Watcher used, so collapse ids don't change.
            "thread-id": "311fffb2:task:5",
        },
        "target": {"kind": "task", "id": "5"},
        "backend": {"readmePath": "docs/README.md", "tunnelId": "yuki-watcher.usw2"},
    }
    assert "backend" not in apns.build_payload(_device(), TARGET, "t", "b")
    assert apns.tag(TARGET, None) == "task:5"


def test_collapse_id_fits_in_64_bytes():
    target = {"kind": "conversation", "id": "é" * 40}
    cid = apns.collapse_id(target, "docs/README.md")
    assert len(cid.encode()) <= 64
    assert apns.tag(target, "docs/README.md").startswith(cid)


# ── Sending ─────────────────────────────────────────────────────────────────


def test_send_posts_to_the_device_environment(key_file):
    apns.devices.upsert(_device(environment="production", readme_path="docs/x.md"))
    recorder = Recorder()
    _sender(key_file, recorder).send_all(TARGET, "Title", "Body")
    (req,) = recorder.requests
    assert str(req.url) == f"https://api.push.apple.com/3/device/{TOKEN}"
    assert req.headers["apns-topic"] == IOS
    assert req.headers["apns-push-type"] == "alert"
    assert req.headers["apns-collapse-id"].endswith(":task:5")
    assert req.headers["apns-expiration"] == str(1_000_000 + 24 * 3600)
    assert req.headers["authorization"].startswith("bearer ")
    assert json.loads(req.content)["backend"] == {"readmePath": "docs/x.md"}


def test_dead_token_removes_device(key_file):
    apns.devices.upsert(_device())
    assert _sender(key_file, Recorder((400, "BadDeviceToken"))).send(
        _device(), TARGET, "t", "b"
    ) == 400
    assert apns.devices.list_all() == []
    apns.devices.upsert(_device())
    assert _sender(key_file, Recorder((410, "Unregistered"))).send(_device(), TARGET, "t", "b") == 410
    assert apns.devices.list_all() == []


def test_rejected_provider_token_is_reminted_once(key_file):
    recorder = Recorder((403, "ExpiredProviderToken"), (200, None))
    assert _sender(key_file, recorder).send(_device(), TARGET, "t", "b") == 200
    first, second = (r.headers["authorization"] for r in recorder.requests)
    assert first != second

    recorder = Recorder((403, "InvalidProviderToken"), (403, "InvalidProviderToken"))
    assert _sender(key_file, recorder).send(_device(), TARGET, "t", "b") == 403
    assert len(recorder.requests) == 2


def test_other_errors_keep_the_device(key_file):
    apns.devices.upsert(_device())
    assert _sender(key_file, Recorder((403, "BadEnvironmentKeyInToken"))).send(
        _device(), TARGET, "t", "b"
    ) == 403
    assert len(apns.devices.list_all()) == 1


def test_without_a_key_sending_is_skipped(tmp_path):
    apns.devices.upsert(_device())
    recorder = Recorder()
    settings = apns.Settings(key_path=tmp_path / "missing.p8", key_id="K", team_id="T", topics=())
    sender = apns.Sender(settings, apns.devices, transport=httpx.MockTransport(recorder))
    assert "not found" in sender.disabled_reason
    sender.send_all(TARGET, "t", "b")
    assert recorder.requests == []
    assert "not all set" in apns.Sender(apns.load_settings(), apns.devices).disabled_reason


def test_web_push_notify_fans_out_to_apns(monkeypatch):
    calls = []
    monkeypatch.setattr(apns, "notify", lambda *args: calls.append(args))

    class Inline:
        def __init__(self, target, args, **_):
            self._run = lambda: target(*args)

        def start(self):
            self._run()

    monkeypatch.setattr(web_push.threading, "Thread", Inline)
    web_push.notify(TARGET, "", "body")
    assert calls == []  # no devices, no thread
    apns.devices.upsert(_device())
    web_push.notify(TARGET, "", "body")
    assert calls == [(TARGET, "yuki-conductor", "body")]
