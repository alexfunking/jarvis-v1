"""Skills (a plugin folder in the vault) and artifacts (pages in data/artifacts shown in the HUD)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent

from jarvis.brain import artifacts, skills, status, tasks
from jarvis.brain.app import create_app
from jarvis.brain.conversations import ConversationStore, Turn
from jarvis.brain.tasks import RunResult, TaskQueue

AUTH = {"Authorization": f"Bearer {TOKEN}"}
CMD_UNSAFE = set('"&|<>^%!')


def test_the_vault_skills_are_copied_into_a_fresh_plugin(tmp_path: Path) -> None:
    source = skills.source_dir(tmp_path / "vault")
    for name in ("tables", "Bad Name", "no-skill-file"):
        (source / name).mkdir(parents=True)
    (source / "tables" / "SKILL.md").write_text("---\nname: tables\n---\nsteps", encoding="utf-8")
    (source / "tables" / "example.md").write_text("x", encoding="utf-8")
    (source / "Bad Name" / "SKILL.md").write_text("x", encoding="utf-8")
    target = tmp_path / "data" / "skills-plugin"
    (target / "skills" / "deleted-since").mkdir(parents=True)
    skills.build_plugin(source, target)
    manifest = json.loads((target / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "jarvis-skills"
    assert sorted(p.name for p in (target / "skills").iterdir()) == ["tables"]
    assert (target / "skills" / "tables" / "example.md").exists()
    skills.build_plugin(tmp_path / "missing", target)  # no skills folder yet: an empty plugin
    assert list((target / "skills").iterdir()) == []


def test_imported_skills_load_and_jarvis_own_version_wins(tmp_path: Path) -> None:
    imported = tmp_path / "imported-skills"
    for name, text in (("pdf", "imported pdf"), ("tables", "imported tables")):
        (imported / name).mkdir(parents=True)
        (imported / name / "SKILL.md").write_text(text, encoding="utf-8")
    source = tmp_path / "vault-skills"
    (source / "tables").mkdir(parents=True)
    (source / "tables" / "SKILL.md").write_text("jarvis tables", encoding="utf-8")
    target = skills.build_plugin(source, tmp_path / "plugin", imported)
    assert (target / "skills" / "pdf" / "SKILL.md").read_text(encoding="utf-8") == "imported pdf"
    assert (target / "skills" / "tables" / "SKILL.md").read_text(encoding="utf-8") == "jarvis tables"


def test_allow_rule_uses_the_form_claude_code_matches_on_windows() -> None:
    rule = artifacts.allow_rule(Path(r"C:\Users\me\jarvis\data\artifacts"))
    if os.name == "nt":
        assert rule == "Edit(//c/Users/me/jarvis/data/artifacts/**)"
    assert rule.startswith("Edit(//") and rule.endswith("/**)")


def _agent(**kwargs: object) -> tasks.ClaudeCode:
    return tasks.ClaudeCode(workdir=Path("v"), memory=Path("v") / tasks.MEMORY_DIR, exe="c", instructions="x",
                            skills_dir=Path("v") / skills.SKILLS_DIR, skills_plugin=Path("d/skills-plugin"),
                            artifacts_dir=Path("d/artifacts"), **kwargs)  # type: ignore[arg-type]


def test_a_chat_request_gets_skills_and_artifacts() -> None:
    args = _agent().ask_args("s", False, "haiku")
    assert args[args.index("--tools") + 1] == tasks.MEMORY_TOOLS + ",Skill"
    assert args[args.index("--plugin-dir") + 1] == str(Path("d/skills-plugin"))  # the copy, not the source
    start = args.index("--allowedTools") + 1
    rules = args[start:start + 3]
    assert rules[:2] == ["Edit(02_Projects/Jarvis/Memory/**)", "Edit(02_Projects/Jarvis/Skills/**)"]
    assert rules[2] == artifacts.allow_rule(Path("d/artifacts"))
    prompt = args[args.index("--append-system-prompt") + 1]
    assert "Skill tool" in prompt and "Artifacts:" in prompt
    assert str(Path("d/artifacts")) in [args[i + 1] for i, a in enumerate(args) if a == "--add-dir"]
    assert not set("".join(args)) & CMD_UNSAFE


def test_the_memory_review_gets_neither() -> None:
    review = _agent()._args(tasks.REVIEW_MODEL, ["--no-session-persistence"])
    assert "--plugin-dir" not in review and "Skill" not in review[review.index("--tools") + 1]
    assert "Artifacts:" not in review[review.index("--append-system-prompt") + 1]


def test_the_backup_reads_skills_and_makes_no_artifacts() -> None:
    args = _agent(memory_writable=False).ask_args("s", False, "sonnet")
    assert args[args.index("--tools") + 1] == tasks.READ_ONLY_TOOLS + ",Skill" and "--plugin-dir" in args
    assert "--allowedTools" not in args and "Artifacts:" not in args[args.index("--append-system-prompt") + 1]


def test_listing_titles_and_safe_names(tmp_path: Path) -> None:
    (tmp_path / "report.html").write_text("<html><title> Job &amp; search </title></html>", encoding="utf-8")
    (tmp_path / "notes.md").write_text("intro\n# סיכום שבועי\n", encoding="utf-8")
    (tmp_path / "plain.svg").write_text("<svg></svg>", encoding="utf-8")
    (tmp_path / "Bad Name.html").write_text("x", encoding="utf-8")
    (tmp_path / "script.js").write_text("x", encoding="utf-8")
    items = {a.name: a for a in artifacts.list_artifacts(tmp_path)}
    assert set(items) == {"report.html", "notes.md", "plain.svg"}
    assert items["report.html"].title == "Job & search" and items["notes.md"].title == "סיכום שבועי"
    assert items["plain.svg"].title == "plain" and items["notes.md"].kind == "markdown"
    for bad in ("../secret.html", "Bad Name.html", "script.js", "x.html/../y.html"):
        assert artifacts.read_artifact(tmp_path, bad) is None
    found = artifacts.read_artifact(tmp_path, "report.html")
    assert found is not None and "<title>" in found[1]


def test_a_run_records_the_artifacts_it_made(tmp_path: Path) -> None:
    folder = tmp_path / "artifacts"
    folder.mkdir()
    (folder / "old.html").write_text("<title>old</title>", encoding="utf-8")

    class Maker:
        def route(self, prompt: str, local: bool = False) -> str:
            return "sonnet"

        def ask(self, prompt: str, session_id: str, resume: bool, model: str) -> RunResult:
            (folder / "table.html").write_text("<title>Table</title>", encoding="utf-8")
            return RunResult("made a table", True, model=model)

        def review(self, prompt: str) -> RunResult:
            return RunResult("nothing", True)

    queue = TaskQueue(Maker(), ConversationStore(), artifacts_dir=folder)
    task = queue.submit("make a table", start=False)
    assert task is not None
    queue.run(task.id)
    done = queue.get(task.id)
    assert done is not None and done.artifacts == ("table.html",)
    reply: Turn = queue.conversations.get(task.conversation_id).turns[-1]  # type: ignore[union-attr]
    assert reply.artifacts == ("table.html",)


def test_turns_with_artifacts_survive_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "conversations.json"
    store = ConversationStore(path)
    chat = store.create("t")
    store.add_exchange(chat.id, Turn("user", "q", 1.0), Turn("jarvis", "a", 2.0, artifacts=("a.html",)), "s")
    assert ConversationStore(path).get(chat.id).turns[-1].artifacts == ("a.html",)  # type: ignore[union-attr]


def test_the_artifact_api(tmp_path: Path) -> None:
    (tmp_path / "plan.md").write_text("# Plan\n- one", encoding="utf-8")
    app = create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                     TaskQueue(EchoAgent(), ConversationStore()), artifacts_dir=tmp_path)
    client = TestClient(app)
    assert client.get("/api/artifacts").status_code == 401
    assert client.get("/api/artifacts/plan.md").status_code == 401
    listed = client.get("/api/artifacts", headers=AUTH).json()
    # Jarvis's own first, then the live pages kept in the repo (web/pages)
    names = [a["name"] for a in listed]
    assert names[0] == "plan.md" and listed[0]["title"] == "Plan"
    assert "study-plan.html" in names and "study-dashboard.html" in names  # the live pages kept in web/pages
    got = client.get("/api/artifacts/plan.md", headers=AUTH).json()
    assert got["content"] == "# Plan\n- one" and got["kind"] == "markdown"
    assert client.get("/api/artifacts/nope.md", headers=AUTH).status_code == 404
    none = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                 TaskQueue(EchoAgent(), ConversationStore())))
    assert none.get("/api/artifacts", headers=AUTH).json() == []
