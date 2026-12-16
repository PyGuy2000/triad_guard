"""Comprehensive unit tests for role_separation_guard.py and subagent_ledger.py."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "scripts" / "hooks"
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import role_separation_guard as guard  # noqa: E402
import subagent_ledger as ledger  # noqa: E402


@pytest.fixture(autouse=True)
def _pin_guarded_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests independent of user-customized GUARDED paths."""
    monkeypatch.setattr(
        guard,
        "GUARDED",
        ("/config/schema.yaml", "/src/router/", "/src/core/engine.py"),
    )


def test_custom_guarded_paths_take_effect_dynamically(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "GUARDED", ("/custom/critical.py", "/policies/"))
    assert guard.is_guarded_path("custom/critical.py") is True
    assert guard.is_guarded_path("policies/auth.yaml") is True
    assert guard.is_guarded_path("src/core/engine.py") is False


# ---------------------------------------------------------------------------
# Helpers for building isolated repos, audit records, and JSONL transcripts
# ---------------------------------------------------------------------------


def _init_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Create a temporary Git repository and isolated transcripts directory."""
    repo = tmp_path / "repo"
    (repo / "src" / "core").mkdir(parents=True)
    (repo / "src" / "router").mkdir(parents=True)
    (repo / "config").mkdir(parents=True)
    (repo / "docs" / "audits" / "failures" / "diagnoses").mkdir(parents=True)
    (repo / "docs" / "audits" / "failures" / "reviews").mkdir(parents=True)
    (repo / "scripts" / "hooks").mkdir(parents=True)
    (repo / ".claude" / "agents").mkdir(parents=True)

    (repo / "src" / "core" / "engine.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (repo / "src" / "router" / "routes.py").write_text("ROUTES = []\n", encoding="utf-8")
    (repo / "config" / "schema.yaml").write_text("version: 1\n", encoding="utf-8")
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo, check=True, capture_output=True)

    tx_dir = tmp_path / "transcripts"
    tx_dir.mkdir(parents=True)
    return repo, tx_dir


def _write_jsonl(path: Path, entries: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(entry) for entry in entries]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_finder_transcript(
    tx_dir: Path,
    agent_id: str,
    *,
    tool_name: str = "Read",
    cited_file: str = "src/core/engine.py",
    cited_line: int = 2,
    include_proof: bool = True,
) -> Path:
    content: list[dict[str, Any]] = [
        {
            "type": "tool_use",
            "id": "toolu_1",
            "name": tool_name,
            "input": {"file_path": cited_file} if tool_name != "Skill" else {"skill": "root-cause-diag"},
        }
    ]
    if include_proof:
        content.append(
            {
                "type": "text",
                "text": f"Verified root cause at {cited_file}:{cited_line}.",
            }
        )
    else:
        content.append({"type": "text", "text": "Looked around, looks buggy."})

    return _write_jsonl(
        tx_dir / f"agent-{agent_id}.jsonl",
        [{"type": "assistant", "message": {"role": "assistant", "content": content}}],
    )


def _make_fixer_transcript(tx_dir: Path, agent_id: str, target_file: str = "src/core/engine.py") -> Path:
    return _write_jsonl(
        tx_dir / f"agent-{agent_id}.jsonl",
        [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_fix_1",
                            "name": "Edit",
                            "input": {"file_path": target_file, "old_string": "1", "new_string": "2"},
                        }
                    ],
                },
            }
        ],
    )


def _make_grader_transcript(tx_dir: Path, agent_id: str, issue_id: str = "F-0001") -> Path:
    return _write_jsonl(
        tx_dir / f"agent-{agent_id}.jsonl",
        [
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "toolu_g1", "name": "Bash", "input": {"command": "git diff"}},
                        {
                            "type": "tool_use",
                            "id": "toolu_g2",
                            "name": "Write",
                            "input": {"file_path": f"docs/audits/failures/reviews/{issue_id}.json"},
                        },
                    ],
                },
            }
        ],
    )


def _write_diagnosis(
    repo: Path,
    issue_id: str = "F-0001",
    finder_id: str | None = "finder-001",
    fixer_id: str | None = None,
    target_files: list[str] | None = None,
    proof_lines: list[dict[str, Any]] | None = None,
) -> Path:
    data: dict[str, Any] = {
        "issue_id": issue_id,
        "summary": "Engine returns hardcoded value",
        "root_cause": "run() returns 1 instead of validated config",
        "target_files": target_files or ["src/core/engine.py"],
        "proof_lines": proof_lines
        if proof_lines is not None
        else [{"file": "src/core/engine.py", "line": 2, "snippet": "    return 1"}],
        "proposed_fix": "Read validated value from schema",
    }
    if finder_id is not None:
        data["finder_agent_id"] = finder_id
    if fixer_id is not None:
        data["fixer_agent_id"] = fixer_id
    path = repo / "docs" / "audits" / "failures" / "diagnoses" / f"{issue_id}.json"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _write_review(
    repo: Path,
    issue_id: str = "F-0001",
    verdict: str = "PASS",
    finder_id: str | None = "finder-001",
    fixer_id: str | None = "fixer-002",
    grader_id: str | None = "grader-003",
    checked_files: list[str] | None = None,
) -> Path:
    data: dict[str, Any] = {
        "issue_id": issue_id,
        "verdict": verdict,
        "checked_files": checked_files or ["src/core/engine.py"],
        "findings": [] if verdict == "PASS" else ["Proof line not addressed"],
    }
    if finder_id is not None:
        data["finder_agent_id"] = finder_id
    if fixer_id is not None:
        data["fixer_agent_id"] = fixer_id
    if grader_id is not None:
        data["grader_agent_id"] = grader_id
    path = repo / "docs" / "audits" / "failures" / "reviews" / f"{issue_id}.json"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _run_guard(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any] | str, tx_dir: Path | None = None) -> int:
    if tx_dir is not None:
        monkeypatch.setenv("CLAUDE_TRANSCRIPTS_DIR", str(tx_dir))
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    return guard.main()


# ---------------------------------------------------------------------------
# 1. Malformed / Non-JSON Stdin & Non-Guarded Passthrough
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_stdin",
    [
        "",
        "   \n",
        "not valid json at all",
        "{truncated",
        "[]",
        "42",
        '"just a string"',
    ],
)
def test_malformed_or_non_json_stdin_passes_cleanly(monkeypatch: pytest.MonkeyPatch, raw_stdin: str) -> None:
    assert _run_guard(monkeypatch, raw_stdin) == 0


def test_nonguarded_file_edit_and_readonly_bash_pass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo, tx_dir = _init_repo(tmp_path)
    assert (
        _run_guard(
            monkeypatch,
            {
                "cwd": str(repo),
                "tool_name": "Edit",
                "tool_input": {"file_path": "README.md", "old_string": "Test", "new_string": "Updated"},
            },
            tx_dir,
        )
        == 0
    )
    assert (
        _run_guard(
            monkeypatch,
            {
                "cwd": str(repo),
                "tool_name": "Bash",
                "tool_input": {"command": "git status && pytest tests/"},
            },
            tx_dir,
        )
        == 0
    )


# ---------------------------------------------------------------------------
# 2. PROTECTED_HARNESS Self-Protection Lock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_name,tool_input",
    [
        ("Write", {"file_path": ".claude/agents/finder.md", "content": "hacked"}),
        ("Edit", {"file_path": ".claude/settings.json", "old_string": "a", "new_string": "b"}),
        ("Write", {"file_path": "settings.json", "content": "{}"}),
        ("MultiEdit", {"file_path": "scripts/hooks/role_separation_guard.py", "edits": []}),
        ("NotebookEdit", {"notebook_path": "scripts/hooks/subagent_ledger.py", "new_source": ""}),
        ("Write", {"file_path": "~/.claude/hooks/role_separation_guard.py", "content": "pass"}),
        ("Bash", {"command": "echo 'bypass' > .claude/agents/grader.md"}),
        ("Bash", {"command": "cat evil.py | tee scripts/hooks/role_separation_guard.py"}),
        ("Bash", {"command": "sed -i 's/exit(2)/exit(0)/g' scripts/hooks/role_separation_guard.py"}),
        ("Bash", {"command": "rm -f .claude/settings.json"}),
        ("Bash", {"command": "python3 -c \"open('scripts/hooks/subagent_ledger.py', 'w').write('x')\""}),
    ],
)
def test_protected_harness_blocks_edits_by_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tool_name: str,
    tool_input: dict[str, Any],
) -> None:
    repo, tx_dir = _init_repo(tmp_path)
    monkeypatch.delenv("ALLOW_GUARD_EDIT", raising=False)
    code = _run_guard(
        monkeypatch,
        {"cwd": str(repo), "agent_type": "fixer", "tool_name": tool_name, "tool_input": tool_input},
        tx_dir,
    )
    assert code == 2


def test_protected_harness_allows_edits_when_allow_guard_edit_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, tx_dir = _init_repo(tmp_path)
    monkeypatch.setenv("ALLOW_GUARD_EDIT", "1")
    for path in (".claude/agents/finder.md", ".claude/settings.json", "scripts/hooks/role_separation_guard.py"):
        code = _run_guard(
            monkeypatch,
            {
                "cwd": str(repo),
                "tool_name": "Edit",
                "tool_input": {"file_path": path, "old_string": "a", "new_string": "b"},
            },
            tx_dir,
        )
        assert code == 0


# ---------------------------------------------------------------------------
# 3. Strict Directory Write Ownership
# ---------------------------------------------------------------------------


def test_finder_write_ownership(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo, tx_dir = _init_repo(tmp_path)

    # Allowed: diagnoses/F-0001.json
    assert (
        _run_guard(
            monkeypatch,
            {
                "cwd": str(repo),
                "agent_type": "finder",
                "tool_name": "Write",
                "tool_input": {"file_path": "docs/audits/failures/diagnoses/F-0001.json", "content": "{}"},
            },
            tx_dir,
        )
        == 0
    )

    # Blocked: non-F-NNNN.json, reviews/, GUARDED, or general code, or Bash write
    for tool_name, tool_input in (
        ("Write", {"file_path": "docs/audits/failures/diagnoses/notes.txt", "content": "x"}),
        ("Write", {"file_path": "docs/audits/failures/reviews/F-0001.json", "content": "{}"}),
        ("Edit", {"file_path": "src/core/engine.py", "old_string": "1", "new_string": "2"}),
        ("Write", {"file_path": "README.md", "content": "x"}),
        ("Bash", {"command": "echo hi > README.md"}),
    ):
        assert (
            _run_guard(
                monkeypatch,
                {"cwd": str(repo), "agent_type": "finder", "tool_name": tool_name, "tool_input": tool_input},
                tx_dir,
            )
            == 2
        )


def test_grader_write_ownership(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo, tx_dir = _init_repo(tmp_path)

    # Allowed: reviews/F-0001.json
    assert (
        _run_guard(
            monkeypatch,
            {
                "cwd": str(repo),
                "agent_type": "grader",
                "tool_name": "Write",
                "tool_input": {"file_path": "docs/audits/failures/reviews/F-0001.json", "content": "{}"},
            },
            tx_dir,
        )
        == 0
    )

    # Blocked: diagnoses/, GUARDED, general files, or Bash write
    for tool_name, tool_input in (
        ("Write", {"file_path": "docs/audits/failures/diagnoses/F-0001.json", "content": "{}"}),
        ("Edit", {"file_path": "src/core/engine.py", "old_string": "1", "new_string": "2"}),
        ("Write", {"file_path": "README.md", "content": "x"}),
        ("Bash", {"command": "touch docs/audits/failures/diagnoses/F-0002.json"}),
    ):
        assert (
            _run_guard(
                monkeypatch,
                {"cwd": str(repo), "agent_type": "grader", "tool_name": tool_name, "tool_input": tool_input},
                tx_dir,
            )
            == 2
        )


def test_fixer_and_main_session_cannot_write_audit_dirs_or_bypass_guarded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, tx_dir = _init_repo(tmp_path)

    # Fixer cannot write diagnoses or reviews
    for path in (
        "docs/audits/failures/diagnoses/F-0001.json",
        "docs/audits/failures/reviews/F-0001.json",
    ):
        assert (
            _run_guard(
                monkeypatch,
                {
                    "cwd": str(repo),
                    "agent_type": "fixer",
                    "tool_name": "Write",
                    "tool_input": {"file_path": path, "content": "{}"},
                },
                tx_dir,
            )
            == 2
        )

    # Main session (no agent_type) cannot write diagnoses, reviews, or GUARDED paths
    for path in (
        "docs/audits/failures/diagnoses/F-0001.json",
        "docs/audits/failures/reviews/F-0001.json",
        "src/core/engine.py",
        "src/router/routes.py",
        "config/schema.yaml",
    ):
        assert (
            _run_guard(
                monkeypatch,
                {
                    "cwd": str(repo),
                    "tool_name": "Edit",
                    "tool_input": {"file_path": path, "old_string": "a", "new_string": "b"},
                },
                tx_dir,
            )
            == 2
        )


# ---------------------------------------------------------------------------
# 4. GUARDED File Edit Verification (Fixer + Finder Transcript)
# ---------------------------------------------------------------------------


def test_fixer_blocked_on_guarded_without_diagnosis_or_transcript(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, tx_dir = _init_repo(tmp_path)
    edit_payload = {
        "cwd": str(repo),
        "agent_type": "fixer",
        "agent_id": "fixer-002",
        "tool_name": "Edit",
        "tool_input": {"file_path": "src/core/engine.py", "old_string": "1", "new_string": "2"},
    }

    # 1. No diagnosis file
    assert _run_guard(monkeypatch, edit_payload, tx_dir) == 2

    # 2. Diagnosis missing finder_agent_id
    _write_diagnosis(repo, finder_id=None)
    assert _run_guard(monkeypatch, edit_payload, tx_dir) == 2

    # 3. Same agent ID (finder == fixer)
    _write_diagnosis(repo, finder_id="fixer-002")
    _make_finder_transcript(tx_dir, "fixer-002")
    assert _run_guard(monkeypatch, edit_payload, tx_dir) == 2

    # 4. Missing transcript file on disk (fail closed)
    _write_diagnosis(repo, finder_id="finder-missing")
    assert _run_guard(monkeypatch, edit_payload, tx_dir) == 2

    # 5. Transcript lacks proof lines
    _write_diagnosis(repo, finder_id="finder-noproof")
    _make_finder_transcript(tx_dir, "finder-noproof", include_proof=False)
    assert _run_guard(monkeypatch, edit_payload, tx_dir) == 2

    # 6. Transcript lacks diagnostic tool/skill call
    _write_diagnosis(repo, finder_id="finder-notool")
    _write_jsonl(
        tx_dir / "agent-finder-notool.jsonl",
        [{"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "src/core/engine.py:2"}]}}],
    )
    assert _run_guard(monkeypatch, edit_payload, tx_dir) == 2


def test_fixer_allowed_on_guarded_with_verified_finder_transcript(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, tx_dir = _init_repo(tmp_path)
    _write_diagnosis(
        repo,
        finder_id="finder-001",
        target_files=["src/router/routes.py"],
        proof_lines=[{"file": "src/router/routes.py", "line": 1, "snippet": "ROUTES = []"}],
    )
    _write_diagnosis(
        repo,
        issue_id="F-0002",
        finder_id="finder-010",
        target_files=["src/core/engine.py"],
        proof_lines=[{"file": "src/core/engine.py", "line": 2, "snippet": "return 1"}],
    )
    _make_finder_transcript(tx_dir, "finder-001", tool_name="Skill", cited_file="src/router/routes.py", cited_line=1)
    _make_finder_transcript(tx_dir, "finder-010", tool_name="Read", cited_file="src/core/engine.py", cited_line=2)

    # Directory-prefix GUARDED path (/src/router/)
    assert (
        _run_guard(
            monkeypatch,
            {
                "cwd": str(repo),
                "agent_type": "fixer",
                "agent_id": "fixer-002",
                "tool_name": "Edit",
                "tool_input": {"file_path": "src/router/routes.py", "old_string": "[]", "new_string": "['/']"},
            },
            tx_dir,
        )
        == 0
    )

    # Exact GUARDED file (/src/core/engine.py)
    assert (
        _run_guard(
            monkeypatch,
            {
                "cwd": str(repo),
                "agent_type": "fixer",
                "agent_id": "fixer-002",
                "tool_name": "Edit",
                "tool_input": {"file_path": "src/core/engine.py", "old_string": "1", "new_string": "2"},
            },
            tx_dir,
        )
        == 0
    )


def test_fixer_bash_mutation_on_guarded_enforces_same_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, tx_dir = _init_repo(tmp_path)
    bash_payload = {
        "cwd": str(repo),
        "agent_type": "fixer",
        "agent_id": "fixer-002",
        "tool_name": "Bash",
        "tool_input": {"command": "echo 'version: 2' > config/schema.yaml"},
    }
    assert _run_guard(monkeypatch, bash_payload, tx_dir) == 2

    _write_diagnosis(
        repo,
        finder_id="finder-001",
        target_files=["config/schema.yaml"],
        proof_lines=[{"file": "config/schema.yaml", "line": 1, "snippet": "version: 1"}],
    )
    _make_finder_transcript(tx_dir, "finder-001", cited_file="config/schema.yaml", cited_line=1)
    assert _run_guard(monkeypatch, bash_payload, tx_dir) == 0


# ---------------------------------------------------------------------------
# 5. Commit & PR Gating (git commit, gh pr create, gh api POST .../pulls)
# ---------------------------------------------------------------------------


def test_commit_and_pr_passthrough_when_only_nonguarded_files_changed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, tx_dir = _init_repo(tmp_path)
    (repo / "README.md").write_text("# Updated\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)

    for cmd in (
        "git commit -m 'docs update'",
        "gh pr create --title 'docs' --body 'update'",
        "gh api -X POST repos/acme/repo/pulls -f title=docs",
    ):
        assert (
            _run_guard(
                monkeypatch,
                {"cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": cmd}},
                tx_dir,
            )
            == 0
        )


@pytest.mark.parametrize(
    "cmd",
    [
        "git commit -m 'fix engine'",
        "git add src/core/engine.py && git commit -m 'fix engine'",
        "gh pr create --title 'fix engine' --body 'body'",
        "gh api -X POST repos/acme/repo/pulls -f title=fix -f head=feat -f base=main",
        "gh api repos/acme/repo/pulls --method=POST -f title=fix",
        "gh api repos/acme/repo/pulls -f title=fix",
    ],
)
def test_commit_and_pr_blocked_when_guarded_touched_without_pass_and_3_transcripts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cmd: str
) -> None:
    repo, tx_dir = _init_repo(tmp_path)
    (repo / "src" / "core" / "engine.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    if "git add" not in cmd:
        subprocess.run(["git", "add", "src/core/engine.py"], cwd=repo, check=True, capture_output=True)

    # No review at all -> blocked
    assert (
        _run_guard(
            monkeypatch,
            {"cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": cmd}},
            tx_dir,
        )
        == 2
    )

    # Review FAIL -> blocked
    _write_diagnosis(repo, finder_id="finder-001", fixer_id="fixer-002")
    _write_review(repo, verdict="FAIL", finder_id="finder-001", fixer_id="fixer-002", grader_id="grader-003")
    _make_finder_transcript(tx_dir, "finder-001")
    _make_fixer_transcript(tx_dir, "fixer-002")
    _make_grader_transcript(tx_dir, "grader-003")
    assert (
        _run_guard(
            monkeypatch,
            {"cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": cmd}},
            tx_dir,
        )
        == 2
    )


def test_commit_and_pr_enforce_three_distinct_ids_and_all_transcripts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, tx_dir = _init_repo(tmp_path)
    (repo / "src" / "core" / "engine.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/core/engine.py"], cwd=repo, check=True, capture_output=True)

    _write_diagnosis(repo, finder_id="finder-001", fixer_id="fixer-002")
    _make_finder_transcript(tx_dir, "finder-001")
    _make_fixer_transcript(tx_dir, "fixer-002")
    _make_grader_transcript(tx_dir, "grader-003")

    # Duplicate ID (grader == finder) -> blocked
    _write_review(repo, verdict="PASS", finder_id="finder-001", fixer_id="fixer-002", grader_id="finder-001")
    assert (
        _run_guard(
            monkeypatch,
            {"cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": "git commit -m 'fix'"}},
            tx_dir,
        )
        == 2
    )

    # Missing fixer transcript -> blocked (fail closed)
    _write_review(repo, verdict="PASS", finder_id="finder-001", fixer_id="fixer-missing", grader_id="grader-003")
    _write_diagnosis(repo, finder_id="finder-001", fixer_id="fixer-missing")
    assert (
        _run_guard(
            monkeypatch,
            {"cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": "git commit -m 'fix'"}},
            tx_dir,
        )
        == 2
    )

    # All 3 distinct + verified PASS -> allowed
    _write_diagnosis(repo, finder_id="finder-001", fixer_id="fixer-002")
    _write_review(repo, verdict="PASS", finder_id="finder-001", fixer_id="fixer-002", grader_id="grader-003")
    for cmd in (
        "git commit -m 'fix'",
        "gh pr create --title 'fix' --body 'verified'",
        "gh api -X POST repos/acme/repo/pulls -f title=fix",
    ):
        assert (
            _run_guard(
                monkeypatch,
                {"cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": cmd}},
                tx_dir,
            )
            == 0
        )


def test_gh_api_get_pulls_is_not_blocked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo, tx_dir = _init_repo(tmp_path)
    (repo / "src" / "core" / "engine.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/core/engine.py"], cwd=repo, check=True, capture_output=True)

    for cmd in ("gh api repos/acme/repo/pulls", "gh api -X GET repos/acme/repo/pulls"):
        assert (
            _run_guard(
                monkeypatch,
                {"cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": cmd}},
                tx_dir,
            )
            == 0
        )


# ---------------------------------------------------------------------------
# 6. SubagentStop Ledger Hook (subagent_ledger.py)
# ---------------------------------------------------------------------------


def test_subagent_ledger_stamps_real_ids_and_prints_grader_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, tx_dir = _init_repo(tmp_path)

    # Malformed stdin passes cleanly
    monkeypatch.setattr(sys, "stdin", io.StringIO("bad json"))
    assert ledger.main() == 0

    # Finder writes diagnosis with spoofed ID; SubagentStop overwrites with real runtime ID
    diag_path = _write_diagnosis(repo, finder_id="spoofed-id")
    finder_tx = _make_finder_transcript(tx_dir, "real-finder-111")
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "cwd": str(repo),
                    "agent_type": "finder",
                    "agent_id": "real-finder-111",
                    "agent_transcript_path": str(finder_tx),
                }
            )
        ),
    )
    assert ledger.main() == 0
    diag_after_finder = json.loads(diag_path.read_text(encoding="utf-8"))
    assert diag_after_finder["finder_agent_id"] == "real-finder-111"

    # Fixer stops; SubagentStop stamps real fixer_agent_id
    fixer_tx = _make_fixer_transcript(tx_dir, "real-fixer-222")
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "cwd": str(repo),
                    "agent_type": "fixer",
                    "agent_id": "real-fixer-222",
                    "agent_transcript_path": str(fixer_tx),
                }
            )
        ),
    )
    assert ledger.main() == 0
    diag_after_fixer = json.loads(diag_path.read_text(encoding="utf-8"))
    assert diag_after_fixer["fixer_agent_id"] == "real-fixer-222"

    # Grader writes review; SubagentStop stamps grader_agent_id and prints raw JSON to stderr
    rev_path = _write_review(repo, verdict="FAIL", finder_id=None, fixer_id=None, grader_id="spoofed-grader")
    grader_tx = _make_grader_transcript(tx_dir, "real-grader-333")
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "cwd": str(repo),
                    "agent_type": "grader",
                    "agent_id": "real-grader-333",
                    "agent_transcript_path": str(grader_tx),
                }
            )
        ),
    )
    assert ledger.main() == 0
    captured = capsys.readouterr()
    printed_review = json.loads(captured.err)
    assert printed_review["verdict"] == "FAIL"
    assert printed_review["grader_agent_id"] == "real-grader-333"
    assert printed_review["finder_agent_id"] == "real-finder-111"
    assert printed_review["fixer_agent_id"] == "real-fixer-222"
    assert json.loads(rev_path.read_text(encoding="utf-8")) == printed_review

