"""Vault sync (vault_sync.py) against real git repositories: two clones of one remote stand in for the laptop and the
desktop. Nothing is mocked but the clock-independent parts; no network (the remote is a folder)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from jarvis.brain import vault_sync
from jarvis.brain.vault_sync import VaultSync


@pytest.fixture(autouse=True)
def no_git_settings_of_this_computer(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same on every computer: no global or system git config (no identity, no autocrlf). The desktop had no
    global identity, and the sync's merge failed there while it passed on the laptop."""
    empty = tmp_path_factory.mktemp("gitconfig") / "empty"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
                          cwd=cwd, check=True, capture_output=True)
    return done.stdout.decode("utf-8", errors="replace")


def make_world(tmp: Path, files: dict[str, str]) -> tuple[Path, Path, Path]:
    """A bare remote seeded with `files`, and two clones of it (the laptop's vault and the desktop's)."""
    remote = tmp / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare", "--initial-branch=main", "-q")
    seed = tmp / "seed"
    git(tmp, "clone", "-q", str(remote), str(seed))
    git(seed, "checkout", "-q", "-b", "main")
    for name, text in files.items():
        (seed / name).write_text(text, encoding="utf-8", newline="")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "seed")
    git(seed, "push", "-q", "origin", "main")
    laptop, desktop = tmp / "laptop", tmp / "desktop"
    for path in (laptop, desktop):
        git(tmp, "clone", "-q", str(remote), str(path))
    return remote, laptop, desktop


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_a_new_note_on_one_computer_reaches_the_other(tmp_path: Path) -> None:
    _, laptop, desktop = make_world(tmp_path, {"note.md": "one\n"})
    memory = laptop / "02_Projects" / "Jarvis" / "Memory"
    memory.mkdir(parents=True)
    (memory / "Jarvis Memory.md").write_text("# memory\n- likes short answers\n", encoding="utf-8")
    first = VaultSync(laptop, "laptop").sync()
    assert first.state == "synced" and first.committed >= 1 and first.pushed == 1
    second = VaultSync(desktop, "desktop").sync()
    assert second.state == "synced" and second.pulled == 1
    assert read(desktop / "02_Projects" / "Jarvis" / "Memory" / "Jarvis Memory.md") == "# memory\n- likes short answers\n"
    assert VaultSync(laptop, "laptop").sync().state == "synced"  # picks up the .gitattributes the desktop added
    assert VaultSync(desktop, "desktop").sync().state == "nothing"  # and then both are quiet


def test_both_computers_editing_the_same_note_keeps_both_lines(tmp_path: Path) -> None:
    _, laptop, desktop = make_world(tmp_path, {"note.md": "one\ntwo\nthree\n"})
    (laptop / "note.md").write_text("one\ntwo from the laptop\nthree\n", encoding="utf-8")
    (desktop / "note.md").write_text("one\ntwo from the desktop\nthree\n", encoding="utf-8")
    assert VaultSync(laptop, "laptop").sync().state == "synced"
    result = VaultSync(desktop, "desktop").sync()
    merged = read(desktop / "note.md")
    assert result.state == "synced" and not result.conflicts
    assert "two from the laptop" in merged and "two from the desktop" in merged and "<<<<<<<" not in merged
    VaultSync(laptop, "laptop").sync()
    assert read(laptop / "note.md") == merged  # the laptop receives the merge: one note on both


def test_a_real_conflict_keeps_this_computers_version_and_saves_the_other(tmp_path: Path) -> None:
    _, laptop, desktop = make_world(tmp_path, {"plan.json": '{"week": 1}\n'})
    (laptop / "plan.json").write_text('{"week": "laptop"}\n', encoding="utf-8")
    (desktop / "plan.json").write_text('{"week": "desktop"}\n', encoding="utf-8")
    VaultSync(laptop, "laptop").sync()
    told: list[tuple[str, str]] = []
    result = VaultSync(desktop, "desktop", notify=lambda key, text: told.append((key, text))).sync()
    assert result.state == "conflict" and result.conflicts == ("plan.json",)
    assert read(desktop / "plan.json") == '{"week": "desktop"}\n'  # this computer's version stays
    copies = list(desktop.glob("plan.conflict-*.json"))
    assert len(copies) == 1 and read(copies[0]) == '{"week": "laptop"}\n'  # the other's is saved beside it
    assert told and told[0][0] == "vault-conflict" and "plan.json" in told[0][1]
    assert "<<<<<<<" not in read(desktop / "plan.json")
    VaultSync(desktop, "desktop").sync()  # the copy itself is committed and shared on the next round
    VaultSync(laptop, "laptop").sync()
    assert list(laptop.glob("plan.conflict-*.json"))
    assert git(desktop, "status", "--porcelain").strip() == ""


def test_a_hebrew_file_name_in_a_conflict_is_handled(tmp_path: Path) -> None:
    name = "תוכנית.json"
    _, laptop, desktop = make_world(tmp_path, {name: "{}\n"})
    (laptop / name).write_text('{"a": 1}\n', encoding="utf-8")
    (desktop / name).write_text('{"a": 2}\n', encoding="utf-8")
    VaultSync(laptop, "laptop").sync()
    result = VaultSync(desktop, "desktop").sync()
    assert result.state == "conflict" and result.conflicts == (name,)
    assert read(desktop / name) == '{"a": 2}\n' and list(desktop.glob("תוכנית.conflict-*.json"))


def test_a_note_deleted_on_one_side_and_changed_on_the_other_is_kept(tmp_path: Path) -> None:
    _, laptop, desktop = make_world(tmp_path, {"keep.json": "{}\n"})
    (laptop / "keep.json").unlink()
    (desktop / "keep.json").write_text('{"changed": true}\n', encoding="utf-8")
    VaultSync(laptop, "laptop").sync()
    result = VaultSync(desktop, "desktop").sync()
    assert result.state in ("conflict", "synced") and read(desktop / "keep.json") == '{"changed": true}\n'


def test_offline_keeps_the_commit_and_the_next_round_sends_it(tmp_path: Path) -> None:
    remote, laptop, _ = make_world(tmp_path, {"note.md": "one\n"})
    gone = tmp_path / "remote-away.git"
    remote.rename(gone)
    (laptop / "note.md").write_text("one\nwritten while offline\n", encoding="utf-8")
    sync = VaultSync(laptop, "laptop")
    assert sync.sync().state == "offline"
    assert "vault sync (laptop)" in git(laptop, "log", "-1", "--format=%s")  # committed locally, not lost
    gone.rename(remote)
    result = sync.sync()
    assert result.state == "synced" and result.pushed >= 1
    assert "written while offline" in git(remote, "show", "main:note.md")


def test_nothing_changed_and_the_odd_states(tmp_path: Path) -> None:
    _, laptop, _ = make_world(tmp_path, {"note.md": "one\n"})
    sync = VaultSync(laptop, "laptop")
    sync.sync()  # the first round adds .gitattributes
    assert sync.sync().state == "nothing"
    (laptop / ".git" / "MERGE_HEAD").write_text("deadbeef\n", encoding="utf-8")
    busy = sync.sync()
    assert busy.state == "busy" and "MERGE_HEAD" in busy.detail
    (laptop / ".git" / "MERGE_HEAD").unlink()
    assert VaultSync(tmp_path / "not-a-repo", "laptop").sync().state == "off"


def test_the_gitattributes_line_is_added_once_and_existing_ones_kept(tmp_path: Path) -> None:
    _, laptop, _ = make_world(tmp_path, {".gitattributes": "*.png binary\n", "note.md": "x\n"})
    sync = VaultSync(laptop, "laptop")
    sync.sync()
    sync.sync()
    text = read(laptop / ".gitattributes")
    assert "*.png binary" in text and text.count("*.md merge=union") == 1


def test_the_status_row_says_what_happened() -> None:
    check = vault_sync.vault_sync_check
    assert check(None).value == "starting"
    assert "in 2, out 1" in check(vault_sync.VaultSyncResult("synced", 0, pulled=2, pushed=1)).value
    assert check(vault_sync.VaultSyncResult("offline", 0)).ok is True
    assert check(vault_sync.VaultSyncResult("conflict", 0, conflicts=("a.json",))).ok is False
    assert check(vault_sync.VaultSyncResult("nothing", 0)).value.endswith("up to date")


def test_the_routes_run_a_round_on_demand_and_report_the_last(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from test_brain import TOKEN, EchoAgent

    from jarvis.brain import status, tasks
    from jarvis.brain.app import create_app
    from jarvis.brain.conversations import ConversationStore

    _, laptop, _ = make_world(tmp_path, {"note.md": "one\n"})
    syncer = VaultSync(laptop, "laptop")
    app = create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                     tasks.TaskQueue(EchoAgent(), ConversationStore()), vault_syncer=syncer)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert client.get("/api/vault/sync").status_code == 401
    assert client.get("/api/vault/sync", headers=headers).json() == {"available": True, "last": None}
    ran = client.post("/api/vault/sync", headers=headers).json()
    assert ran["available"] is True and ran["last"]["state"] == "synced"
    assert client.get("/api/vault/sync", headers=headers).json()["last"]["state"] == "synced"
    off = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                tasks.TaskQueue(EchoAgent(), ConversationStore())))
    assert off.get("/api/vault/sync", headers=headers).json() == {"available": False}
    assert off.post("/api/vault/sync", headers=headers).status_code == 404
