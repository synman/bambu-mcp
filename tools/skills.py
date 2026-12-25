"""tools/skills.py: this server's skills, for a client or subagent that cannot load a served skill."""

from __future__ import annotations

import sdk


def _skill_files() -> dict[str, list[str]]:
    """{skill: [its text files, SKILL.md first]} for every skill this server serves."""
    found = {}
    for main in sorted(sdk.SKILLS_DIR.glob("*/SKILL.md")):
        others = sorted(p.relative_to(main.parent).as_posix() for p in main.parent.rglob("*.md") if p != main)
        found[main.parent.name] = ["SKILL.md", *others]
    return found


def _summary(name: str) -> str:
    """The skill's description, joined to one line."""
    lines, on = [], False
    for line in (sdk.SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8").splitlines()[1:]:
        if line.startswith("description:"):
            on, line = True, line.split(":", 1)[1].strip().removeprefix(">-")
        elif on and not line.startswith(" "):
            break
        if on and line.strip():
            lines.append(line.strip())
    return " ".join(lines)


def get_skill(name: str = "", file: str = "SKILL.md") -> dict:
    """
    Read one of this server's skills: how to use its tools, what results mean, and the printer facts behind them.

    WHEN to use: before work a skill covers, when your client cannot load skills this server serves, or
    when a skill you loaded names a file under ``references/``. With no ``name`` it lists the skills.

    Args:
        name: Skill name, such as "printing". Empty lists every skill.
        file: File inside that skill, such as "references/scoring.md". Default "SKILL.md".

    Returns:
        ``{"skills": {name: {"description", "files"}}}`` with no name, else ``{"name", "file", "text",
        "files"}``. ``{"error": ...}`` naming the valid choices for an unknown skill or file.
    """
    known = _skill_files()
    if not name:
        return {"skills": {k: {"description": _summary(k), "files": v} for k, v in known.items()}}
    if name not in known:
        return {"error": f"no skill '{name}': choose one of {', '.join(known)}"}
    if file not in known[name]:
        return {"error": f"skill '{name}' has no file '{file}': choose one of {', '.join(known[name])}"}
    return {"name": name, "file": file, "files": known[name],
            "text": (sdk.SKILLS_DIR / name / file).read_text(encoding="utf-8")}
