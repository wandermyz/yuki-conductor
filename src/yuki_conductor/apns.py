"""Apple push notifications (APNs) for the iOS and macOS apps.

The apps (yuki-conductor-ios, "mico") register their device token with
`POST /api/apns/devices` through the dev tunnel, which has already
authenticated the user. Every notification `web_push.notify` sends to browsers
is also sent here, to each registered device, over APNs' HTTP/2 API with
token auth: an ES256 JWT signed with the team's `.p8` key. One key and one JWT
serve every app on the team; each device is sent its own bundle ID as
`apns-topic`.

A device registers with the backend it knows this daemon as —
`{"readmePath": "docs/x.md", "tunnelId": "…"}`, its tunnel page and dev tunnel
ID — and gets that back in each payload's `backend`, so a tap opens the right
backend when the app talks to several dev boxes.

Configured in `.env`; sending is off (devices still register) until all three
of `APNS_KEY_PATH`, `APNS_KEY_ID` and `APNS_TEAM_ID` are set and the key
loads. `APNS_TOPICS` is the comma-separated list of bundle IDs a device may
register with.
"""

import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from yuki_conductor.config import DB_FILE

logger = logging.getLogger(__name__)

PRODUCTION_HOST = "https://api.push.apple.com"
DEVELOPMENT_HOST = "https://api.sandbox.push.apple.com"
DEVELOPMENT = "development"
PRODUCTION = "production"

# Apple rejects a provider token older than an hour and answers
# TooManyProviderTokenUpdates when one is replaced more often than every 20 minutes.
JWT_LIFETIME_S = 40 * 60
MAX_COLLAPSE_ID_BYTES = 64
EXPIRATION_S = 24 * 3600
_HEX_TOKEN = re.compile(r"^(?:[0-9a-f]{2}){8,100}$")


@dataclass(frozen=True)
class Device:
    token: str
    environment: str
    bundle_id: str
    device_name: str | None = None
    readme_path: str | None = None
    tunnel_id: str | None = None


@dataclass(frozen=True)
class Settings:
    key_path: Path | None
    key_id: str
    team_id: str
    topics: tuple[str, ...]


def load_settings() -> Settings:
    """Read the `APNS_*` settings from the environment (`.env`)."""
    raw_path = os.environ.get("APNS_KEY_PATH", "").strip()
    topics = tuple(t.strip() for t in os.environ.get("APNS_TOPICS", "").split(",") if t.strip())
    return Settings(
        key_path=Path(os.path.expanduser(raw_path)) if raw_path else None,
        key_id=os.environ.get("APNS_KEY_ID", "").strip(),
        team_id=os.environ.get("APNS_TEAM_ID", "").strip(),
        topics=topics,
    )


def short(token: str) -> str:
    """Enough of a device token to tell devices apart in the log."""
    return token if len(token) <= 8 else token[:8] + "…"


def app_label(bundle_id: str) -> str:
    """`ios` / `mac` from `com.example.app-ios` / `-mac`, for logs."""
    return re.split(r"[-.]", bundle_id)[-1]


def normalize_token(token: object) -> str:
    """Lowercase hex, or ValueError."""
    if not isinstance(token, str) or not _HEX_TOKEN.match(token.strip().lower()):
        raise ValueError("token must be hex")
    return token.strip().lower()


class DeviceStore:
    """Registered APNs devices, keyed by lowercased device token."""

    def __init__(self, db_path: Path | None = None):
        self._db_path = db_path or DB_FILE
        self._lock = threading.Lock()
        with self._lock, self._connect() as con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS apns_devices ("
                "token TEXT PRIMARY KEY, "
                "environment TEXT NOT NULL, "
                "bundle_id TEXT NOT NULL, "
                "device_name TEXT, "
                "readme_path TEXT, "
                "tunnel_id TEXT, "
                "registered_at REAL NOT NULL, "
                "last_seen_at REAL NOT NULL)"
            )

    @contextmanager
    def _connect(self):
        """One connection, committed and closed."""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self._db_path))
        try:
            with con:
                yield con
        finally:
            con.close()

    def upsert(self, device: Device) -> bool:
        """Add or refresh a device; True when it is new."""
        now = time.time()
        with self._lock, self._connect() as con:
            existed = con.execute(
                "SELECT 1 FROM apns_devices WHERE token = ?", (device.token,)
            ).fetchone()
            con.execute(
                "INSERT INTO apns_devices (token, environment, bundle_id, device_name, "
                "readme_path, tunnel_id, registered_at, last_seen_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(token) DO UPDATE SET environment = excluded.environment, "
                "bundle_id = excluded.bundle_id, device_name = excluded.device_name, "
                "readme_path = excluded.readme_path, tunnel_id = excluded.tunnel_id, "
                "last_seen_at = excluded.last_seen_at",
                (
                    device.token,
                    device.environment,
                    device.bundle_id,
                    device.device_name,
                    device.readme_path,
                    device.tunnel_id,
                    now,
                    now,
                ),
            )
        return existed is None

    def remove(self, token: str) -> bool:
        with self._lock, self._connect() as con:
            return con.execute("DELETE FROM apns_devices WHERE token = ?", (token,)).rowcount > 0

    def list_all(self) -> list[Device]:
        with self._lock, self._connect() as con:
            rows = con.execute(
                "SELECT token, environment, bundle_id, device_name, readme_path, tunnel_id "
                "FROM apns_devices"
            ).fetchall()
        return [Device(*row) for row in rows]


devices = DeviceStore()


def register(body: dict, topics: tuple[str, ...]) -> Device:
    """Validate a `POST /api/apns/devices` body and store it. ValueError on bad input."""
    token = normalize_token(body.get("token"))
    environment = body.get("environment")
    if environment not in (DEVELOPMENT, PRODUCTION):
        raise ValueError('environment must be "development" or "production"')
    bundle_id = body.get("bundleId")
    if not isinstance(bundle_id, str) or bundle_id not in topics:
        raise ValueError(f"bundleId must be one of {', '.join(topics) or '(none configured)'}")
    backend = body.get("backend") if isinstance(body.get("backend"), dict) else {}
    device = Device(
        token=token,
        environment=environment,
        bundle_id=bundle_id,
        device_name=_text(body.get("deviceName"), 200),
        readme_path=_text(backend.get("readmePath"), 500),
        tunnel_id=_text(backend.get("tunnelId"), 200),
    )
    if devices.upsert(device):
        # The app re-registers on every connect; only a new device is worth a line.
        logger.info(
            "APNs: registered device %s (%s, %s, %s)",
            short(token),
            device.device_name or "unnamed",
            environment,
            app_label(bundle_id),
        )
    return device


def unregister(token: object) -> None:
    token = normalize_token(token)
    if devices.remove(token):
        logger.info("APNs: removed device %s: unregistered by app", short(token))


def _text(value: object, limit: int) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:limit]


# ── Provider token ──────────────────────────────────────────────────────────


def load_key(path: Path) -> ec.EllipticCurvePrivateKey:
    """An Apple `.p8`: a PEM-wrapped PKCS#8 P-256 private key."""
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ValueError("not an EC private key")
    return key


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def create_jwt(key: ec.EllipticCurvePrivateKey, key_id: str, team_id: str, issued_at: int) -> str:
    """ES256 JWT `{"alg","kid"}.{"iss","iat"}`, signed as raw 64-byte r||s."""
    header = _b64url(json.dumps({"alg": "ES256", "kid": key_id}, separators=(",", ":")).encode())
    claims = _b64url(
        json.dumps({"iss": team_id, "iat": issued_at}, separators=(",", ":")).encode()
    )
    signing_input = f"{header}.{claims}"
    r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
    return f"{signing_input}.{_b64url(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


# ── Payload ─────────────────────────────────────────────────────────────────


def tag(target: dict, readme_path: str | None) -> str:
    """`kind:id`, prefixed with a short hash of the backend's page when known.

    Two boxes both have a `task:5`; an unscoped tag would make one's
    notification replace the other's. A hash keeps the collapse id short.
    """
    base = f"{target['kind']}:{target['id']}"
    if not readme_path:
        return base
    digest = hashlib.sha256(readme_path.lower().encode()).hexdigest()[:8]
    return f"{digest}:{base}"


def collapse_id(target: dict, readme_path: str | None) -> str:
    """`tag()`, cut to APNs' 64-byte cap at a UTF-8 character boundary."""
    raw = tag(target, readme_path).encode()
    return raw[:MAX_COLLAPSE_ID_BYTES].decode(errors="ignore")


def build_payload(device: Device, target: dict, title: str, body: str) -> dict:
    payload = {
        "aps": {
            "alert": {"title": title, "body": body},
            "sound": "default",
            "thread-id": tag(target, device.readme_path),
        },
        "target": {"kind": target["kind"], "id": str(target["id"])},
    }
    if device.readme_path:
        backend = {"readmePath": device.readme_path}
        if device.tunnel_id:
            backend["tunnelId"] = device.tunnel_id
        payload["backend"] = backend
    return payload


def host_for(environment: str) -> str:
    return PRODUCTION_HOST if environment == PRODUCTION else DEVELOPMENT_HOST


# ── Sending ─────────────────────────────────────────────────────────────────


class Sender:
    """Sends to every registered device, minting and caching the provider token."""

    def __init__(
        self,
        settings: Settings,
        store: DeviceStore,
        transport: httpx.BaseTransport | None = None,
        clock=time.time,
    ):
        self._settings = settings
        self._store = store
        self._clock = clock
        self._jwt_lock = threading.Lock()
        self._jwt: str | None = None
        self._jwt_issued_at = 0.0
        self._key: ec.EllipticCurvePrivateKey | None = None
        self.disabled_reason: str | None = None
        self._disabled_logged = False
        if not (settings.key_path and settings.key_id and settings.team_id):
            self.disabled_reason = "APNS_KEY_PATH, APNS_KEY_ID and APNS_TEAM_ID are not all set"
        elif not settings.key_path.is_file():
            self.disabled_reason = f"key not found at {settings.key_path}"
        else:
            try:
                self._key = load_key(settings.key_path)
            except Exception as exc:  # the message never includes key material
                self.disabled_reason = f"could not load key at {settings.key_path}: {exc}"
        self._client = httpx.Client(
            http2=transport is None, transport=transport, timeout=30
        )

    def jwt(self, rejected: str | None = None) -> str:
        """The cached token, replaced when stale or when APNs just `rejected` it.

        Comparing against the rejected token keeps a parallel fan-out to one
        regeneration.
        """
        assert self._key is not None
        with self._jwt_lock:
            now = self._clock()
            if (
                self._jwt is None
                or now - self._jwt_issued_at >= JWT_LIFETIME_S
                or (rejected is not None and rejected == self._jwt)
            ):
                self._jwt = create_jwt(
                    self._key, self._settings.key_id, self._settings.team_id, int(now)
                )
                self._jwt_issued_at = now
            return self._jwt

    def send_all(self, target: dict, title: str, body: str) -> None:
        all_devices = self._store.list_all()
        if not all_devices:
            return
        if self._key is None:
            if not self._disabled_logged:
                self._disabled_logged = True
                logger.warning(
                    "APNs: not sending to %d device(s): %s", len(all_devices), self.disabled_reason
                )
            return
        threads = [
            threading.Thread(target=self.send, args=(d, target, title, body), daemon=True)
            for d in all_devices
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    def send(self, device: Device, target: dict, title: str, body: str) -> int | None:
        """One device. Never logs the full token, the JWT or the body."""
        payload = json.dumps(build_payload(device, target, title, body))
        label = (
            f"{short(device.token)} ({device.environment}, {app_label(device.bundle_id)}) "
            f"{target['kind']}:{target['id']}"
        )
        rejected = None
        for attempt in range(2):
            token = self.jwt(rejected)
            try:
                res = self._client.post(
                    f"{host_for(device.environment)}/3/device/{device.token}",
                    content=payload,
                    headers={
                        "authorization": f"bearer {token}",
                        "apns-topic": device.bundle_id,
                        "apns-push-type": "alert",
                        "apns-priority": "10",
                        "apns-collapse-id": collapse_id(target, device.readme_path),
                        "apns-expiration": str(int(self._clock()) + EXPIRATION_S),
                        "content-type": "application/json",
                    },
                )
            except httpx.HTTPError as exc:
                logger.warning("APNs: send to %s failed: %s", label, exc)
                return None
            if res.status_code == 200:
                logger.info("APNs 200 for %s", label)
                return 200
            reason = _reason(res)
            logger.warning("APNs %d %s for %s", res.status_code, reason, label)
            if (
                res.status_code == 403
                and reason in ("ExpiredProviderToken", "InvalidProviderToken")
                and attempt == 0
            ):
                rejected = token
                continue
            if res.status_code == 410 or (
                res.status_code == 400 and reason in ("BadDeviceToken", "DeviceTokenNotForTopic")
            ):
                if self._store.remove(device.token):
                    logger.info(
                        "APNs: removed device %s: %d %s",
                        short(device.token),
                        res.status_code,
                        reason,
                    )
            return res.status_code
        return 403


def _reason(res: httpx.Response) -> str | None:
    try:
        return res.json().get("reason")
    except Exception:
        return None


_sender_lock = threading.Lock()
_sender: Sender | None = None


def sender() -> Sender:
    """The process's sender, built from `.env` on first use."""
    global _sender
    with _sender_lock:
        if _sender is None:
            _sender = Sender(load_settings(), devices)
            if _sender.disabled_reason:
                logger.info("APNs sending disabled: %s", _sender.disabled_reason)
        return _sender


def notify(target: dict, title: str, body: str) -> None:
    """Send to every registered device. Blocking; call it off the request thread."""
    if not devices.list_all():
        return
    try:
        sender().send_all(target, title, body)
    except Exception:
        logger.warning("APNs fan-out failed", exc_info=True)
