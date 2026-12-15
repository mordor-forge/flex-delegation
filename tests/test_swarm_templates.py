"""Tests for the Swarm Template (Blueprint) engine and bundled templates.

Covers template validation, bundled/user/extra-dir overlay resolution, and
instantiation against a real ``SwarmBroker`` + Shared Board with a no-op
harness adapter (no Hermes runtime, no subprocesses).
"""
from __future__ import annotations

import copy
import importlib
import json
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- helpers


def _role(name: str, role: str = "worker", **overrides):
    item = {
        "name": name,
        "role": role,
        "default_target": "deepseek-v4.1-flash-worker" if role == "worker" else "free-reviewer",
        "description": f"{name} description",
        "owns": [],
        "skills": [],
        "infra_watch": [],
        "brief": f"{name} brief",
        "done_when": f"{name} done",
    }
    item.update(overrides)
    return item


def _raw_template(**overrides):
    raw = {
        "id": "sample-team",
        "name": "Sample Team",
        "description": "A sample swarm template.",
        "workspace_mode": "shared",
        "default_config": {"max_active_workers": 2, "wake_debounce_seconds": 0},
        "coordinator_workflow": "Classify, route, verify.",
        "roles": [
            _role("worker-one"),
            _role("@verifier", "verifier"),
        ],
    }
    raw.update(overrides)
    return raw


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _member(result, handle: str):
    return next(member for member in result["members"] if member["name"] == handle)


class _NoopAdapter:
    """The broker never dispatches during template instantiation; keep teardown cheap."""

    def spawn_member(self, swarm, member, prompt, policy_name, target):
        return {"status": "dispatched", "subagent_id": ""}

    def wake_member(self, swarm, member, delta_posts, prompt):
        return {"status": "dispatched", "subagent_id": ""}

    def steer_member(self, swarm, member, message):
        return {"delivered": True, "mode": "steer"}

    def stop_member(self, swarm, member, reason):
        return True

    def resume_member(self, swarm, member, delta_posts, prompt):
        return {"status": "dispatched", "subagent_id": ""}


# --------------------------------------------------------------------------- fixtures


@pytest.fixture()
def templates_mod(hermes_env):
    return importlib.import_module("flex_delegation_pkg.swarm_templates")


@pytest.fixture()
def broker(hermes_env):
    broker_mod = importlib.import_module("flex_delegation_pkg.swarm_broker")
    instance = broker_mod.SwarmBroker(
        board=broker_mod.get_board_store(),
        adapter=_NoopAdapter(),
        coordinator_wake_callback=lambda *args: None,
    )
    yield instance
    instance.shutdown()


# --------------------------------------------------------------------------- bundled templates


def test_bundled_templates_load_validate_and_are_listed(templates_mod):
    store_mod = importlib.import_module("flex_delegation_pkg.store")
    known_presets = set(store_mod.RECOMMENDED_PRESETS)

    expected_ids = {
        "context-diet",
        "security-review",
        "deep-bug-hunt",
    }
    listed = {template["id"]: template for template in templates_mod.list_templates()}

    assert expected_ids <= set(listed)
    for template_id in sorted(expected_ids):
        template = templates_mod.get_template(template_id)
        assert template["origin"] == "bundled"
        assert template["id"] == template_id
        assert template["workspace_mode"] in ("shared", "worktree")
        assert template["name"].strip()
        assert template["coordinator_workflow"].strip()
        roles = template["roles"]
        handles = [role["name"] for role in roles]
        assert len(handles) == len(set(handles))
        assert all(handle.startswith("@") for handle in handles)
        # The engine's core invariant: at least one non-optional worker.
        assert any(role["role"] == "worker" and not role["optional"] for role in roles)
        assert any(role["role"] == "verifier" for role in roles)
        for role in roles:
            assert role["default_target"].strip()
            assert role["default_target"] in known_presets, (
                f"{template_id} {role['name']} references unknown preset {role['default_target']!r}"
            )
            assert role["name"] not in ("@coordinator", "@monitor", "@user")

def test_user_templates_dir_honors_hermes_home(templates_mod, hermes_env):
    home = hermes_env[0]
    assert templates_mod.user_templates_dir() == home / "flex-delegation" / "templates"


def test_user_templates_override_bundled_and_add_custom_templates(templates_mod, hermes_env):
    home = hermes_env[0]
    tdir = templates_mod.user_templates_dir()
    tdir.mkdir(parents=True)
    _write_json(
        tdir / "ticket-master.json",
        _raw_template(id="deep-bug-hunt", name="Local Ticket Master", description="local override"),
    )
    _write_json(tdir / "audit-team.json", _raw_template(id="audit-team", name="Audit Team"))

    listed = {template["id"]: template for template in templates_mod.list_templates()}
    assert listed["deep-bug-hunt"]["origin"] == "user"
    assert listed["deep-bug-hunt"]["name"] == "Local Ticket Master"
    assert listed["deep-bug-hunt"]["source"] == str(tdir / "ticket-master.json")
    assert listed["audit-team"]["origin"] == "user"
    assert listed["context-diet"]["origin"] == "bundled"

    assert templates_mod.get_template("deep-bug-hunt")["name"] == "Local Ticket Master"
    assert templates_mod.get_template("audit-team")["name"] == "Audit Team"


def test_extra_dirs_override_bundled_and_user_templates(templates_mod, hermes_env):
    home = hermes_env[0]
    extra_one = home / "extra-one"
    extra_two = home / "extra-two"
    _write_json(extra_one / "ticket-master.json", _raw_template(id="deep-bug-hunt", name="Extra One"))
    _write_json(extra_two / "ticket-master.json", _raw_template(id="deep-bug-hunt", name="Extra Two"))

    got = templates_mod.get_template("deep-bug-hunt", extra_dirs=[extra_one, extra_two])
    assert got["name"] == "Extra Two"
    assert got["origin"] == "user"

    listed = {template["id"]: template for template in templates_mod.list_templates(extra_dirs=[extra_one])}
    assert listed["deep-bug-hunt"]["name"] == "Extra One"


def test_broken_user_template_is_skipped_and_does_not_hide_the_bundled_one(
    templates_mod, hermes_env
):
    tdir = templates_mod.user_templates_dir()
    tdir.mkdir(parents=True)
    (tdir / "deep-bug-hunt.yaml").write_text(
        "id: ticket-master\nname: Broken\nroles: []\n", encoding="utf-8"
    )

    assert templates_mod.get_template("deep-bug-hunt")["origin"] == "bundled"
    listed = {template["id"] for template in templates_mod.list_templates()}
    assert "context-diet" in listed


# --------------------------------------------------------------------------- validation


def test_validate_template_applies_documented_defaults(templates_mod):
    raw = _raw_template()
    del raw["workspace_mode"]
    del raw["description"]
    for role in raw["roles"]:
        for key in ("optional", "owns", "skills", "infra_watch", "brief", "done_when"):
            role.pop(key, None)

    result = templates_mod.validate_template(raw, source="unit")
    assert result["workspace_mode"] == "shared"
    assert result["description"] == ""
    assert result["roles"][0]["optional"] is False
    assert result["roles"][0]["owns"] == []
    assert result["roles"][0]["skills"] == []
    assert result["roles"][0]["infra_watch"] == []
    assert result["roles"][0]["policy"] is None


def test_validation_rejects_bad_template_id(templates_mod):
    with pytest.raises(templates_mod.TemplateError, match="Invalid template id"):
        templates_mod.validate_template(_raw_template(id="bad id!"), source="unit")


@pytest.mark.parametrize("bad_id", [None, "", "has/slash", "spaces here"])
def test_validation_rejects_missing_or_invalid_ids(templates_mod, bad_id):
    raw = _raw_template()
    if bad_id is None:
        del raw["id"]
    else:
        raw["id"] = bad_id
    with pytest.raises(templates_mod.TemplateError, match="template id"):
        templates_mod.validate_template(raw, source="unit")


def test_validation_rejects_duplicate_role_handles_after_normalization(templates_mod):
    raw = _raw_template()
    duplicate = copy.deepcopy(raw["roles"][0])
    duplicate["name"] = "@worker-one"  # same handle as "worker-one"
    raw["roles"].append(duplicate)
    with pytest.raises(templates_mod.TemplateError, match="Duplicate role handle '@worker-one'"):
        templates_mod.validate_template(raw, source="unit")


@pytest.mark.parametrize("handle", ["@coordinator", "coordinator", "@monitor", "monitor", "@user"])
def test_validation_rejects_reserved_role_handles(templates_mod, handle):
    raw = _raw_template()
    raw["roles"][0]["name"] = handle
    with pytest.raises(templates_mod.TemplateError, match="reserved"):
        templates_mod.validate_template(raw, source="unit")


def test_validation_rejects_a_template_with_no_required_worker(templates_mod):
    raw = _raw_template(
        roles=[
            _role("sometimes-worker", optional=True),
            _role("@verifier", "verifier"),
        ]
    )
    with pytest.raises(templates_mod.TemplateError, match="non-optional worker"):
        templates_mod.validate_template(raw, source="unit")


def test_validation_rejects_a_verifier_only_template(templates_mod):
    raw = _raw_template(roles=[_role("@verifier", "verifier")])
    with pytest.raises(templates_mod.TemplateError, match="non-optional worker"):
        templates_mod.validate_template(raw, source="unit")


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda raw: raw.update(workspace_mode="vagrant"), "workspace_mode"),
        (lambda raw: raw.update(default_config=["not", "a", "dict"]), "default_config"),
        (lambda raw: raw.update(roles=[]), "non-empty list"),
        (lambda raw: raw.update(roles="worker-one"), "non-empty list"),
        (lambda raw: raw["roles"][0].update(role="manager"), "worker' or 'verifier"),
        (lambda raw: raw["roles"][0].update(default_target=""), "default_target"),
        (lambda raw: raw["roles"][0].update(optional="yes"), "optional must be a boolean"),
        (lambda raw: raw["roles"][0].update(owns="src"), "owns must be a list"),
        (lambda raw: raw["roles"][0].update(skills=[1]), "skills must contain only strings"),
        (lambda raw: raw["roles"][0].update(policy="bad policy!"), "policy"),
        (lambda raw: raw["roles"][0].update(name="@bad handle!"), "Invalid"),
    ],
)
def test_validation_rejects_malformed_fields(templates_mod, mutate, message):
    raw = _raw_template()
    mutate(raw)
    with pytest.raises(templates_mod.TemplateError, match=message):
        templates_mod.validate_template(raw, source="unit")


# --------------------------------------------------------------------------- instantiation


def test_instantiate_creates_swarm_and_members_with_target_overrides(templates_mod, broker):
    result = templates_mod.instantiate_template(
        broker,
        "deep-bug-hunt",
        swarm_id="dbh-1",
        goal="Track down flaky test",
        repo_path=str(PLUGIN_ROOT),
        workspace_mode="shared",
        target_overrides={
            "log-trace-analyst": "hydrogen-worker",
            "@repro-builder": "code-worker",
        },
        extra_context="Focus on the race condition in worker startup.",
        config_overrides={"max_active_workers": 2},
        parent_session_id="sess-42",
    )

    assert result["template_id"] == "deep-bug-hunt"
    swarm = result["swarm"]
    assert swarm["swarm_id"] == "dbh-1"
    assert swarm["goal"] == "Track down flaky test"
    assert swarm["repo_path"] == str(PLUGIN_ROOT)
    assert swarm["workspace_mode"] == "shared"
    assert swarm["parent_session_id"] == "sess-42"
    assert swarm["config"]["max_active_workers"] == 2

    handles = {member["name"] for member in result["members"]}
    assert handles == {
        "@repro-builder",
        "@hypothesis-challenger",
        "@log-trace-analyst",
        "@verifier",
    }
    assert result["skipped_optional_roles"] == []

    # External-state read-back: the persisted board members carry the overrides.
    log_member = broker.board.get_member("dbh-1", "@log-trace-analyst")
    assert log_member["target"] == "hydrogen-worker"
    assert log_member["role"] == "worker"
    repro_member = broker.board.get_member("dbh-1", "@repro-builder")
    assert repro_member["target"] == "code-worker"

    brief = _member(result, "@repro-builder")["brief"]
    assert "You are @repro-builder, worker" in brief
    assert "Target route: `code-worker`." in brief
    assert "Additional context from the coordinator:" in brief
    assert "Focus on the race condition in worker startup." in brief

    verifier_brief = _member(result, "@verifier")["brief"]
    assert "Policy hint: `read-only`." in verifier_brief
    assert "You are @verifier, verifier" in verifier_brief

    assert result["coordinator_workflow"]


def test_include_roles_enables_optional_role(templates_mod, broker):
    result = templates_mod.instantiate_template(
        broker,
        "security-review",
        swarm_id="sr-with-repro",
        repo_path=str(PLUGIN_ROOT),
        include_roles=["reproducer"],
    )
    handles = {member["name"] for member in result["members"]}
    assert "@reproducer" in handles
    assert result["skipped_optional_roles"] == []
    assert result["target_map"]["@reproducer"] == "code-worker"
    assert broker.board.get_member("sr-with-repro", "@reproducer")["status"] == "waiting"


def test_exclude_roles_drops_specialists(templates_mod, broker):
    result = templates_mod.instantiate_template(
        broker,
        "deep-bug-hunt",
        swarm_id="dbh-exclude-1",
        repo_path=str(PLUGIN_ROOT),
        workspace_mode="shared",
        exclude_roles=["@log-trace-analyst", "@hypothesis-challenger"],
    )

    handles = {member["name"] for member in result["members"]}
    assert "@log-trace-analyst" not in handles
    assert "@log-trace-analyst" not in result["target_map"]
    assert handles == {"@repro-builder", "@verifier"}


def test_exclude_roles_refuses_to_remove_every_worker(templates_mod, broker):
    with pytest.raises(templates_mod.TemplateError, match="every worker"):
        templates_mod.instantiate_template(
            broker,
            "deep-bug-hunt",
            swarm_id="dbh-exclude-all-1",
            repo_path=str(PLUGIN_ROOT),
            exclude_roles=[
                "@repro-builder",
                "@hypothesis-challenger",
                "@log-trace-analyst",
            ],
        )


def test_unknown_template_raises_a_clear_error(templates_mod, broker):
    with pytest.raises(templates_mod.TemplateError, match="Unknown swarm template"):
        templates_mod.get_template("does-not-exist")
    with pytest.raises(templates_mod.TemplateError, match="Unknown swarm template"):
        templates_mod.instantiate_template(broker, "does-not-exist", swarm_id="tm-missing-1")


def test_rejects_unknown_target_override_and_include_exclude_roles(templates_mod, broker):
    with pytest.raises(templates_mod.TemplateError, match="Unknown role '@nobody'"):
        templates_mod.instantiate_template(
            broker,
            "deep-bug-hunt",
            swarm_id="tm-bad-override-1",
            target_overrides={"nobody": "glm-5.3-worker"},
        )
    with pytest.raises(templates_mod.TemplateError, match="Unknown role '@nobody'"):
        templates_mod.instantiate_template(
            broker,
            "deep-bug-hunt",
            swarm_id="tm-bad-include-1",
            include_roles=["nobody"],
        )
    with pytest.raises(templates_mod.TemplateError, match="Unknown role '@nobody'"):
        templates_mod.instantiate_template(
            broker,
            "deep-bug-hunt",
            swarm_id="tm-bad-exclude-1",
            exclude_roles=["nobody"],
        )


def test_rejects_empty_target_override_and_bad_workspace_mode(templates_mod, broker):
    with pytest.raises(templates_mod.TemplateError, match="non-empty target"):
        templates_mod.instantiate_template(
            broker,
            "deep-bug-hunt",
            swarm_id="tm-empty-target-1",
            target_overrides={"@repro-builder": "   "},
        )
    with pytest.raises(templates_mod.TemplateError, match="workspace_mode"):
        templates_mod.instantiate_template(
            broker,
            "deep-bug-hunt",
            swarm_id="tm-bad-workspace-1",
            workspace_mode="vagrant",
        )


def test_instantiate_custom_user_template_with_json_and_policy_hint(
    templates_mod, broker, hermes_env
):
    home = hermes_env[0]
    tdir = templates_mod.user_templates_dir()
    custom = _raw_template(
        id="audit-team",
        name="Audit Team",
        roles=[
            _role("auditor", skills=["code-review"], owns=["reports/"]),
            _role("@verifier", "verifier", policy="read-only"),
        ],
    )
    _write_json(tdir / "audit-team.json", custom)

    result = templates_mod.instantiate_template(
        broker,
        "audit-team",
        swarm_id="audit-1",
        target_overrides={"auditor": "glm-5.3-worker"},
    )

    assert result["swarm"]["swarm_id"] == "audit-1"
    assert result["swarm"]["name"] == "Audit Team"
    assert result["target_map"] == {
        "@auditor": "glm-5.3-worker",
        "@verifier": "free-reviewer",
    }
    assert result["skipped_optional_roles"] == []
    assert _member(result, "@auditor")["owns"] == ["reports/"]
    assert "Policy hint: `read-only`." in _member(result, "@verifier")["brief"]
    assert broker.board.get_member("audit-1", "@auditor")["target"] == "glm-5.3-worker"

def _provision(broker, result: dict, handle: str) -> dict:
    broker_mod = importlib.import_module("flex_delegation_pkg.swarm_broker")
    adapter = broker_mod.HermesHarnessAdapter(board=broker.board)
    safe = handle.lstrip("@")
    return adapter.provision_member_policy(
        result["swarm"], _member(result, handle), f"test-{result['swarm']['swarm_id']}-{safe}"
    )


def test_context_diet_template_enforces_blinding_boundary_and_optional_eval_harness(
    templates_mod, broker
):
    template = templates_mod.get_template("context-diet")
    roles = {role["name"]: role for role in template["roles"]}

    assert set(roles) == {"@prose-auditor", "@enforcer", "@eval-harness", "@verifier"}
    assert roles["@eval-harness"]["optional"] is True
    assert roles["@eval-harness"]["policy"] == "read-only"
    assert roles["@prose-auditor"]["policy"] == "read-only"
    assert roles["@enforcer"]["default_target"] == "code-worker"
    assert roles["@enforcer"]["policy"] == "code-only"
    assert roles["@enforcer"]["owns"] == ["**"]
    assert template["workspace_mode"] == "worktree"
    assert "OFF the Swarm Board" in template["coordinator_workflow"]
    assert "EXTERNAL-CONTRACT" in template["coordinator_workflow"]
    assert 'flex_decide(action="decide")' in template["coordinator_workflow"]

    default_res = templates_mod.instantiate_template(
        broker,
        "context-diet",
        swarm_id="cd-default-1",
        goal="Diet docs-mcp docs",
        workspace_mode="shared",
    )
    assert default_res["skipped_optional_roles"] == ["@eval-harness"]
    assert {m["name"] for m in default_res["members"]} == {
        "@prose-auditor",
        "@enforcer",
        "@verifier",
    }
    assert default_res["owns_map"]["@enforcer"] == ["**"]
    enforcer_policy = _provision(broker, default_res, "@enforcer")
    auditor_policy = _provision(broker, default_res, "@prose-auditor")
    assert "write_file" not in enforcer_policy["deny_tools"]
    assert "patch" not in enforcer_policy["deny_tools"]
    assert enforcer_policy["allow_write_paths"] == ["**"]
    assert enforcer_policy["deny_write_paths"] == []
    assert "write_file" in auditor_policy["deny_tools"]

    full_res = templates_mod.instantiate_template(
        broker,
        "context-diet",
        swarm_id="cd-full-1",
        workspace_mode="shared",
        include_roles=["eval-harness"],
        owns_overrides={"enforcer": ["src/**", "tests/**"]},
    )
    assert full_res["skipped_optional_roles"] == []
    assert full_res["owns_map"]["@enforcer"] == ["src/**", "tests/**"]
    assert "@eval-harness" in {m["name"] for m in full_res["members"]}
    assert "Never launch blinded" in _member(full_res, "@eval-harness")["brief"]

def test_security_review_template_wires_guardian_ocr_and_optional_reproducer(
    templates_mod, broker
):
    template = templates_mod.get_template("security-review")
    roles = {role["name"]: role for role in template["roles"]}

    assert set(roles) == {
        "@guardian-scanner",
        "@code-auditor",
        "@architecture-reviewer",
        "@reproducer",
        "@verifier",
    }
    assert roles["@reproducer"]["optional"] is True
    assert roles["@guardian-scanner"]["default_target"] == "astra-reviewer"
    assert roles["@architecture-reviewer"]["default_target"] == "astra-worker"
    assert roles["@reproducer"]["default_target"] == "code-worker"
    assert "needs_validation" in template["coordinator_workflow"]

    res = templates_mod.instantiate_template(
        broker,
        "security-review",
        swarm_id="sec-rev-1",
        include_roles=["reproducer"],
    )
    assert res["skipped_optional_roles"] == []
    assert res["target_map"]["@guardian-scanner"] == "astra-reviewer"
    assert "tests/**" in res["owns_map"]["@reproducer"]
    assert "dummy principals" in _member(res, "@reproducer")["brief"]
    repro_policy = _provision(broker, res, "@reproducer")
    guardian_policy = _provision(broker, res, "@guardian-scanner")
    assert "write_file" not in repro_policy["deny_tools"]
    assert "tests/**" in repro_policy["allow_write_paths"]
    assert "write_file" in guardian_policy["deny_tools"]


def test_deep_bug_hunt_template_enforces_red_loop_gate_and_clean_teardown(
    templates_mod, broker
):
    template = templates_mod.get_template("deep-bug-hunt")
    roles = {role["name"]: role for role in template["roles"]}

    assert set(roles) == {
        "@repro-builder",
        "@log-trace-analyst",
        "@hypothesis-challenger",
        "@verifier",
    }
    assert template["workspace_mode"] == "worktree"
    assert all(role["optional"] is False for role in roles.values())
    assert roles["@repro-builder"]["default_target"] == "code-worker"
    assert roles["@repro-builder"]["owns"] == ["**"]
    assert roles["@hypothesis-challenger"]["default_target"] == "astra-worker"
    assert "No red loop, no theories" in template["coordinator_workflow"]
    assert "[DEBUG-" in template["coordinator_workflow"]

    res = templates_mod.instantiate_template(
        broker,
        "deep-bug-hunt",
        swarm_id="bug-hunt-1",
        goal="Diagnose flake",
        workspace_mode="shared",
    )
    assert res["skipped_optional_roles"] == []
    assert res["owns_map"]["@repro-builder"] == ["**"]
    assert "diagnosing-bugs" in _member(res, "@repro-builder")["brief"]
    assert "ZERO" in template["coordinator_workflow"]
    builder_policy = _provision(broker, res, "@repro-builder")
    assert "write_file" not in builder_policy["deny_tools"]
    assert builder_policy["deny_write_paths"] == []


def test_owns_overrides_rejects_unknown_role_and_invalid_type(templates_mod, broker):
    with pytest.raises(templates_mod.TemplateError, match="Unknown role"):
        templates_mod.instantiate_template(
            broker,
            "context-diet",
            swarm_id="bad-owns-1",
            workspace_mode="shared",
            owns_overrides={"@ghost": ["src/**"]},
        )
    with pytest.raises(templates_mod.TemplateError, match="must be a list of strings"):
        templates_mod.instantiate_template(
            broker,
            "context-diet",
            swarm_id="bad-owns-2",
            workspace_mode="shared",
            owns_overrides={"@enforcer": "src/**"},
        )
