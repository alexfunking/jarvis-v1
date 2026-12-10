"""Remote updates of the Android app (app_update.py and the two routes): only a build that matches its record is
offered, and both routes need the user's token."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent

from jarvis.brain import app_update, status, tasks
from jarvis.brain.app import create_app
from jarvis.brain.conversations import ConversationStore

AUTH = {"Authorization": f"Bearer {TOKEN}"}
FAKE_APK = b"PK\x03\x04 not a real apk, only bytes with a hash"


def publish(folder: Path, code: int = 3, name: str = "0.3.0", apk: bytes = FAKE_APK, size: int | None = None) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / app_update.APK_NAME).write_bytes(apk)
    (folder / app_update.VERSION_NAME).write_text(json.dumps({
        "versionCode": code, "versionName": name, "size": len(apk) if size is None else size,
        "sha256": app_update.sha256_of(folder / app_update.APK_NAME), "built": "2026-12-10T11:00:00"}), encoding="utf-8")


def client(folder: Path | None) -> TestClient:
    return TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                 tasks.TaskQueue(EchoAgent(), ConversationStore()), app_dir=folder))


def test_a_matching_build_is_the_release(tmp_path: Path) -> None:
    publish(tmp_path / "app")
    found = app_update.release(tmp_path / "app")
    assert found is not None and found["versionCode"] == 3 and found["versionName"] == "0.3.0"
    assert app_update.apk_path(tmp_path / "app") == tmp_path / "app" / "jarvis.apk"


def test_a_version_file_with_a_byte_order_mark_is_read(tmp_path: Path) -> None:
    publish(tmp_path / "app")
    path = tmp_path / "app" / app_update.VERSION_NAME
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())  # the build script runs in PowerShell 5
    assert app_update.release(tmp_path / "app") is not None


def test_nothing_published_or_a_mismatch_is_no_release(tmp_path: Path) -> None:
    assert app_update.release(tmp_path / "none") is None
    publish(tmp_path / "short", size=999)  # the recorded size is not the file's
    assert app_update.release(tmp_path / "short") is None
    publish(tmp_path / "bad")
    (tmp_path / "bad" / "jarvis.apk").write_bytes(FAKE_APK[:-1] + b"X")  # same size, different bytes
    assert app_update.release(tmp_path / "bad") is None
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "version.json").write_text("{not json", encoding="utf-8")
    assert app_update.release(tmp_path / "broken") is None


def test_the_routes_need_the_token_and_serve_the_published_build(tmp_path: Path) -> None:
    publish(tmp_path / "app")
    web = client(tmp_path / "app")
    assert web.get("/api/app/version").status_code == 401
    assert web.get("/api/app/apk").status_code == 401
    version = web.get("/api/app/version", headers=AUTH).json()
    assert version["available"] is True and version["versionCode"] == 3 and len(version["sha256"]) == 64
    download = web.get("/api/app/apk", headers=AUTH)
    assert download.status_code == 200 and download.content == FAKE_APK
    assert download.headers["content-type"] == "application/vnd.android.package-archive"


def test_without_a_build_the_routes_say_so(tmp_path: Path) -> None:
    for folder in (None, tmp_path / "empty"):
        web = client(folder)
        assert web.get("/api/app/version", headers=AUTH).json() == {"available": False}
        assert web.get("/api/app/apk", headers=AUTH).status_code == 404
