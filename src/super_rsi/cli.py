from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .adapters.codex import CodexAdapter
from .adapters.kimi import KimiAdapter
from .automation import (
    _run_auto, detect_local_harnesses, doctor, launch_session_end, next_actions,
    preview_home, run_auto, setup,
)
from .engine import LearningEngine
from .evaluation import EvaluationRunner
from .migration import migrate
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


def adapter_for(args: argparse.Namespace):
    if args.source == "kimi":
        return KimiAdapter(Path(args.kimi_home) if args.kimi_home else None)
    return CodexAdapter(Path(args.codex_sessions) if args.codex_sessions else None)


def add_fallback_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--fallback-reviewer", dest="fallback_reviewers", action="append", choices=("kimi", "codex"),
        help="Backup reviewer in priority order; may be repeated",
    )
    group.add_argument("--no-failover", dest="fallback_reviewers", action="store_const", const=[], help="Disable reviewer failover")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="super-rsi", description="Log-first experiential learning for agents")
    parser.add_argument("--home", default=os.environ.get("SUPER_RSI_HOME", str(Path.home() / ".super-rsi")))
    parser.add_argument("--kimi-home")
    parser.add_argument("--codex-sessions")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("setup", help="Install the agent skill and optional scheduling")
    command.add_argument("--harness", action="append", choices=("kimi", "codex", "claude", "opencode"))
    command.add_argument("--workspace", type=Path, default=Path.cwd())
    command.add_argument("--schedule", action="store_true")
    command.add_argument("--force", action="store_true")
    command.add_argument("--notify", action=argparse.BooleanOptionalAction, default=True)
    command.add_argument("--reviewer", choices=("kimi", "codex"), help="Reviewer for logs from all sources")
    add_fallback_options(command)
    command.add_argument("--dry-run", action="store_true")
    command.add_argument("--json", action="store_true")

    command = commands.add_parser("auto", help="Synchronize logs and learn from completed sessions")
    command.add_argument("--source", action="append", choices=("kimi", "codex"))
    command.add_argument("--reviewer", choices=("kimi", "codex"), help="Override the saved reviewer for this run")
    add_fallback_options(command)
    command.add_argument("--workspace", type=Path)
    command.add_argument("--session-id")
    command.add_argument("--max-reviews", type=int, default=5)
    command.add_argument("--idle-seconds", type=int, default=600)
    command.add_argument("--timeout-seconds", type=int, default=600)
    command.add_argument("--dry-run", action="store_true")
    command.add_argument("--json", action="store_true")

    command = commands.add_parser("session-end", help="Process one SessionEnd hook payload")
    command.add_argument("--source", choices=("kimi", "codex"), required=True)
    command.add_argument("--data", default="-")
    for name in ("next", "doctor"):
        command = commands.add_parser(name)
        command.add_argument("--json", action="store_true")
    commands.add_parser("status")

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
    command = commands.add_parser("migrate", help="Import a legacy JSON home without changing it")
    command.add_argument("--from", dest="source_home", type=Path, required=True)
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
    command.add_argument("--source", choices=("kimi", "codex"), required=True)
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
    command = commands.add_parser("restore")
    command.add_argument("skill_name")
    return parser


def _run_auto_command(args: argparse.Namespace, root: Path) -> dict:
    config_path = root / "setup.json"
    config = read_json(config_path) if config_path.is_file() else {}
    selected = args.source or config.get("sources") or ["kimi", "codex"]
    reviewer = args.reviewer or config.get("reviewer")
    if reviewer is not None and reviewer not in ("kimi", "codex"):
        raise ValidationError(f"unsupported reviewer: {reviewer}")
    fallbacks = args.fallback_reviewers if args.fallback_reviewers is not None else config.get("fallback_reviewers", [])
    if not isinstance(fallbacks, list) or any(name not in ("kimi", "codex") for name in fallbacks):
        raise ValidationError("fallback reviewers must be a list of supported harnesses")
    fallbacks = list(dict.fromkeys(fallbacks))
    adapters = {
        "kimi": KimiAdapter(Path(args.kimi_home) if args.kimi_home else None),
        "codex": CodexAdapter(Path(args.codex_sessions) if args.codex_sessions else None),
    }
    engine = LearningEngine(root)
    manager = SkillManager(root, engine)
    runner = _run_auto if args.dry_run else run_auto
    return runner(
        engine, manager, {name: adapters[name] for name in selected}, args.workspace,
        max_reviews=args.max_reviews, idle_seconds=args.idle_seconds, dry_run=args.dry_run,
        timeout=args.timeout_seconds, session_id=args.session_id,
        review_adapter=adapters[reviewer] if reviewer else None,
        fallback_adapters=[adapters[name] for name in fallbacks],
    )


def run(args: argparse.Namespace) -> Any:
    root = Path(args.home)
    command = args.command
    if command == "setup":
        return setup(
            root, Path(__file__).parents[2], args.workspace, args.harness or detect_local_harnesses(),
            schedule=args.schedule, force=args.force, dry_run=args.dry_run, notifications=args.notify,
            reviewer=args.reviewer,
            fallback_reviewers=args.fallback_reviewers,
        )
    if command == "auto":
        if args.dry_run:
            with preview_home(root) as preview:
                return _run_auto_command(args, preview)
        return _run_auto_command(args, root)
    engine = LearningEngine(root)
    manager = SkillManager(root, engine)
    if command == "doctor":
        return doctor(root)
    if command == "next":
        return next_actions(engine, manager)
    if command == "status":
        return {
            "home": str(root),
            "database": str(engine.store.path),
            "learning": engine.metrics(),
            "skills": engine.store.registry()["skills"],
            "transcripts": engine.store.transcript_count(),
        }
    if command == "migrate":
        return migrate(args.source_home, root)
    if command == "session-end":
        return launch_session_end(root, args.source, json_data(args.data))
    if command == "recall":
        return engine.recall(
            args.query[0] if len(args.query) == 1 else args.query,
            args.capability, args.limit, args.project, args.include_other_projects,
            task_id=args.task_id, session_id=args.session_id, harness=args.harness,
        )
    if command == "revise":
        result = engine.revise(args.lesson_id, json_data(args.data), project=args.project)
        result["skill_stops"] = manager.disable_invalid_skills()
        return result
    if command == "archive-lesson":
        lesson = engine.archive(args.lesson_id, args.reason)
        return {"lesson": lesson, "skill_stops": manager.disable_invalid_skills()}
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
    if command == "restore":
        return manager.restore(args.skill_name)
    raise ValueError(f"unknown command: {command}")


def print_human(command: str, result: dict[str, Any]) -> None:
    if command == "next":
        for action in result["actions"]:
            print(f"{action['reason']}\n  {action['command']}")
    elif command == "doctor":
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
        for source in result["sources"]:
            print(
                f"{source['source']}: synced={source['synced']}, reviewed={source['reviewed']}, "
                f"pending={source['pending']}, backoff={source['backoff']}, errors={len(source['errors'])}, "
                f"reviewer={source['reviewer']}, fallbacks={','.join(source['fallback_reviewers']) or 'none'}"
            )
            for review in source["reviews"]:
                if review["reviewer"] != source["reviewer"]:
                    print(f"  failover: {source['reviewer']} -> {review['reviewer']} ({review['event_id']})")
            for error in source["errors"]:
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
        return 1 if args.command == "auto" and result.get("status") == "degraded" else 0
    except (EvidenceError, ValidationError, KeyError, ValueError, OSError, RuntimeError, sqlite3.Error) as error:
        print_json({"error": type(error).__name__, "message": str(error)})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
