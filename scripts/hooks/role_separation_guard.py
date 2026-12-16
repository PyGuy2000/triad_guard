#!/usr/bin/env python3
"""Deterministic PreToolUse guardrail enforcing 3-agent role separation.

Enforces:
1. PROTECTED_HARNESS lock (.claude/agents/, settings.json, scripts/hooks/) unless ALLOW_GUARD_EDIT=1.
2. Strict directory write ownership:
   - finder -> docs/audits/failures/diagnoses/ only
   - grader -> docs/audits/failures/reviews/ only
   - fixer  -> GUARDED & non-audit project files (no diagnoses/ or reviews/)
   - other  -> no writes to diagnoses/, reviews/, or GUARDED paths
3. Guarded file edits require a valid F-NNNN.json diagnosis with a distinct
   finder_agent_id backed by a verified agent-<id>.jsonl transcript showing
   a diagnostic tool/skill call and proof lines.
4. git commit, gh pr create, and gh api POST .../pulls touching GUARDED files
   require a matching reviews/F-NNNN.json with verdict == "PASS", three distinct
   agent IDs (finder != fixer != grader), and verified transcripts for all three.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

# Critical paths requiring 3-agent verification. Paths are repo-root relative.
GUARDED: tuple[str, ...] = (
    "/config/schema.yaml",
    "/src/router/",
    "/src/core/engine.py",
)

DIAGNOSES_REL = "docs/audits/failures/diagnoses"
REVIEWS_REL = "docs/audits/failures/reviews"

FILE_MUTATION_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
DIAGNOSTIC_TOOLS = frozenset({"Skill", "Read", "Grep", "Glob"})
FIXER_ACTIVITY_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "Bash"})
GRADER_INSPECTION_TOOLS = frozenset({"Read", "Grep", "Glob", "Bash", "Write"})

ISSUE_FILENAME_RE = re.compile(r"^F-\d{4}\.json$")
ISSUE_ID_RE = re.compile(r"^F-\d{4}$")
FILE_LINE_RE = re.compile(r"[A-Za-z0-9_./\\-]+\.[A-Za-z0-9_]+:\d+")

SHELL_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\n)\s*")
REDIRECT_RE = re.compile(r"(?:^|[\s;|&])(?:\d*>>?|&>>?)\s*([^\s;|&]+)")
TEE_RE = re.compile(r"\btee\b(?:\s+-[a-zA-Z]+)*\s+(.+)")
MUTATING_BINARIES = frozenset({
    "rm",
    "mv",
    "cp",
    "ln",
    "chmod",
    "chown",
    "touch",
    "truncate",
    "install",
    "dd",
})


def _norm_posix(path_str: str) -> str:
    """Normalize a path string to forward slashes without trailing slash (except root)."""
    normalized = path_str.replace("\\", "/").strip()
    while "//" in normalized and not normalized.startswith("//"):
        normalized = normalized.replace("//", "/")
    if len(normalized) > 1 and normalized.endswith("/"):
        normalized = normalized.rstrip("/")
    return normalized


def _expand_user_path(raw: str) -> str:
    """Expand ~ if present while keeping POSIX slashes."""
    if raw == "~" or raw.startswith("~/") or raw.startswith("~\\"):
        return _norm_posix(os.path.expanduser(raw))
    return _norm_posix(raw)


def find_repo_root(cwd: str | Path | None = None) -> Path:
    """Locate the repository root from cwd by checking for .git, .claude, or scripts/hooks."""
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


def to_repo_rel(raw_path: str, repo_root: Path, cwd: Path) -> tuple[str, str]:
    """Return (repo_relative_posix_path, absolute_posix_path) for a raw path."""
    expanded = _expand_user_path(raw_path)
    p = Path(expanded)
    if not p.is_absolute():
        abs_path = Path(os.path.normpath(str(cwd / p)))
    else:
        abs_path = Path(os.path.normpath(str(p)))

    abs_posix = _norm_posix(str(abs_path))
    root_posix = _norm_posix(str(Path(os.path.normpath(str(repo_root)))))

    # Compare case-insensitively on Windows drive letters if needed.
    abs_cmp = abs_posix.lower() if os.name == "nt" else abs_posix
    root_cmp = root_posix.lower() if os.name == "nt" else root_posix

    if abs_cmp == root_cmp:
        return "", abs_posix
    if abs_cmp.startswith(root_cmp + "/"):
        return abs_posix[len(root_posix) + 1 :], abs_posix

    rel_clean = expanded.lstrip("./") if not p.is_absolute() else abs_posix
    return rel_clean, abs_posix


def is_protected_harness(raw_path: str, repo_root: Path, cwd: Path) -> bool:
    """Return True if raw_path points inside PROTECTED_HARNESS."""
    rel, abs_posix = to_repo_rel(raw_path, repo_root, cwd)
    home_posix = _norm_posix(str(Path.home()))

    candidates = [rel]
    if abs_posix.startswith(home_posix + "/"):
        candidates.append(abs_posix[len(home_posix) + 1 :])
    candidates.append(abs_posix)

    for cand in candidates:
        c = cand.lstrip("/")
        if os.name == "nt":
            c = c.lower()
        if c == ".claude/agents" or c.startswith(".claude/agents/"):
            return True
        if c == "scripts/hooks" or c.startswith("scripts/hooks/"):
            return True
        if c == "hooks" or c.startswith("hooks/"):
            # Matches ~/.claude/hooks/... when stripped of ~/.claude/
            if "/.claude/hooks" in abs_posix.lower():
                return True
        if "/.claude/agents/" in abs_posix.lower() or abs_posix.lower().endswith("/.claude/agents"):
            return True
        if "/.claude/hooks/" in abs_posix.lower() or abs_posix.lower().endswith("/.claude/hooks"):
            return True
        if "/scripts/hooks/" in abs_posix.lower() or abs_posix.lower().endswith("/scripts/hooks"):
            return True
        if (
            c == "settings.json"
            or c.endswith("/settings.json")
            or c in (".claude/settings.json", ".claude/settings.local.json", ".claude/settings.example.json")
        ):
            return True
    return False


def is_in_dir(rel_path: str, dir_rel: str) -> bool:
    """Check whether repo-relative path resides inside dir_rel."""
    clean = rel_path.lstrip("/")
    target = dir_rel.strip("/")
    if os.name == "nt":
        clean = clean.lower()
        target = target.lower()
    return clean == target or clean.startswith(target + "/")


def is_guarded_path(rel_path: str, guarded: tuple[str, ...] | None = None) -> bool:
    """Return True if rel_path matches any configured GUARDED file or directory prefix."""
    if guarded is None:
        guarded = GUARDED
    clean = rel_path.lstrip("/")
    if not clean:
        return False
    for entry in guarded:
        norm = entry.replace("\\", "/").strip()
        is_dir = norm.endswith("/")
        pattern = norm.strip("/")
        if not pattern:
            continue
        c_cmp = clean.lower() if os.name == "nt" else clean
        p_cmp = pattern.lower() if os.name == "nt" else pattern
        if is_dir:
            if c_cmp == p_cmp or c_cmp.startswith(p_cmp + "/"):
                return True
        else:
            if c_cmp == p_cmp or c_cmp.startswith(p_cmp + "/"):
                return True
    return False


def extract_tool_file_paths(tool_name: str, tool_input: dict[str, Any]) -> list[str]:
    """Extract target file paths from Write/Edit/MultiEdit/NotebookEdit tool_input."""
    paths: list[str] = []
    if tool_name == "NotebookEdit":
        for key in ("notebook_path", "file_path", "path"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val.strip())
    else:
        for key in ("file_path", "path"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val.strip())
        for key in ("edits", "files"):
            items = tool_input.get(key)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        fp = item.get("file_path") or item.get("path")
                        if isinstance(fp, str) and fp.strip():
                            paths.append(fp.strip())
    # Deduplicate preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return unique


def _split_shell_segments(command: str) -> list[str]:
    """Split a shell command on unquoted &&, ||, ;, and newlines."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escape = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if escape:
            buf.append(ch)
            escape = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escape = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if command[i : i + 2] in ("&&", "||"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2
                continue
            if ch in (";", "\n"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _extract_mutated_paths_from_bash(command: str) -> tuple[bool, list[str]]:
    """Detect whether a Bash command attempts file mutations and extract target paths.

    Returns (is_mutating, candidate_paths).
    """
    mutating = False
    paths: list[str] = []

    for match in REDIRECT_RE.finditer(command):
        mutating = True
        target = match.group(1).strip("'\"")
        if target and not target.startswith("&") and target != "/dev/null":
            paths.append(target)

    for match in TEE_RE.finditer(command):
        mutating = True
        try:
            tokens = shlex.split(match.group(1))
        except ValueError:
            tokens = match.group(1).split()
        for tok in tokens:
            if tok.startswith("-") or tok in ("|", "&&", "||", ";"):
                if tok in ("|", "&&", "||", ";"):
                    break
                continue
            paths.append(tok)

    for segment in _split_shell_segments(command):
        # Also split pipelines inside the segment
        for pipe_part in segment.split("|"):
            part = pipe_part.strip()
            if not part:
                continue
            try:
                tokens = shlex.split(part)
            except ValueError:
                tokens = part.split()
            if not tokens:
                continue
            cmd = os.path.basename(tokens[0])

            if cmd in MUTATING_BINARIES:
                mutating = True
                for tok in tokens[1:]:
                    if tok.startswith("of="):
                        paths.append(tok[3:])
                    elif not tok.startswith("-"):
                        paths.append(tok)
            elif cmd in ("sed", "perl"):
                if any(t == "-i" or t.startswith("-i") for t in tokens[1:]):
                    mutating = True
                    for tok in tokens[1:]:
                        if not tok.startswith("-") and ("/" in tok or "." in tok):
                            paths.append(tok)
            elif cmd in ("python", "python3", "node", "ruby"):
                inline_code = " ".join(tokens[1:])
                write_indicators = ("write_text", "write_bytes", "open(", "unlink", "rename", "replace", "json.dump", "fs.write")
                if any(ind in inline_code for ind in write_indicators):
                    mutating = True
                    # Extract quoted path-like strings from inline script
                    for qm in re.finditer(r"""['"]([^'"]+(?:/|\\|\.)[^'"]+)['"]""", inline_code):
                        paths.append(qm.group(1))
            elif cmd == "git" and len(tokens) >= 2:
                sub = tokens[1]
                if sub in ("checkout", "restore", "apply", "rm", "mv"):
                    mutating = True
                    for tok in tokens[2:]:
                        if not tok.startswith("-") and tok != "--":
                            paths.append(tok)
            elif cmd == "patch":
                mutating = True
                for tok in tokens[1:]:
                    if not tok.startswith("-"):
                        paths.append(tok)

    seen: set[str] = set()
    unique: list[str] = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return mutating, unique


def _load_json_file(path: Path) -> dict[str, Any] | None:
    """Safely read a JSON object file; return None if unreadable or invalid."""
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        return None
    return None


def _parse_jsonl(path: Path) -> list[dict[str, Any]] | None:
    """Parse a JSONL file strictly. Return None if missing, empty, or malformed."""
    try:
        if not path.is_file():
            return None
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    entries: list[dict[str, Any]] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None
        entries.append(obj)

    return entries if entries else None


def find_agent_transcript(
    agent_id: str,
    repo_root: Path,
    payload: dict[str, Any] | None = None,
    explicit_path: str | None = None,
) -> Path | None:
    """Locate agent-<agent_id>.jsonl across known Claude Code transcript locations."""
    if not agent_id:
        return None
    expected_name = f"agent-{agent_id}.jsonl"

    if explicit_path:
        cand = Path(os.path.expanduser(explicit_path))
        if cand.is_file() and cand.name == expected_name:
            return cand

    env_dir = os.environ.get("CLAUDE_TRANSCRIPTS_DIR")
    if env_dir:
        base = Path(os.path.expanduser(env_dir))
        direct = base / expected_name
        if direct.is_file():
            return direct
        if base.is_dir():
            for hit in base.rglob(expected_name):
                if hit.is_file():
                    return hit

    if payload:
        tp = payload.get("transcript_path") or payload.get("agent_transcript_path")
        if isinstance(tp, str) and tp.strip():
            tp_path = Path(os.path.expanduser(tp.strip()))
            for candidate_dir in (
                tp_path.parent,
                tp_path.parent / "subagents",
                tp_path.parent / tp_path.stem / "subagents",
            ):
                cand = candidate_dir / expected_name
                if cand.is_file():
                    return cand

    repo_transcripts = repo_root / ".claude" / "transcripts"
    if repo_transcripts.is_dir():
        for hit in repo_transcripts.rglob(expected_name):
            if hit.is_file():
                return hit

    projects_dir = Path.home() / ".claude" / "projects"
    if projects_dir.is_dir():
        for hit in projects_dir.rglob(expected_name):
            if hit.is_file():
                return hit

    return None


def _extract_transcript_signals(entries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """Extract tool_use blocks and serialized text content from JSONL transcript entries."""
    tool_uses: list[dict[str, Any]] = []
    text_chunks: list[str] = []

    for entry in entries:
        # Handle direct tool_use event lines if present in synthetic transcripts
        if entry.get("type") == "tool_use" and isinstance(entry.get("name"), str):
            tool_uses.append(entry)
            text_chunks.append(json.dumps(entry))

        msg = entry.get("message")
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str):
                text_chunks.append(content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_use":
                        tool_uses.append(block)
                        text_chunks.append(json.dumps(block))
                    elif btype == "text" and isinstance(block.get("text"), str):
                        text_chunks.append(block["text"])
                    elif btype == "tool_result":
                        text_chunks.append(json.dumps(block.get("content", "")))
        elif isinstance(entry.get("content"), str):
            text_chunks.append(entry["content"])

    return tool_uses, "\n".join(text_chunks)


def _extract_proof_references(diagnosis: dict[str, Any]) -> list[tuple[str, int | None]]:
    """Extract (file_basename_or_path, line_number) pairs from diagnosis proof_lines."""
    refs: list[tuple[str, int | None]] = []
    proof_lines = diagnosis.get("proof_lines")
    if not isinstance(proof_lines, list):
        return refs

    for item in proof_lines:
        if isinstance(item, dict):
            f = item.get("file") or item.get("path")
            ln = item.get("line")
            if isinstance(f, str) and f.strip():
                line_num = ln if isinstance(ln, int) and ln > 0 else None
                refs.append((_norm_posix(f).lstrip("./"), line_num))
        elif isinstance(item, str) and item.strip():
            m = re.match(r"^([^:]+):(\d+)", item.strip())
            if m:
                refs.append((_norm_posix(m.group(1)).lstrip("./"), int(m.group(2))))
            else:
                refs.append((_norm_posix(item.strip()), None))
    return refs


def verify_finder_transcript(
    transcript_path: Path,
    diagnosis: dict[str, Any],
) -> tuple[bool, str]:
    """Verify finder's agent-<id>.jsonl shows diagnostic tool/skill calls and proof lines."""
    entries = _parse_jsonl(transcript_path)
    if not entries:
        return False, f"Finder transcript missing, empty, or malformed: {transcript_path}"

    tool_uses, combined_text = _extract_transcript_signals(entries)
    tool_names = {tu.get("name") for tu in tool_uses if isinstance(tu.get("name"), str)}
    if not (tool_names & DIAGNOSTIC_TOOLS):
        return (
            False,
            f"Finder transcript {transcript_path.name} lacks a diagnostic tool/skill call ({sorted(DIAGNOSTIC_TOOLS)}).",
        )

    proof_refs = _extract_proof_references(diagnosis)
    if not proof_refs:
        return False, "Diagnosis JSON contains no valid proof_lines entries."

    # Verify proof line citations appear in the transcript (either as file:line or matching file & line).
    has_file_line_citation = bool(FILE_LINE_RE.search(combined_text))
    matched_ref = False
    for file_ref, line_num in proof_refs:
        base_name = os.path.basename(file_ref)
        if file_ref in combined_text or base_name in combined_text:
            if line_num is None or str(line_num) in combined_text:
                matched_ref = True
                break

    if not (matched_ref and (has_file_line_citation or any(ln is not None and str(ln) in combined_text for _, ln in proof_refs))):
        return (
            False,
            f"Finder transcript {transcript_path.name} does not corroborate diagnosis proof lines.",
        )

    return True, "ok"


def verify_fixer_transcript(transcript_path: Path) -> tuple[bool, str]:
    """Verify fixer's agent-<id>.jsonl exists, is valid JSONL, and shows code-editing activity."""
    entries = _parse_jsonl(transcript_path)
    if not entries:
        return False, f"Fixer transcript missing, empty, or malformed: {transcript_path}"

    tool_uses, _ = _extract_transcript_signals(entries)
    tool_names = {tu.get("name") for tu in tool_uses if isinstance(tu.get("name"), str)}
    if not (tool_names & FIXER_ACTIVITY_TOOLS):
        return False, f"Fixer transcript {transcript_path.name} shows no edit/bash activity."
    return True, "ok"


def verify_grader_transcript(transcript_path: Path) -> tuple[bool, str]:
    """Verify grader's agent-<id>.jsonl exists, is valid JSONL, and shows audit inspection."""
    entries = _parse_jsonl(transcript_path)
    if not entries:
        return False, f"Grader transcript missing, empty, or malformed: {transcript_path}"

    tool_uses, _ = _extract_transcript_signals(entries)
    tool_names = {tu.get("name") for tu in tool_uses if isinstance(tu.get("name"), str)}
    if not (tool_names & GRADER_INSPECTION_TOOLS):
        return False, f"Grader transcript {transcript_path.name} shows no inspection/audit tool activity."
    return True, "ok"


def _diagnosis_covers_file(diagnosis: dict[str, Any], target_rel: str) -> bool:
    """Check whether diagnosis JSON covers the edited GUARDED file."""
    clean_target = target_rel.lstrip("/")
    if os.name == "nt":
        clean_target_cmp = clean_target.lower()
    else:
        clean_target_cmp = clean_target

    declared: list[str] = []
    for key in ("target_files", "affected_files", "files"):
        val = diagnosis.get(key)
        if isinstance(val, list):
            declared.extend(str(v) for v in val if isinstance(v, str))
    for file_ref, _ in _extract_proof_references(diagnosis):
        declared.append(file_ref)

    for entry in declared:
        norm = _norm_posix(entry).lstrip("./").lstrip("/")
        if not norm:
            continue
        norm_cmp = norm.lower() if os.name == "nt" else norm
        if (
            clean_target_cmp == norm_cmp
            or clean_target_cmp.startswith(norm_cmp.rstrip("/") + "/")
            or norm_cmp.startswith(clean_target_cmp.rstrip("/") + "/")
        ):
            return True
    return False


def _is_valid_diagnosis_schema(diagnosis: dict[str, Any], filename: str) -> tuple[bool, str]:
    """Validate required fields in a diagnosis F-NNNN.json record."""
    issue_id = diagnosis.get("issue_id")
    if not isinstance(issue_id, str) or not ISSUE_ID_RE.match(issue_id):
        return False, f"{filename}: missing or invalid issue_id (expected F-NNNN)."
    if f"{issue_id}.json" != filename:
        return False, f"{filename}: issue_id {issue_id!r} does not match filename."

    finder_id = diagnosis.get("finder_agent_id")
    if not isinstance(finder_id, str) or not finder_id.strip():
        return False, f"{filename}: missing finder_agent_id (stamped on SubagentStop)."

    root_cause = diagnosis.get("root_cause")
    if not isinstance(root_cause, str) or not root_cause.strip():
        return False, f"{filename}: missing root_cause."

    proof_lines = diagnosis.get("proof_lines")
    if not isinstance(proof_lines, list) or not proof_lines:
        return False, f"{filename}: missing non-empty proof_lines."

    for entry in proof_lines:
        if isinstance(entry, dict):
            f = entry.get("file") or entry.get("path")
            ln = entry.get("line")
            if not isinstance(f, str) or not f.strip() or not isinstance(ln, int) or ln <= 0:
                return False, f"{filename}: each proof_lines object must include file and positive integer line."
        elif isinstance(entry, str):
            if not FILE_LINE_RE.search(entry):
                return False, f"{filename}: string proof_lines entry must cite file:line."
        else:
            return False, f"{filename}: invalid proof_lines entry type."

    return True, "ok"


def authorize_guarded_edit(
    target_rel: str,
    repo_root: Path,
    payload: dict[str, Any],
) -> tuple[bool, str]:
    """Verify a valid diagnosis + finder transcript exists before allowing a fixer edit."""
    diag_dir = repo_root / DIAGNOSES_REL
    if not diag_dir.is_dir():
        return False, f"No diagnoses directory found at {DIAGNOSES_REL}; run finder first."

    diag_files = sorted(
        (p for p in diag_dir.iterdir() if p.is_file() and ISSUE_FILENAME_RE.match(p.name)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not diag_files:
        return False, f"No F-NNNN.json diagnosis found in {DIAGNOSES_REL}; run finder first."

    current_agent_id = str(payload.get("agent_id") or "").strip()
    reasons: list[str] = []

    for diag_path in diag_files:
        diag = _load_json_file(diag_path)
        if diag is None:
            reasons.append(f"{diag_path.name}: invalid JSON")
            continue
        if not _diagnosis_covers_file(diag, target_rel):
            continue
        ok_schema, schema_msg = _is_valid_diagnosis_schema(diag, diag_path.name)
        if not ok_schema:
            reasons.append(schema_msg)
            continue

        finder_id = str(diag["finder_agent_id"]).strip()
        if current_agent_id and finder_id == current_agent_id:
            reasons.append(
                f"{diag_path.name}: role separation violation (finder_agent_id == current fixer agent_id {current_agent_id})."
            )
            continue

        transcript = find_agent_transcript(
            finder_id,
            repo_root,
            payload=payload,
            explicit_path=diag.get("finder_transcript_path") if isinstance(diag.get("finder_transcript_path"), str) else None,
        )
        if transcript is None:
            reasons.append(f"{diag_path.name}: missing runtime transcript agent-{finder_id}.jsonl.")
            continue

        ok_tx, tx_msg = verify_finder_transcript(transcript, diag)
        if not ok_tx:
            reasons.append(f"{diag_path.name}: {tx_msg}")
            continue

        return True, f"Authorized by {diag_path.name} (finder={finder_id})"

    if not reasons:
        return (
            False,
            f"No diagnosis in {DIAGNOSES_REL} covers guarded file '{target_rel}'. Run finder first.",
        )
    return False, "; ".join(reasons)


def _is_commit_or_pr_command(command: str) -> tuple[bool, str, bool]:
    """Detect git commit, gh pr create, or gh api POST to .../pulls.

    Returns (is_gated, action_kind, includes_staging_or_all).
    """
    action_kind = ""
    includes_staging = False
    has_git_add = False

    for segment in _split_shell_segments(command):
        for pipe_part in segment.split("|"):
            part = pipe_part.strip()
            if not part:
                continue
            try:
                tokens = shlex.split(part)
            except ValueError:
                tokens = part.split()
            if not tokens:
                continue
            cmd = os.path.basename(tokens[0])

            if cmd == "git":
                # Skip global git flags like -C <dir>, -c k=v
                idx = 1
                while idx < len(tokens):
                    tok = tokens[idx]
                    if tok in ("-C", "-c", "--git-dir", "--work-tree"):
                        idx += 2
                        continue
                    if tok.startswith("-"):
                        idx += 1
                        continue
                    break
                if idx < len(tokens):
                    sub = tokens[idx]
                    rest = tokens[idx + 1 :]
                    if sub == "add":
                        has_git_add = True
                    elif sub == "commit":
                        action_kind = "git commit"
                        if has_git_add or any(
                            t in ("-a", "--all") or (t.startswith("-") and not t.startswith("--") and "a" in t[1:])
                            for t in rest
                        ):
                            includes_staging = True
            elif cmd == "gh":
                rest = tokens[1:]
                if len(rest) >= 2 and rest[0] == "pr" and rest[1] == "create":
                    action_kind = "gh pr create"
                elif rest and rest[0] == "api":
                    if _is_gh_api_pulls_post(rest[1:]):
                        action_kind = "gh api POST .../pulls"

    return bool(action_kind), action_kind, includes_staging


def _is_gh_api_pulls_post(args: list[str]) -> bool:
    """Return True if `gh api` arguments represent a POST to a .../pulls endpoint."""
    method: str | None = None
    has_body_flag = False
    endpoint: str | None = None

    i = 0
    while i < len(args):
        tok = args[i]
        if tok in ("-X", "--method"):
            if i + 1 < len(args):
                method = args[i + 1].upper()
                i += 2
                continue
        elif tok.startswith("-X") and len(tok) > 2:
            method = tok[2:].upper()
            i += 1
            continue
        elif tok.startswith("--method="):
            method = tok.split("=", 1)[1].upper()
            i += 1
            continue
        elif tok in ("-f", "-F", "--field", "--raw-field", "--input"):
            has_body_flag = True
            if i + 1 < len(args):
                i += 2
                continue
        elif tok.startswith(("-f", "-F", "--field=", "--raw-field=", "--input=")):
            has_body_flag = True
        elif not tok.startswith("-") and endpoint is None:
            endpoint = tok
        i += 1

    if not endpoint:
        return False
    clean_ep = endpoint.split("?", 1)[0].rstrip("/")
    if not (clean_ep == "pulls" or clean_ep.endswith("/pulls")):
        return False

    if method is not None:
        return method == "POST"
    return has_body_flag


def _run_git(repo_root: Path, args: list[str]) -> list[str]:
    """Run a read-only git command and return non-empty output lines."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _collect_changed_files_for_gate(
    repo_root: Path,
    action_kind: str,
    command: str,
    includes_staging: bool,
) -> list[str]:
    """Collect changed files relevant to the commit or PR command."""
    changed: set[str] = set()

    if action_kind == "git commit":
        changed.update(_run_git(repo_root, ["diff", "--cached", "--name-only"]))
        if includes_staging:
            changed.update(_run_git(repo_root, ["diff", "--name-only"]))
            changed.update(_run_git(repo_root, ["ls-files", "--others", "--exclude-standard"]))
        if "--amend" in command:
            changed.update(_run_git(repo_root, ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]))
        # Also catch explicit file paths passed after `git commit` or `git add`
        for segment in _split_shell_segments(command):
            try:
                tokens = shlex.split(segment)
            except ValueError:
                tokens = segment.split()
            if len(tokens) >= 2 and os.path.basename(tokens[0]) == "git" and tokens[1] in ("add", "commit"):
                skip_next = False
                for tok in tokens[2:]:
                    if skip_next:
                        skip_next = False
                        continue
                    if tok in ("-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c", "--reedit-message", "--author", "--date"):
                        skip_next = True
                        continue
                    if tok.startswith("-") or tok in (".", "-A", "--all"):
                        continue
                    rel, _ = to_repo_rel(tok, repo_root, repo_root)
                    changed.add(rel)
    else:
        # PR creation / pulls POST: inspect diff against base branch + HEAD + staged/unstaged
        base_found = False
        for base in ("origin/main", "origin/master", "main", "master"):
            lines = _run_git(repo_root, ["diff", "--name-only", f"{base}...HEAD"])
            if lines:
                changed.update(lines)
                base_found = True
                break
        if not base_found:
            changed.update(_run_git(repo_root, ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]))
        changed.update(_run_git(repo_root, ["diff", "--cached", "--name-only"]))
        changed.update(_run_git(repo_root, ["diff", "--name-only"]))

    return sorted(changed)


def authorize_commit_or_pr(
    repo_root: Path,
    action_kind: str,
    command: str,
    includes_staging: bool,
    payload: dict[str, Any],
) -> tuple[bool, str]:
    """Verify PASS review, 3 distinct agent IDs, and 3 verified transcripts before commit/PR."""
    changed_files = _collect_changed_files_for_gate(repo_root, action_kind, command, includes_staging)
    touched_guarded = [f for f in changed_files if is_guarded_path(f)]
    if not touched_guarded:
        return True, "No GUARDED files in diff."

    reviews_dir = repo_root / REVIEWS_REL
    diagnoses_dir = repo_root / DIAGNOSES_REL
    if not reviews_dir.is_dir():
        return (
            False,
            f"Blocked {action_kind}: GUARDED files modified ({touched_guarded}) but {REVIEWS_REL} does not exist.",
        )

    review_files = sorted(
        (p for p in reviews_dir.iterdir() if p.is_file() and ISSUE_FILENAME_RE.match(p.name)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not review_files:
        return (
            False,
            f"Blocked {action_kind}: GUARDED files modified ({touched_guarded}) but no reviews/F-NNNN.json exists.",
        )

    reasons: list[str] = []
    for rev_path in review_files:
        review = _load_json_file(rev_path)
        if review is None:
            reasons.append(f"{rev_path.name}: invalid JSON")
            continue

        issue_id = review.get("issue_id")
        if not isinstance(issue_id, str) or f"{issue_id}.json" != rev_path.name:
            reasons.append(f"{rev_path.name}: missing or mismatched issue_id")
            continue

        verdict = review.get("verdict")
        if verdict != "PASS":
            reasons.append(f"{rev_path.name}: verdict is {verdict!r} (must be 'PASS')")
            continue

        diag_path = diagnoses_dir / rev_path.name
        diag = _load_json_file(diag_path) if diag_path.is_file() else None
        if diag is None:
            reasons.append(f"{rev_path.name}: missing matching {DIAGNOSES_REL}/{rev_path.name}")
            continue

        ok_diag, diag_msg = _is_valid_diagnosis_schema(diag, diag_path.name)
        if not ok_diag:
            reasons.append(diag_msg)
            continue

        # Check all touched guarded files are covered by the diagnosis/review
        uncovered = [
            gf
            for gf in touched_guarded
            if not (_diagnosis_covers_file(diag, gf) or _diagnosis_covers_file(review, gf))
        ]
        if uncovered:
            reasons.append(f"{rev_path.name}: does not cover guarded file(s) {uncovered}")
            continue

        finder_id = str(review.get("finder_agent_id") or diag.get("finder_agent_id") or "").strip()
        fixer_id = str(review.get("fixer_agent_id") or diag.get("fixer_agent_id") or "").strip()
        grader_id = str(review.get("grader_agent_id") or "").strip()

        if not (finder_id and fixer_id and grader_id):
            reasons.append(
                f"{rev_path.name}: missing runtime agent ID(s) "
                f"(finder={finder_id!r}, fixer={fixer_id!r}, grader={grader_id!r})"
            )
            continue

        if len({finder_id, fixer_id, grader_id}) != 3:
            reasons.append(
                f"{rev_path.name}: agent IDs must be 3 distinct agents "
                f"(finder={finder_id}, fixer={fixer_id}, grader={grader_id})"
            )
            continue

        finder_tx = find_agent_transcript(
            finder_id,
            repo_root,
            payload=payload,
            explicit_path=diag.get("finder_transcript_path") if isinstance(diag.get("finder_transcript_path"), str) else None,
        )
        if finder_tx is None:
            reasons.append(f"{rev_path.name}: missing finder transcript agent-{finder_id}.jsonl")
            continue
        ok_f, msg_f = verify_finder_transcript(finder_tx, diag)
        if not ok_f:
            reasons.append(f"{rev_path.name}: {msg_f}")
            continue

        fixer_tx = find_agent_transcript(
            fixer_id,
            repo_root,
            payload=payload,
            explicit_path=diag.get("fixer_transcript_path") if isinstance(diag.get("fixer_transcript_path"), str) else None,
        )
        if fixer_tx is None:
            reasons.append(f"{rev_path.name}: missing fixer transcript agent-{fixer_id}.jsonl")
            continue
        ok_x, msg_x = verify_fixer_transcript(fixer_tx)
        if not ok_x:
            reasons.append(f"{rev_path.name}: {msg_x}")
            continue

        grader_tx = find_agent_transcript(
            grader_id,
            repo_root,
            payload=payload,
            explicit_path=review.get("grader_transcript_path") if isinstance(review.get("grader_transcript_path"), str) else None,
        )
        if grader_tx is None:
            reasons.append(f"{rev_path.name}: missing grader transcript agent-{grader_id}.jsonl")
            continue
        ok_g, msg_g = verify_grader_transcript(grader_tx)
        if not ok_g:
            reasons.append(f"{rev_path.name}: {msg_g}")
            continue

        return True, f"Verified PASS review {rev_path.name} with 3 distinct transcripts."

    return False, f"Blocked {action_kind} touching GUARDED files {touched_guarded}: {'; '.join(reasons)}"


def _check_write_target(
    raw_path: str,
    agent_type: str,
    repo_root: Path,
    cwd: Path,
    payload: dict[str, Any],
) -> tuple[bool, str]:
    """Validate a single file write target against harness lock, ownership, and GUARDED gates."""
    allow_guard_edit = os.environ.get("ALLOW_GUARD_EDIT") == "1"

    if is_protected_harness(raw_path, repo_root, cwd):
        if allow_guard_edit:
            return True, "ALLOW_GUARD_EDIT=1 permits protected harness edit."
        return (
            False,
            f"Blocked write to PROTECTED_HARNESS '{raw_path}'. Start session with ALLOW_GUARD_EDIT=1 to update guardrails.",
        )

    rel, _ = to_repo_rel(raw_path, repo_root, cwd)
    in_diagnoses = is_in_dir(rel, DIAGNOSES_REL)
    in_reviews = is_in_dir(rel, REVIEWS_REL)
    guarded = is_guarded_path(rel)

    if agent_type == "finder":
        if not in_diagnoses:
            return False, f"Role ownership violation: 'finder' may only write under {DIAGNOSES_REL}/ (attempted '{rel}')."
        if not ISSUE_FILENAME_RE.match(os.path.basename(rel)):
            return False, f"Role ownership violation: 'finder' must write {DIAGNOSES_REL}/F-NNNN.json (attempted '{rel}')."
        return True, "ok"

    if agent_type == "grader":
        if not in_reviews:
            return False, f"Role ownership violation: 'grader' may only write under {REVIEWS_REL}/ (attempted '{rel}')."
        if not ISSUE_FILENAME_RE.match(os.path.basename(rel)):
            return False, f"Role ownership violation: 'grader' must write {REVIEWS_REL}/F-NNNN.json (attempted '{rel}')."
        return True, "ok"

    if agent_type == "fixer":
        if in_diagnoses or in_reviews:
            return False, f"Role ownership violation: 'fixer' cannot write audit files under '{rel}'."
        if guarded:
            return authorize_guarded_edit(rel, repo_root, payload)
        return True, "ok"

    # Untyped main session or other roles
    if in_diagnoses:
        return False, f"Role ownership violation: only 'finder' may write under {DIAGNOSES_REL}/ (attempted '{rel}')."
    if in_reviews:
        return False, f"Role ownership violation: only 'grader' may write under {REVIEWS_REL}/ (attempted '{rel}')."
    if guarded:
        return (
            False,
            f"Role separation violation: GUARDED path '{rel}' cannot be edited directly by '{agent_type or 'main'}'. Dispatch finder -> fixer -> grader.",
        )
    return True, "ok"


def evaluate_hook(payload: dict[str, Any]) -> tuple[int, str]:
    """Evaluate a parsed PreToolUse payload and return (exit_code, message)."""
    tool_name = str(payload.get("tool_name") or "").strip()
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0, ""

    raw_cwd = payload.get("cwd")
    cwd = Path(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd.strip() else Path.cwd()
    repo_root = find_repo_root(cwd)
    agent_type = str(payload.get("agent_type") or "").strip().lower()

    if tool_name in FILE_MUTATION_TOOLS:
        targets = extract_tool_file_paths(tool_name, tool_input)
        for target in targets:
            allowed, reason = _check_write_target(target, agent_type, repo_root, cwd, payload)
            if not allowed:
                return 2, reason
        return 0, ""

    if tool_name == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            return 0, ""

        is_mutating, candidate_paths = _extract_mutated_paths_from_bash(command)
        if is_mutating:
            if agent_type in ("finder", "grader") and not candidate_paths:
                return (
                    2,
                    f"Role ownership violation: '{agent_type}' may not execute mutating shell commands outside its audit directory.",
                )
            for target in candidate_paths:
                allowed, reason = _check_write_target(target, agent_type, repo_root, cwd, payload)
                if not allowed:
                    return 2, reason

        is_gated, action_kind, includes_staging = _is_commit_or_pr_command(command)
        if is_gated:
            allowed, reason = authorize_commit_or_pr(
                repo_root,
                action_kind,
                command,
                includes_staging,
                payload,
            )
            if not allowed:
                return 2, reason

    return 0, ""


def main() -> int:
    """Read PreToolUse JSON from stdin; fail open on malformed stdin, fail closed on policy violations."""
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

    exit_code, message = evaluate_hook(payload)
    if exit_code != 0 and message:
        print(f"[triad_guard] {message}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())

