"""Skills: reusable craft knowledge in skills/<name>/SKILL.md or a role's .skills/.

Skills are linkable per company (company.yaml `skills: all` or a list).
Only a compact index goes into the system prompt; agents Read the full
SKILL.md on demand — progressive disclosure keeps the prompt lean while
every project shares the same evolving craft library.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .config import REPO_ROOT

SKILLS_DIR = REPO_ROOT / "skills"
SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


@dataclass
class Skill:
    name: str
    description: str
    path: Path


def _parse_frontmatter(md: str) -> dict:
    meta: dict = {}
    if md.startswith("---"):
        try:
            _, front, _ = md.split("---", 2)
            for line in front.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
        except ValueError:
            pass
    return meta


def load_skills(selection: str | list[str] = "all") -> list[Skill]:
    if not SKILLS_DIR.exists():
        return []
    wanted = None if selection == "all" else {s.strip() for s in selection}
    skills = []
    for f in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        name = f.parent.name
        if wanted is not None and name not in wanted:
            continue
        meta = _parse_frontmatter(f.read_text(encoding="utf-8"))
        skills.append(Skill(
            name=meta.get("name", name),
            description=meta.get("description", ""),
            path=f,
        ))
    return skills


def load_role_skills(company, role: dict | None) -> list[Skill]:
    """Materialize assigned Zander skills for one run, or use the company's local selection."""
    items = (role or {}).get("skills") or []
    if not items:
        return load_skills(company.skills)
    root = company.path / ".skills"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    skills = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not SKILL_NAME.fullmatch(name):
            continue
        path = root / name / "SKILL.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(str(item.get("text") or ""), encoding="utf-8")
        skills.append(Skill(name=name, description=str(item.get("beschreibung") or ""), path=path))
    return skills


def index_block(skills: list[Skill]) -> str:
    """Markdown block for the CEO system prompt."""
    if not skills:
        return ""
    lines = [
        "\n## Skills library",
        "",
        "Craft playbooks shared across all companies. BEFORE doing work of a "
        "kind listed here, Read the skill file first and follow it — skills "
        "encode hard-won standards and outrank your defaults. Cite in the "
        "journal which skills you used.",
        "",
    ]
    for s in skills:
        lines.append(f"- **{s.name}** — {s.description}\n  → Read: {s.path}")
    return "\n".join(lines) + "\n"
