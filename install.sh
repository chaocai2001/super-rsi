#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
python3 -m venv .venv
.venv/bin/python -m pip install -e .

harnesses=()
force=0
auto=1
notify=1
dry_run=0
reviewer=""
fallback_reviewers=()
no_failover=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --harness)
      harnesses+=("$2")
      shift 2
      ;;
    --force)
      force=1
      shift
      ;;
    --reviewer)
      reviewer="$2"
      shift 2
      ;;
    --fallback-reviewer)
      fallback_reviewers+=("$2")
      shift 2
      ;;
    --no-failover)
      no_failover=1
      shift
      ;;
    --auto)
      auto=1
      shift
      ;;
    --no-auto)
      auto=0
      shift
      ;;
    --no-notify)
      notify=0
      shift
      ;;
    --dry-run)
      dry_run=1
      shift
      ;;
    *)
      echo "unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ $auto -eq 1 ]]; then
  setup_args=(setup --workspace "$ROOT" --schedule)
  for harness in ${harnesses[@]+"${harnesses[@]}"}; do
    setup_args+=(--harness "$harness")
  done
  if [[ $force -eq 1 ]]; then
    setup_args+=(--force)
  fi
  if [[ -n "$reviewer" ]]; then
    setup_args+=(--reviewer "$reviewer")
  fi
  for fallback in ${fallback_reviewers[@]+"${fallback_reviewers[@]}"}; do
    setup_args+=(--fallback-reviewer "$fallback")
  done
  if [[ $no_failover -eq 1 ]]; then
    setup_args+=(--no-failover)
  fi
  if [[ $notify -eq 0 ]]; then
    setup_args+=(--no-notify)
  fi
  if [[ $dry_run -eq 1 ]]; then
    setup_args+=(--dry-run)
  fi
  .venv/bin/super-rsi "${setup_args[@]}"
  if [[ $dry_run -eq 0 ]]; then
    echo ""
    echo "Codex hook trust step:"
    echo "  1. Open Codex and enter /hooks in the Codex conversation."
    echo "  2. Find 'Super-RSI session learning hooks' or the SessionEnd command containing 'session-end --source codex'."
    echo "  3. Review and trust the hook. Super-RSI does not bypass Codex hook trust."
  fi
  exit 0
fi

if [[ $dry_run -eq 1 ]]; then
  echo "--dry-run requires automatic setup; omit --no-auto" >&2
  exit 2
fi

for harness in ${harnesses[@]+"${harnesses[@]}"}; do
  case "$harness" in
    kimi) destination="${KIMI_CODE_HOME:-$HOME/.kimi-code}/skills" ;;
    codex) destination="$HOME/.codex/skills" ;;
    claude) destination="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills" ;;
    opencode) destination="$HOME/.config/opencode/skills" ;;
    *) echo "unsupported harness: $harness" >&2; exit 2 ;;
  esac
  for skill in super-rsi; do
    target="$destination/$skill"
    if [[ -e "$target" && $force -eq 0 ]]; then
      echo "refusing to overwrite $target; use --force to replace it" >&2
      exit 3
    fi
    rm -rf "$target"
    mkdir -p "$destination"
    cp -R "$ROOT/skills/$skill" "$target"
    echo "installed $skill into $target"
  done
done

echo "Super-RSI installed without automatic setup. Run: $ROOT/install.sh --auto to install skills and enable scheduling."
