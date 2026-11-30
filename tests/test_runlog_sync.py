"""The run log in sync: ids and origin on each line, each computer sends only its own lines."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from test_sync_transport import PEER, SYNC, _over

from jarvis.brain import sync
from jarvis.brain.conversations import ConversationStore
from jarvis.brain.runlog import RunLog


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_every_line_gets_an_id_and_its_computer(tmp_path: Path) -> None:
    log = RunLog(tmp_path / "runs.jsonl", "laptop")
    log.append({"model": "sonnet", "seconds": 2.0})
    (entry,) = _lines(tmp_path / "runs.jsonl")
    assert entry["origin"] == "laptop" and len(str(entry["id"])) == 32 and entry["model"] == "sonnet"


def test_only_own_lines_go_out_and_nothing_comes_back(tmp_path: Path) -> None:
    desktop, laptop = RunLog(tmp_path / "d.jsonl", "desktop"), RunLog(tmp_path / "l.jsonl", "laptop")
    (tmp_path / "d.jsonl").write_text('{"model": "old line without an id"}\n', encoding="utf-8")
    desktop.append({"model": "opus"})
    laptop.append({"model": "haiku"})
    lines, cursor = desktop.own_since(0)
    assert [e["model"] for e in lines] == ["opus"] and cursor == 1  # the old line stays local
    assert laptop.merge(lines) == 1 and laptop.merge(lines) == 0
    back, _ = laptop.own_since(0)
    assert [e["model"] for e in back] == ["haiku"]  # the desktop's line is not sent back
    assert desktop.merge(back) == 1 and desktop.merge([{"id": "x", "origin": "desktop"}]) == 0


def test_the_run_log_moves_over_the_listener(tmp_path: Path) -> None:
    desktop_log, laptop_log = RunLog(tmp_path / "d.jsonl", "desktop"), RunLog(tmp_path / "l.jsonl", "laptop")
    for i in range(3):
        desktop_log.append({"model": "sonnet", "n": i})
    laptop_log.append({"model": "gemini"})
    to_desktop = _over(TestClient(sync.build_sync_app(ConversationStore(origin="desktop"), SYNC, "desktop",
                                                      runs=desktop_log)))
    client = sync.SyncClient(PEER, SYNC, "laptop", ConversationStore(origin="laptop"), tmp_path / "s.json",
                             http=to_desktop, runs=laptop_log)
    assert client.sync_once().ok
    assert sorted(str(e["origin"]) for e in _lines(tmp_path / "l.jsonl")) == ["desktop"] * 3 + ["laptop"]
    assert sorted(str(e["origin"]) for e in _lines(tmp_path / "d.jsonl")) == ["desktop"] * 3 + ["laptop"]
    assert client.sync_once().ok
    assert len(_lines(tmp_path / "l.jsonl")) == 4 and len(_lines(tmp_path / "d.jsonl")) == 4  # no duplicates
    state = sync.SyncState.load(tmp_path / "s.json")
    assert state.runs_pull == 3 and state.runs_push == 1
