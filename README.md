# Deterministic Separation of Duties for AI Coding Agents

Core Rule: The agent that finds the cause cannot be the same agent that writes the fix, nor the same agent that grades it.

When a single AI coding agent investigates a bug, writes a patch, and grades its own work, prompt-based rules eventually fail. Under context pressure, an agent will rationalize shortcuts, ship band-aid fixes (like prose hints instead of structural fixes), and grade its own work as PASS.
This repository provides a deterministic Python guardrail architecture (built for Claude Code hooks) that turns prompt promises into machine-enforced rules.

## How It Works

Instead of trusting an LLM to self-report compliance, two Python scripts sit outside the model in the harness lifecycle (PreToolUse and SubagentStop) and inspect the runtime's isolated subagent transcripts (agent-<id>.jsonl):

![Three-Agent Separation of Duties](docs/assets/Three-Agent%20Separation%20of%20Duties.png)

```text
  [ Main Session ]
         │
         ├──► 1. Dispatches `finder` (read-only code, writes diagnoses/F-NNNN.json)
         │          └─► SubagentStop stamps real runtime `finder_agent_id`
         │
         ├──► 2. Dispatches `fixer` (reads diagnosis, edits guarded files)
         │          └─► PreToolUse verifies `finder` transcript before allowing edit
         │
         ├──► 3. Dispatches `grader` (blind to fixer reasoning; audits diff vs. proof lines)
         │          └─► SubagentStop stamps `grader_agent_id` & prints raw verdict to user
         │
         └──► 4. Commits / Opens PR
                    └─► PreToolUse blocks git commit / PR unless:
                          • reviews/F-NNNN.json has verdict == "PASS"
                          • finder_id != fixer_id != grader_id (3 distinct transcripts)
```

## Key Defenses Against Shortcuts & Spoofing

• No Self-Grading: The grader subagent receives only the original diagnoses/F-NNNN.json, git diff, and test outputs—never the fixer's explanation.
• Unforgeable Runtime IDs: Agents never type their own IDs. subagent_ledger.py captures the runtime agent_id on SubagentStop and writes it directly into the JSON record.
• Transcript-Backed Verification: role_separation_guard.py reads the runtime's agent-<id>.jsonl files on disk to verify that three distinct subagents actually executed their required steps.
• Direct Human Visibility: When grader finishes, the hook prints the raw audit report straight to stderr so the main session cannot summarize or soften a FAIL.
• Self-Protection Lock: Any attempt by an agent to edit .claude/agents/, settings.json, or the hook scripts is blocked unless the human operator starts the session with ALLOW_GUARD_EDIT=1.

## Repository Structure

```text
triad_guard/
├── .claude/
│   ├── agents/
│   │   ├── finder.md                  # Read-only investigator role & diagnosis schema
│   │   ├── fixer.md                   # Patch implementer role (gated on GUARDED paths)
│   │   └── grader.md                  # Blind verification auditor role & review schema
│   └── settings.example.json          # PreToolUse & SubagentStop hook configuration
├── .github/
│   └── workflows/
│       └── ci.yml                     # Pytest suite & PR review-gate workflow
├── docs/
│   ├── assets/
│   │   └── Three-Agent Separation of Duties.png
│   └── audits/
│       └── failures/
│           ├── diagnoses/             # Finder F-NNNN.json records (+ stamped finder/fixer IDs)
│           └── reviews/               # Grader F-NNNN.json PASS/FAIL records
├── scripts/
│   ├── hooks/
│   │   ├── role_separation_guard.py   # PreToolUse guardrail (ownership, harness lock, commit/PR gate)
│   │   └── subagent_ledger.py         # SubagentStop ID stamper & raw stderr verdict printer
│   └── install-links.sh               # Symlinks hooks/agents into ~/.claude/ & merges settings.json
├── tests/
│   └── test_role_separation_guard.py  # Pytest unit tests for hooks and bypass attempts
├── .gitignore
└── README.md
```

## Quickstart


### 1. Define Your Guarded Paths

Open `scripts/hooks/role_separation_guard.py` and add the critical files or directories in your repo that require 3-agent verification (e.g., routing rules, schemas, core business logic, or semantic configs) to `GUARDED`:

```python
GUARDED = (
    "/config/schema.yaml",
    "/src/router/",
    "/src/core/engine.py",
)
```

Paths are **repo-root-relative**: entries ending with `/` (such as `"/src/router/"`) protect an entire directory tree, while entries without a trailing `/` match specific files. The unit tests in `tests/test_role_separation_guard.py` pin `GUARDED` via monkeypatching, so customizing `GUARDED` for your repository will not break `pytest`.



### 2. Install Hooks & Subagent Definitions

Run the install script to symlink the hooks and agent definitions into ~/.claude/, and merge .claude/settings.example.json into ~/.claude/settings.json:

```bash
chmod +x scripts/install-links.sh scripts/hooks/*.py
./scripts/install-links.sh
```

Ensure ~/.claude/settings.json includes both hook events:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Write|Edit|MultiEdit|NotebookEdit|Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ~/.claude/hooks/role_separation_guard.py",
            "timeout": 10
          }
        ]
      }
    ],
    "SubagentStop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python3 ~/.claude/hooks/subagent_ledger.py",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

### 3. Run the Workflow

Start a normal session (claude) and instruct it to fix a tracked issue (e.g., F-0001):

1. Find: The main session spawns finder, which inspects the codebase, quotes exact file/line proof in docs/audits/failures/diagnoses/F-0001.json, and exits.

2. Fix: The main session spawns fixer to implement the structural change specified in F-0001.json.

3. Grade: The main session spawns grader to audit git diff against the proof lines in F-0001.json. The raw PASS/FAIL report prints directly to your terminal.

4. Land: Only after a verified PASS with three distinct agent IDs will git commit or PR creation succeed.

## Modifying the Guardrails

Because PROTECTED_HARNESS blocks agents from editing hooks, agent prompts, or settings.json, you must explicitly unlock the session when updating the guardrails yourself:

``` bash
ALLOW_GUARD_EDIT=1 claude
```



## CI Integration

Run the test suite in CI to guarantee the hook logic cannot regress:
```bash
pytest tests/test_role_separation_guard.py
```

Pair this hook with a branch-protection CI check that rejects any PR modifying GUARDED files unless a matching docs/audits/failures/reviews/F-NNNN.json file with "verdict": "PASS" and three distinct agent IDs is included in the diff.