"""Unit and behavior tests for flex-delegation store, provider, policy guard, tool, /flex, and CLI."""
from __future__ import annotations

import argparse
import importlib
import json

import pytest


def test_hybrid_resolution_order_and_catalog_validation(hermes_env):
    _, _, store_mod, _ = hermes_env
    s = store_mod.get_store()

    # 1. Profile target (explicit and bare)
    r_prof = s.resolve_target("profile:deepseek")
    assert r_prof["kind"] == "profile"
    assert r_prof["route"] == {"profile": "deepseek", "label": "profile:deepseek"}

    r_bare_prof = s.resolve_target("coder")
    assert r_bare_prof["kind"] == "profile"
    assert r_bare_prof["route"]["profile"] == "coder"

    # 2. Alias target (explicit and bare)
    r_alias = s.resolve_target("glm", effort="high")
    assert r_alias["kind"] == "model"
    assert r_alias["route"]["provider"] == "custom:openrouter"
    assert r_alias["route"]["model"] == "glm-5-3"
    assert r_alias["route"]["reasoning_effort"] == "high"
    assert r_alias["cost_tier"] == "paid"

    # 3. Direct validated catalog target (including model IDs containing '/')
    r_direct = s.resolve_target("litellm/gemini-4-neon", policy="read-only")
    assert r_direct["kind"] == "model"
    assert r_direct["route"] == {
        "provider": "custom:litellm",
        "model": "gemini-4-neon",
        "label": "litellm/gemini-4-neon",
    }
    assert r_direct["cost_tier"] in ("paid", "unknown")
    assert r_direct["policy_name"] == "read-only"

    r_direct_slash = s.resolve_target("openrouter/glm-5-3")
    assert r_direct_slash["route"]["provider"] == "custom:openrouter"
    assert r_direct_slash["route"]["model"] == "glm-5-3"
    assert r_direct_slash["cost_tier"] == "paid"

    # 4. Fail-closed on unknown provider / model / target
    with pytest.raises(store_mod.FlexDelegationError, match="Unknown provider"):
        s.resolve_target("made-up-provider/gpt-99")
    with pytest.raises(store_mod.FlexDelegationError, match="not listed under provider"):
        s.resolve_target("litellm/nonexistent-model")
    with pytest.raises(store_mod.FlexDelegationError, match="Unknown delegation target"):
        s.resolve_target("does-not-exist")

    # 5. Effort on profile route fails closed
    with pytest.raises(store_mod.FlexDelegationError, match="profile route"):
        s.resolve_target("profile:deepseek", effort="high")


def test_session_overrides_isolated_and_precedence(hermes_env):
    _, _, store_mod, _ = hermes_env
    s = store_mod.get_store()

    s.define_route(
        "neon",
        {"kind": "model", "provider": "custom:litellm", "model": "gemini-4-neon", "default_policy": "read-only"},
        scope="persistent",
    )
    # Session A overrides `neon` with effort=high; Session B sees persistent version.
    s.define_route(
        "neon",
        {"kind": "model", "provider": "custom:litellm", "model": "gemini-4-argon", "reasoning_effort": "high"},
        scope="session",
        session_id="sess-A",
    )
    a = s.resolve_target("neon", session_id="sess-A")
    b = s.resolve_target("neon", session_id="sess-B")
    assert a["route"]["model"] == "gemini-4-argon"
    assert a["route"]["reasoning_effort"] == "high"
    assert b["route"]["model"] == "gemini-4-neon"
    assert b["policy_name"] == "read-only"

    # Clearing session A falls back to persistent.
    assert s.clear_session("sess-A") is True
    assert s.resolve_target("neon", session_id="sess-A")["route"]["model"] == "gemini-4-neon"


def test_policy_guard_fifo_duplicate_goals_and_blocking(hermes_env):
    _, _, store_mod, guard_mod = hermes_env
    s = store_mod.get_store()

    # Two parallel tasks with the EXACT same goal, different policies.
    r0 = s.resolve_target("glm", policy="read-only")
    r1 = s.resolve_target("glm", policy="code-only")
    guard_mod.enqueue_pending("Inspect repo", r0)
    guard_mod.enqueue_pending("Inspect repo", r1)

    guard_mod.on_subagent_start(
        parent_session_id="p1", child_session_id="c0", child_subagent_id="sa0", child_goal="Inspect repo"
    )
    guard_mod.on_subagent_start(
        parent_session_id="p1", child_session_id="c1", child_subagent_id="sa1", child_goal="Inspect repo"
    )

    # c0 has read-only: blocks write_file, terminal, and write MCP; allows read_file and read MCP.
    assert guard_mod.on_pre_tool_call(session_id="c0", tool_name="read_file") is None
    assert guard_mod.on_pre_tool_call(session_id="c0", tool_name="mcp__github__list_issues") is None
    blk_w = guard_mod.on_pre_tool_call(session_id="c0", tool_name="write_file")
    assert blk_w and blk_w["action"] == "block" and "read-only" in blk_w["message"]
    blk_mcp = guard_mod.on_pre_tool_call(session_id="c0", tool_name="mcp__github__create_pull_request")
    assert blk_mcp and blk_mcp["action"] == "block"

    # c1 has code-only (allow mode): allows write_file + terminal; blocks web_search + MCP.
    assert guard_mod.on_pre_tool_call(session_id="c1", tool_name="write_file") is None
    assert guard_mod.on_pre_tool_call(session_id="c1", tool_name="terminal") is None
    blk_web = guard_mod.on_pre_tool_call(session_id="c1", tool_name="web_search")
    assert blk_web and blk_web["action"] == "block" and "code-only" in blk_web["message"]

    # Unrelated parent session is untouched.
    assert guard_mod.on_pre_tool_call(session_id="p1", tool_name="write_file") is None

    # Stop cleans up active child bindings and appends to ledger (including policy='full' children).
    guard_mod.on_subagent_stop(parent_session_id="p1", child_session_id="c0", child_subagent_id="sa0", status="completed", duration_ms=1234)
    assert guard_mod.active_policy_for("c0") is None
    assert guard_mod.on_pre_tool_call(session_id="c0", tool_name="write_file") is None

    # A policy='full' child is bound to block accidental nested delegation, while allowing normal tools and logging stop rows.
    r_full = s.resolve_target("profile:deepseek")
    guard_mod.enqueue_pending("Full policy check", r_full)
    guard_mod.on_subagent_start(parent_session_id="p1", child_session_id="c_full", child_subagent_id="sa_full", child_goal="Full policy check")
    assert guard_mod.active_policy_for("c_full")["policy_name"] == "full"
    assert guard_mod.on_pre_tool_call(session_id="c_full", tool_name="write_file") is None
    blk_nest = guard_mod.on_pre_tool_call(session_id="c_full", tool_name="delegate_task", args={"tasks": [{"goal": "sub", "target": "glm"}]})
    assert blk_nest and blk_nest["action"] == "block" and "nested delegate_task is disabled" in blk_nest["message"]
    guard_mod.on_subagent_stop(parent_session_id="p1", child_session_id="c_full", status="completed", duration_ms=500)
    assert guard_mod.active_policy_for("c_full") is None

    ledger = s.read_ledger(limit=10)
    assert len(ledger) == 5  # 3 starts + 2 stops
    assert ledger[0]["event"] == "stop" and ledger[0]["label"] == "profile:deepseek" and ledger[0]["duration_ms"] == 500
    assert ledger[2]["event"] == "stop" and ledger[2]["duration_ms"] == 1234


def test_free_orchestrator_nesting_gate_and_presets(hermes_env):
    home, _, store_mod, guard_mod = hermes_env
    # Give reviewer profile a paid model in config.yaml so profile cost inference distinguishes free vs paid.
    (home / "profiles" / "reviewer" / "config.yaml").write_text(
        "model:\n  default: gpt-6.2-sol\n  provider: custom:openai-proxy\n", encoding="utf-8"
    )
    (home / "profiles" / "deepseek" / "config.yaml").write_text(
        "model:\n  default: qwen3-coder\n  provider: ollama\n", encoding="utf-8"
    )
    s = store_mod.get_store()
    seeded = s.seed_presets(overwrite=False)
    assert "fast-worker" in seeded["added"]
    assert "astra-reviewer" in seeded["added"]
    assert "code-worker" in seeded["added"]
    assert s.resolve_target("fast-worker")["route"]["reasoning_effort"] == "low"
    assert s.resolve_target("astra-reviewer")["policy_name"] == "read-only"
    assert s.resolve_target("profile:deepseek")["cost_tier"] == "free"
    assert s.resolve_target("profile:reviewer")["cost_tier"] == "paid"

    # Spawn a depth-1 free-orchestrator child.
    r_orch = s.resolve_target("local-worker", policy="free-orchestrator")
    guard_mod.enqueue_pending("Orchestrate audit", r_orch)
    guard_mod.on_subagent_start(
        parent_session_id="p1", child_session_id="c_orch", child_subagent_id="sa_orch", child_goal="Orchestrate audit"
    )

    # Free nested spawns allowed (routes, free profile, free alias, free direct catalog).
    assert (
        guard_mod.on_pre_tool_call(
            session_id="c_orch",
            tool_name="delegate_task",
            args={
                "tasks": [
                    {"goal": "Review diff", "target": "local-worker"},
                    {"goal": "Check tests", "target": "profile:deepseek"},
                ]
            },
        )
        is None
    )
    # Control actions (list/steer/stop) allowed.
    assert guard_mod.on_pre_tool_call(session_id="c_orch", tool_name="delegate_task", args={"action": "list"}) is None

    # Paid nested targets MUST be blocked (paid preset, paid profile, paid direct model).
    for bad_target in ("sonnet-worker", "deep-architect", "profile:reviewer", "litellm/gemini-4-neon"):
        blk = guard_mod.on_pre_tool_call(
            session_id="c_orch",
            tool_name="delegate_task",
            args={"tasks": [{"goal": "Expensive task", "target": bad_target}]},
        )
        assert blk and blk["action"] == "block" and "FREE targets" in blk["message"], f"expected block for {bad_target}"

    # Nested free-orchestrator policy is blocked (grandchildren stay leaf).
    blk_re = guard_mod.on_pre_tool_call(
        session_id="c_orch",
        tool_name="delegate_task",
        args={"tasks": [{"goal": "Recurse", "target": "deepseek-v4.1-flash-worker", "policy": "free-orchestrator"}]},
    )
    assert blk_re and blk_re["action"] == "block" and "leaf workers" in blk_re["message"]


def test_agent_tool_and_slash_command_and_cli(hermes_env, capsys):
    _, pkg, store_mod, _ = hermes_env
    slash_mod = importlib.import_module("flex_delegation_pkg.slash")
    cli_mod = importlib.import_module("flex_delegation_pkg.cli")

    # Agent tool define_route (session-scoped) + list + define_policy + set_default + reset
    res = json.loads(
        pkg.flex_delegation_tool(
            {
                "action": "define_route",
                "name": "neon-ro",
                "provider": "litellm",
                "model": "gemini-4-neon",
                "default_policy": "read-only",
                "description": "Read-only Neon",
            },
            session_id="chat-1",
        )
    )
    assert res["ok"] is True
    assert res["route"]["provider"] == "custom:litellm"
    assert res["route"]["cost_tier"] in ("paid", "unknown")

    listed = json.loads(pkg.flex_delegation_tool({"action": "list"}, session_id="chat-1"))
    assert listed["ok"] is True
    assert "neon-ro" in listed["routes"]
    assert listed["session_override_count"] == 1

    # Custom allow-list policy
    pol = json.loads(
        pkg.flex_delegation_tool(
            {
                "action": "define_policy",
                "name": "docs-only",
                "mode": "allow",
                "allow_tools": ["read_file"],
                "allow_prefixes": ["mcp__docs__"],
            },
            session_id="chat-1",
        )
    )
    assert pol["ok"] is True
    assert "docs-only" in store_mod.get_store().all_policies(session_id="chat-1")

    # /flex slash command
    out_add = slash_mod.handle("add quick openrouter/glm-5-3 --effort low --policy no-mcp --persist", session_key="chat-1")
    assert "Defined route `quick`" in out_add
    out_use = slash_mod.handle("use route:quick", session_key="chat-1")
    assert "zero cache break" in out_use
    out_status = slash_mod.handle("status", session_key="chat-1")
    assert "`quick`" in out_status and "`deepseek`" in out_status

    # /flex enable calls ctx.delegation_backends
    calls = []

    class FakeApi:
        def set_global_backend(self, name, *, session_key="", apply_now=False):
            calls.append((name, session_key, apply_now))

    out_en = slash_mod.handle("enable --now", session_key="chat-1", api=FakeApi())
    assert "tool rebuild" in out_en
    assert calls == [("flex", "chat-1", True)]

    # CLI import-advanced + status --json
    parser = argparse.ArgumentParser()
    cli_mod.setup_parser(parser)
    rc = cli_mod.handle(parser.parse_args(["import-advanced"]))
    assert rc == 0
    imported = json.loads(capsys.readouterr().out)
    assert "fast" in imported["imported_routes"]
    assert imported["default_target"] == "profile:deepseek"

    rc2 = cli_mod.handle(parser.parse_args(["status", "--json"]))
    assert rc2 == 0
    snap = json.loads(capsys.readouterr().out)
    assert "fast" in snap["routes"] and "quick" in snap["routes"]


def test_named_profile_discovers_sibling_and_default_profiles(hermes_env, monkeypatch):
    home, _, store_mod, _ = hermes_env
    tm_home = home / "profiles" / "ticket-master"
    tm_home.mkdir(parents=True)
    (tm_home / "config.yaml").write_text(
        "delegation:\n  backend: flex\n  backends:\n    profile_routes:\n      default: deepseek\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(tm_home))
    tm_store = store_mod.FlexStore(
        data_dir=tm_home / "plugin-data" / "flex-delegation",
        config_path=tm_home / "config.yaml",
    )
    store_mod._CATALOG_CACHE._key = None
    snap = tm_store.snapshot()
    assert "default" in snap["profiles"]
    assert "deepseek" in snap["profiles"]
    assert "coder" in snap["profiles"]

    r_def = tm_store.resolve_target("profile:default")
    assert r_def["kind"] == "profile" and r_def["route"]["profile"] == "default"
    r_sib = tm_store.resolve_target("profile:deepseek")
    assert r_sib["kind"] == "profile" and r_sib["route"]["profile"] == "deepseek"


def test_deleted_profile_in_stale_config_is_not_discovered(tmp_path, hermes_env):
    _, _, store_mod, _ = hermes_env
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    (hermes_home / "profiles" / "deepseek").mkdir(parents=True)
    (hermes_home / "profiles" / "deepseek" / "config.yaml").write_text("model: {provider: custom:openrouter}\n")
    # Stale profile_routes entry references a deleted profile ("ghost") with no config.yaml on disk
    (hermes_home / "config.yaml").write_text(
        "delegation:\n"
        "  backends:\n"
        "    profile_routes:\n"
        "      profiles:\n"
        "        - name: deepseek\n"
        "          description: live deepseek\n"
        "        - name: ghost\n"
        "          description: deleted profile\n"
    )
    s = store_mod.FlexStore(data_dir=tmp_path / "data", config_path=hermes_home / "config.yaml")
    snap = s.snapshot()
    assert "deepseek" in snap["profiles"]
    assert snap["profiles"]["deepseek"]["description"] == "live deepseek"
    assert "ghost" not in snap["profiles"]


def test_free_cost_tier_and_presets_present(hermes_env):
    _, _, store_mod, _ = hermes_env
    assert store_mod.infer_cost_tier("local", "qwen3-coder") == "free"
    assert store_mod.infer_cost_tier("ollama", "qwen3-coder") == "free"
    assert store_mod.infer_cost_tier("ollama", "qwen3") == "free"
    assert store_mod.infer_cost_tier("ollama-cloud", "qwen3") == "unknown"
    assert store_mod.RECOMMENDED_PRESETS["local-worker"]["cost_tier"] == "free"
    assert store_mod.RECOMMENDED_PRESETS["fast-worker"]["cost_tier"] in ("free", "paid")
