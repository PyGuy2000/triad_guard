#!/usr/bin/env python3
"""SubagentStop hook for stamping unforgeable runtime agent IDs and printing grader verdicts.

On SubagentStop:
- Reads runtime payload (agent_id, agent_type, agent_transcript_path, cwd).
- Stamps the runtime's real agent_id into the active F-NNNN.json diagnosis or review file
  (overwriting any self-reported ID so agents cannot spoof identity).
- Prints the grader's raw JSON report directly to stderr so the user sees the unedited verdict.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

DIAGNOSES_REL = "docs/audits/failures/diagnoses"
REVIEWS_REL = "docs/audits/failures/reviews"
ISSUE_FILENAME_RE = re.compile(r"F-\d{4}\.json")
ISSUE_FILE_PATH_RE = re.compile(
    r"docs/audits/failures/(?:diagnoses|reviews)/(F-\d{4}\.json)"
)


def _find_repo_root(cwd: str | Path | None = None) -> Path:
    """Locate the repository root from cwd."""
    start = Path(cwd) if cwd else Path.cwd()
    try:
        start = start.resolve()
    except OSError:
        start = Path(os.path.abspath(str(start)))

    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
        if (candidate / ".claude" / "agents").exists() or (candidate / "scripts" / "hooks").exists():
            return candidate
    return start


def _normalize_role(agent_type: str) -> str:
    """Normalize agent_type (e.g., 'finder' or 'ns:finder') into a known role."""
    cleaned = agent_type.strip().lower()
    if ":" in cleaned:
        cleaned = cleaned.rsplit(":", 1)[-1]
    if cleaned in ("finder", "fixer", "grader"):
        return cleaned
    return ""


def _extract_issue_filename_from_transcript(
    transcript_path: str | None,
    prefer_dir: str | None = None,
) -> str | None:
    """Inspect a subagent's JSONL transcript for the active F-NNNN.json path."""
    if not transcript_path:
        return None
    path = Path(os.path.expanduser(transcript_path))
    if not path.is_file():
        return None

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError:
        return None

    norm_text = raw_text.replace("\\", "/")
    if prefer_dir:
        prefer_re = re.compile(
            rf"{re.escape(prefer_dir)}/(F-\d{{4}}\.json)"
        )
        preferred_matches = prefer_re.findall(norm_text)
        if preferred_matches:
            return preferred_matches[-1]

    path_matches = ISSUE_FILE_PATH_RE.findall(norm_text)
    if path_matches:
        return path_matches[-1]

    generic_matches = ISSUE_FILENAME_RE.findall(norm_text)
    if generic_matches:
        return generic_matches[-1]
    return None


def _latest_issue_file(directory: Path) -> Path | None:
    """Return the most recently modified F-NNNN.json file in directory, if any."""
    if not directory.is_dir():
        return None
    candidates = [
        p
        for p in directory.iterdir()
        if p.is_file() and re.fullmatch(r"F-\d{4}\.json", p.name)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def _resolve_target_record(
    role: str,
    repo_root: Path,
    agent_transcript_path: str | None,
) -> Path | None:
    """Resolve which F-NNNN.json file should be stamped for the stopped subagent."""
    diagnoses_dir = repo_root / DIAGNOSES_REL
    reviews_dir = repo_root / REVIEWS_REL

    if role == "finder":
        issue_name = _extract_issue_filename_from_transcript(agent_transcript_path, DIAGNOSES_REL)
        if issue_name and (diagnoses_dir / issue_name).is_file():
            return diagnoses_dir / issue_name
        return _latest_issue_file(diagnoses_dir)

    if role == "fixer":
        issue_name = _extract_issue_filename_from_transcript(agent_transcript_path, DIAGNOSES_REL)
        if issue_name and (diagnoses_dir / issue_name).is_file():
            return diagnoses_dir / issue_name
        return _latest_issue_file(diagnoses_dir)

    if role == "grader":
        issue_name = _extract_issue_filename_from_transcript(agent_transcript_path, REVIEWS_REL)
        if issue_name and (reviews_dir / issue_name).is_file():
            return reviews_dir / issue_name
        return _latest_issue_file(reviews_dir)

    return None


def _load_json(path: Path) -> dict[str, Any] | None:
    """Load a JSON object from disk, returning None on failure."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: dict[str, Any]) -> str:
    """Serialize data with pretty formatting, write to disk, and return raw JSON text."""
    raw = json.dumps(data, indent=2) + "\n"
    path.write_text(raw, encoding="utf-8")
    return raw


def process_subagent_stop(payload: dict[str, Any]) -> tuple[int, str]:
    """Handle a SubagentStop hook payload and return (exit_code, stderr_output)."""
    role = _normalize_role(str(payload.get("agent_type") or ""))
    agent_id = str(payload.get("agent_id") or "").strip()
    if not role or not agent_id:
        return 0, ""

    raw_cwd = payload.get("cwd")
    cwd = Path(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd.strip() else Path.cwd()
    repo_root = _find_repo_root(cwd)

    tx_path_raw = payload.get("agent_transcript_path")
    agent_tx_path = tx_path_raw.strip() if isinstance(tx_path_raw, str) and tx_path_raw.strip() else None

    target_path = _resolve_target_record(role, repo_root, agent_tx_path)
    if target_path is None or not target_path.is_file():
        return 0, ""

    record = _load_json(target_path)
    if record is None:
        return 0, ""

    if role == "finder":
        record["finder_agent_id"] = agent_id
        if agent_tx_path:
            record["finder_transcript_path"] = agent_tx_path
        _write_json(target_path, record)
        return 0, ""

    if role == "fixer":
        record["fixer_agent_id"] = agent_id
        if agent_tx_path:
            record["fixer_transcript_path"] = agent_tx_path
        _write_json(target_path, record)
        return 0, ""

    if role == "grader":
        record["grader_agent_id"] = agent_id
        if agent_tx_path:
            record["grader_transcript_path"] = agent_tx_path

        # Cross-populate finder_agent_id and fixer_agent_id from matching diagnosis if present.
        diag_path = repo_root / DIAGNOSES_REL / target_path.name
        diag = _load_json(diag_path) if diag_path.is_file() else None
        if diag is not None:
            if isinstance(diag.get("finder_agent_id"), str) and diag["finder_agent_id"].strip():
                record["finder_agent_id"] = diag["finder_agent_id"].strip()
            if isinstance(diag.get("fixer_agent_id"), str) and diag["fixer_agent_id"].strip():
                record["fixer_agent_id"] = diag["fixer_agent_id"].strip()

        raw_report = _write_json(target_path, record)
        return 0, raw_report

    return 0, ""


def main() -> int:
    """Read SubagentStop JSON from stdin and stamp runtime agent IDs."""
    try:
        raw = sys.stdin.read()
    except OSError:
        return 0

    if not raw or not raw.strip():
        return 0

    try:
        payload = json.loads(raw)
    except ValueError:
        return 0

    if not isinstance(payload, dict):
        return 0

    exit_code, stderr_output = process_subagent_stop(payload)
    if stderr_output:
        sys.stderr.write(stderr_output)
        if not stderr_output.endswith("\n"):
            sys.stderr.write("\n")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())

