"""Jarvis's own skills: how-to notes he uses, creates and improves on his own, kept in the vault.

Each skill is `02_Projects/Jarvis/Skills/<name>/SKILL.md` in the vault: a vault note the user reads and
edits in Obsidian (frontmatter with name and description for Claude Code, type, tags and dates for the
vault), which reaches the laptop with the vault. Before every request the Brain copies them into a plugin
under `data/skills-plugin` and passes it with `--plugin-dir`, so Jarvis sees his skills next to the ones
installed for the user's Claude Code and picks with the Skill tool. The copy is needed because Claude Code
refuses edits inside a loaded plugin folder (tested: an allow rule does not help), and Jarvis must be able
to write the source.

On the desktop Jarvis writes skills without an approval, like memory: a skill is only instructions, and
any change it leads to still needs one. The backup loads them but never writes them.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Final

SKILLS_DIR: Final = "02_Projects/Jarvis/Skills"  # inside the vault: the source the user and Jarvis edit
PLUGIN_NAME: Final = "jarvis-skills"
NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

INSTRUCTIONS: Final = (
    f"Skills: before a task, check whether a skill fits it, yours or one installed for the user, and use it "
    f"with the Skill tool. Your own skills are in the vault folder {SKILLS_DIR}, one folder per skill holding "
    "SKILL.md, and you may write there without asking; a new or changed skill is loaded from the next "
    "request on. When you notice a kind of task that will come back, or the user tells you how they want "
    "something done, create a skill for it or improve the one that exists: a short kebab-case folder name, "
    "then SKILL.md starting with YAML frontmatter with name (the folder name), description (one line saying "
    "when to use it, which is how you will find it later), type skill, tags, created and updated, followed "
    "by the steps in plain imperative sentences. Keep each skill to one job and fix a skill that turned out "
    "wrong instead of adding another. Never put secrets in a skill. When you created or changed a skill, "
    "end the answer with one line starting with Skill and saying which one and why."
)


def source_dir(vault: Path) -> Path:
    return vault / SKILLS_DIR


def skill_folders(source: Path) -> list[Path]:
    """The skills in the source folder: subfolders with a valid name that hold SKILL.md."""
    if not source.is_dir():
        return []
    return sorted(p for p in source.iterdir() if p.is_dir() and NAME_RE.match(p.name) and (p / "SKILL.md").is_file())


def build_plugin(source: Path, target: Path, imported: Path | None = None) -> Path:
    """Copy the skills into a fresh plugin folder for --plugin-dir; returns it. `imported` holds skills copied
    from the user's Claude account (data/imported-skills, read only for Jarvis); Jarvis's own skill of the
    same name wins."""
    skills = target / "skills"
    if skills.exists():
        shutil.rmtree(skills)
    skills.mkdir(parents=True)
    manifest = target / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({
        "name": PLUGIN_NAME, "version": "0.1.0",
        "description": "Skills Jarvis made for himself: how-to notes for tasks that come back.",
    }, indent=2), encoding="utf-8")
    for folder in skill_folders(imported) if imported is not None else []:
        shutil.copytree(folder, skills / folder.name)
    for folder in skill_folders(source):
        if (skills / folder.name).exists():
            shutil.rmtree(skills / folder.name)
        shutil.copytree(folder, skills / folder.name)
    return target
