"""Artifacts shared through the vault: the folder choice and the one-time, non-destructive move (artifacts.py)."""

from pathlib import Path

from jarvis.brain import artifacts


def test_folder_is_in_the_vault_or_local(tmp_path: Path) -> None:
    local = tmp_path / "data" / "artifacts"
    assert artifacts.shared_folder(None, local) == local
    assert artifacts.shared_folder(tmp_path / "Vault", local) == tmp_path / "Vault" / "02_Projects" / "Jarvis" / "Artifacts"


def test_migrate_copies_once_and_never_overwrites(tmp_path: Path) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    (old / "plan.md").write_text("desktop plan", encoding="utf-8")
    (old / "same.md").write_text("same", encoding="utf-8")
    (old / "only-here.html").write_text("<title>x</title>", encoding="utf-8")
    (old / "Bad Name.md").write_text("ignored", encoding="utf-8")
    (new / "plan.md").write_text("laptop plan", encoding="utf-8")
    (new / "same.md").write_text("same", encoding="utf-8")

    copied = artifacts.migrate(old, new, "desktop")

    assert sorted(copied) == ["only-here.html", "plan-desktop.md"]
    assert (new / "plan.md").read_text(encoding="utf-8") == "laptop plan"  # never overwritten
    assert (new / "plan-desktop.md").read_text(encoding="utf-8") == "desktop plan"
    assert not (new / "Bad Name.md").exists()
    assert (old / "plan.md").exists()  # nothing deleted from the old folder
    assert (old / artifacts.MOVED_MARKER).exists()
    assert artifacts.migrate(old, new, "desktop") == []  # once: the marker stops a second copy


def test_migrate_with_nothing_to_move(tmp_path: Path) -> None:
    assert artifacts.migrate(tmp_path / "missing", tmp_path / "new", "laptop") == []
    same = tmp_path / "same"
    same.mkdir()
    assert artifacts.migrate(same, same, "laptop") == []
