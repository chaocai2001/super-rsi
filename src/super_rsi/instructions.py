"""Opt-in workspace instructions. Never overwrite an edited managed block."""
from __future__ import annotations

from pathlib import Path

from .schema import EvidenceError
from .util import atomic_write_text

START = "<!-- super-rsi:recall:start -->"
END = "<!-- super-rsi:recall:end -->"
BLOCK = f"""
{START}
Before substantive work, use the super-rsi skill once. Run
`super-rsi inject "task keywords" "English paraphrase" --harness CLIENT --task-id TASK`
with the actual client (codex, claude, kimi or opencode), a fresh task ID (reuse on retry),
and only available --capability values. Supply --session-id and --project when known.
Never guess a session. Skip internal workers. Continue on read_only or no results.
Check scope and exceptions. Preserve evidence of actual use and outcomes in the ordinary task log.
{END}
"""


def workspace_instructions(workspace: Path, selected: list[str], *, remove: bool, dry_run: bool) -> dict:
    if not selected or not workspace.is_dir():
        raise EvidenceError("choose a harness and an existing workspace")
    plans = []
    for filename in sorted({"CLAUDE.md" if name == "claude" else "AGENTS.md" for name in selected}):
        path = workspace.resolve() / filename
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise EvidenceError(f"expected a regular instruction file: {path}")
        before = path.read_bytes().decode("utf-8") if path.exists() else ""
        found = START in before or END in before
        if found and (before.count(START) != 1 or before.count(END) != 1 or BLOCK not in before):
            raise EvidenceError(f"refusing to overwrite modified recall instructions in {path}")
        after = before.replace(BLOCK, "") if remove else before if found else before + BLOCK
        plans.append((path, before, after))
    actions = []
    for path, before, after in plans:
        changed = before != after
        if changed and not dry_run:
            mode = path.stat().st_mode & 0o777 if path.exists() else None
            atomic_write_text(path, after)
            if mode is not None:
                path.chmod(mode)
        actions.append({"target": str(path), "changed": changed,
                        "action": "remove" if remove else "install",
                        "block": BLOCK if changed and dry_run else None})
    return {"dry_run": dry_run, "instructions": actions}
