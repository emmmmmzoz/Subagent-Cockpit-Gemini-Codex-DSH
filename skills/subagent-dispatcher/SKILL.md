---
name: subagent-dispatcher
description: >-
  Orchestrate local sub-agents via the bundled `local_subagents` MCP server (`ask_codex_gpt`,
  `start_codex_gpt`, `ask_dsh`, `start_dsh`, `wait_subagent`, `resume_subagent`,
  `cancel_subagent`, `list_active_sessions`, `get_run_memory`, `plan_init`,
  `plan_update_step`, `get_account_usage`, `telemetry_reset`, `open_cockpit`). Route
  higher-difficulty engineering tasks (code modification, code logic review, bug
  hunting, unit tests) to Codex, and lower-difficulty / documentation tasks
  (reading docs, summarizing, editing docs per primary agent instructions) to
  DeepSeek Harness (`dsh`), with persistent cross-plan session registry, automatic
  Prompt Cache resume, and cross-subagent memory handoff.
---

# Local Sub-Agent Dispatcher (`local_subagents`)

Use this skill to orchestrate local **Codex (GPT)** and **DeepSeek Harness (`dsh`)** sub-agents while keeping real-time execution progress, model routing, live dialogue events, token usage, and account quota synchronized with the **Subagent Cockpit** panel.

The data directory is `${PLUGIN_DATA}` in the native plugin. Manual MCP installs can pass `--data-dir` or set `SUBAGENT_TELEMETRY_DIR`. The local fallback is `telemetry/` under the repository.

## 1. Difficulty-Based Role Division (Routing Policy)

Assign sub-agents strictly by **task difficulty and domain**:

| MCP Tool | Backing Engine | Difficulty Tier | Primary Responsibilities |
| :--- | :--- | :--- | :--- |
| `ask_codex_gpt` / `start_codex_gpt` | Local Codex Desktop / CLI (`codex exec --json` / `exec resume`) | **High difficulty (Core Code & Logic)** | **Code modification & implementation** (bug fixes, refactoring, feature patches, unit tests), **code logic review** (control flow, state machines, edge cases, correctness auditing), and complex debugging. |
| `ask_dsh` / `start_dsh` | Local DeepSeek Harness (`dsh --profile headless --json`) | **Lower difficulty (Docs & Lightweight Tasks)** | **Document reading & synthesis** (reading Markdown/specs/plans/READMEs, extracting key points, cross-checking docs), **document editing per primary agent's instructions** (updating, polishing, formatting, or drafting docs according to Antigravity's explicit comments), and lightweight file/text inventory. |
| `wait_subagent` / `resume_subagent` / `cancel_subagent` | Background job & session lifecycle | Orchestration | Collect long-running background jobs without hitting host MCP call timeouts; resume interrupted/completed sessions; stop stuck runs. |
| `list_active_sessions` | Persistent `session_registry.json` in the data directory | Session Discovery | List active/recent cross-plan sessions (`session_id`, `touched_files`, `rolling_summary`, `is_pinned`) for a workspace before dispatching follow-ups. |
| `get_run_memory` | Local telemetry runs & archive index | Memory Lookup | Inspect current plan's runs + persistent cross-plan sessions (`runs/` & `archive/`), `session_id`, model, and conclusion summaries. |
| `plan_init` / `plan_update_step` | Local telemetry state | Orchestration | Publish and advance the live execution plan steps displayed in Subagent Cockpit. |
| `get_account_usage` | Codex session `rate_limits` + DSH balance/ledger | Telemetry | Report Codex 5h/weekly quota windows, DSH balance/routing, and today / 7-day / cumulative local token ledger. |
| `open_cockpit` / `telemetry_reset` | Subagent Cockpit UI | Telemetry UI | Open the live dashboard in Antigravity's side pane, or clear current panel state/events (never clears `usage_ledger.json`). |

### Core Routing, Concurrency & Fail-Fast Rules
- **Codex Model Selection Iron Law (Document Prose vs Code and Logic)**:
  - Whenever using Codex (`ask_codex_gpt` / `start_codex_gpt`) to **edit or write document prose / document text content** (e.g., drafting, rewriting, polishing, or editing Word `.docx` / Markdown / technical reports / manuals / specification prose text), **MUST pass the configured `doc_model` as `model`**. Cockpit Settings stores `doc_model` in `settings.json`. Use `gpt-6.1-sol` by default.
  - For **all other Codex tasks** (code edits, code logic review, debugging, Simulink/MATLAB analysis, Visio/matplotlib scripts, data processing, structural tooling): **MUST use `gpt-6.2-sol`** (pass `model="gpt-6.2-sol"` or leave `model=""` to default to Cockpit's `gpt-6.2-sol`).
- **Reasoning Effort & DSH Model (Cockpit-First)**: Default to leaving `reasoning_effort` (and DSH `model`) empty so calls follow the user's Subagent Cockpit panel configuration (`server.py` locks non-default Cockpit effort such as `xhigh` and ignores caller downgrades).
- **Code changes & code logic review → ALWAYS prefer Codex (`ask_codex_gpt` / `start_codex_gpt`)**. Do not delegate complex code logic audits or non-trivial code edits to `dsh` when Codex is available.
- **Document reading & parent-directed doc edits → ALWAYS prefer DSH (`ask_dsh` / `start_dsh`)**. Give DSH the primary agent's concrete revision instructions (what sections to change, exact conclusions/facts from Antigravity or Codex, target tone/structure).
- **Concurrency Limits & Launch Stagger**:
  - **Codex**: Run **serially or at most 2–3 concurrent tasks**. Never launch 5+ Codex jobs at once. The runtime defaults to `Semaphore(3)` queueing and a `2.0s` stagger between consecutive Codex launches.
  - **DeepSeek Harness (`dsh`)**: **No concurrency limit** — dispatch parallel DSH document/research tasks freely and mix with Codex.
- **Codex Error & Rate-Limit Fail-Fast Rule (NO AUTO-RETRY)**:
  - **Heartbeat / long-idle timeout only**: If a Codex run stops due to heartbeat/idle timeout (`无任何输出/心跳`), inspect progress and optionally continue via `resume_subagent` if appropriate.
  - **Any other error or rate limit**: If Codex returns **any other error, non-zero exit, 429 rate-limit, quota/usage limit, auth/model error, or `[NO_AUTO_RETRY]` / `no_auto_retry: true`**, **STOP calling Codex immediately and report the exact error to the user. NEVER auto-retry in a loop.**
- **Codex Quota Auto-Stop & Account-Switch Archive Iron Law**:
  - On every Codex orchestration round (before launching a new Codex batch and while tracking long-running Codex batches via `wait_subagent`), call `get_account_usage(refresh=True)` (which strictly re-parses local `codex-session-jsonl` without probing Codex) to monitor remaining quota.
  - Use the thresholds configured in Cockpit Settings (`settings.json`), as reported by `get_account_usage().quota_alert` when available. The defaults are **5-hour remaining `≤ 8%`** (`used_percent >= 92%`) and **weekly remaining `≤ 1%`** (`used_percent >= 99%`). As soon as **either** window reaches or falls below its remaining quota threshold:
    1. **Immediately stop** launching any new Codex tasks, and call `cancel_subagent` on any still-running unfinished Codex subagents so the account does not hit hard exhaustion.
    2. **Write a complete account-switch handoff archive** (both in chat and saved as a clean checkpoint Markdown file in the workspace/scratch/artifact directory if multi-step work is in progress) covering: current 5h/weekly remaining percentages, completed vs. remaining steps, exact inspected/modified file paths, verified conclusions/decisions, `run_id`s / `session_id`s (`get_run_memory()`), and exact next-step commands/prompts for seamless continuation after switching accounts.
    3. Update active Cockpit plan step notes (`plan_update_step`) with the checkpoint status and **pause immediately** to let the user switch accounts.
    4. **After switching accounts, NEVER unnecessarily open `session_mode="new"`**: switching Codex accounts only refreshes quota without breaking local thread continuity, so **MUST resume the original session directly** via `resume_subagent(run_id, prompt=...)` (or `session_id` + `session_mode="resume"`) to preserve the full prior context and Prompt Cache.
- **Refresh button / quota checks**: `get_account_usage(refresh=True)` strictly re-parses local `codex-session-jsonl` files and local ledger; never send dummy probe prompts to Codex just to refresh quota percentages.
- Always pass the target project's absolute directory path as `workspace` instead of relying on `"."`.

## 2. Session Resume (Prompt Cache) & Cross-Subagent Memory Handoff Iron Laws

1. **Always inspect `recent_sessions` returned by `plan_init(..., workspace=...)` (or call `list_active_sessions`)**:
   - Session metadata (`session_registry.json`) and archived runs (`archive/`) persist in the data directory across `plan_init` and `telemetry_reset`.
   - When the user gives a new follow-up request on an existing project, **pass `workspace` to `plan_init`** and read its returned `recent_sessions` immediately to spot prior sessions (`session_id`, `touched_files`, `rolling_summary`, `is_pinned`).
2. **Vertical Deep-Dive / Rework / Follow-Up on the Same Module → Resume via `session_id` or `session_mode="auto"`**:
   - Use `session_mode: "auto" | "resume" | "new"` (defaults to `"auto"`):
     - If following up on a module/file/topic seen in `recent_sessions`, pass its `session_id` with `session_mode="resume"` (or leave `session_mode="auto"` to let Cockpit pin + strong file/topic anchors auto-resume).
     - `server.py` enforces a per-`session_id` lock and skips busy locked sessions during `auto` routing; sessions exceeding 24h / 10 turns / 4M tokens or switching engines automatically degrade to compressed `inherit_run_ids` handoff (`auto_handoff`) so context never overflows.
3. **Horizontal Parallel Split or User-Requested Fresh Session → Explicitly Pass `session_mode="new"`**:
   - When splitting independent parallel modules/files OR when the user explicitly asks to start a fresh clean session ("另开一个干净会话"), **pass `session_mode="new"`** (keep Codex at 2–3 concurrent max; prefer mixing Codex + DSH in parallel).
4. **Cross-Agent Relay & Step Dependencies → Pass `inherit_run_ids` or `inherit_plan_memory=True`**:
   - When handing off work across different sub-agents or steps (e.g., Codex finishes a code/logic audit and hands findings to DSH to update docs or cross-check specs, or Step 2 depends on Step 1's conclusions), **pass `inherit_run_ids=["<prev_run_id>"]`** (or `inherit_plan_memory=True` to inherit all completed runs in the current plan).
   - The server automatically reads `runs/<run_id>.json` or `archive/<run_id>.json` from the data directory and appends a structured `## 前序子代理工作交接（只读参考）` section at the **end** of the new prompt. Keep the historical prompt prefix intact on resume and leave project files untouched during handoff.

## 3. Mandatory Cockpit Orchestration Protocol

1. **Always initialize the plan first (with `workspace`)**:
   - Whenever handling a multi-step task or delegating to any sub-agent, **MUST call `plan_init(title, steps, workspace="<abs_project_path>")`** before starting work, and check its returned `recent_sessions` / `pinned_sessions` to continue relevant prior context.
   - Each step should specify a clear `title` and expected `agent` (`"antigravity"`, `"codex"`, or `"dsh"`).
2. **Track every step transition in real time**:
   - Before executing a step, call `plan_update_step(step_id, "running")`.
   - When calling Codex or DSH, **MUST pass both `step_id` and a concise `task_title`** so Subagent Cockpit binds the live stream, badges, and tokens to the right step.
   - Immediately upon completing or failing a step, call `plan_update_step(step_id, "done"` or `"failed", note="<concise conclusion>")`.
3. **Account consumption & quota queries**:
   - Whenever the user asks about current account usage, remaining quota, or token consumption, **prefer calling `get_account_usage(refresh=True)`** and summarize both account-level quota windows and local persistent ledger totals.
4. **Never clear the long-term ledger, archive, or session registry**:
   - Use `telemetry_reset()` only when starting a clean panel session. It clears `state.json` and active `events.jsonl` and moves finished runs to `archive/`, while preserving `usage_ledger.json`, `settings.json`, and `session_registry.json` in the data directory.

## 4. Safety Iron Laws

1. **Read-only by default**:
   - Always call `ask_codex_gpt(..., read_only=True)` and `ask_dsh(..., permission_mode="read-only")` by default.
   - Let sub-agents analyze, propose patches/drafts, and cite exact line ranges; the primary agent reviews findings and applies final edits to the workspace.
2. **Never allow concurrent writes to the same file**:
   - Strictly prohibit multiple agents (including the primary agent and sub-agents) from modifying the same file or working tree simultaneously.
3. **Mandatory `git worktree` isolation for sub-agent writes**:
   - Only enable write mode (`read_only=False` for Codex code edits, or `permission_mode="workspace-write"` for DSH doc edits) when explicitly warranted.
   - Before granting write access in a Git repository, create an isolated Git worktree (e.g., `git worktree add ../wt-<task> -b subagent/<task>`) and pass that isolated worktree path as `workspace`.
   - After the sub-agent finishes, the primary agent MUST inspect `git status` and `git diff` in the worktree and run relevant tests/checks before merging or cherry-picking into the main branch, then remove the temporary worktree.
4. **Never pass or print secrets**:
   - Never embed API keys, tokens, or credentials in prompts, and never print secret values in summaries or telemetry.

## 5. Prompting & Verification Requirements

Every prompt sent to Codex or DSH MUST be **self-contained**:

- **Context & goal**: State the concrete objective, constraints, relevant file paths/symbols, and what NOT to modify. For DSH document edits, include the primary agent's exact revision points and verified facts.
- **Expected deliverable**: Specify the exact output structure (root cause, ranked risks, minimal patch diff, or revised document sections).
- **Mandatory evidence reporting**: Explicitly require the sub-agent to report:
  1. **Files read** (exact paths and key line ranges inspected).
  2. **Verification basis** (checks/invariants verified, assumptions, and any unverified areas).
