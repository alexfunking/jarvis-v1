"""Push to the phone (Firebase Cloud Messaging): the widget changes the moment something waits for the user.

The phone cannot learn that a question or approval is waiting unless something tells it: Android runs a widget's
refresh at most every 15 minutes, and a question waits only ten. When an approval or question is opened or answered,
the Brain sends each registered phone one small high-priority data message, `{"type": "refresh"}`, through FCM
(HTTP v1). That wakes the app for a few seconds, and the app asks this computer what is waiting over Tailscale and
redraws the widget. What waits, and what it says, never goes through Google: only the word "refresh".

Setup (once, by the user): a free Firebase project with an Android app `com.jarvis.app`, and a service account key
saved as `data/firebase-service-account.json` (a secret, never committed; `data/` is ignored). Without the key, or
without a registered phone, nothing is sent and nothing breaks.

The Brain signs a short-lived JWT with the service account's key, trades it for an access token at Google (kept for
55 minutes), and posts the message. A token Google reports as unregistered (the app was removed) is forgotten.
"""

from __future__ import annotations

import base64
import json
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

SCOPE: Final = "https://www.googleapis.com/auth/firebase.messaging"
TOKEN_URL: Final = "https://oauth2.googleapis.com/token"
SEND_URL: Final = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
KEY_FILE: Final = "firebase-service-account.json"
DEVICES_FILE: Final = "push-devices.json"
ACCESS_SECONDS: Final = 55 * 60
MAX_DEVICES: Final = 10
PAYLOAD: Final = {"type": "refresh"}  # all that Google ever sees


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@dataclass(frozen=True, slots=True)
class ServiceAccount:
    email: str
    private_key: str
    project_id: str
    token_uri: str = TOKEN_URL

    @classmethod
    def load(cls, path: Path) -> ServiceAccount | None:
        """The key file the user saved, or None when it is missing or is not a service account key."""
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            account = cls(str(data["client_email"]), str(data["private_key"]), str(data["project_id"]),
                          str(data.get("token_uri") or TOKEN_URL))
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return account if account.email and account.private_key and account.project_id else None

    def signed_jwt(self, now: float) -> str:
        """The assertion Google trades for an access token: RS256, one hour."""
        header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
        claims = _b64(json.dumps({"iss": self.email, "scope": SCOPE, "aud": self.token_uri, "iat": int(now),
                                  "exp": int(now) + 3600}, separators=(",", ":")).encode())
        signing = f"{header}.{claims}"
        key = serialization.load_pem_private_key(self.private_key.encode("utf-8"), password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("the service account key is not an RSA key")
        return f"{signing}.{_b64(key.sign(signing.encode('ascii'), padding.PKCS1v15(), hashes.SHA256()))}"


class Devices:
    """The phones that asked for pushes, in `data/push-devices.json` (this computer only, never synced)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> list[dict[str, object]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        items = data.get("devices") if isinstance(data, dict) else None
        return [d for d in items if isinstance(d, dict) and d.get("token")] if isinstance(items, list) else []

    def _save(self, items: list[dict[str, object]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"devices": items}), encoding="utf-8")

    def add(self, token: str, name: str, now: float) -> None:
        with self._lock:
            items = [d for d in self._load() if d.get("token") != token]
            items.append({"token": token, "name": name[:60], "added": now})
            self._save(items[-MAX_DEVICES:])

    def remove(self, token: str) -> None:
        with self._lock:
            self._save([d for d in self._load() if d.get("token") != token])

    def tokens(self) -> list[str]:
        with self._lock:
            return [str(d["token"]) for d in self._load()]


@dataclass
class Pusher:
    account: ServiceAccount | None
    devices: Devices
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=10))
    clock: Callable[[], float] = time.time
    _access: str = field(default="", repr=False)
    _access_until: float = field(default=0.0, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def available(self) -> bool:
        return self.account is not None and bool(self.devices.tokens())

    def describe(self) -> tuple[bool, str]:
        """(ok, words) for the Systems panel."""
        if self.account is None:
            return True, "off: no Firebase key"
        count = len(self.devices.tokens())
        return True, f"ready, {count} phone(s)" if count else "ready, no phone registered"

    def _access_token(self) -> str:
        with self._lock:
            now = self.clock()
            if self._access and now < self._access_until:
                return self._access
            assert self.account is not None
            response = self.http.post(self.account.token_uri, data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": self.account.signed_jwt(now)})
            response.raise_for_status()
            self._access = str(response.json()["access_token"])
            self._access_until = now + ACCESS_SECONDS
            return self._access

    def notify(self, event: str = "") -> None:
        """Tell every phone to look again, off the caller's thread. Quiet when push is not set up."""
        if self.available:
            threading.Thread(target=self.send_now, daemon=True).start()

    def send_now(self) -> int:
        """Send to every registered phone; how many Google took. Errors are logged by kind, never by content."""
        if self.account is None:
            return 0
        sent = 0
        try:
            access = self._access_token()
            url = SEND_URL.format(project=self.account.project_id)
            for token in self.devices.tokens():
                response = self.http.post(url, headers={"Authorization": f"Bearer {access}"}, json={"message": {
                    "token": token, "data": PAYLOAD, "android": {"priority": "HIGH", "ttl": "600s"}}})
                if response.status_code == 200:
                    sent += 1
                elif response.status_code == 404:  # the app was removed or its token replaced
                    self.devices.remove(token)
                else:
                    print(f"push: Google answered {response.status_code}", file=sys.stderr)
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            print(f"push failed: {type(exc).__name__}", file=sys.stderr)
        return sent


def build(data_dir: Path, key_path: Path | None = None, http: httpx.Client | None = None) -> Pusher:
    account = ServiceAccount.load(key_path or data_dir / KEY_FILE)
    return Pusher(account, Devices(data_dir / DEVICES_FILE), http or httpx.Client(timeout=10))
