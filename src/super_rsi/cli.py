from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .adapters.claude import ClaudeAdapter
from .adapters.codex import CodexAdapter
from .adapters.kimi import KimiAdapter
from .adapters.opencode import OpenCodeAdapter
from .automation import (
    LEARNING_SOURCES, detect_local_harnesses, doctor, launch_session_end, next_actions, preview_home, run_auto, setup,
)
from .engine import LearningEngine
from .evaluation import EvaluationRunner
from .inject import check_recall, duplicates, inject
from .instructions import workspace_instructions
from .schema import EvidenceError, ValidationError
from .skills import SkillManager
from .util import read_json


def json_data(text: str) -> Any:
    if text == "-":
        text = sys.stdin.read()
    elif text.startswith("@"):
        text = Path(text[1:]).read_text(encoding="utf-8")
    return json.loads(text)


def print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def adapters_for(args: argparse.Namespace) -> dict:
    return {
        "kimi": KimiAdapter(Path(args.kimi_home) if args.kimi_home else None),
        "codex": CodexAdapter(Path(args.codex_sessions) if args.codex_sessions else None),
        "claude": ClaudeAdapter(Path(args.claude_home) if args.claude_home else None),
        "opencode": OpenCodeAdapter(Path(args.opencode_data) if args.opencode_data else None),
    }


def adapter_for(args: argparse.Namespace):
    return adapters_for(args)[args.source]


def add_fallback_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--fallback-reviewer", dest="fallback_reviewers", action="append", choices=LEARNING_SOURCES,
        help="Backup reviewer in priority order; may be repeated",
    )
    group.add_argument("--no-failover", dest="fallback_reviewers", action="store_const", const=[], help="Disable reviewer failover")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="super-rsi", description="Log-first experiential learning for agents")
    parser.add_argument("--home", default=os.environ.get("SUPER_RSI_HOME", str(Path.home() / ".super-rsi")))
    parser.add_argument("--kimi-home")
    parser.add_argument("--codex-sessions")
    parser.add_argument("--claude-home")
    parser.add_argument("--opencode-data")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("setup", help="Install the agent skill and optional scheduling")
    command.add_argument("--harness", action="append", choices=("kimi", "codex", "claude", "opencode"))
    command.add_argument("--workspace", type=Path, default=Path.cwd())
    instructions = command.add_mutually_exclusive_group()
    instructions.add_argument("--install-recall-instructions", action="store_true",
                              help="Only install workspace recall guidance in AGENTS.md or CLAUDE.md")
    instructions.add_argument("--remove-recall-instructions", action="store_true",
                              help="Only remove unmodified workspace recall guidance")
    command.add_argument("--schedule", action="store_true")
    command.add_argument("--force", action="store_true")
    command.add_argument("--notify", action=argparse.BooleanOptionalAction, default=True)
    command.add_argument("--reviewer", choices=LEARNING_SOURCES, help="Reviewer for logs from all sources")
    add_fallback_options(command)
    command.add_argument("--dry-run", action="store_true")
    command.add_argument("--json", action="store_true")

    command = commands.add_parser("auto", help="Synchronize logs and learn from completed sessions")
    command.add_argument("--source", action="append", choices=LEARNING_SOURCES)
    command.add_argument("--reviewer", choices=LEARNING_SOURCES, help="Override the saved reviewer for this run")
    add_fallback_options(command)
    command.add_argument("--workspace", type=Path)
    command.add_argument("--session-id")
    command.add_argument("--max-reviews", type=int, default=5)
    command.add_argument("--idle-seconds", type=int, default=600)
    command.add_argument("--timeout-seconds", type=int, default=600)
    command.add_argument("--dry-run", action="store_true")
    command.add_argument("--json", action="store_true")

    command = commands.add_parser("session-end", help="Process one SessionEnd hook payload")
    command.add_argument("--source", choices=LEARNING_SOURCES, required=True)
    command.add_argument("--data", default="-")
    for name in ("next", "doctor"):
        command = commands.add_parser(name)
        command.add_argument("--json", action="store_true")
        if name == "doctor":
            command.add_argument("--check-recall", action="store_true")
    commands.add_parser("status")

    command = commands.add_parser("inject", help="Recall lessons with idempotent task tracking")
    command.add_argument("queries", nargs="+")
    command.add_argument("--harness", choices=LEARNING_SOURCES)
    command.add_argument("--session-id")
    command.add_argument("--task-id")
    command.add_argument("--project")
    command.add_argument("--capability", action="append", default=[])
    command.add_argument("--limit", type=int, default=3)
    command.add_argument("--require-tracking", action="store_true", help="Exit 1 on skipped or read-only calls")

    command = commands.add_parser("duplicates", help="Preview possible duplicates within one project")
    command.add_argument("--project", required=True)
    command.add_argument("--limit", type=int, default=10)

    command = commands.add_parser("recall", help="Recall concise lessons and optionally record prospective reuse")
    command.add_argument("--query", required=True, action="append", help="Query paraphrase; repeat for Chinese/English variants")
    command.add_argument("--capability", action="append", default=[])
    command.add_argument("--limit", type=int, default=3)
    command.add_argument("--project", default="default")
    command.add_argument("--include-other-projects", action="store_true")
    command.add_argument("--task-id")
    command.add_argument("--session-id", default="manual")
    command.add_argument("--harness", default="manual")

    command = commands.add_parser("revise", help="Replace a rule with a fresh unverified version")
    command.add_argument("lesson_id")
    command.add_argument("--data", required=True)
    command.add_argument("--project", help="Private project for a revised public rule")
    command = commands.add_parser("archive-lesson", help="Stop recalling a rule while preserving its history")
    command.add_argument("lesson_id")
    command.add_argument("--reason")
    command = commands.add_parser("draft")
    command.add_argument("lesson_id")
    command.add_argument("--skill-name", required=True)
    command = commands.add_parser("approve")
    command.add_argument("revision_id")
    command.add_argument("--approved-by", default=os.environ.get("USER") or os.environ.get("USERNAME") or "local-user")
    command = commands.add_parser("publicize")
    command.add_argument("lesson_id")
    command.add_argument("--data", required=True)
    command.add_argument("--approved-by", required=True)
    command = commands.add_parser("evaluate")
    command.add_argument("revision_id")
    command.add_argument("--data", required=True)
    command.add_argument("--source", choices=LEARNING_SOURCES, required=True)
    command.add_argument("--refinement-round", type=int, default=1)
    command.add_argument("--allow-execution", action="store_true")
    command = commands.add_parser("export")
    command.add_argument("skill_name")
    command.add_argument("--harness", choices=("kimi", "codex", "claude", "opencode"), required=True)
    command.add_argument("--destination", type=Path)
    command.add_argument("--force", action="store_true")
    command = commands.add_parser("rollback")
    command.add_argument("revision_id")
    command.add_argument("--approved-by", required=True)
    command = commands.add_parser("protect")
    command.add_argument("skill_name")
    command.add_argument("--locked", action=argparse.BooleanOptionalAction, default=None)
    command.add_argument("--pinned", action=argparse.BooleanOptionalAction, default=None)
    return parser


def _run_auto_command(args: argparse.Namespace, root: Path) -> dict:
    config_path = root / "setup.json"
    config = read_json(config_path) if config_path.is_file() else {}
    selected = args.source or config.get("sources") or list(LEARNING_SOURCES)
    reviewer = args.reviewer or config.get("reviewer")
    if reviewer is not None and reviewer not in LEARNING_SOURCES:
        raise ValidationError(f"unsupported reviewer: {reviewer}")
    fallbacks = args.fallback_reviewers if args.fallback_reviewers is not None else config.get("fallback_reviewers", [])
    if not isinstance(fallbacks, list) or any(name not in LEARNING_SOURCES for name in fallbacks):
        raise ValidationError("fallback reviewers must be a list of supported harnesses")
    fallbacks = list(dict.fromkeys(fallbacks))
    adapters = adapters_for(args)
    return run_auto(
        root, {name: adapters[name] for name in selected}, args.workspace,
        max_reviews=args.max_reviews, idle_seconds=args.idle_seconds, dry_run=args.dry_run,
        timeout=args.timeout_seconds, session_id=args.session_id,
        review_adapter=adapters[reviewer] if reviewer else None,
        fallback_adapters=[adapters[name] for name in fallbacks],
    )


def run(args: argparse.Namespace) -> Any:
    root = Path(args.home)
    command = args.command
    if command == "inject":
        return inject(root, args, adapters_for(args))
    if command == "duplicates":
        return duplicates(root, args.project, args.limit)
    if command == "setup":
        if args.install_recall_instructions or args.remove_recall_instructions:
            if args.schedule or args.force or args.reviewer or args.fallback_reviewers is not None or not args.notify:
                raise ValidationError("manage workspace instructions separately from ordinary setup")
            return workspace_instructions(args.workspace, args.harness or detect_local_harnesses(),
                                          remove=args.remove_recall_instructions, dry_run=args.dry_run)
        return setup(
            root, None, args.workspace, args.harness or detect_local_harnesses(),
            schedule=args.schedule, force=args.force, dry_run=args.dry_run, notifications=args.notify,
            reviewer=args.reviewer,
            fallback_reviewers=args.fallback_reviewers,
        )
    if command == "auto":
        return _run_auto_command(args, root)
    if command == "session-end":
        return launch_session_end(root, args.source, json_data(args.data))
    if command == "doctor":
        if args.check_recall:
            return {"recall": check_recall(root)}
        return doctor(root, adapters_for(args))
    if command == "status" or (command == "recall" and not args.task_id):
        with preview_home(root) as tmp:
            snapshot = LearningEngine(tmp)
            if command == "status":
                return {
                    "home": str(root),
                    "database": str(root / "state.db"),
                    "learning": snapshot.metrics(),
                    "skills": snapshot.store.registry()["skills"],
                    "transcripts": snapshot.store.transcript_count(),
                }
            return snapshot.recall(args.query, args.capability, args.limit, args.project, args.include_other_projects)
    engine = LearningEngine(root)
    manager = SkillManager(root, engine)
    if command == "next":
        return next_actions(engine, manager)
    if command == "recall":
        return engine.recall(
            args.query[0] if len(args.query) == 1 else args.query,
            args.capability, args.limit, args.project, args.include_other_projects,
            task_id=args.task_id, session_id=args.session_id, harness=args.harness,
        )
    if command == "revise":
        result = engine.revise(args.lesson_id, json_data(args.data), project=args.project)
        result["skill_stops"] = manager.disable_invalid_skills({args.lesson_id})
        return result
    if command == "archive-lesson":
        lesson = engine.archive(args.lesson_id, args.reason)
        return {"lesson": lesson, "skill_stops": manager.disable_invalid_skills({args.lesson_id})}
    if command == "draft":
        return manager.draft(args.lesson_id, args.skill_name)
    if command == "approve":
        return manager.publish(args.revision_id, args.approved_by)
    if command == "publicize":
        data = json_data(args.data)
        return engine.publicize(args.lesson_id, data["statement"], data["scope"], args.approved_by)
    if command == "evaluate":
        cases = json_data(args.data)
        if isinstance(cases, dict):
            cases = cases.get("cases", [])
        runner = EvaluationRunner(engine, adapter_for(args), args.allow_execution)
        return runner.run(args.revision_id, cases, args.refinement_round)
    if command == "export":
        return manager.export(args.skill_name, args.harness, args.destination, args.force)
    if command == "rollback":
        return manager.rollback(args.revision_id, args.approved_by)
    if command == "protect":
        return manager.set_protection(args.skill_name, locked=args.locked, pinned=args.pinned)
    raise ValueError(f"unknown command: {command}")


def print_human(command: str, result: dict[str, Any]) -> None:
    if command == "next":
        for action in result["actions"]:
            print(f"{action['reason']}\n  {action['command']}")
    elif command == "doctor":
        if "recall" in result:
            print_json(result)
            return
        for check in result["checks"]:
            print(
                f"{check['harness']}: cli={'ok' if check['cli_ready'] else 'missing'}, "
                f"sessions={'ok' if check['sessions_ready'] else 'missing'}, "
                f"skills={'ok' if check['skills_installed'] else 'not installed'}"
            )
        for failure in result.get("recent_failures", []):
            print(f"recent failure ({failure.get('source')}): {failure.get('error', '')}")
        print(f"next: {result['next']}")
    elif command == "setup":
        if "instructions" in result:
            print_json(result)
            return
        for action in result["actions"]:
            print(f"{action['action']}: {action['harness']} -> {action['target']}")
            if action.get("requires_trust"):
                print("Codex hook trust required: open /hooks and trust the Super-RSI SessionEnd hook")
        if result.get("scheduler"):
            scheduler = result["scheduler"]
            if scheduler.get("skipped"):
                print(f"scheduler: {scheduler['skipped']}")
            else:
                print(
                    f"scheduler: every {scheduler['interval_seconds']} seconds; "
                    f"loaded={scheduler['loaded']}; path={scheduler['path']}"
                )
        if result["config"].get("reviewer"):
            print(f"reviewer: {result['config']['reviewer']}")
        if result["config"].get("fallback_reviewers"):
            print(f"fallback reviewers: {', '.join(result['config']['fallback_reviewers'])}")
        print("next: super-rsi auto")
    elif command == "auto":
        if result.get("status") == "skipped":
            print(f"skipped: {result['reason']}")
            return
        for source in result["sources"]:
            print(
                f"{source['source']}: synced={source['synced']}, reviewed={source['reviewed']}, "
                f"pending={source['pending']}, backoff={source['backoff']}, errors={len(source['errors'])}, "
                f"skipped={len(source['skipped'])}, "
                f"reviewer={source['reviewer']}, fallbacks={','.join(source['fallback_reviewers']) or 'none'}"
            )
            for review in source["reviews"]:
                if review["reviewer"] != source["reviewer"]:
                    print(f"  failover: {source['reviewer']} -> {review['reviewer']} ({review['event_id']})")
            for error in source["errors"]:
                if error.get("stage") == "sync":
                    print(f"  sync failed: {error['error']}")
                    continue
                chain = " -> ".join(item["reviewer"] for item in error["attempts"]) or error["reviewer"]
                print(f"  {error['event_id']} (reviewer={chain}): {error['error']}")
        repairs = result.get("repairs", {})
        if repairs.get("attempted"):
            print(
                f"repairs: attempted={repairs['attempted']}, replaced={len(repairs['repaired'])}, "
                f"archived={len(repairs['archived'])}, errors={len(repairs['errors'])}"
            )
            for repaired in repairs["repaired"]:
                print(f"  replaced: {repaired['lesson_id']} -> {repaired['replacement_id']}")
            for error in repairs["errors"]:
                print(f"  repair failed ({error['lesson_id']}): {error['error']}")
        for change in result.get("skill_stops", {}).get("changed", []):
            print(f"skill stopped: {change['skill_name']}")
        print(f"status: {result['status']}")
        notification = result.get("notification", {})
        if notification.get("status") == "sent":
            print(f"notification: sent ({notification['actions']} actionable items)")
        elif notification.get("status") == "failed":
            print(f"notification failed: {notification['error']}")
        for action in result["next"]["actions"]:
            print(f"next: {action['command']}  # {action['reason']}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = run(args)
        if args.command in {"setup", "auto", "next", "doctor"} and not args.json:
            print_human(args.command, result)
        else:
            print_json(result)
        if args.command == "inject" and args.require_tracking and result["mode"] != "tracked":
            return 1
        return 1 if args.command == "auto" and result.get("status") == "degraded" else 0
    except (EvidenceError, ValidationError, KeyError, ValueError, OSError, RuntimeError, sqlite3.Error) as error:
        print_json({"error": type(error).__name__, "message": str(error)})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
