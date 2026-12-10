"""Push to the phone (push.py): a real RSA key signs the Google assertion, a fake Google answers, and what is sent
is only the word "refresh". No network."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent

from jarvis.brain import approvals, push, status, tasks
from jarvis.brain.app import create_app
from jarvis.brain.conversations import ConversationStore

AUTH = {"Authorization": f"Bearer {TOKEN}"}
PHONE = "phone-token-" + "a" * 40
OTHER = "other-token-" + "b" * 40


@pytest.fixture(scope="module")
def key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def write_key(folder: Path, key: rsa.RSAPrivateKey, bom: bool = False) -> Path:
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    text = json.dumps({"type": "service_account", "project_id": "jarvis-test", "private_key": pem,
                       "client_email": "push@jarvis-test.iam.gserviceaccount.com"})
    path = folder / "firebase-service-account.json"
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode())
    return path


class FakeGoogle:
    """The token endpoint and the send endpoint; remembers every call."""

    def __init__(self, dead: tuple[str, ...] = ()) -> None:
        self.token_calls = 0
        self.sent: list[dict[str, object]] = []
        self.headers: list[str] = []
        self.urls: list[str] = []
        self.dead = dead

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            self.token_calls += 1
            return httpx.Response(200, json={"access_token": "ACCESS", "expires_in": 3600})
        body = json.loads(request.content)
        self.sent.append(body)
        self.headers.append(request.headers["authorization"])
        self.urls.append(str(request.url))
        token = body["message"]["token"]
        return httpx.Response(404 if token in self.dead else 200, json={})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))


def make(tmp_path: Path, key: rsa.RSAPrivateKey, google: FakeGoogle, *tokens: str) -> push.Pusher:
    pusher = push.build(tmp_path, write_key(tmp_path, key), google.client())
    for token in tokens:
        pusher.devices.add(token, "S24+", 1.0)
    return pusher


def test_the_key_file_loads_even_with_a_byte_order_mark_and_a_bad_one_is_none(tmp_path: Path, key: rsa.RSAPrivateKey) -> None:
    account = push.ServiceAccount.load(write_key(tmp_path, key, bom=True))
    assert account is not None and account.project_id == "jarvis-test" and account.email.startswith("push@")
    assert push.ServiceAccount.load(tmp_path / "missing.json") is None
    (tmp_path / "junk.json").write_text("{not json", encoding="utf-8")
    assert push.ServiceAccount.load(tmp_path / "junk.json") is None
    (tmp_path / "other.json").write_text('{"client_email": "x"}', encoding="utf-8")
    assert push.ServiceAccount.load(tmp_path / "other.json") is None


def test_the_assertion_is_a_valid_rs256_jwt_for_the_right_scope(tmp_path: Path, key: rsa.RSAPrivateKey) -> None:
    account = push.ServiceAccount.load(write_key(tmp_path, key))
    assert account is not None
    jwt = account.signed_jwt(1_000_000)
    header, claims, signature = jwt.split(".")

    def decode(part: str) -> bytes:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    assert json.loads(decode(header)) == {"alg": "RS256", "typ": "JWT"}
    body = json.loads(decode(claims))
    assert body["iss"] == account.email and body["scope"] == push.SCOPE and body["exp"] - body["iat"] == 3600
    key.public_key().verify(decode(signature), f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())


def test_every_phone_gets_only_the_word_refresh_and_the_token_is_reused(tmp_path: Path, key: rsa.RSAPrivateKey) -> None:
    google = FakeGoogle()
    pusher = make(tmp_path, key, google, PHONE, OTHER)
    assert pusher.send_now() == 2 and pusher.send_now() == 2
    assert google.token_calls == 1  # one access token serves both rounds
    assert {m["message"]["token"] for m in google.sent} == {PHONE, OTHER}  # type: ignore[index]
    for message in google.sent:
        inner = message["message"]
        assert inner["data"] == {"type": "refresh"} and inner["android"]["priority"] == "HIGH"  # type: ignore[index]
        assert "notification" not in inner  # type: ignore[operator]
    assert set(google.headers) == {"Bearer ACCESS"}
    assert all("/projects/jarvis-test/messages:send" in url for url in google.urls)


def test_a_phone_google_no_longer_knows_is_forgotten(tmp_path: Path, key: rsa.RSAPrivateKey) -> None:
    google = FakeGoogle(dead=(OTHER,))
    pusher = make(tmp_path, key, google, PHONE, OTHER)
    assert pusher.send_now() == 1
    assert pusher.devices.tokens() == [PHONE]


def test_without_a_key_or_a_phone_nothing_is_sent(tmp_path: Path, key: rsa.RSAPrivateKey) -> None:
    google = FakeGoogle()
    no_key = push.build(tmp_path, tmp_path / "none.json", google.client())
    no_key.devices.add(PHONE, "x", 1.0)
    assert no_key.available is False and no_key.send_now() == 0 and no_key.describe()[1] == "off: no Firebase key"
    (tmp_path / "second").mkdir()
    no_phone = make(tmp_path / "second", key, google)  # a key but no phone registered
    assert no_phone.available is False and "no phone registered" in no_phone.describe()[1]
    no_phone.notify()
    assert google.sent == [] and google.token_calls == 0


def test_a_requests_words_never_go_to_google(tmp_path: Path, key: rsa.RSAPrivateKey) -> None:
    google = FakeGoogle()
    pusher = make(tmp_path, key, google, PHONE)
    store = approvals.ApprovalStore()
    store.subscribe(pusher.notify)
    store.open_custom("Bash", "Run a command: delete the thesis folder", "rm -rf C:/thesis", approvals.QUESTION,
                      ("Yes, go ahead", "No, skip that"))
    deadline = time.time() + 3
    while not google.sent and time.time() < deadline:
        time.sleep(0.02)
    assert google.sent, "the push was not sent"
    text = json.dumps(google.sent)
    assert "thesis" not in text and "rm -rf" not in text and "delete" not in text and "Yes, go ahead" not in text


def test_the_store_tells_listeners_when_a_request_opens_is_answered_or_expires() -> None:
    heard: list[str] = []
    store = approvals.ApprovalStore(timeout=0.05)
    store.subscribe(heard.append)
    first = store.open("Write", {"file_path": "n.md", "content": "hi"})
    store.decide(first.id, True)
    second = store.open("Write", {"file_path": "m.md", "content": "hi"})
    time.sleep(0.2)
    store.get(second.id)  # the expiry is noticed on the next look
    deadline = time.time() + 3
    while len(heard) < 4 and time.time() < deadline:
        time.sleep(0.02)
    assert sorted(heard) == ["closed", "closed", "opened", "opened"]


def test_the_phone_registers_through_the_api(tmp_path: Path, key: rsa.RSAPrivateKey) -> None:
    google = FakeGoogle()
    pusher = make(tmp_path, key, google)
    client = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                   tasks.TaskQueue(EchoAgent(), ConversationStore()), pusher=pusher))
    body = {"token": PHONE, "name": "S24+"}
    assert client.post("/api/push/register", json=body).status_code == 401
    assert client.post("/api/push/register", json={"token": "short"}, headers=AUTH).status_code == 422
    assert client.post("/api/push/register", json=body, headers=AUTH).json() == {"registered": True, "ready": True}
    assert client.post("/api/push/register", json=body, headers=AUTH).status_code == 200  # again: still one phone
    assert client.get("/api/push", headers=AUTH).json() == {"available": True, "ready": True, "phones": 1}
    assert client.post("/api/push/test", headers=AUTH).json() == {"sent": 1}
    off = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                tasks.TaskQueue(EchoAgent(), ConversationStore())))
    assert off.get("/api/push", headers=AUTH).json() == {"available": False}
    assert off.post("/api/push/register", json=body, headers=AUTH).status_code == 404
