"""Hermes core integration tests: DelegationProvider schema extension and hybrid batch routing."""
from __future__ import annotations

import importlib

import pytest


def test_bundled_skills_register_routing_council_wave_and_swarm(hermes_env):
    """The swarm coordinator skill ships alongside the routing, council, and wave skills."""
    _, pkg, _, _ = hermes_env
    try:
        import agent.delegation_provider  # noqa: F401
    except ImportError:
        pytest.skip("Hermes core agent.delegation_provider not importable in this environment")

    class FakeCtx:
        def __init__(self):
            self.skills = {}

        def register_delegation_provider(self, provider):
            self.provider = provider

        def register_tool(self, name, toolset, schema, handler, description, **kwargs):
            pass

        def register_hook(self, name, fn):
            pass

        def register_command(self, name, handler, **kwargs):
            pass

        def register_cli_command(self, name, **kwargs):
            pass

        def register_skill(self, name, path, description):
            self.skills[name] = (path, description)

    ctx = FakeCtx()
    pkg.register(ctx)

    assert {"routing", "council", "wave", "swarm"} <= set(ctx.skills)
    swarm_path, swarm_desc = ctx.skills["swarm"]
    assert swarm_path.is_file()
    assert swarm_path.parent.name == "swarm"
    assert "@verifier" in swarm_desc and "worktree" in swarm_desc
    assert len(swarm_desc) <= 70

    text = swarm_path.read_text(encoding="utf-8")
    assert text.startswith("---\nname: swarm\n")
    # Coordinator discipline the skill must encode.
    for marker in ("✓ Owns", "× Must not touch", "○ Done when", "flex_swarm", "flex_swarm_board"):
        assert marker in text


def test_provider_schema_has_no_dynamic_enum_and_routes_hybrid_batch(hermes_env):
    _, _, store_mod, guard_mod = hermes_env
    try:
        from agent.delegation_provider import DelegationRouteError
        from agent.subagents.routes import _declared_parameters, _route_one
    except ImportError:
        pytest.skip("Hermes core agent.delegation_provider not importable in this environment")

    provider_mod = importlib.import_module("flex_delegation_pkg.provider")
    provider = provider_mod.FlexDelegationProvider()

    cfg = {"backend": "flex", "backends": {"flex": {"default": "profile:deepseek"}}}
    declared = _declared_parameters(provider, cfg)
    assert set(declared) == {"target", "effort", "policy"}
    # Crucial prompt-cache invariant: target and policy must NOT declare a dynamic enum.
    assert "enum" not in declared["target"]
    assert "enum" not in declared["policy"]
    assert "enum" in declared["effort"]

    # Define a live route mid-session; schema bytes do not change, route_task picks it up immediately.
    before_schema = provider.task_parameters(cfg)
    store_mod.get_store().define_route(
        "neon-ro",
        {"kind": "model", "provider": "custom:litellm", "model": "gemini-4-neon", "default_policy": "read-only"},
        scope="session",
    )
    after_schema = provider.task_parameters(cfg)
    assert before_schema == after_schema

    # Task 0: profile route; Task 1: live model route; Task 2: direct catalog target.
    r0 = _route_one(provider, declared, 0, {"goal": "Investigate Jira", "target": "profile:deepseek"}, cfg)
    r1 = _route_one(provider, declared, 1, {"goal": "Critique design", "target": "neon-ro", "effort": "high"}, cfg)
    r2 = _route_one(
        provider,
        declared,
        2,
        {"goal": "Scan logs", "target": "openrouter/glm-5-3", "policy": "no-mcp"},
        cfg,
    )
    assert r0 == {"profile": "deepseek", "label": "profile:deepseek"}
    assert r1 == {
        "provider": "custom:litellm",
        "model": "gemini-4-neon",
        "reasoning_effort": "high",
        "label": "neon-ro",
    }
    assert r2 == {
        "provider": "custom:openrouter",
        "model": "glm-5-3",
        "label": "openrouter/glm-5-3",
    }

    # Unknown target fails closed with DelegationRouteError.
    with pytest.raises(DelegationRouteError, match="Unknown delegation target"):
        _route_one(provider, declared, 3, {"goal": "Bad task", "target": "nope"}, cfg)

    # Pending queue captured policies for tasks 0, 1, 2 in order.
    p0 = guard_mod.pop_pending("Investigate Jira")
    p1 = guard_mod.pop_pending("Critique design")
    p2 = guard_mod.pop_pending("Scan logs")
    assert p0["policy_name"] == "full"
    assert p1["policy_name"] == "read-only"
    assert p2["policy_name"] == "no-mcp"
