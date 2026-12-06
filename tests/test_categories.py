"""Chats filed under categories by Jarvis (or the user), synced between the computers, and the memory review told
to keep memory organized the same way."""

from __future__ import annotations

from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent

from jarvis.brain import status, tasks
from jarvis.brain.app import create_app
from jarvis.brain.conversations import ConversationStore, Turn, merge
from jarvis.brain.tasks import RunResult, TaskQueue

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _chat(store: ConversationStore, text: str, at: float = 100.0) -> str:
    cid = store.create(text).id
    store.add_exchange(cid, Turn("user", text, at), Turn("jarvis", "ok", at + 1), "")
    return cid


def test_a_category_is_kept_listed_and_synced_with_the_later_one_winning() -> None:
    store = ConversationStore(origin="laptop")
    cid = _chat(store, "solve HW3 in signals")
    assert store.set_category(cid, "  לימודים  ", at=10.0) and store.get(cid).category == "לימודים"  # type: ignore[union-attr]
    other = ConversationStore(origin="desktop")
    records, _ = store.changes_since(0.0)
    other.apply_remote(records)
    assert other.get(cid).category == "לימודים"  # type: ignore[union-attr]
    local = store.get(cid)
    assert local is not None
    older = {**local.to_sync(), "category": "כללי", "category_at": 5.0}
    assert merge(local, older).category == "לימודים"  # the earlier choice does not win
    newer = {**local.to_sync(), "category": "מחקר", "category_at": 20.0}
    assert merge(local, newer).category == "מחקר"
    assert not store.set_category("nope", "x")


def test_only_quiet_uncategorized_chats_of_this_computer_are_asked_about() -> None:
    store = ConversationStore(origin="laptop")
    old = _chat(store, "old chat", at=100.0)
    _chat(store, "fresh chat", at=10_000.0)
    filed = _chat(store, "filed chat", at=100.0)
    store.set_category(filed, "Jarvis")
    store.create("empty")  # no turns yet
    assert [c.id for c in store.uncategorized(idle_since=5_000.0)] == [old]
    assert store.categories() == ["Jarvis"]


class Filer(EchoAgent):
    def __init__(self, answer: str, ok: bool = True) -> None:
        super().__init__()
        self.answer = answer
        self.ok = ok
        self.prompts: list[str] = []

    def complete(self, prompt: str, model: str) -> RunResult:
        self.prompts.append(prompt)
        return RunResult(self.answer, self.ok, model=model)


def test_jarvis_files_quiet_chats_in_one_call() -> None:
    store = ConversationStore(origin="laptop")
    a, b = _chat(store, "plan my week of training", 100.0), _chat(store, "summarize lecture 5", 100.0)
    agent = Filer(f'Here: {{"{a}": "אימונים", "{b}": "לימודים", "someone-else": "x"}}')
    queue = TaskQueue(agent, store, clock=lambda: 10_000.0)
    assert queue.categorize_idle() == {a: "אימונים", b: "לימודים"}
    assert "plan my week of training" in agent.prompts[0] and "לימודים" in agent.prompts[0]  # seed categories offered
    assert queue.categorize_idle() == {}  # nothing left to file
    assert len(agent.prompts) == 1


def test_a_bad_answer_files_nothing() -> None:
    store = ConversationStore(origin="laptop")
    cid = _chat(store, "hello", 100.0)
    for answer, ok in (("not json", True), ("[1, 2]", True), (f'{{"{cid}": "x"}}', False)):
        queue = TaskQueue(Filer(answer, ok), store, clock=lambda: 10_000.0)
        assert queue.categorize_idle() == {}
    assert store.get(cid).category == ""  # type: ignore[union-attr]
    assert TaskQueue(EchoAgent(), store, clock=lambda: 10_000.0).categorize_idle() == {}  # cannot complete: skip


def test_the_memory_review_sees_categories_and_is_told_to_keep_memory_by_them() -> None:
    prompt = tasks.memory_review_prompt([("HW3", [Turn("user", "x", 1.0)]), ("hi", [Turn("user", "y", 2.0)])],
                                        ["לימודים", ""])
    assert 'title="HW3" category="לימודים"' in prompt and '<chat title="hi">' in prompt
    assert "a section per category" in prompt


def test_the_list_shows_categories_and_the_user_can_refile() -> None:
    queue = TaskQueue(EchoAgent(), ConversationStore())
    cid = _chat(queue.conversations, "hello")
    client = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False, queue))
    assert client.put(f"/api/conversations/{cid}/category", json={"category": "אישי"}, headers=AUTH).json() == {"saved": True}
    assert client.get("/api/conversations", headers=AUTH).json()[0]["category"] == "אישי"
    assert client.put("/api/conversations/nope/category", json={"category": "x"}, headers=AUTH).status_code == 404
    assert client.delete(f"/api/conversations/{cid}", headers=AUTH).json() == {"deleted": True}
