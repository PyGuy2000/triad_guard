#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CLAUDE_DIR="${CLAUDE_HOME:-${HOME}/.claude}"
HOOKS_DIR="${CLAUDE_DIR}/hooks"
AGENTS_DIR="${CLAUDE_DIR}/agents"
SETTINGS_TARGET="${CLAUDE_DIR}/settings.json"
SETTINGS_EXAMPLE="${REPO_ROOT}/.claude/settings.example.json"

mkdir -p "${HOOKS_DIR}" "${AGENTS_DIR}"

chmod +x "${REPO_ROOT}/scripts/hooks/role_separation_guard.py"
chmod +x "${REPO_ROOT}/scripts/hooks/subagent_ledger.py"

for hook in role_separation_guard.py subagent_ledger.py; do
  ln -sfn "${REPO_ROOT}/scripts/hooks/${hook}" "${HOOKS_DIR}/${hook}"
  echo "Linked ${HOOKS_DIR}/${hook} -> ${REPO_ROOT}/scripts/hooks/${hook}"
done

for agent in finder.md fixer.md grader.md; do
  ln -sfn "${REPO_ROOT}/.claude/agents/${agent}" "${AGENTS_DIR}/${agent}"
  echo "Linked ${AGENTS_DIR}/${agent} -> ${REPO_ROOT}/.claude/agents/${agent}"
done

python3 - "${SETTINGS_EXAMPLE}" "${SETTINGS_TARGET}" <<'PY'
import json
import sys
from pathlib import Path

example_path = Path(sys.argv[1])
target_path = Path(sys.argv[2])

example_cfg = json.loads(example_path.read_text(encoding="utf-8"))
if target_path.exists():
    raw = target_path.read_text(encoding="utf-8").strip()
    target_cfg = json.loads(raw) if raw else {}
else:
    target_cfg = {}

if not isinstance(target_cfg, dict):
    raise SystemExit(f"Error: {target_path} does not contain a JSON object.")

target_hooks = target_cfg.setdefault("hooks", {})
if not isinstance(target_hooks, dict):
    raise SystemExit(f"Error: 'hooks' in {target_path} is not a JSON object.")

for event_name, entries in example_cfg.get("hooks", {}).items():
    existing_list = target_hooks.setdefault(event_name, [])
    if not isinstance(existing_list, list):
        raise SystemExit(f"Error: hooks.{event_name} in {target_path} is not a JSON array.")
    existing_serialized = {json.dumps(item, sort_keys=True) for item in existing_list}
    for entry in entries:
        serialized = json.dumps(entry, sort_keys=True)
        if serialized not in existing_serialized:
            existing_list.append(entry)
            existing_serialized.add(serialized)

target_path.write_text(json.dumps(target_cfg, indent=2) + "\n", encoding="utf-8")
print(f"Updated {target_path} with triad_guard hooks.")
PY

