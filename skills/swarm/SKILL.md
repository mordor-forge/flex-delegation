---
name: swarm
description: "Run shared-board swarm teams from blueprints; @verifier; gc."
version: 0.3.0
author: Giorgio De Trane
---

# Flex Swarm (`flex-delegation:swarm`)

Coordinator-led team workflow built on `flex_swarm` (control plane), `flex_swarm_board` (the one static worker tool), and a deterministic zero-token `SwarmBroker`. Use it for broad, interactive engineering work that splits across files, packages, or investigation threads and benefits from named peers handing diffs to a dedicated `@verifier`.

## Choose the Right Execution Shape

- **Single-shot `delegate_task`** — one focused side task (research, a test run, one review, one file). No coordination overhead.
- **`flex-delegation:wave` / `flex_wave`** — measurable hill-climbing where independent hypotheses are scored centrally in clean-room worktrees against one metric. Use `execution_backend="swarm"` only when the optimization spans interacting packages or needs peer diff verification.
- **`/swarm` (this skill)** — 2–6 named workers collaborating over minutes to hours with public briefs, shared findings, `@mention` handoffs, and a `@verifier` gate. Choose it when the work is broader than one subagent but not a scored optimization campaign. Recurring team shapes (bug hunt, security review, context diet) start from a bundled Swarm Template instead of hand-built members — see **Swarm Templates (Blueprints)**.

## Coordinator Invariants (Never Bypass)

1. **Never edit target code yourself.** Your live conversation is `@coordinator`: you split work, publish briefs, and decide; launched workers edit inside their jails; `@verifier` runs tests and reviews diffs.
2. **Partition non-overlapping slices.** Every worker owns distinct files/packages/globs. If two slices must touch the same file, split by symbol or serialize them — do not rely on models "being careful".
3. **Publish a public brief for every member.** `add_member` emits it on the board; it must state `✓ Owns`, `× Must not touch`, and `○ Done when` in concrete terms.
4. **Include exactly 1 `@verifier` per 2–4 workers.** The verifier gets a read-and-test-only policy: it runs real tests and reviews scoped diffs, but never edits source; findings go back to the owning worker.
5. **Cost-aware economics.** Workers default to `fast-worker`; `@verifier` defaults to `astra-reviewer`. Escalate an individual member to `deep-architect` or `neon-deep` only when the task genuinely needs frontier reasoning and the user approves — never silently.

## Create & Launch

```
flex_swarm(action="create", swarm_id="api-refactor", name="API refactor",
           goal="...", repo_path="/abs/repo", workspace_mode="shared",
           config={"max_active_workers": 4, "max_fix_rounds": 3})
flex_swarm(action="add_member", swarm_id="api-refactor", member="@api",
           role="worker", owns=["src/api/**"], done_when="...",
           target="fast-worker")
flex_swarm(action="add_member", swarm_id="api-refactor", member="@verifier",
           role="verifier", target="astra-reviewer",
           done_when="tests pass and diff reviewed")
flex_swarm(action="start", swarm_id="api-refactor")
```

`@coordinator` and `@monitor` are created automatically. `/swarm <task>` launches the coordinator LLM turn via the skill; zero-token control commands live at `/flex swarm status|board|steer|pause|resume|stop|integrate|gc`. When a blueprint already matches the team shape, launch it with `from_template` instead of hand-building members.

## Swarm Templates (Blueprints)

A template is a data-only YAML blueprint for a recurring team: coordinator workflow, roles, each role's default target, skills, infra brief, and default config. Loading one never spawns a member — it creates the swarm and registers the selected roles; you still decide when to spend tokens.

```
flex_swarm(action="list_templates")                     # catalog: roles, targets, optional flags, origin
flex_swarm(action="from_template", template_id="security-review",
           swarm_id="sec-2026-12-11", goal="...", repo_path="/abs/repo",
           target_overrides={"@verifier": "astra-reviewer"},
           owns_overrides={"@reproducer": ["tests/**"]},
           include_roles=["@reproducer"],
           exclude_roles=["@architecture-reviewer"],
           extra_context="scope + constraints",
           auto_start=False)
```

- `from_template` returns the swarm, members, `target_map`, `owns_map`, `skipped_optional_roles`, and the template's `coordinator_workflow` — follow that workflow as your procedure. `auto_start=True` starts the swarm in the same call; the default is false, so inspect and adjust first.
- Optional roles stay out of the team at 0 tokens unless named in `include_roles`; `exclude_roles` drops required roles too, but never every worker. Override keys accept `@handle` or bare `handle`; an unknown role fails with the valid list.
- Resolution order: bundled `flex-delegation/templates/*.yaml`, overlaid by `$HERMES_HOME/flex-delegation/templates/*.yaml` (`~/.hermes/...` per profile, or a fleet pack). A same-`id` file wins wholesale — copy a bundled template there to customize it without editing the plugin.

Built-in blueprints:

- **`context-diet`** — repository prose audit, enforcement, and ablation prep: `@prose-auditor` (`context_diet.py inventory` + 4-bucket `flex_decide` classification + `EXTERNAL-CONTRACT` protection), `@enforcer` (converts enforceable prose into shared-helper linters/types/tests), optional `@eval-harness` (A/B/C condition commits + idempotent probes/blinding/unblinding), and `@verifier` (real enforcement + dangling-link sweep). Keeps blinded Phase 3 replicates and judges OFF the shared board via isolated `delegate_task` calls.
- **`security-review`** — multi-lens defensive security & architecture review: `@guardian-scanner` (`astra-reviewer`), `@code-auditor` (trust boundaries + deletion dangling-ref sweep), `@architecture-reviewer` (reuse/quality/efficiency/altitude + `git blame`), optional `@reproducer` (offline dummy-fixture PoC tests), and `@verifier` (severity anchors + `needs_validation` discipline).
- **`deep-bug-hunt`** — 6-phase hard-bug & performance regression diagnosis: `@repro-builder` (mandatory Phase 1 tight red-capable loop + seam regression test/fix), `@log-trace-analyst` (deployed SHA/version identity + redacted log/metric timelines), `@hypothesis-challenger` (3–5 competing falsifiable hypotheses + buggy-test audit), and `@verifier` (un-minimized repro + zero `[DEBUG-*]` teardown).

### Adaptive model selection at launch

1. `flex_swarm(action="list_templates")` — read the roles, default targets, and optional flags before overriding anything.
2. Optionally `flex_decide(action="recommend_swarm_models", template_id="security-review", goal="...")` — probability-calibrated role→model suggestions from the configured decision endpoint. Keep the template default where a role comes back low-confidence.
3. When the user wants control over role models or optional specialists, ask once in a single `clarify` form, putting the recommended preset first in each role's choices, then call `from_template` with `target_overrides` and `include_roles`. Routine runs with sound defaults need no form.

Template swarms are ordinary swarms: `post`, `steer`, `resume`, `integrate`, `gc`, and the `@verifier` gate below behave identically.

## Shared Workspace vs Worktrees

- **`workspace_mode="shared"` (default):** one working tree, unrestricted reads, hard `policy_guard` write jails scoped to each member's `owns` paths plus sibling `deny_write_paths`. Cheapest and fastest; use when ownership is truly disjoint.
- **`workspace_mode="worktree"` (opt-in):** every worker gets `~/worktrees/<repo>/swarm-<id>-<member>` on branch `swarm-member/<id>/<member>`; `@verifier` inspects read-only. When verdicts are green, `flex_swarm(action="integrate", swarm_id=...)` merges approved worker branches into a local `swarm/<id>` branch in a staging worktree. It never pushes and never touches `main`; conflicts abort cleanly with an `@coordinator` brief. Re-running `integrate` refuses to reset a `swarm/<id>` that holds commits you added by hand; pass `force_reset=true` to save them under a `swarm-backup/<id>-<timestamp>` ref first.
- **Prune finished trees:** `flex_swarm(action="gc")` previews; `apply=true` removes clean, merged swarm/wave worktrees and reports reclaimed bytes. Active swarms/waves, dirty trees, and unmerged branches are skipped unless `force=true`.

## Autonomous Loop, Monitor & Restart

- Idle members exit and consume **0 tokens**; the broker wakes them only on `@mention` with the unread board delta (prompt-cache friendly). Worker → `@verifier` fix rounds run autonomously; `max_fix_rounds` escalates to `@coordinator` instead of looping forever.
- **Lazy `@verifier`:** `start` keeps the verifier `waiting` at 0 tokens. The first worker `diff_ready` (or any `@verifier` mention) spawns it on demand; later review requests wake/continue the same child. Do not expect a verifier turn before the first diff exists.
- **Verified-before-done gate:** post `kind="diff_ready"` mentioning `@verifier` to have the broker stamp scoped diff metadata. A worker must **not** post `kind="done"` until `@verifier` has posted `kind="verdict"` with `refs={"pass": true}` for that worker's **latest** `diff_ready`. A pass on an older diff does not count; after a failing verdict the worker fixes the code and posts a new `diff_ready`. When all workers are done and every reviewed slice has its approving verdict, the broker marks the swarm `done` and wakes `@coordinator` — a `done` post alone never completes a verifier-gated swarm.
- **Blocked on a human?** A worker posts `kind="needs_input"` mentioning `@coordinator` with the exact question, then exits. The broker wakes the main chat with an actionable summary naming the blocked member; the coordinator asks the user (chat or `clarify`) and relays the answer back with `flex_swarm(action="post", to=["@member"], ...)` or `flex_swarm(action="steer", ...)`.
- The deterministic `@monitor` watchdog posts a `[stall]` notice only when work is unfinished and everyone is quiet. Wake the stuck owner with a private `flex_swarm(action="steer", ...)` — never a public blame post.
- After a gateway restart, members are marked `interrupted` and **never auto-spawn**. Resume explicitly with `/flex swarm resume <id>` (or `flex_swarm(action="resume")`), which re-delivers each member's unread delta and keeps a verifier waiting unless an unverified `diff_ready` needs review.

## Coordinator Follow-ups (Main-Chat Wakes)

The broker emits Hermes `async_delegation` events routed to this exact chat session (`session_key` + `origin_ui_session_id`) for swarm **completion**, **`needs_input`/`question` mentions**, **`stall`**, **`interrupted`**, and **`max_fix_rounds`** escalations. Treat every wake as work, not a notification:

1. Read the summary: it names the swarm, the event, and (for blocks) the exact member waiting on you.
2. On `needs_input`/`question`: ask the user via chat (or `clarify` when you need a structured answer), then relay the answer to the blocked member with `flex_swarm(action="post", swarm_id=..., sender="@coordinator", to=["@member"], kind="update", body=...)` — or `flex_swarm(action="steer", ...)` when the answer is private. Never leave the member waiting silently.
3. On `completed`: report the verified slices, any `swarm/<id>`/worker branches ready to `integrate`, and the remaining risks to the user.
4. On `stall`/`interrupted`/`max_fix_rounds`: decide (narrow scope, resume, re-steer, or stop) and tell the user what happened — a stalled swarm never resolves itself.

## Board Discipline & Cross-Harness Access

- Hermes workers use the static `flex_swarm_board` tool: `action="post"|"read"|"status"` with `swarm_id`, `sender`, `kind`, `body`, `to`. Keep it to brief/update/question/needs_input/diff_ready/verdict/stall/done; use `refs` for files, `diff_stat`, `test_cmd`, and `exit_code`. Mentions are normalized (`@verifier.` becomes `@verifier`), so trailing punctuation never creates a phantom member or graph node. From a bound worker/verifier session `sender`/`reader` are forced to that member and `swarm_id` must be its own; `@all`, stall escalations, and coordinator/monitor control stay on `flex_swarm`.
- External harnesses (Claude Code, Codex, Pi) attach to the same SQLite board through the `flex-swarm-mcp` stdio server (`board_post` / `board_read` / `board_status`) or the `flex-swarm` CLI (`post` / `read` / `status` / `list`), pointing at `FLEX_SWARM_DATA_DIR` or `HERMES_HOME`.
- The board is the source of truth for team state. Route public handoffs through it; reserve `steer` for private course corrections.

## Finish

1. `flex_swarm(action="status", swarm_id=...)` — confirm every member is retired/done and no task is blocked.
2. Confirm `@verifier` verdicts cover the final diffs and tests actually ran.
3. In worktree mode, `integrate`, then run the repository's real test suite yourself before reporting.
4. `gc` dry-run to surface stale worktrees; prune only when the user approves.
5. Report: what changed, verification evidence, unresolved risks, and the `swarm/<id>` branch or worktree path.
