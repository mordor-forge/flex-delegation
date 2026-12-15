---
name: routing
description: "Route subagents with flex-delegation presets and policies."
version: 0.4.0
author: Giorgio De Trane
---

# Flex Delegation Routing

`flex-delegation` (`delegation.backend: flex`) is the single delegation entry point for `delegate_task`. Every task accepts:
- `target`: a saved preset (`fast-worker`, `code-worker`, `astra-reviewer`, …), a Hermes profile (`profile:<name>`), a `config.yaml` alias (`alias:<name>`), or a validated direct catalog model (`<provider>/<model>`). Omit for the active default target.
- `effort`: optional `reasoning_effort` (`none|minimal|low|medium|high|xhigh|max`) for non-profile targets only (profiles own their configured reasoning effort).
- `policy`: optional tool guardrail (`full`, `read-only`, `read-only-with-shell`, `no-mcp`, `code-only`, `free-orchestrator`, or custom).

## Default Routing Matrix

Pick the cheapest preset that fits the task's actual shape:

| Task shape | Default `target` | Effort / Policy | Why |
|---|---|---|---|
| Fast focused research, SWE investigation, general subagent | `fast-worker` (`deepseek/deepseek-flash`) | `low` | Fast, capable general-purpose worker. |
| Fast multimodal / web / general worker | `hydrogen-worker` (`google-ai-ultra/gemini-4-hydrogen`) | `low` | Fast Gemini worker for general tasks. |
| Local coding, refactoring, shell/CLI & running tests | `code-worker` (`deepseek/deepseek-flash`) | `medium`, `code-only` | Focused coding worker with write-scoped policy. |
| Independent coding / analysis worker | `astra-worker` (`openai-codex/gpt-6.3-astra`) | `low` | OpenAI Codex worker for coding and analysis. |
| Surgical diff/patch review, data/log analysis | `astra-reviewer` (`openai-codex/gpt-6.3-astra`) | `high`, `read-only` | High-effort read-only reviewer. |
| Local / offline privacy-preserving worker | `local-worker` (`ollama/qwen3.5:32b`) | **free** | Local Ollama execution with zero API spend. |
| Huge-context synthesis (256k–1M), multi-log/security audit | `neon-deep` (`google-ai-ultra/gemini-4-neon`) | `high` | Deep Gemini reasoning and long-context synthesis. |
| Hard open-ended architecture / escalation coding | `deep-architect` (`anthropic/claude-opus-5-5`) | `high` | Frontier architecture and complex problem solving. |
| Fast paid CLI/workflow execution | `sonnet-worker` (`anthropic/claude-sonnet-5-5`) | `medium` | Balanced Anthropic worker for CLI and workflows. |
| Multi-model review / second-opinion debate | Load `flex-delegation:council` | default | 3-delegate parallel council with round scoring. |
| Deterministic typed decision (classification, routing, role→model choice) | `flex_decide` (typed `noul`/`choice`/`score` DAGs) | configured | Calibrated probability answers plus a confidence gate, not prose. |
| Broad multi-file/package engineering team with `@verifier` | Load `flex-delegation:swarm` (`/swarm`), launching a blueprint with `list_templates` / `from_template` | default | Shared SQLite board, ownership jails, 0-token idle waits, `@verifier` fix loops, worktree `integrate`/`gc`. |
| Recurring multi-agent team shape (bug hunt, security review, context diet) | `flex_swarm(action="list_templates")` → `from_template` | default | Bundled YAML blueprints pre-wire roles, briefs and targets; override per run with `target_overrides` / `include_roles`. |
| Measurable performance optimization & regression gates | Load `flex-delegation:wave` (`flex_wave`) | default | Clean-room evaluator, Kendall's τ yardsticks, hash-chained ledger; chooses `subagents` or `swarm` backend per goal. |

## Typed Decisions (`flex_decide`)

`flex_decide` asks the configured decision endpoint a DAG of typed questions about a state blob and returns calibrated probability answers, not prose.

- `action="classify_ticket"` — ticket text (+ optional `past_context`) → category, owning specialist role, `needs_rca` probability.
- `action="recommend_swarm_models"` — `template_id` + `goal` → one preset target per swarm role with probabilities and a per-role confidence gate.
- Custom DAGs — `state` plus `questions`, each question `type` = `noul` | `choice` | `score`, with `instructions`, `criteria`, and optional `depends_on`.

Read the returned `gate` (`needs_escalation`, `min_observed_confidence`): a low-confidence, high-entropy, or ambiguous (`0.35 < p < 0.65`) answer must be escalated to a higher-capability reasoning model or surfaced to the user — never silently executed.

## Interactive Choice (`clarify`)

- For routine single-task free delegations, route directly using the table above without pestering the user.
- For a swarm fan-out, run `flex_decide(action="recommend_swarm_models", template_id=..., goal=...)` first and put its recommended preset first in each role's choices.
- When delegating a **multi-agent fan-out**, **paid** models not explicitly requested, or whenever the user asks to customize subagent models/tools, present your recommended default first in a **single `clarify` call** with clear choices (default recommended first, plus alternatives and tool policy) so the user can accept or override in one click.

## Profiles vs Presets & Ephemeral On-the-Fly Routes

- **Use `profile:<name>`** when true MCP/tool schema isolation, a profile's `SOUL.md`, or profile-specific credentials matter.
- **Use a preset, alias, or `<provider>/<model>`** when you want a different model inheriting the parent's toolset (narrowed via `policy`).
- **Ephemeral on-the-fly routes:** Whenever the user asks for a one-off or session-specific subagent setup, call `flex_delegation(action="define_route", scope="session", ...)` — it takes effect immediately with **zero prompt-cache break** and disappears when the chat ends. Only pass `scope="persistent"` when the user explicitly asks to save a preset permanently.

## Guardrail Notes

- `policy` enforces blocks in `pre_tool_call` at runtime (the child still sees blocked tools in its schema). Always state the restriction briefly in `context` so the child does not waste turns.
- Custom policies also support path- and worktree-jailed boundaries (`writable_roots`, `deny_write_paths`, `workdir_roots`) plus ledger telemetry `tags` via `flex_delegation(action="define_policy", ...)`.
- Built-in `wave-worker` policy scopes a subagent to local coding tools while blocking `flex_wave`, `flex_delegation`, and `delegate_task`. For measurable performance optimization & regression-prevention campaigns, load `flex-delegation:wave`.
- Nested `delegate_task` is **blocked by default** on all depth-1 children unless `policy="free-orchestrator"` is selected, and nested children are hard-locked to `cost_tier == "free"`.
- Verify the completion report's model/route before attributing output to a named model.
