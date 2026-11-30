"""N7 step 1: ids, origin, tombstones and the merge rules for conversations (docs/sync.md). No network."""

from __future__ import annotations

import json
from pathlib import Path

from jarvis.brain.conversations import Conversation, ConversationStore, Turn, merge


def _chat(store: ConversationStore, *texts: str) -> Conversation:
    chat = store.create(texts[0])
    for i, text in enumerate(texts):
        store.add_exchange(chat.id, Turn("user", text, 10.0 + i), Turn("jarvis", "re " + text, 10.5 + i), "s1", True)
    found = store.get(chat.id)
    assert found is not None
    return found


def test_every_record_gets_an_id_and_its_computer() -> None:
    chat = _chat(ConversationStore(origin="laptop"), "hi")
    assert chat.origin == "laptop" and all(t.origin == "laptop" and len(t.turn_id) == 32 for t in chat.turns)
    assert len({t.turn_id for t in chat.turns}) == 2


def test_sync_form_leaves_out_this_computers_session() -> None:
    data = _chat(ConversationStore(), "hi").to_sync()
    assert "session_id" not in data and "claude_turns" not in data and "changed" not in data


def test_turns_join_by_id_in_time_order_and_reviewed_true_wins() -> None:
    desktop, laptop = ConversationStore(origin="desktop"), ConversationStore(origin="laptop")
    chat = _chat(desktop, "first")
    laptop.apply_remote([chat.to_sync()])
    laptop.add_exchange(chat.id, Turn("user", "second", 20.0), Turn("jarvis", "re second", 20.5), "s2")
    desktop.mark_reviewed(chat.id, 2)
    desktop_copy, laptop_copy = desktop.get(chat.id), laptop.get(chat.id)
    assert desktop_copy is not None and laptop_copy is not None
    merged = merge(desktop_copy, laptop_copy.to_sync())
    assert [t.text for t in merged.turns] == ["first", "re first", "second", "re second"]
    assert [t.reviewed for t in merged.turns] == [True, True, False, False]
    assert merged.session_id == "s1" and merged.claude_turns == 2  # the desktop's own session, untouched


def test_the_title_comes_from_the_copy_updated_last() -> None:
    old = Conversation("c1", "old title", 1.0, 5.0)
    assert merge(old, {"id": "c1", "title": "new title", "created": 1.0, "updated": 9.0, "turns": []}).title == "new title"
    assert merge(old, {"id": "c1", "title": "older", "created": 1.0, "updated": 2.0, "turns": []}).title == "old title"


def test_a_delete_wins_and_drops_the_turns() -> None:
    desktop, laptop = ConversationStore(origin="desktop"), ConversationStore(origin="laptop")
    chat = _chat(desktop, "secret")
    laptop.apply_remote([chat.to_sync()])
    assert laptop.delete(chat.id) and laptop.get(chat.id) is None
    changes, _ = laptop.changes_since(0.0)
    assert desktop.apply_remote(changes) == 1
    assert desktop.get(chat.id) is None and desktop.recent() == []
    desktop.apply_remote([chat.to_sync()])  # an old copy does not bring it back
    assert desktop.get(chat.id) is None


def test_a_merge_that_changes_nothing_is_not_sent_back() -> None:
    desktop, laptop = ConversationStore(origin="desktop"), ConversationStore(origin="laptop")
    chat = _chat(desktop, "hi")
    assert laptop.apply_remote([chat.to_sync()]) == 1
    assert laptop.apply_remote([chat.to_sync()]) == 0
    changes, cursor = laptop.changes_since(0.0)
    assert desktop.apply_remote(changes) == 0  # the copy came back unchanged: no new change, no ping-pong
    assert laptop.changes_since(cursor) == ([], cursor)


def test_changes_since_moves_with_this_computers_clock() -> None:
    store = ConversationStore()
    first = _chat(store, "one")
    changes, cursor = store.changes_since(0.0)
    assert [c["id"] for c in changes] == [first.id]
    second = _chat(store, "two")
    later, _ = store.changes_since(cursor)
    assert [c["id"] for c in later] == [second.id]


def test_only_the_origin_computer_reviews_a_chat() -> None:
    desktop, laptop = ConversationStore(origin="desktop"), ConversationStore(origin="laptop")
    chat = _chat(desktop, "hi")
    laptop.apply_remote([chat.to_sync()])
    assert [c.id for c in desktop.unreviewed(1e12)] == [chat.id]
    assert laptop.unreviewed(1e12) == []
    # While the laptop is the read-only backup, the desktop reviews the laptop's chats too.
    backup_chat = _chat(laptop, "from the laptop")
    review_all = ConversationStore(origin="desktop", review_all=True)
    review_all.apply_remote([backup_chat.to_sync()])
    assert [c.id for c in review_all.unreviewed(1e12)] == [backup_chat.id]


def test_chats_saved_before_sync_are_migrated(tmp_path: Path) -> None:
    path = tmp_path / "conversations.json"
    path.write_text(json.dumps([{"id": "a1", "title": "t", "created": 1.0, "updated": 2.0, "session_id": "s",
                                 "claude_turns": 2, "reviewed_turns": 1, "turns": [
                                     {"role": "user", "text": "q", "at": 1.0},
                                     {"role": "jarvis", "text": "a", "at": 2.0}]}]), encoding="utf-8")
    chat = ConversationStore(path, origin="laptop").get("a1")
    assert chat is not None and chat.origin == "desktop"  # what existed before sync was the desktop's
    assert [t.reviewed for t in chat.turns] == [True, False] and chat.reviewed_turns == 1
    assert all(t.origin == "desktop" and t.turn_id for t in chat.turns)
    again = ConversationStore(path).get("a1")  # the ids made in the migration were saved: a reload keeps them
    assert again is not None and [t.turn_id for t in again.turns] == [t.turn_id for t in chat.turns]
    assert "reviewed_turns" not in path.read_text(encoding="utf-8")


def test_ids_survive_a_save_and_reload(tmp_path: Path) -> None:
    path = tmp_path / "conversations.json"
    store = ConversationStore(path, origin="laptop")
    chat = _chat(store, "hi")
    again = ConversationStore(path, origin="laptop").get(chat.id)
    assert again is not None and [t.turn_id for t in again.turns] == [t.turn_id for t in chat.turns]
    assert again.origin == "laptop"
