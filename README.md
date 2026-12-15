# flex-delegation — hybrid delegation backend for Hermes

Custom Hermes delegation provider (`delegation.backend: flex`) that solves the two core limits of
official `advanced-delegation` while keeping Hermes Desktop's native expandable subagents popup UI:

- **Hybrid routing in one backend:** mix Hermes profiles (`profile:deepseek`, `profile:coder`),
  named model routes (`route:neon-deep`), `config.yaml` model aliases (`alias:fast-worker`, `alias:astra-reviewer`), and
  validated direct `<provider>/<model>` catalog targets (`openai-codex/gpt-6.3-astra`, `deepseek/deepseek-flash`) in the same
  session and the same parallel `delegate_task` batch.
- **Zero-cache-break live configurability:** `target` and `policy` omit rigid tool-schema enums, so
  adding, editing, or switching routes mid-session via `/flex`, the `flex_delegation` tool, or the
  Desktop panel takes effect on the very next `delegate_task` call without rebuilding tools or
  breaking prompt cache. Unknown names still fail closed via `DelegationRouteError`.
- **Per-task tool & path policies:** built-in (`full`, `read-only`, `read-only-with-shell`, `no-mcp`,
  `code-only`, `wave-worker`, `free-orchestrator`) and custom path-jailed policies (`writable_roots`,
  `allow_write_paths`, `deny_write_paths`, `workdir_roots`, `shell_write_jail`, ledger `tags`) enforced
  deterministically via `subagent_start` + `pre_tool_call` + `subagent_stop`.

## Flex Swarm

Antigravity-inspired `/swarm` runtime for 2–6 named agents collaborating over a shared board:

- **Shared Board (`flex_swarm_board`):** harness-agnostic per-swarm SQLite (WAL) store at
  `$HERMES_HOME/plugin-data/flex-delegation/swarms/<id>/board.db` with a self-healing `index.json`
  registry. One static worker-facing tool (`post`/`read`/`status`, zero prompt-cache churn) with
  per-member read cursors, `@name` mention extraction, and a directed mention graph. External
  harnesses attach to the exact same store through `swarm_mcp.py` (`flex-swarm-mcp`, JSON-RPC 2.0
  stdio, newline- or Content-Length-framed) and `swarm_cli.py` (`flex-swarm` CLI:
  `post`/`read`/`status`/`list`).
- **Broker + `flex_swarm` coordinator tool + `/swarm`:** deterministic zero-token `SwarmBroker`
  routing `@mention` wakes with only unread posts, debounce coalescing, `max_active_workers` /
  `max_fix_rounds` / coordinator-monitor-only `@all` guardrails, scoped `diff_ready` git metadata,
  a `@monitor` stall watchdog, private off-board steering, per-member ownership jails
  (`allow_write_paths` + sibling `deny_write_paths`; read-and-test-only verifier), and a completion
  event on the coordinator's `process_registry.completion_queue`.
- **0-token loop, crash resume:** idle members exit at 0 tokens and wake only on `@mention`; the
  worker↔`@verifier` fix loop runs autonomously while the paid coordinator sleeps. A gateway restart
  marks active members `interrupted` without silent spend — resume explicitly with
  `/flex swarm resume <id>` or the Desktop Resume button.
- **Opt-in worktrees + gardener:** `workspace_mode="worktree"` gives every worker an isolated
  `~/worktrees/<repo>/swarm-<id>-<member>` worktree and `swarm-member/<id>/<member>` branch
  (verifier inspects them read-only). `flex_swarm(action="integrate")` merges worker branches
  sequentially into a local `swarm/<id>` branch inside a temporary staging worktree — never pushing
  or touching `main` — aborts conflicts cleanly with an `@coordinator` brief, and prunes clean merged
  worktrees. Re-running integration fails closed if `swarm/<id>` holds hand-added commits; pass
  `force_reset=true` to keep them under a `swarm-backup/<id>-<timestamp>` ref before resetting.
  `flex_swarm(action="gc")` / `/flex swarm gc [--apply]` previews or removes finished swarm/wave
  worktrees, skipping active swarms, active waves, dirty trees, and unmerged branches unless forced.
- **Desktop Swarms tab:** a **Swarms** tab inside the **Flex Delegation** pane with **Board**
  (chronological feed, `New` divider, member/kind filters, `@user` composer), **Members** (status
  cards, target/cost badges, ownership, private steer), and **Graph** (`@mention` topology), plus
  Pause/Resume/Stop and **Prune stale worktrees** controls.
- **Bundled skill:** `flex-delegation:swarm` encodes coordinator discipline: non-overlapping
  partitioning, public `✓ Owns` / `× Must not touch` / `○ Done when` briefs, one `@verifier` per
  2–4 workers, cost-aware routing (`local-worker`, `fast-worker`, `astra-reviewer`) with
  escalation only when justified, and coordinator no-edit discipline.

## DuoDiscover Wave

- **`flex_wave` engine:** deterministic clean-room evaluator, noise-filtered Kendall's $\tau$
  yardstick fidelity test, SHA-256 hash-chained append-only ledger, Victory Auditor confirmation,
  and standalone `.wave-gate/` regression-gate export (`--fast` and `--full`).
- **`execution_backend`:** every campaign records `subagents` (default: isolated parallel
  hill-climbing slots evaluated centrally by `flex_wave`) or `swarm` (shared-board team with
  `@verifier` and peer handoffs via `flex_swarm`, still clean-room evaluated by `flex_wave`). The
  `flex-delegation:wave` skill recommends one in Wave 0 and confirms it interactively with `clarify`;
  `status`, `list`, and the Desktop **Waves** tab surface the active backend badge.
- **Optional `wireproof` formal-invariant gate:** pin a repo-relative `wireproof_workflow` plus
  `wireproof_mode` (`lean` for live Lean 4 or `mock` for the offline verifier) and `flex_wave`
  enforces the statement-locked Lean 4 + sandboxed numeric workflow in `baseline`, `evaluate`, and
  `verify_victory`, recording its proof digests in the hash-chained ledger; the exported
  `.wave-gate/check_regression.py --full` re-runs the same gate. Campaigns without a workflow are
  unchanged.
- **Bundled skills:** `flex-delegation:wave` (campaign workflow) and the routing/council/swarm skills.

## Install (development link)

```bash
ln -sfn ~/projects/hermes-plugins/flex-delegation ~/.hermes/plugins/flex-delegation
hermes plugins enable flex-delegation
# Optional: migrate your existing advanced-delegation routes/default:
hermes flex import-advanced
# Switch backend (new sessions pick it up; or use `/flex enable --now` in a live chat):
hermes flex enable
# Desktop: Capabilities → Plugins → Rescan, enable "Flex Delegation", and restart gateway between chats.
```

## Usage

- **In `delegate_task`:**
  - `target`: `"profile:deepseek"`, `"openai-codex/gpt-6.3-astra"`, `"fast-worker"`, or any named route.
  - `effort`: `"none"|"minimal"|"low"|"medium"|"high"|"xhigh"|"max"` (non-profile targets only).
  - `policy`: `"full"` (default), `"read-only"`, `"read-only-with-shell"`, `"no-mcp"`, `"code-only"`, or a custom policy.
- **In chat:** `/flex`, `/flex use profile:deepseek`, `/flex add astra openai-codex/gpt-6.3-astra --policy read-only`, `/flex reset`.
- **Agent tool:** `flex_delegation(action="list"|"define_route"|"delete_route"|"define_policy"|"set_default"|"reset_session"|"ledger")`.
- **Swarm members:** `flex_swarm_board(action="post"|"read"|"status", swarm_id=...)`.
- **Coordinator:** `flex_swarm(action="create"|"add_member"|"start"|"status"|"list"|"post"|"steer"|"pause"|"resume"|"stop"|"integrate"|"gc")`
  and `/swarm <task>` (skill launch) plus zero-LLM `/flex swarm list|status|board|steer|post|pause|resume|stop|integrate|gc`.
- **Wave:** `flex_wave(action="init", ..., execution_backend="subagents"|"swarm")`, then
  `baseline`, `spawn_slot`, `evaluate`, `verify_victory`, and `export_gate`.
- **External harnesses:** `python flex-delegation/swarm_mcp.py` (`flex-swarm-mcp` MCP stdio server) or
  `python flex-delegation/swarm_cli.py post <swarm-id> --sender @worker --kind update --body "..."`;
  point them at the board via `FLEX_SWARM_DATA_DIR` or `HERMES_HOME`.

## `flex_decide` Configuration (`FLEX_DECIDE_*`)

The `flex_decide` typed decision client reads these `FLEX_DECIDE_*` environment variables (with
support for both direct API keys and OAuth2 client-credentials flows for enterprise AI gateways):

- `FLEX_DECIDE_URL`: Typed Decisions API endpoint URL (HTTPS).
- `FLEX_DECIDE_MODEL`: Default model ID for primary decision calls (default: `gemini-decision-2`).
- `FLEX_DECIDE_API_KEY`: Static bearer API key (used when OAuth2 client credentials are not set).
- `FLEX_DECIDE_TOKEN_URL`: OAuth2 token endpoint for client-credentials exchange (HTTPS).
- `FLEX_DECIDE_CLIENT_ID`: OAuth2 client ID.
- `FLEX_DECIDE_CLIENT_SECRET`: OAuth2 client secret (default env var name).
- `FLEX_DECIDE_CLIENT_SECRET_ENV`: Constructor-configurable env var name for the OAuth2 client secret (default: `FLEX_DECIDE_CLIENT_SECRET`).
- `FLEX_DECIDE_FALLBACK_URL`: OpenAI-compatible fallback chat completions URL (default: `https://api.deepseek.com/chat/completions`).
- `FLEX_DECIDE_FALLBACK_MODEL`: Default model ID for fallback calls (default: `deepseek-flash`).
- `FLEX_DECIDE_FALLBACK_KEY_ENV`: Constructor-configurable env var name for the fallback API key (default: `DEEPSEEK_API_KEY`).

Inside Hermes these names resolve through the active profile's secret scope
(`agent.secret_scope.get_secret`), so each profile's own `.env` applies. This matters on a
multiplexed gateway (`gateway.multiplex_profiles: true`): the process is launched with the *launch*
profile's `HERMES_HOME` and `.env` in `os.environ`, while a routed profile's `.env` (for example
`~/.hermes/profiles/<name>/.env`) is only installed per turn as a scope. Reading `os.environ` there
shows the launch profile's values (or none). Clients are cached per non-secret configuration, so
each profile keeps its own cooldown and OAuth2 token cache. Outside Hermes, `os.environ` is used.

`flex_decide(action="status")` reports `auth_mode` (`oauth2_client_credentials`, `bearer_api_key`
or `none`), `primary_url`/`primary_model`, `token_url`, `client_id`, `client_secret_env`,
`client_secret_configured`, `primary_key_env`, `api_key_configured`, `primary_configured`,
`fallback_*`, cooldown state and `config_source` (`hermes_profile_scope` or `os.environ`). The
legacy `systemone_url`, `systemone_model` and `systemone_key_configured` (credential for the active
auth mode) stay. Secret values are never returned, only whether they are set.

## Tests

```bash
cd tests && uv run --no-project --with pytest --with pyyaml --with fastapi --with httpx \
  python -m pytest -c pytest.ini --rootdir . .
cd .. && node tests/smoke_render.mjs       # needs ~/.hermes/hermes-agent/node_modules
hermes plugins validate .
```
