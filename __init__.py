"""Flex Delegation plugin: hybrid DelegationProvider, live config tool, hooks, /flex, CLI, and skill."""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from . import decision_client as _decision_mod
from . import policy_guard as _policy_guard
from . import store as _store_mod
from . import swarm_board as _swarm_mod
from . import swarm_broker as _broker_mod
from . import swarm_templates as _templates_mod
from . import wave_engine as _wave_mod
from .decision_client import (
    DEFAULT_MAX_ENTROPY,
    DEFAULT_MIN_CONFIDENCE,
    DecisionError,
    get_decision_client,
)
from .store import (
    VALID_COST_TIERS,
    VALID_EFFORTS,
    VALID_TIERS,
    FlexDelegationError,
    current_session_id,
    get_store,
)
from .swarm_board import POST_KINDS, get_board_store
from .swarm_broker import get_swarm_broker
from .swarm_templates import get_template, instantiate_template, list_templates
from .wave_engine import (
    VALID_EXECUTION_BACKENDS,
    VALID_INTEGRITY_MODES,
    VALID_WIREPROOF_MODES,
    VALID_YARDSTICK_KINDS,
    get_wave_engine,
)

# Share module singletons with dashboard/plugin_api.py (loaded by path).
sys.modules.setdefault("hermes_flex_delegation_store", _store_mod)
sys.modules.setdefault("hermes_flex_delegation_guard", _policy_guard)
sys.modules.setdefault("hermes_flex_delegation_wave", _wave_mod)
sys.modules.setdefault("hermes_flex_delegation_swarm_board", _swarm_mod)
sys.modules.setdefault("hermes_flex_delegation_swarm_broker", _broker_mod)
sys.modules.setdefault("hermes_flex_delegation_decision", _decision_mod)
sys.modules.setdefault("hermes_flex_delegation_swarm_templates", _templates_mod)

logger = logging.getLogger(__name__)
PLUGIN_ID = "flex-delegation"
TOOLSET = "flex_delegation"
SKILLS_DIR = Path(__file__).resolve().parent / "skills"
BUNDLED_SKILLS = (
    ("routing", "Route subagents with flex-delegation presets and policies."),
    ("council", "Convene a 3-model flex-delegation Council for review/feedback."),
    ("wave", "Run DuoDiscover Wave optimization campaigns and regression gates."),
    ("swarm", "Coordinate shared-board multi-agent teams with @verifier; worktree gc."),
)


def _ok(**payload: Any) -> str:
    return json.dumps({"ok": True, **payload}, ensure_ascii=False)


def _err(exc: Exception) -> str:
    msg = str(exc) if isinstance(exc, FlexDelegationError) else f"{type(exc).__name__}: {exc}"
    return json.dumps({"ok": False, "error": msg}, ensure_ascii=False)


def _as_string_list(value: Any) -> list[str]:
    """Accept a JSON array, a comma-separated string, or None from model tool calls."""
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


# Startup reconciliation may only run in a long-lived gateway/server process: a plain
# `hermes chat -q` or `hermes plugins validate` load must never mark a live gateway's
# members interrupted. Module markers cover the gateway/Desktop plugin host; env markers
# cover surfaces whose modules are shared with short-lived commands. An explicit
# HERMES_SWARM_RECONCILE_ON_START always wins (operator escape hatch / tests).
_GATEWAY_MODULE_MARKERS = (
    "hermes_cli.plugin_host",
    "hermes_cli.plugin_host_child",
    "hermes_cli.plugin_events",
    "hermes_cli.tui_gateway",
    "hermes_cli.gateway",
    "hermes_cli.gateway_server",
    "tui_gateway",
    "gateway",
)
_NON_GATEWAY_ENV_MARKERS = ("HERMES_SINGLE_QUERY_SESSION", "HERMES_CRON_SESSION")


def _env_flag(name: str) -> Any:
    """True/False for a set boolean-ish env var, None when unset/empty."""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return None
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _is_gateway_process() -> bool:
    """True only for long-lived gateway/server processes (startup reconciliation gate)."""
    override = _env_flag("HERMES_SWARM_RECONCILE_ON_START")
    if override is not None:
        return bool(override)
    if _env_flag("HERMES_GATEWAY_SESSION") or str(os.environ.get("HERMES_TUI_GATEWAY_URL") or "").strip():
        return True
    if any(_env_flag(name) for name in _NON_GATEWAY_ENV_MARKERS):
        return False
    return any(name in sys.modules for name in _GATEWAY_MODULE_MARKERS)


FLEX_DELEGATION_SCHEMA: dict[str, Any] = {
    "name": "flex_delegation",
    "description": (
        "Inspect or modify flex-delegation routes, default targets, and tool policies on the fly — "
        "without rebuilding delegate_task or breaking prompt cache. "
        "Use action='list' to see available routes, Hermes profiles, config.yaml model aliases, configured "
        "providers/models, and policies. Use 'define_route', 'define_policy', or 'set_default' when the user "
        "asks for custom subagent models or tool restrictions mid-session (defaults to scope='session'; pass "
        "scope='persistent' only when asked to save across sessions)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "list",
                    "define_route",
                    "delete_route",
                    "define_policy",
                    "delete_policy",
                    "set_default",
                    "reset_session",
                    "seed_presets",
                    "ledger",
                ],
                "description": "Operation to perform.",
            },
            "scope": {
                "type": "string",
                "enum": ["session", "persistent"],
                "default": "session",
                "description": "Where mutations apply ('session' clears when this chat ends; 'persistent' writes routes.json).",
            },
            "name": {"type": "string", "description": "Route or policy name (for define_*/delete_*)."},
            "kind": {"type": "string", "enum": ["model", "profile"], "description": "Route kind for define_route."},
            "provider": {"type": "string", "description": "Provider name from config.yaml (e.g. 'custom:litellm' or 'openrouter')."},
            "model": {"type": "string", "description": "Model ID (e.g. 'gemini-4-neon')."},
            "profile": {"type": "string", "description": "Hermes profile name (for kind='profile')."},
            "effort": {"type": "string", "enum": list(VALID_EFFORTS), "description": "Default reasoning_effort for this route."},
            "service_tier": {"type": "string", "enum": list(VALID_TIERS), "description": "Optional speed tier."},
            "cost_tier": {"type": "string", "enum": list(VALID_COST_TIERS), "description": "Cost hint ('free', 'paid', 'unknown')."},
            "default_policy": {"type": "string", "description": "Default tool policy attached to this route (default 'full')."},
            "description": {"type": "string", "description": "Short human/agent-readable description."},
            "target": {"type": "string", "description": "Target string for set_default (empty string inherits parent)."},
            "mode": {"type": "string", "enum": ["deny", "allow"], "description": "Policy mode for define_policy."},
            "allow_tools": {"type": "array", "items": {"type": "string"}},
            "allow_prefixes": {"type": "array", "items": {"type": "string"}},
            "deny_tools": {"type": "array", "items": {"type": "string"}},
            "deny_prefixes": {"type": "array", "items": {"type": "string"}},
            "writable_roots": {"type": "array", "items": {"type": "string"}, "description": "Optional allowed write directory roots for write_file/patch."},
            "allow_write_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional file-level write allowlist (repo-relative globs or exact paths); blocks everything else under writable_roots.",
            },
            "deny_write_paths": {"type": "array", "items": {"type": "string"}, "description": "Optional protected path globs/prefixes blocked from edits."},
            "workdir_roots": {"type": "array", "items": {"type": "string"}, "description": "Optional allowed terminal workdir roots."},
            "shell_write_jail": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional roots where mutating shell commands are blocked (read-and-test-only verifier jails).",
            },
            "tags": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Optional telemetry tags stamped onto ledger rows."},
            "allow_nesting": {"type": "boolean", "description": "Allow depth-1 child to call delegate_task (default false)."},
            "free_only_nesting": {"type": "boolean", "description": "Restrict nested delegate_task targets to cost_tier=='free' (default true)."},
            "overwrite": {"type": "boolean", "description": "For action='seed_presets': overwrite existing routes with recommended presets."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Row cap for action='ledger'."},
        },
        "required": ["action"],
    },
}


def flex_delegation_tool(args: dict[str, Any], **kwargs: Any) -> str:
    try:
        a = dict(args or {})
        action = str(a.get("action") or "").strip()
        scope = str(a.get("scope") or "session").strip()
        sid = str(kwargs.get("session_id") or "").strip() or current_session_id()
        s = get_store()

        if action == "list":
            return _ok(**s.snapshot(session_id=sid))

        if action == "ledger":
            limit = int(a.get("limit") or 30)
            return _ok(entries=s.read_ledger(limit=limit))

        if action == "define_route":
            name = str(a.get("name") or "")
            prov = str(a.get("provider") or "").strip()
            cat_providers = s.catalog().get("providers") or {}
            if prov in cat_providers:
                prov = cat_providers[prov]["canonical_provider"]
            entry = s.define_route(
                name,
                {
                    "kind": a.get("kind"),
                    "provider": prov,
                    "model": a.get("model"),
                    "profile": a.get("profile"),
                    "reasoning_effort": a.get("effort"),
                    "service_tier": a.get("service_tier"),
                    "cost_tier": a.get("cost_tier"),
                    "default_policy": a.get("default_policy") or "full",
                    "description": a.get("description") or "",
                },
                scope=scope,
                session_id=sid,
            )
            _policy_guard._broadcast_changed({"event": "route_defined", "name": name})
            return _ok(name=name, scope=scope, route=entry)

        if action == "delete_route":
            name = str(a.get("name") or "")
            removed = s.delete_route(name, scope=scope, session_id=sid)
            if removed:
                _policy_guard._broadcast_changed({"event": "route_deleted", "name": name})
            return _ok(deleted=removed, name=name, scope=scope)

        if action == "define_policy":
            name = str(a.get("name") or "")
            entry = s.define_policy(
                name,
                {
                    "description": a.get("description") or "",
                    "mode": a.get("mode") or "deny",
                    "allow_tools": a.get("allow_tools") or [],
                    "allow_prefixes": a.get("allow_prefixes") or [],
                    "deny_tools": a.get("deny_tools") or [],
                    "deny_prefixes": a.get("deny_prefixes") or [],
                    "writable_roots": a.get("writable_roots") or [],
                    "allow_write_paths": a.get("allow_write_paths") or [],
                    "deny_write_paths": a.get("deny_write_paths") or [],
                    "workdir_roots": a.get("workdir_roots") or [],
                    "shell_write_jail": a.get("shell_write_jail") or [],
                    "tags": a.get("tags") or {},
                    "allow_nesting": bool(a.get("allow_nesting", False)),
                    "free_only_nesting": bool(a.get("free_only_nesting", True)),
                },
                scope=scope,
                session_id=sid,
            )
            _policy_guard._broadcast_changed({"event": "policy_defined", "name": name})
            return _ok(name=name, scope=scope, policy=entry)

        if action == "delete_policy":
            name = str(a.get("name") or "")
            removed = s.delete_policy(name, scope=scope, session_id=sid)
            if removed:
                _policy_guard._broadcast_changed({"event": "policy_deleted", "name": name})
            return _ok(deleted=removed, name=name, scope=scope)

        if action == "set_default":
            chosen = s.set_default_target(a.get("target", ""), scope=scope, session_id=sid)
            _policy_guard._broadcast_changed({"event": "default_changed"})
            return _ok(default_target=chosen, scope=scope)

        if action == "reset_session":
            cleared = s.clear_session(sid)
            _policy_guard._broadcast_changed({"event": "session_reset"})
            return _ok(cleared=cleared)

        if action == "seed_presets":
            res = s.seed_presets(overwrite=bool(a.get("overwrite", False)))
            _policy_guard._broadcast_changed({"event": "presets_seeded"})
            return _ok(**res)

        raise FlexDelegationError(f"Unknown action {action!r}.")
    except Exception as exc:
        return _err(exc)


FLEX_DECIDE_SCHEMA: dict[str, Any] = {
    "name": "flex_decide",
    "description": (
        "Typed, probability-calibrated decisions from a primary decision endpoint (OAuth2 or Bearer) with "
        "automatic spill-over to an OpenAI-compatible fallback (e.g. DeepSeek) on HTTP 429/503. "
        "Use action='decide' to answer a DAG of noul/choice/score questions over a state blob (answers "
        "carry probabilities, a calibrated confidence gate, and diagnostics); 'classify_ticket' to "
        "classify an engineering ticket and pick the specialist swarm role; 'recommend_swarm_models' to map "
        "swarm roles (or a template_id's roles) to flex-delegation model presets; and 'status' to report "
        "backend configuration and cooldown state (never secret values). Allowed for swarm workers: "
        "@triage-runner calls classify_ticket."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["decide", "classify_ticket", "recommend_swarm_models", "status"],
                "description": "Decision operation.",
            },
            "state": {
                "type": "object",
                "description": "decide: arbitrary JSON state blob the questions are answered against.",
            },
            "questions": {
                "type": "object",
                "description": (
                    "decide: mapping of question key -> {type: 'noul'|'choice'|'score', instructions, "
                    "criteria?, depends_on?}. Choice criteria need at least two options."
                ),
            },
            "min_confidence": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "description": "Confidence-gate floor (default 0.75).",
            },
            "max_entropy": {
                "type": "number",
                "minimum": 0.0,
                "description": "Normalized first-read entropy ceiling for the gate (default 0.35).",
            },
            "allow_fallback": {
                "type": "boolean",
                "description": "decide: spill to the OpenAI-compatible fallback on 429/503 or missing primary key (default true).",
            },
            "text": {"type": "string", "description": "classify_ticket: the ticket text to classify."},
            "past_context": {
                "type": "string",
                "description": "classify_ticket: optional prior decisions / precedent text.",
            },
            "goal": {"type": "string", "description": "recommend_swarm_models: the team goal."},
            "roles": {
                "type": "array",
                "items": {"type": "object"},
                "description": (
                    "recommend_swarm_models: role dicts with name plus brief/description or needs. "
                    "Ignored when template_id is provided."
                ),
            },
            "template_id": {
                "type": "string",
                "description": "recommend_swarm_models: load the role list from this swarm template instead.",
            },
        },
        "required": ["action"],
    },
}


def flex_decide_tool(args: dict[str, Any], **kwargs: Any) -> str:
    try:
        a = dict(args or {})
        action = str(a.get("action") or "").strip()
        sid = str(kwargs.get("session_id") or "").strip() or current_session_id()
        client = get_decision_client()

        if action == "decide":
            questions = a.get("questions")
            if not isinstance(questions, dict) or not questions:
                raise DecisionError("questions must be a non-empty object mapping question keys to specs.")
            raw_min = a.get("min_confidence")
            raw_max = a.get("max_entropy")
            result = client.decide(
                a.get("state"),
                questions,
                min_confidence=float(raw_min) if raw_min is not None else DEFAULT_MIN_CONFIDENCE,
                max_entropy=float(raw_max) if raw_max is not None else DEFAULT_MAX_ENTROPY,
                allow_fallback=bool(a.get("allow_fallback", True)),
            )
            return _ok(**dict(result))

        if action == "classify_ticket":
            text = a.get("text")
            if not isinstance(text, str) or not text.strip():
                raise DecisionError("text is required for classify_ticket.")
            raw_min = a.get("min_confidence")
            result = client.classify_ticket(
                text,
                past_context=str(a.get("past_context") or ""),
                min_confidence=float(raw_min) if raw_min is not None else DEFAULT_MIN_CONFIDENCE,
            )
            return _ok(**dict(result))

        if action == "recommend_swarm_models":
            goal = str(a.get("goal") or "").strip()
            if not goal:
                raise DecisionError("goal is required for recommend_swarm_models.")
            template_id = str(a.get("template_id") or "").strip()
            raw_roles = a.get("roles")
            if template_id:
                roles = list(get_template(template_id).get("roles") or [])
            elif isinstance(raw_roles, list) and raw_roles:
                roles = raw_roles
            else:
                raise DecisionError(
                    "recommend_swarm_models needs a non-empty roles list or a template_id."
                )
            catalog: Any = None
            try:
                # Best-effort: a broken catalog read must never block the recommendation call.
                catalog = get_store().snapshot(session_id=sid)
            except Exception as exc:  # noqa: BLE001 - optional context only
                logger.debug("flex_decide: catalog snapshot unavailable (%s)", exc)
                catalog = None
            result = client.recommend_swarm_models(goal, roles, catalog=catalog)
            return _ok(**dict(result))

        if action == "status":
            now = float(client._now())
            remaining = max(0.0, float(client.cooldown_until) - now)
            # Never expose secret values: report only whether each key environment variable is set.
            return _ok(
                systemone_url=str(client._systemone_url),
                systemone_model=str(client._systemone_model),
                fallback_url=str(client._fallback_url),
                fallback_model=str(client._fallback_model),
                systemone_key_configured=bool(os.environ.get(client._systemone_key_env, "").strip()),
                fallback_key_configured=bool(os.environ.get(client._fallback_key_env, "").strip()),
                cooldown_active=remaining > 0.0,
                cooldown_remaining_seconds=round(remaining, 3),
            )

        raise DecisionError(f"Unknown flex_decide action {action!r}.")
    except Exception as exc:
        return _err(exc)


FLEX_WAVE_SCHEMA: dict[str, Any] = {
    "name": "flex_wave",
    "description": (
        "Deterministic DuoDiscover Wave campaign engine: sole writer to the hash-chained evaluation ledger "
        "and clean-room patch boundary. Manages contracts, baseline noise-floor seeding, isolated worktree "
        "slots (with automatic path-jailed flex-delegation policies), yardstick registration, clean-room "
        "evaluation with Kendall's tau fidelity testing, transfer/combine, Victory Audit verification, "
        "and standalone .wave-gate/ regression-gate export. Optional wireproof formal-invariant gate: "
        "set wireproof_workflow plus wireproof_mode ('lean' or 'mock') and every baseline, true evaluation, "
        "Victory Audit, and exported --full CI check enforces the statement-locked Lean 4 + numeric workflow. "
        "Blocked from wave-worker, code-only, read-only, no-mcp, and auto-jailed slot policies."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "init",
                    "baseline",
                    "spawn_slot",
                    "register_yardstick",
                    "record_yardstick_score",
                    "evaluate",
                    "transfer",
                    "combine",
                    "advance_wave",
                    "verify_victory",
                    "export_gate",
                    "verify_ledger",
                    "status",
                    "list",
                ],
                "description": "Wave engine operation.",
            },
            "campaign_id": {"type": "string", "description": "Campaign identifier ([a-zA-Z0-9._-])."},
            "repo_path": {"type": "string", "description": "Absolute path to target git repository (for init)."},
            "metric": {"type": "string", "description": "Metric name, e.g. 'throughput_rps' or 'p95_latency_ms'."},
            "direction": {
                "type": "string",
                "enum": ["higher_is_better", "lower_is_better"],
                "description": "Optimization direction (default 'higher_is_better').",
            },
            "test_cmd": {"type": "string", "description": "Canonical correctness test shell command."},
            "bench_cmd": {"type": "string", "description": "Canonical benchmark shell command."},
            "score_regex": {"type": "string", "description": "Regex with capture group 1 extracting the numeric score."},
            "score_json_key": {"type": "string", "description": "Dotted JSON key in benchmark output for the score."},
            "baseline_ref": {"type": "string", "description": "Git ref to pin as baseline commit (default HEAD)."},
            "allowlisted_paths": {"type": "array", "items": {"type": "string"}, "description": "Mutable path globs workers may edit."},
            "protected_paths": {"type": "array", "items": {"type": "string"}, "description": "Protected path globs blocked from edits."},
            "integrity_mode": {"type": "string", "enum": list(VALID_INTEGRITY_MODES)},
            "execution_backend": {
                "type": "string",
                "enum": list(VALID_EXECUTION_BACKENDS),
                "description": (
                    "Execution model for the campaign: 'subagents' (default isolated parallel hill-climbing "
                    "slots) or 'swarm' (shared-board team with @verifier and peer handoffs)."
                ),
            },
            "wireproof_workflow": {
                "type": "string",
                "description": (
                    "Optional repo-relative path to a wireproof workflow.toml (e.g. '.wave-proof/workflow.toml'). "
                    "The workflow file and its parent spec tree are auto-added to protected_paths; supplying it "
                    "without wireproof_mode pins the live 'lean' gate."
                ),
            },
            "wireproof_mode": {
                "type": "string",
                "enum": list(VALID_WIREPROOF_MODES),
                "description": (
                    "Optional formal-invariant gate mode: 'off' (default; no gate), 'lean' (live Lean 4 "
                    "certificate required), or 'mock' (offline mock verifier for harness development only)."
                ),
            },
            "wireproof_bin": {
                "type": "string",
                "description": "Path or name of the wireproof CLI used by the gate (default 'wireproof' on PATH).",
            },
            "wireproof_lean_bin": {
                "type": "string",
                "description": "Optional Lean binary path passed to wireproof as --lean when wireproof_mode='lean'.",
            },
            "max_true_evals": {"type": "integer", "minimum": 1, "description": "Max canonical evaluations budget (default 30)."},
            "max_paid_calls": {"type": "integer", "minimum": 0, "description": "Max paid subagent calls (default 2)."},
            "min_states_for_fidelity": {"type": "integer", "minimum": 3, "description": "Distinct resolved states before validation (default 6)."},
            "tau_min": {"type": "number", "description": "Kendall tau validation threshold (default 0.5)."},
            "alpha": {"type": "number", "description": "Permutation test significance level (default 0.05)."},
            "min_sep": {"type": "number", "description": "Minimum relative separation floor (default 0.01 = 1%)."},
            "worktree_base": {"type": "string", "description": "Optional base directory for slot worktrees."},
            "timeout_seconds": {"type": "integer", "minimum": 10},
            "repeats": {"type": "integer", "minimum": 1, "description": "Benchmark repetitions (baseline/verify default 3, evaluate default 1)."},
            "slot": {"type": "string", "description": "Slot name (for spawn_slot/register_yardstick/record_yardstick_score/evaluate/transfer/combine)."},
            "role": {"type": "string", "description": "Slot role (default 'worker', or 'combiner')."},
            "seed_from_best": {"type": "boolean", "description": "Seed new slot worktree with verified best patch."},
            "name": {"type": "string", "description": "Yardstick name (for register_yardstick)."},
            "target": {"type": "string", "description": "Target code region description (for register_yardstick)."},
            "kind": {"type": "string", "enum": list(VALID_YARDSTICK_KINDS), "description": "Yardstick kind."},
            "command": {"type": "string", "description": "Yardstick command."},
            "script_path": {"type": "string", "description": "Optional yardstick script path to export into .wave-gate/."},
            "amdahl_weight": {"type": "number", "description": "Estimated share w_T in [0, 1] of total score."},
            "c_g_seconds": {"type": "number", "description": "Measured runtime in seconds for one yardstick run."},
            "yardstick_direction": {"type": "string", "enum": ["higher_is_better", "lower_is_better"]},
            "yardstick": {"type": "string", "description": "Yardstick name (for record_yardstick_score/evaluate)."},
            "score": {"type": "number", "description": "Local yardstick score."},
            "passed": {"type": "boolean", "description": "Whether local yardstick correctness passed (default true)."},
            "source_hash": {"type": "string", "description": "Optional explicit source_hash for record_yardstick_score."},
            "yardstick_score": {"type": "number", "description": "Optional companion yardstick score for evaluate."},
            "yardstick_passed": {"type": "boolean", "description": "Whether the companion yardstick correctness check passed (default true)."},
            "note": {"type": "string", "description": "Optional evaluation note."},
            "eval_ids": {"type": "array", "items": {"type": "string"}, "description": "Verified snapshot eval_ids to combine."},
            "summary": {"type": "string", "description": "Wave summary (for advance_wave)."},
            "retire_slots": {"type": "array", "items": {"type": "string"}, "description": "Slots to retire when advancing wave."},
            "auditor_notes": {"type": "string", "description": "Independent Victory Auditor notes."},
            "output_dir": {"type": "string", "description": "Destination dir for export_gate (default <repo>/.wave-gate)."},
            "include_unverified": {"type": "boolean", "description": "Allow exporting baseline-only gate before verify_victory."},
            "ledger_limit": {"type": "integer", "minimum": 1, "maximum": 200},
        },
        "required": ["action"],
    },
}


def flex_wave_tool(args: dict[str, Any], **kwargs: Any) -> str:
    try:
        a = dict(args or {})
        action = str(a.get("action") or "").strip()
        sid = str(kwargs.get("session_id") or "").strip() or current_session_id()
        eng = get_wave_engine()
        cid = str(a.get("campaign_id") or "").strip()

        if action == "list":
            return _ok(campaigns=eng.list_campaigns())

        if action == "init":
            raw_max_paid = a.get("max_paid_calls")
            raw_tau = a.get("tau_min")
            raw_alpha = a.get("alpha")
            raw_sep = a.get("min_sep")
            res = eng.init_campaign(
                campaign_id=cid,
                repo_path=str(a.get("repo_path") or ""),
                metric=str(a.get("metric") or ""),
                test_cmd=str(a.get("test_cmd") or ""),
                bench_cmd=str(a.get("bench_cmd") or ""),
                direction=str(a.get("direction") or "higher_is_better"),
                allowlisted_paths=a.get("allowlisted_paths") or (),
                protected_paths=a.get("protected_paths") or (),
                score_regex=str(a.get("score_regex") or ""),
                score_json_key=str(a.get("score_json_key") or ""),
                baseline_ref=str(a.get("baseline_ref") or "HEAD"),
                integrity_mode=str(a.get("integrity_mode") or "development"),
                execution_backend=str(a.get("execution_backend") or "subagents"),
                wireproof_workflow=str(a.get("wireproof_workflow") or ""),
                wireproof_mode=str(a.get("wireproof_mode") or ""),
                wireproof_bin=str(a.get("wireproof_bin") or "wireproof"),
                wireproof_lean_bin=str(a.get("wireproof_lean_bin") or ""),
                max_true_evals=int(a.get("max_true_evals") or 30),
                max_paid_calls=int(raw_max_paid) if raw_max_paid is not None else 2,
                min_states_for_fidelity=int(a.get("min_states_for_fidelity") or 6),
                tau_min=float(raw_tau) if raw_tau is not None else 0.5,
                alpha=float(raw_alpha) if raw_alpha is not None else 0.05,
                min_sep=float(raw_sep) if raw_sep is not None else 0.01,
                worktree_base=str(a.get("worktree_base") or ""),
                timeout_seconds=int(a.get("timeout_seconds") or 600),
            )
            _policy_guard._broadcast_changed({"event": "wave_init", "campaign_id": cid})
            return _ok(**res)

        if action == "baseline":
            res = eng.run_baseline(cid, repeats=int(a.get("repeats") or 3))
            _policy_guard._broadcast_changed({"event": "wave_baseline", "campaign_id": cid})
            return _ok(**res)

        if action == "spawn_slot":
            res = eng.spawn_slot(
                cid,
                slot_name=str(a.get("slot") or ""),
                role=str(a.get("role") or "worker"),
                seed_from_best=bool(a.get("seed_from_best", False)),
                session_id=sid,
            )
            _policy_guard._broadcast_changed({"event": "wave_slot", "campaign_id": cid, "slot": res["slot"]})
            return _ok(slot=res)

        if action == "register_yardstick":
            res = eng.register_yardstick(
                cid,
                name=str(a.get("name") or ""),
                slot=str(a.get("slot") or ""),
                target=str(a.get("target") or ""),
                command=str(a.get("command") or ""),
                kind=str(a.get("kind") or "reduced_input"),
                amdahl_weight=float(a.get("amdahl_weight") or 0.0),
                c_g_seconds=float(a.get("c_g_seconds") or 0.0),
                yardstick_direction=str(a.get("yardstick_direction") or ""),
                script_path=str(a.get("script_path") or ""),
            )
            _policy_guard._broadcast_changed({"event": "wave_yardstick", "campaign_id": cid})
            return _ok(yardstick=res)

        if action == "record_yardstick_score":
            if a.get("score") is None:
                raise FlexDelegationError("score is required for record_yardstick_score.")
            res = eng.record_yardstick_score(
                cid,
                yardstick=str(a.get("yardstick") or ""),
                score=float(a["score"]),
                passed=bool(a.get("passed", True)),
                slot=str(a.get("slot") or ""),
                source_hash=str(a.get("source_hash") or ""),
            )
            _policy_guard._broadcast_changed({"event": "wave_yardstick_score", "campaign_id": cid})
            return _ok(**res)

        if action == "evaluate":
            res = eng.evaluate_slot(
                cid,
                slot=str(a.get("slot") or ""),
                yardstick=str(a.get("yardstick") or ""),
                yardstick_score=float(a["yardstick_score"]) if a.get("yardstick_score") is not None else None,
                yardstick_passed=bool(a.get("yardstick_passed", True)),
                repeats=int(a.get("repeats") or 1),
                note=str(a.get("note") or ""),
            )
            _policy_guard._broadcast_changed({"event": "wave_evaluate", "campaign_id": cid})
            return _ok(**res)

        if action == "transfer":
            res = eng.transfer_best(cid, target_slot=str(a.get("slot") or ""))
            _policy_guard._broadcast_changed({"event": "wave_transfer", "campaign_id": cid})
            return _ok(**res)

        if action == "combine":
            res = eng.create_combine_slot(
                cid,
                slot_name=str(a.get("slot") or ""),
                eval_ids=a.get("eval_ids") or (),
                session_id=sid,
            )
            _policy_guard._broadcast_changed({"event": "wave_combine", "campaign_id": cid})
            return _ok(**res)

        if action == "advance_wave":
            res = eng.advance_wave(
                cid,
                summary=str(a.get("summary") or ""),
                retire_slots=a.get("retire_slots") or (),
                session_id=sid,
            )
            _policy_guard._broadcast_changed({"event": "wave_advanced", "campaign_id": cid})
            return _ok(**res)

        if action == "verify_victory":
            res = eng.verify_victory(
                cid,
                repeats=int(a.get("repeats") or 3),
                auditor_notes=str(a.get("auditor_notes") or ""),
            )
            _policy_guard._broadcast_changed({"event": "wave_victory", "campaign_id": cid})
            return _ok(audit=res)

        if action == "export_gate":
            res = eng.export_regression_gate(
                cid,
                output_dir=str(a.get("output_dir") or ""),
                include_unverified=bool(a.get("include_unverified", False)),
            )
            _policy_guard._broadcast_changed({"event": "wave_gate_exported", "campaign_id": cid})
            return _ok(**res)

        if action == "verify_ledger":
            return _ok(ledger_integrity=eng.verify_ledger(cid))

        if action == "status":
            return _ok(**eng.status(cid, ledger_limit=int(a.get("ledger_limit") or 20)))

        raise FlexDelegationError(f"Unknown flex_wave action {action!r}.")
    except Exception as exc:
        return _err(exc)


FLEX_SWARM_BOARD_SCHEMA: dict[str, Any] = {
    "name": "flex_swarm_board",
    "description": (
        "Flex Swarm Shared Board: the one static worker-facing tool for swarm members. "
        "Post briefs/updates/questions/diff_ready/verdicts with @name mentions, read "
        "unread posts since your cursor, or fetch swarm status. When called from a bound "
        "swarm member session the sender/reader are forced to that member and the swarm_id "
        "must match its own swarm; @all broadcasts, stall escalations and privileged "
        "verdict routing only exist on flex_swarm. The schema is fixed so "
        "spawned subagents inherit it with zero prompt-cache churn; external harnesses "
        "reach the exact same board through the flex-swarm MCP server or CLI."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["post", "read", "status"],
                "description": "Board operation.",
            },
            "swarm_id": {"type": "string", "description": "Swarm identifier ([a-zA-Z0-9._-])."},
            "sender": {
                "type": "string",
                "description": "post: author @name (normalized). read: only posts from this sender.",
            },
            "kind": {"type": "string", "enum": list(POST_KINDS), "description": "post: post kind."},
            "body": {"type": "string", "description": "post: message body; @name mentions are auto-extracted."},
            "to": {"type": "array", "items": {"type": "string"}, "description": "post: explicit @name mention targets."},
            "refs": {"type": "object", "description": "post: structured refs (files, diff_stat, test_cmd, exit_code, ...)."},
            "reader": {"type": "string", "description": "read: member @name whose last_read_seq cursor drives unread_only/advance_cursor."},
            "since_seq": {"type": "integer", "minimum": 0, "description": "read: return posts with seq > since_seq (default 0)."},
            "mention": {"type": "string", "description": "read: only posts whose to list mentions this @name."},
            "unread_only": {"type": "boolean", "description": "read: only posts past the reader's cursor (default false)."},
            "advance_cursor": {"type": "boolean", "description": "read: advance the reader's cursor to the last returned seq (default true)."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "read: max posts returned (default 200)."},
        },
        "required": ["action", "swarm_id"],
    },
}


def _swarm_board_binding(session_id: str) -> tuple[dict[str, Any], str, str, bool]:
    """Resolve the calling session's swarm child binding.

    Returns ``(binding, swarm_member, swarm_id, allow_privileged)``. Only a bound
    coordinator/monitor child may exercise privileged routing powers; unbound calls
    (standalone use, Desktop, tests) never do — they go through ``flex_swarm`` instead.
    """
    binding = _policy_guard.get_active_child(session_id) if session_id else None
    tags = dict((binding or {}).get("tags") or {})
    member = str(tags.get("swarm_member") or "").strip()
    swarm = str(tags.get("swarm_id") or "").strip()
    role = str(tags.get("role") or "").strip().lower()
    return dict(binding or {}), member, swarm, bool(member) and role in ("coordinator", "monitor")


def flex_swarm_board_tool(args: dict[str, Any], **kwargs: Any) -> str:
    try:
        a = dict(args or {})
        action = str(a.get("action") or "").strip()
        board = get_board_store()
        swarm_id = str(a.get("swarm_id") or "").strip()
        session_id = str(kwargs.get("session_id") or "").strip() or current_session_id()
        _, bound_member, bound_swarm, allow_privileged = _swarm_board_binding(session_id)
        if bound_member:
            # A swarm child is confined to its own swarm and its own identity: no sender,
            # cursor or cross-swarm spoofing can reach the broker guardrails.
            if bound_swarm and swarm_id != bound_swarm:
                raise FlexDelegationError(
                    f"Swarm member {bound_member} belongs to swarm {bound_swarm!r}; it cannot use "
                    f"flex_swarm_board against {swarm_id!r}."
                )
            if action == "post":
                raw_sender = str(a.get("sender") or "").strip()
                if not raw_sender:
                    a["sender"] = bound_member
                else:
                    candidate = raw_sender if raw_sender.startswith("@") else "@" + raw_sender
                    if candidate != bound_member:
                        raise FlexDelegationError(
                            f"Sender spoofing blocked: swarm member {bound_member} cannot post as "
                            f"{candidate!r}. A worker's posts are always attributed to its own member name; "
                            "privileged coordinator/monitor posts go through flex_swarm."
                        )
            elif action == "read":
                raw_reader = str(a.get("reader") or "").strip()
                if not raw_reader:
                    a["reader"] = bound_member
                else:
                    candidate = raw_reader if raw_reader.startswith("@") else "@" + raw_reader
                    if candidate != bound_member:
                        raise FlexDelegationError(
                            f"Cursor spoofing blocked: swarm member {bound_member} cannot read as {candidate!r}."
                        )

        if action == "post":
            post = get_swarm_broker().post(
                swarm_id,
                sender=str(a.get("sender") or ""),
                kind=str(a.get("kind") or ""),
                body=str(a.get("body") or ""),
                to=_as_string_list(a.get("to")),
                refs=a.get("refs") if isinstance(a.get("refs"), dict) else None,
                allow_privileged=allow_privileged,
                trusted_sender=bound_member or None,
            )
            return _ok(post=post)

        if action == "read":
            posts = board.read_posts(
                swarm_id,
                reader=str(a.get("reader") or "").strip() or None,
                since_seq=int(a.get("since_seq") or 0),
                sender=str(a.get("sender") or "").strip() or None,
                mention=str(a.get("mention") or "").strip() or None,
                unread_only=bool(a.get("unread_only", False)),
                advance_cursor=bool(a.get("advance_cursor", True)),
                limit=int(a.get("limit") or 200),
            )
            return _ok(posts=posts, count=len(posts))

        if action == "status":
            return _ok(status=board.board_status(swarm_id))

        raise FlexDelegationError(f"Unknown flex_swarm_board action {action!r}. Use 'post', 'read', or 'status'.")
    except Exception as exc:
        return _err(exc)


FLEX_SWARM_SCHEMA: dict[str, Any] = {
    "name": "flex_swarm",
    "description": (
        "Flex Swarm coordinator control: create a shared-board team, register named workers with "
        "non-overlapping ownership, start it on free routes, post/steer, and pause/resume/stop. "
        "With workspace_mode='worktree' every worker gets an isolated git worktree; 'integrate' merges "
        "approved worker branches into a local swarm/<id> branch (never pushing or touching main), and "
        "'gc' previews/removes finished swarm-* and wave-* worktrees safely. "
        "The broker wakes idle members only on @mention, runs worker↔@verifier fix loops and a "
        "zero-token @monitor stall detector, and escalates to @coordinator when a guardrail trips. "
        "Blocked from swarm workers by their per-member policy jail."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "create",
                    "add_member",
                    "start",
                    "status",
                    "list",
                    "post",
                    "steer",
                    "pause",
                    "resume",
                    "stop",
                    "integrate",
                    "gc",
                    "list_templates",
                    "from_template",
                ],
                "description": "Coordinator operation.",
            },
            "swarm_id": {"type": "string", "description": "Swarm identifier ([a-zA-Z0-9._-])."},
            "name": {"type": "string", "description": "create: human-readable swarm name."},
            "goal": {"type": "string", "description": "create: team goal shared in every member prompt."},
            "repo_path": {"type": "string", "description": "create: absolute path to the shared git repository."},
            "workspace_mode": {
                "type": "string",
                "enum": ["shared", "worktree"],
                "description": (
                    "create: 'shared' jails workers by owned paths in one working tree; 'worktree' gives every "
                    "worker an isolated git worktree + branch and merges approved branches into local swarm/<id>."
                ),
            },
            "config": {
                "type": "object",
                "description": (
                    "create: per-swarm overrides for max_active_workers, max_fix_rounds, "
                    "wake_debounce_seconds, stall_timeout_seconds, default_worker_target, default_verifier_target."
                ),
            },
            "parent_session_id": {"type": "string", "description": "create: coordinator session id (defaults to this session)."},
            "member": {"type": "string", "description": "add_member/steer: @name of the member."},
            "role": {
                "type": "string",
                "enum": ["worker", "verifier"],
                "description": "add_member: member role (coordinator/monitor are created automatically).",
            },
            "owns": {
                "type": "array",
                "items": {"type": "string"},
                "description": "add_member: paths the worker owns (repo-relative globs or exact files).",
            },
            "target": {"type": "string", "description": "add_member: flex-delegation target override (route/profile/alias/model)."},
            "brief": {"type": "string", "description": "add_member: optional private brief stored on the member row."},
            "done_when": {"type": "string", "description": "add_member: completion contract shown in the public brief."},
            "sender": {"type": "string", "description": "post: author @name (defaults to @user)."},
            "kind": {"type": "string", "enum": list(POST_KINDS), "description": "post: post kind (defaults to update)."},
            "body": {"type": "string", "description": "post: message body; @name mentions are auto-extracted."},
            "to": {"type": "array", "items": {"type": "string"}, "description": "post: explicit @name targets."},
            "refs": {"type": "object", "description": "post: structured refs (files, diff_stat, test_cmd, exit_code, ...)."},
            "message": {"type": "string", "description": "steer: private message (never posted to the public board)."},
            "reason": {"type": "string", "description": "stop: reason recorded when stopping active members."},
            "members": {
                "type": "array",
                "items": {"type": "string"},
                "description": "integrate: optional subset of worker @names to merge (default: every worker with a branch).",
            },
            "base_ref": {"type": "string", "description": "integrate: git ref the integration branch resets to (default HEAD)."},
            "force_reset": {
                "type": "boolean",
                "description": (
                    "integrate: when local swarm/<id> holds commits the user added outside the swarm, save them "
                    "as a swarm-backup/<id>-<timestamp> ref before resetting (default false: fail closed)."
                ),
            },
            "apply": {"type": "boolean", "description": "gc: actually remove finished worktrees (default false = dry-run preview)."},
            "force": {"type": "boolean", "description": "gc: also remove dirty/unmerged finished worktrees (never active swarms/waves)."},
            "worktrees_root": {"type": "string", "description": "gc: override the worktrees root (default ~/worktrees)."},
            "template_id": {
                "type": "string",
                "description": "from_template: id of a bundled or user Swarm Template (see list_templates).",
            },
            "target_overrides": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "from_template: per-role target overrides keyed by @handle or bare handle.",
            },
            "owns_overrides": {
                "type": "object",
                "additionalProperties": {"type": "array", "items": {"type": "string"}},
                "description": "from_template: per-role ownership glob overrides keyed by @handle or bare handle.",
            },
            "include_roles": {
                "type": "array",
                "items": {"type": "string"},
                "description": "from_template: optional template roles to add to the default team.",
            },
            "exclude_roles": {
                "type": "array",
                "items": {"type": "string"},
                "description": "from_template: template roles to drop (never every worker).",
            },
            "extra_context": {
                "type": "string",
                "description": "from_template: coordinator context appended to every member brief.",
            },
            "auto_start": {
                "type": "boolean",
                "description": "from_template: also start the swarm immediately (default false: inspect first).",
            },
        },
        "required": ["action"],
    },
}


def flex_swarm_tool(args: dict[str, Any], **kwargs: Any) -> str:
    try:
        a = dict(args or {})
        action = str(a.get("action") or "").strip()
        broker = get_swarm_broker()
        swarm_id = str(a.get("swarm_id") or "").strip()
        sid = str(kwargs.get("session_id") or "").strip() or current_session_id()
        parent_agent = kwargs.get("parent_agent")
        if parent_agent is None:
            from .swarm_broker import _resolve_active_parent_agent

            parent_agent = _resolve_active_parent_agent()

        if action == "create":
            meta = broker.create_swarm(
                swarm_id,
                name=str(a.get("name") or ""),
                goal=str(a.get("goal") or ""),
                repo_path=str(a.get("repo_path") or ""),
                workspace_mode=str(a.get("workspace_mode") or "shared"),
                parent_session_id=str(a.get("parent_session_id") or sid or ""),
                config=a.get("config") if isinstance(a.get("config"), dict) else None,
                parent_agent=parent_agent,
            )
            return _ok(swarm=meta)

        if action == "add_member":
            member = broker.add_member(
                swarm_id,
                str(a.get("member") or ""),
                role=str(a.get("role") or "worker"),
                owns=_as_string_list(a.get("owns")),
                target=a.get("target"),
                brief=str(a.get("brief") or ""),
                done_when=str(a.get("done_when") or ""),
            )
            return _ok(member=member)

        if action == "start":
            return _ok(status=broker.start_swarm(swarm_id, parent_agent=parent_agent))

        if action == "status":
            return _ok(status=broker.get_status(swarm_id))

        if action == "list":
            return _ok(swarms=broker.list_swarms())

        if action == "list_templates":
            return _ok(templates=list_templates())

        if action == "from_template":
            template_id = str(a.get("template_id") or "").strip()
            if not template_id:
                raise FlexDelegationError("template_id is required for from_template.")
            if not swarm_id:
                raise FlexDelegationError("swarm_id is required for from_template.")
            result = instantiate_template(
                broker,
                template_id,
                swarm_id=swarm_id,
                goal=str(a.get("goal") or ""),
                repo_path=str(a.get("repo_path") or ""),
                target_overrides=a.get("target_overrides")
                if isinstance(a.get("target_overrides"), dict)
                else None,
                owns_overrides=a.get("owns_overrides")
                if isinstance(a.get("owns_overrides"), dict)
                else None,
                include_roles=_as_string_list(a.get("include_roles")) or None,
                exclude_roles=_as_string_list(a.get("exclude_roles")) or None,
                extra_context=str(a.get("extra_context") or ""),
                workspace_mode=str(a.get("workspace_mode") or "").strip() or None,
                config_overrides=a.get("config") if isinstance(a.get("config"), dict) else None,
                parent_session_id=str(a.get("parent_session_id") or sid or ""),
            )
            payload = dict(result)
            # auto_start mirrors action="start": bind the coordinator's parent agent on the
            # adapter and capture routing origin before any member is dispatched.
            if bool(a.get("auto_start", False)):
                payload["status"] = broker.start_swarm(swarm_id, parent_agent=parent_agent)
            return _ok(**payload)

        if action == "post":
            post = broker.post(
                swarm_id,
                sender=str(a.get("sender") or "@user"),
                kind=str(a.get("kind") or "update"),
                body=str(a.get("body") or ""),
                to=_as_string_list(a.get("to")),
                refs=a.get("refs") if isinstance(a.get("refs"), dict) else None,
            )
            return _ok(post=post)

        if action == "steer":
            result = broker.steer_member(swarm_id, str(a.get("member") or ""), str(a.get("message") or ""))
            return _ok(swarm_id=swarm_id, member=str(a.get("member") or ""), **result)

        if action == "pause":
            return _ok(swarm=broker.pause_swarm(swarm_id))

        if action == "resume":
            return _ok(swarm=broker.resume_swarm(swarm_id, parent_agent=parent_agent))

        if action == "stop":
            return _ok(swarm=broker.stop_swarm(swarm_id, reason=str(a.get("reason") or "stopped by coordinator")))

        if action == "integrate":
            subset = _as_string_list(a.get("members")) or None
            integration = broker.integrate_swarm(
                swarm_id,
                members=subset,
                base_ref=str(a.get("base_ref") or "HEAD"),
                force_reset=bool(a.get("force_reset", False)),
            )
            _policy_guard._broadcast_changed({"event": "swarm_integrated", "swarm_id": swarm_id})
            return _ok(integration=integration)

        if action == "gc":
            gc = broker.gc_worktrees(
                apply=bool(a.get("apply", False)),
                force=bool(a.get("force", False)),
                worktrees_root=str(a.get("worktrees_root") or "").strip() or None,
            )
            _policy_guard._broadcast_changed({"event": "swarm_gc", "apply": bool(a.get("apply", False))})
            return _ok(gc=gc)

        raise FlexDelegationError(f"Unknown flex_swarm action {action!r}.")
    except Exception as exc:
        return _err(exc)


def register(ctx) -> None:
    # Classify the process before importing anything: our own provider import must not
    # change whether this is a long-lived gateway/server process.
    gateway_process = _is_gateway_process()
    try:
        from .provider import FlexDelegationProvider
    except ModuleNotFoundError as exc:
        if exc.name != "agent.delegation_provider":
            raise
        logger.warning(
            "flex-delegation needs a Hermes core with pluggable delegation providers "
            "(agent.delegation_provider); update Hermes. The plugin is inactive until then."
        )
        return

    ctx.register_delegation_provider(FlexDelegationProvider())

    # Crash recovery: a previous gateway process may have died with members still
    # marked active. Reconcile them to interrupted now; resuming is always an
    # explicit user action, so boot never spawns or burns tokens.
    # Only a long-lived gateway/server process may do this: a short-lived CLI load
    # (hermes chat -q, hermes plugins validate) must never interrupt a live gateway's
    # members. reconcile_startup additionally skips rows whose owner PID is alive.
    if gateway_process:
        try:
            get_swarm_broker().reconcile_startup()
        except Exception as exc:  # pragma: no cover - read-only data dirs must not break startup
            logger.warning("flex-delegation: swarm startup reconciliation skipped (%s)", exc)
    else:
        logger.debug("flex-delegation: swarm startup reconciliation skipped (not a gateway process)")

    ctx.register_tool(
        name=FLEX_DELEGATION_SCHEMA["name"],
        toolset=TOOLSET,
        schema=FLEX_DELEGATION_SCHEMA,
        handler=flex_delegation_tool,
        description=FLEX_DELEGATION_SCHEMA["description"],
        emoji="🔀",
    )
    ctx.register_tool(
        name=FLEX_DECIDE_SCHEMA["name"],
        toolset=TOOLSET,
        schema=FLEX_DECIDE_SCHEMA,
        handler=flex_decide_tool,
        description=FLEX_DECIDE_SCHEMA["description"],
        emoji="🧭",
    )
    ctx.register_tool(
        name=FLEX_WAVE_SCHEMA["name"],
        toolset=TOOLSET,
        schema=FLEX_WAVE_SCHEMA,
        handler=flex_wave_tool,
        description=FLEX_WAVE_SCHEMA["description"],
        emoji="🌊",
    )
    ctx.register_tool(
        name=FLEX_SWARM_BOARD_SCHEMA["name"],
        toolset=TOOLSET,
        schema=FLEX_SWARM_BOARD_SCHEMA,
        handler=flex_swarm_board_tool,
        description=FLEX_SWARM_BOARD_SCHEMA["description"],
        emoji="🗂️",
    )
    ctx.register_tool(
        name=FLEX_SWARM_SCHEMA["name"],
        toolset=TOOLSET,
        schema=FLEX_SWARM_SCHEMA,
        handler=flex_swarm_tool,
        description=FLEX_SWARM_SCHEMA["description"],
        emoji="🐝",
    )

    ctx.register_hook("subagent_start", _policy_guard.on_subagent_start)
    ctx.register_hook("pre_tool_call", _policy_guard.on_pre_tool_call)
    ctx.register_hook("subagent_stop", _policy_guard.on_subagent_stop)
    ctx.register_hook("on_session_finalize", _policy_guard.on_session_cleanup)
    ctx.register_hook("on_session_reset", _policy_guard.on_session_cleanup)

    from . import cli, slash

    ctx.register_command(
        "flex",
        slash.make_handler(ctx),
        description="Inspect/edit flex-delegation routes, defaults, policies, waves, and swarms in-flight",
        args_hint="[status|use|add|rm|policies|reset|enable|import|wave|swarm]",
    )
    # Do NOT register a top-level plugin slash command named "swarm": Hermes plugin
    # commands intercept input before the LLM runs and take priority over skill slash
    # commands, which would shadow `/swarm <task>` (skill invocation) and prevent the
    # coordinator turn from launching. Zero-LLM swarm controls live at `/flex swarm ...`.
    ctx.register_cli_command(
        name="flex",
        help="Flex hybrid delegation: routes, profiles, aliases, policies",
        setup_fn=cli.setup_parser,
        handler_fn=cli.handle,
        description="Manage flex-delegation routes and defaults (`hermes flex status|add|rm|default|enable|import-advanced`).",
    )

    for skill_name, skill_desc in BUNDLED_SKILLS:
        try:
            skill_md = SKILLS_DIR / skill_name / "SKILL.md"
            if skill_md.is_file():
                ctx.register_skill(name=skill_name, path=skill_md, description=skill_desc)
        except Exception as exc:
            logger.warning("flex-delegation: could not register %s skill (%s)", skill_name, exc)


__all__ = [
    "register",
    "flex_delegation_tool",
    "FLEX_DELEGATION_SCHEMA",
    "flex_decide_tool",
    "FLEX_DECIDE_SCHEMA",
    "flex_wave_tool",
    "FLEX_WAVE_SCHEMA",
    "flex_swarm_board_tool",
    "FLEX_SWARM_BOARD_SCHEMA",
    "flex_swarm_tool",
    "FLEX_SWARM_SCHEMA",
]
