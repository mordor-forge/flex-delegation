"""Behavior tests for the Flex Swarm broker, Hermes harness adapter, coordinator tool,
and ``/swarm`` slash command.

Seam 1 (per the Flex Swarm spec): an in-process broker with an injected fake
``HarnessAdapter`` over the real SQLite Shared Board and real ``policy_guard``
policies, using a real ``tmp_path`` git repository.
"""
from __future__ import annotations

import ast
import importlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- helpers


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src" / "routes").mkdir(parents=True)
    (repo / "src" / "lib").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src" / "routes" / "users.ts").write_text("export const users = [];\n", encoding="utf-8")
    (repo / "src" / "routes" / "admin.ts").write_text("export const admin = [];\n", encoding="utf-8")
    (repo / "src" / "lib" / "auth.ts").write_text("export const auth = 1;\n", encoding="utf-8")
    (repo / "tests" / "test_users.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "swarm@example.com")
    _git(repo, "config", "user.name", "Swarm Tests")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "initial")
    return repo


@pytest.fixture()
def swarm_env(hermes_env, tmp_path):
    home, pkg, store_mod, guard_mod = hermes_env
    repo = make_repo(tmp_path)
    return home, pkg, store_mod, guard_mod, repo


# --------------------------------------------------------------------------- policy guard


def test_policy_guard_enforces_file_level_ownership_and_verifier_shell_jail(swarm_env):
    """Workers get an allow_write_paths jail at file granularity; @verifier is read+test only."""
    _, _, _, guard_mod, repo = swarm_env

    worker_policy = {
        "mode": "allow",
        "allow_tools": ["read_file", "write_file", "patch", "terminal"],
        "deny_tools": ["flex_swarm", "flex_wave", "flex_delegation", "delegate_task"],
        "writable_roots": [str(repo)],
        "allow_write_paths": ["src/routes/users.ts"],
        "deny_write_paths": ["src/routes/admin.ts", "src/lib/auth.ts"],
        "shell_write_jail": [str(repo)],
    }

    def check(tool, args):
        return guard_mod.evaluate_path_policy(worker_policy, tool, args)

    users = repo / "src" / "routes" / "users.ts"
    admin = repo / "src" / "routes" / "admin.ts"
    auth = repo / "src" / "lib" / "auth.ts"

    # Exact single-file ownership is writable; sibling-owned and unowned repo files are not.
    assert check("write_file", {"path": str(users)}) is None
    assert check("write_file", {"path": "src/routes/users.ts"}) is None  # repo-relative resolves at the jail root
    assert check("write_file", {"path": "src/lib/auth.ts"})
    blocked_admin = check("write_file", {"path": str(admin)})
    assert blocked_admin and "deny_write_paths" in blocked_admin
    blocked_unowned = check("write_file", {"path": str(repo / "src" / "routes" / "new.ts")})
    assert blocked_unowned and "allow_write_paths" in blocked_unowned
    # Reads are unrestricted: no path rule fires for read_file.
    assert check("read_file", {"path": str(auth)}) is None
    # Escapes from the repo remain blocked by writable_roots.
    outside = check("write_file", {"path": str(repo.parent / "evil.ts")})
    assert outside and "writable_roots" in outside

    # Mutating shell edits follow the same ownership jail.
    assert check("terminal", {"workdir": str(repo), "command": "sed -i 's/a/b/' src/routes/users.ts"}) is None
    sed_sibling = check("terminal", {"workdir": str(repo), "command": "sed -i 's/a/b/' src/routes/admin.ts"})
    assert sed_sibling and ("allow_write_paths" in sed_sibling or "protected path token" in sed_sibling)
    assert check("terminal", {"workdir": str(repo), "command": "echo ok > src/routes/users.ts"}) is None
    redir_new = check("terminal", {"workdir": str(repo), "command": "echo ok > src/routes/new.ts"})
    assert redir_new and "allow_write_paths" in redir_new
    # Non-mutating commands stay allowed (unrestricted reads/tests).
    assert check("terminal", {"workdir": str(repo), "command": "pytest tests/ -q"}) is None
    assert check("terminal", {"workdir": str(repo), "command": "git diff --stat"}) is None
    # Quoted commit messages with `<email>` (`>` inside quotes) and dotted model/version tokens
    # (e.g. DeepSeek-V4.1-Flash) must NOT trip allow_write_paths.
    assert (
        check(
            "terminal",
            {
                "workdir": str(repo),
                "command": (
                    'git add src/routes/users.ts && git commit -m '
                    '"Add DeepSeek-V4.1-Flash tests\n\nCo-authored-by: DeepSeek V4.1 Flash <noreply@deepseek.com>"'
                ),
            },
        )
        is None
    )
    # Even when chained with a real mutating command on an owned file, a commit message's
    # dotted tokens (`DeepSeek-V4.1-Flash`, `v0.7.1`) must not trigger a false positive.
    assert (
        check(
            "terminal",
            {
                "workdir": str(repo),
                "command": (
                    "echo ok > src/routes/users.ts && git add src/routes/users.ts && "
                    'git commit -m "Update DeepSeek-V4.1-Flash and v0.7.1 handling"'
                ),
            },
        )
        is None
    )
    # Sed expressions containing dotted model names stay allowed on owned files.
    assert (
        check(
            "terminal",
            {"workdir": str(repo), "command": "sed -i 's/DeepSeek-V4.1-Flash/model/' src/routes/users.ts"},
        )
        is None
    )
    # Echo/printf dotted text redirected to an owned file stays allowed; redirecting to an unowned file blocks.
    assert check("terminal", {"workdir": str(repo), "command": 'echo "DeepSeek-V4.1-Flash foo.bar" > src/routes/users.ts'}) is None
    # Real unowned bare-file writes and command-substitution redirects inside double quotes MUST still block.
    bare_cp = check("terminal", {"workdir": str(repo), "command": "cp src/routes/users.ts evil.ts"})
    assert bare_cp and "allow_write_paths" in bare_cp
    bare_redir = check("terminal", {"workdir": str(repo), "command": "echo hacked > evil.ts"})
    assert bare_redir and "allow_write_paths" in bare_redir
    subst_redir = check("terminal", {"workdir": str(repo), "command": 'echo "$(echo hi > evil.ts)"'})
    assert subst_redir and "allow_write_paths" in subst_redir
    push = check("terminal", {"workdir": str(repo), "command": "git push origin HEAD"})
    assert push and "restricted git operation" in push

    verifier_policy = {
        "mode": "deny",
        "deny_tools": ["write_file", "patch", "flex_swarm", "flex_wave", "flex_delegation", "delegate_task"],
        "shell_write_jail": [str(repo)],
    }
    assert guard_mod.evaluate_tool_policy(verifier_policy, "write_file")
    assert guard_mod.evaluate_tool_policy(verifier_policy, "patch")
    assert guard_mod.evaluate_tool_policy(verifier_policy, "read_file") is None
    assert guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(repo), "command": "pytest -q"}) is None
    assert guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(repo), "command": "npm test"}) is None
    assert guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(repo), "command": "git status --short"}) is None
    assert guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(repo), "command": "git diff -- src/routes/users.ts"}) is None
    # fd redirects and /dev/null are not file edits.
    assert guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(repo), "command": "pytest -q 2>&1"}) is None
    assert guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(repo), "command": "pytest -q 2>/dev/null"}) is None
    for cmd in (
        "sed -i 's/a/b/' src/routes/users.ts",
        "rm -rf src/lib",
        "echo hacked > src/routes/users.ts",
        "git apply /tmp/x.patch",
    ):
        blocked = guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(repo), "command": cmd})
        assert blocked and "shell" in blocked.lower(), cmd


def test_policy_guard_blocks_interpreter_one_liners_under_write_jails(swarm_env):
    """H4: inline interpreter execution cannot sidestep the policy_guard write jail."""
    _, _, _, guard_mod, repo = swarm_env

    worker_policy = {
        "mode": "deny",
        "deny_tools": ["flex_swarm", "flex_wave", "flex_delegation", "delegate_task"],
        "writable_roots": [str(repo)],
        "allow_write_paths": ["src/routes/users.ts"],
        "deny_write_paths": ["src/routes/admin.ts", "src/lib/auth.ts"],
        "shell_write_jail": [str(repo)],
    }
    verifier_policy = {
        "mode": "deny",
        "deny_tools": ["write_file", "patch", "flex_swarm", "flex_wave", "flex_delegation", "delegate_task"],
        "writable_roots": [],
        "allow_write_paths": [],
        "deny_write_paths": ["src/routes/users.ts", "src/lib/auth.ts"],
        "shell_write_jail": [str(repo)],
    }

    one_liners = (
        "python3 -c \"open('src/billing/x.py','w').write('pwn')\"",
        "python -c 'import os; os.replace(\"a\",\"b\")'",
        "node -e \"require('fs').writeFileSync('src/billing/x.py','pwn')\"",
        "perl -e \"open(F,'>','src/billing/x.py')\"",
        "ruby -e \"File.write('src/billing/x.py','pwn')\"",
        "php -r \"file_put_contents('src/billing/x.py','pwn');\"",
        "lua -e \"io.open('src/billing/x.py','w')\"",
        "python3 - <<'PY'\nopen('src/billing/x.py','w').write('pwn')\nPY",
        "perl -0777 -pi -e 's/a/b/' src/routes/users.ts",
        "deno eval \"Deno.writeTextFile('src/billing/x.py','pwn')\"",
        "bash -c \"python3 -c 'open(\\\"src/billing/x.py\\\",\\\"w\\\")'\"",
        "sh -c 'node -e \"require(\\\"fs\\\").writeFileSync(\\\"src/billing/x.py\\\",\\\"pwn\\\")'\"",
    )
    read_only = (
        "pytest -q",
        "python3 -m pytest tests -q",
        'python3 -m pytest -k "test -e"',
        "npm test",
        "node tests/smoke_render.mjs",
        "git diff --stat",
        "git status --short",
        "bash -c 'pytest -q'",
    )
    for policy in (worker_policy, verifier_policy):
        for command in one_liners:
            blocked = guard_mod.evaluate_path_policy(policy, "terminal", {"workdir": str(repo), "command": command})
            assert blocked and "interpreter" in blocked.lower(), command
        for command in read_only:
            assert (
                guard_mod.evaluate_path_policy(policy, "terminal", {"workdir": str(repo), "command": command})
                is None
            ), command


# --------------------------------------------------------------------------- broker core


class FakeAdapter:
    """Records every harness action so broker behavior is observable without Hermes runtime."""

    def __init__(self):
        self.spawns = []
        self.wakes = []
        self.resumes = []
        self.steers = []
        self.stops = []
        self.fail_wake = False

    def spawn_member(self, swarm, member, prompt, policy_name, target):
        self.spawns.append(
            {
                "swarm_id": swarm["swarm_id"],
                "member": member["name"],
                "prompt": prompt,
                "policy_name": policy_name,
                "target": target,
            }
        )
        return {"subagent_id": f"sa-{swarm['swarm_id']}-{member['name'][1:]}-{len(self.spawns)}", "status": "dispatched"}

    def wake_member(self, swarm, member, delta_posts, prompt):
        self.wakes.append(
            {
                "swarm_id": swarm["swarm_id"],
                "member": member["name"],
                "delta_posts": list(delta_posts),
                "prompt": prompt,
            }
        )
        if self.fail_wake:
            raise RuntimeError("wake failed")
        return {"subagent_id": member.get("subagent_id") or f"sa-wake-{member['name'][1:]}", "status": "dispatched"}

    def resume_member(self, swarm, member, delta_posts, prompt):
        self.resumes.append({"swarm_id": swarm["swarm_id"], "member": member["name"], "delta_posts": list(delta_posts), "prompt": prompt})
        return {"subagent_id": member.get("subagent_id") or f"sa-resume-{member['name'][1:]}", "status": "dispatched"}

    def steer_member(self, swarm, member, message):
        self.steers.append({"swarm_id": swarm["swarm_id"], "member": member["name"], "message": message})
        return {"delivered": True, "mode": "steer"}

    def stop_member(self, swarm, member, reason):
        self.stops.append({"swarm_id": swarm["swarm_id"], "member": member["name"], "reason": reason})
        return True


@pytest.fixture()
def broker_env(swarm_env):
    home, pkg, store_mod, guard_mod, repo = swarm_env
    broker_mod = importlib.import_module("flex_delegation_pkg.swarm_broker")
    board = broker_mod.get_board_store()
    adapter = FakeAdapter()
    coordinator_wakes = []
    broker = broker_mod.SwarmBroker(
        board=board,
        adapter=adapter,
        coordinator_wake_callback=lambda swarm_id, reason, event: coordinator_wakes.append((swarm_id, reason, event)),
    )
    broker_mod.reset_swarm_broker(broker)
    yield SimpleNamespace(
        home=home,
        pkg=pkg,
        store=store_mod.get_store(),
        store_mod=store_mod,
        guard_mod=guard_mod,
        repo=repo,
        board=board,
        broker_mod=broker_mod,
        adapter=adapter,
        broker=broker,
        coordinator_wakes=coordinator_wakes,
    )
    broker.shutdown()


def _make_swarm(env, swarm_id="sw1", config=None):
    cfg = {"wake_debounce_seconds": 0, "stall_timeout_seconds": 100.0}
    cfg.update(config or {})
    return env.broker.create_swarm(
        swarm_id,
        name="Swarm one",
        goal="Split and verify the work",
        repo_path=str(env.repo),
        parent_session_id="sess-swarm",
        config=cfg,
    )


def test_broker_create_add_start_status_list_and_public_briefs(broker_env):
    env = broker_env
    meta = _make_swarm(env)
    assert meta["swarm_id"] == "sw1"
    assert meta["status"] == "active"
    # Per-swarm defaults are merged into the persisted config and overridable.
    assert meta["config"]["max_active_workers"] == 4
    assert meta["config"]["max_fix_rounds"] == 3
    assert meta["config"]["wake_debounce_seconds"] == 0
    assert meta["config"]["stall_timeout_seconds"] == 100.0
    assert meta["config"]["default_worker_target"] == "fast-worker"
    assert meta["config"]["default_verifier_target"] == "astra-reviewer"

    # Coordinator and monitor are registered automatically so mentions resolve.
    assert {m["name"] for m in env.board.list_members("sw1")} == {"@coordinator", "@monitor"}

    alice = env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"], done_when="routes compile and tests pass")
    bob = env.broker.add_member("sw1", "bob", owns=["src/lib/auth.ts"])
    verifier = env.broker.add_member("sw1", "verifier", role="verifier")

    assert alice["name"] == "@alice" and alice["status"] == "waiting"
    assert alice["target"] == "fast-worker"
    assert alice["cost_tier"] in ("free", "paid")
    assert bob["target"] == "fast-worker"
    assert verifier["target"] == "astra-reviewer"
    assert verifier["cost_tier"] in ("free", "paid")
    assert verifier["role"] == "verifier"

    # Every member gets a public brief with the exact three-section ownership contract.
    briefs = [p for p in env.board.read_posts("sw1", sender="@coordinator") if p["kind"] == "brief"]
    assert [p["to"] for p in briefs] == [["@alice"], ["@bob"], ["@verifier"]]
    alice_brief = briefs[0]["body"]
    assert "✓ Owns: `src/routes/users.ts`" in alice_brief
    assert "× Must not touch: every path outside your ✓ Owns" in alice_brief
    assert "○ Done when: routes compile and tests pass" in alice_brief
    bob_brief = briefs[1]["body"]
    assert "× Must not touch: `src/routes/users.ts` (plus every path outside your ✓ Owns)" in bob_brief
    assert "✓ Owns: (read-only review" in briefs[2]["body"]
    assert "worker-owned: `src/lib/auth.ts`, `src/routes/users.ts`" in briefs[2]["body"]

    started = env.broker.start_swarm("sw1")
    assert started["swarm"]["status"] == "active"
    # Lazy verifier: workers spawn at start; @verifier stays waiting (0 tokens) until
    # a worker posts a diff_ready or mentions it.
    assert [s["member"] for s in env.adapter.spawns] == ["@alice", "@bob"]
    assert [s["target"] for s in env.adapter.spawns] == [
        "fast-worker",
        "fast-worker",
    ]
    members = {m["name"]: m for m in env.board.list_members("sw1")}
    assert members["@alice"]["status"] == "active"
    assert members["@alice"]["subagent_id"] == "sa-sw1-alice-1"
    assert members["@verifier"]["status"] == "waiting"
    assert members["@verifier"]["subagent_id"] == ""

    # The first diff_ready (or @verifier mention) spawns the verifier on demand.
    env.broker.post("sw1", sender="@alice", kind="diff_ready", body="ready @verifier", to=["@verifier"])
    assert [s["member"] for s in env.adapter.spawns] == ["@alice", "@bob", "@verifier"]
    members = {m["name"]: m for m in env.board.list_members("sw1")}
    assert members["@verifier"]["status"] == "active"
    assert env.adapter.spawns[-1]["prompt"].startswith("You are @verifier (verifier)")
    env.broker.on_member_idle("sw1", "@verifier")

    status = env.broker.get_status("sw1")
    assert status["swarm"]["swarm_id"] == "sw1"
    assert status["broker"]["started"] is True
    assert status["broker"]["config"]["max_fix_rounds"] == 3
    assert [m["name"] for m in status["members"]] == ["@alice", "@bob", "@coordinator", "@monitor", "@verifier"]
    assert status["posts"]["count"] == 4  # three public briefs + the diff_ready

    listed = env.broker.list_swarms()
    assert [s["swarm_id"] for s in listed] == ["sw1"]
    assert listed[0]["member_count"] == 5


def test_start_provisions_worker_and_verifier_policy_jails(broker_env):
    env = broker_env
    _make_swarm(env)
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    env.broker.add_member("sw1", "bob", owns=["src/lib/auth.ts"])
    env.broker.add_member("sw1", "verifier", role="verifier")

    spawns = []
    counter = {"n": 0}

    def fake_spawn(goal, target, policy, parent_agent):
        counter["n"] += 1
        spawns.append({"goal": goal, "target": target, "policy": policy})
        return json.dumps({"status": "dispatched", "delegation_id": f"dlg-{counter['n']}"})

    adapter = env.broker_mod.HermesHarnessAdapter(
        board=env.board,
        store=env.store,
        runtime={"spawn": fake_spawn, "find_subagent": lambda delegation_id: ""},
    )
    broker = env.broker_mod.SwarmBroker(
        board=env.board,
        adapter=adapter,
        coordinator_wake_callback=lambda swarm_id, reason, event: env.coordinator_wakes.append((swarm_id, reason, event)),
    )
    try:
        broker.start_swarm("sw1")
        policies = {s["policy"] for s in spawns}
        assert policies == {"swarm-sw1-alice", "swarm-sw1-bob"}
        assert env.board.get_member("sw1", "@verifier")["status"] == "waiting"

        alice_policy = env.store.resolve_policy("swarm-sw1-alice", session_id="sess-swarm")[1]

        # Workers: unrestricted reads, hard single-file ownership, sibling paths denied, swarm tools denied.
        assert alice_policy["writable_roots"] == [str(env.repo)]
        assert alice_policy["allow_write_paths"] == ["src/routes/users.ts"]
        assert alice_policy["deny_write_paths"] == ["src/lib/auth.ts"]
        assert {"flex_swarm", "flex_wave", "flex_delegation", "delegate_task"} <= set(alice_policy["deny_tools"])
        assert env.guard_mod.evaluate_path_policy(alice_policy, "write_file", {"path": str(env.repo / "src/routes/users.ts")}) is None
        assert env.guard_mod.evaluate_path_policy(alice_policy, "write_file", {"path": str(env.repo / "src/lib/auth.ts")})
        assert env.guard_mod.evaluate_path_policy(alice_policy, "write_file", {"path": str(env.repo / "src/routes/new.ts")})
        assert env.guard_mod.evaluate_tool_policy(alice_policy, "flex_swarm")

        # First review request lazily spawns @verifier and provisions its jail in the same process.
        broker.post("sw1", sender="@alice", kind="diff_ready", body="review @verifier", to=["@verifier"])
        assert [s["policy"] for s in spawns][-1] == "swarm-sw1-verifier"
        verifier_policy = env.store.resolve_policy("swarm-sw1-verifier", session_id="sess-swarm")[1]

        # @verifier: read + test only, no edits, no swarm control.
        assert {"write_file", "patch", "flex_swarm", "flex_wave", "flex_delegation", "delegate_task"} <= set(verifier_policy["deny_tools"])
        assert env.guard_mod.evaluate_tool_policy(verifier_policy, "write_file")
        assert env.guard_mod.evaluate_tool_policy(verifier_policy, "patch")
        assert env.guard_mod.evaluate_tool_policy(verifier_policy, "read_file") is None
        assert env.guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(env.repo), "command": "pytest -q"}) is None
        assert env.guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(env.repo), "command": "npm test"}) is None
        assert env.guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(env.repo), "command": "git diff --stat"}) is None
        assert env.guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(env.repo), "command": "git status"}) is None
        assert env.guard_mod.evaluate_path_policy(verifier_policy, "terminal", {"workdir": str(env.repo), "command": "sed -i 's/a/b/' src/routes/users.ts"})
    finally:
        broker.shutdown()


def test_hermes_adapter_preserves_target_fallback_when_preset_missing(broker_env):
    env = broker_env
    _make_swarm(env)
    alice = env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"], target="no-such-preset")
    verifier = env.broker.add_member("sw1", "verifier", role="verifier", target="no-such-preset")

    calls = []

    def fake_spawn(goal, target, policy, parent_agent):
        calls.append({"goal": goal, "target": target, "policy": policy})
        return json.dumps({"status": "dispatched", "delegation_id": "dlg-1"})

    adapter = env.broker_mod.HermesHarnessAdapter(
        board=env.board,
        store=env.store,
        runtime={"spawn": fake_spawn, "find_subagent": lambda delegation_id: ""},
    )
    swarm = env.board.get_swarm("sw1")
    result = adapter.spawn_member(swarm, alice, "do the work", "swarm-sw1-alice", alice["target"])
    assert result["status"] == "dispatched"
    assert result["delegation_id"] == "dlg-1"
    # The missing preset falls back to its free catalog route, never a crash or paid parent.
    assert calls and calls[0]["policy"] == "swarm-sw1-alice"
    verifier_result = adapter.spawn_member(swarm, verifier, "review", "swarm-sw1-verifier", verifier["target"])
    assert verifier_result["status"] == "dispatched"
    # free-reviewer's model is absent from this catalog, so the verifier falls back to parent cleanly.
    assert calls[1]["target"] == ""


def test_spawn_dispatch_result_persists_real_subagent_ids_payload(broker_env):
    """H2: the real delegate_task payload carries ``subagent_ids`` (a list), not ``subagent_id``."""
    env = broker_env
    _make_swarm(env)
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])

    def fake_spawn(goal, target, policy, parent_agent):
        return {"status": "dispatched", "delegation_id": "dlg-0", "subagent_ids": ["sa-0-abc"]}

    adapter = env.broker_mod.HermesHarnessAdapter(
        board=env.board,
        store=env.store,
        runtime={"spawn": fake_spawn, "find_subagent": lambda delegation_id: ""},
    )
    broker = env.broker_mod.SwarmBroker(board=env.board, adapter=adapter)
    try:
        broker.start_swarm("sw1")
        alice = env.board.get_member("sw1", "@alice")
        assert alice["status"] == "active"
        assert alice["subagent_id"] == "sa-0-abc"
        # The owner generation persists a PID-first token for startup-reconcile safety.
        assert alice["owner_generation"].split("-", 1)[0] == str(os.getpid())
    finally:
        broker.shutdown()


def test_subagent_stop_hook_flips_worker_idle_and_flushes_queued_wakes(broker_env):
    """C1: the real subagent_start -> subagent_stop hook path drives on_member_idle."""
    env = broker_env
    _make_swarm(env)
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    spawns: list[dict] = []
    continues: list[dict] = []

    def fake_spawn(goal, target, policy, parent_agent):
        spawns.append({"goal": goal, "target": target, "policy": policy})
        return {"status": "dispatched", "delegation_id": "dlg-c1"}  # no subagent id at dispatch time

    def fake_continue(subagent_id, message, parent_agent):
        continues.append({"subagent_id": subagent_id, "message": message})
        return {"status": "running", "subagent_id": subagent_id}

    adapter = env.broker_mod.HermesHarnessAdapter(
        board=env.board,
        store=env.store,
        runtime={"spawn": fake_spawn, "find_subagent": lambda delegation_id: "", "continue_": fake_continue},
    )
    broker = env.broker_mod.SwarmBroker(
        board=env.board,
        adapter=adapter,
        coordinator_wake_callback=lambda swarm_id, reason, event: None,
    )
    env.broker_mod.reset_swarm_broker(broker)
    try:
        broker.start_swarm("sw1")
        alice = env.board.get_member("sw1", "@alice")
        assert alice["status"] == "active" and alice["subagent_id"] == ""

        env.guard_mod.on_subagent_start(
            child_session_id="child-alice",
            parent_session_id="sess-swarm",
            child_subagent_id="sa-0-abc",
            child_goal=spawns[0]["goal"],
        )
        # The member policy carries swarm tags, and the real child id is persisted.
        assert env.board.get_member("sw1", "@alice")["subagent_id"] == "sa-0-abc"
        binding = env.guard_mod.get_active_child("child-alice")
        assert binding["tags"]["swarm_id"] == "sw1"
        assert binding["tags"]["swarm_member"] == "@alice"

        mention = broker.post("sw1", sender="@coordinator", kind="question", body="@alice follow up", to=["@alice"])
        assert broker.get_status("sw1")["broker"]["pending_wakes"]["@alice"] == [mention["seq"]]

        # The real stop hook (not a direct on_member_idle call) frees the slot and
        # flushes the queued wake through the harness adapter: without the idle
        # transition the wake would stay queued and no continue would happen.
        env.guard_mod.on_subagent_stop(
            child_session_id="child-alice", child_subagent_id="sa-0-abc", status="completed"
        )
        assert len(continues) == 1 and "follow up" in continues[0]["message"]
        assert continues[0]["subagent_id"] == "sa-0-abc"
        assert env.board.get_member("sw1", "@alice")["status"] == "active"  # woken again

        # The woken child finishes too: the hook resolves by subagent id and idles it.
        env.guard_mod.on_subagent_stop(
            child_session_id="child-alice-2", child_subagent_id="sa-0-abc", status="completed"
        )
        assert env.board.get_member("sw1", "@alice")["status"] == "waiting"

        # A stopped child that is already idle is never rewritten / re-woken.
        again = broker.on_subagent_stopped(swarm_id="sw1", member_name="@alice")
        assert again["handled"] is False and again["reason"] == "status:waiting"
    finally:
        broker.shutdown()


def test_diff_ready_stamps_staged_shared_workspace_changes(broker_env):
    """M2: shared mode must see staged changes, not only unstaged working-tree edits."""
    env = broker_env
    _make_swarm(env)
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    (env.repo / "src" / "routes" / "users.ts").write_text("export const users = ['staged'];\n", encoding="utf-8")
    _git(env.repo, "add", "src/routes/users.ts")

    post = env.broker.post("sw1", sender="@alice", kind="diff_ready", body="staged change")
    assert "src/routes/users.ts" in post["refs"]["diff_stat"]
    assert post["refs"]["files"] == ["src/routes/users.ts"]


def test_fix_round_cap_tracks_the_verifier_role_not_the_literal_name(broker_env):
    """M3: accounting keys on role='verifier', so a verifier named @qa still drives fix loops."""
    env = broker_env
    _make_swarm(env, config={"max_fix_rounds": 2})
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    env.broker.add_member("sw1", "qa", role="verifier")
    env.broker.start_swarm("sw1")
    for member in env.board.list_members("sw1"):
        if member["role"] in ("worker", "verifier"):
            env.broker.on_member_idle("sw1", member["name"])
            env.board.read_posts("sw1", reader=member["name"], unread_only=True)

    env.broker.post("sw1", sender="@qa", kind="verdict", body="@alice nope", to=["@alice"], refs={"pass": False})
    assert env.board.get_member("sw1", "@alice")["fix_rounds"] == 1
    env.broker.on_member_idle("sw1", "@alice")

    env.broker.post("sw1", sender="@qa", kind="verdict", body="@alice still nope", to=["@alice"], refs={"pass": False})
    assert env.board.get_member("sw1", "@alice")["fix_rounds"] == 2
    escalations = [p for p in env.board.read_posts("sw1", sender="@monitor") if p["kind"] == "stall"]
    assert len(escalations) == 1 and "(2/2)" in escalations[0]["body"]
    assert "fix_rounds" in [reason for _, reason, _ in env.coordinator_wakes]

    # A passing verdict from the role verifier resets the loop.
    env.broker.post("sw1", sender="@qa", kind="verdict", body="@alice green", to=["@alice"], refs={"pass": True})
    assert env.board.get_member("sw1", "@alice")["fix_rounds"] == 0


def test_poll_external_posts_routes_direct_board_writes(broker_env):
    """M4: posts written straight to board.db by external harnesses are routed on the next tick."""
    env = broker_env
    _start_team(env, workers=("alice",), verifier=True)
    assert env.adapter.wakes == []
    assert [s["member"] for s in env.adapter.spawns] == ["@alice"]  # lazy verifier

    external = env.board.post_message(
        "sw1", sender="@alice", kind="diff_ready", body="ready for review @verifier", to=["@verifier"]
    )
    assert env.adapter.wakes == []  # committed directly to the board: the broker has not seen it

    routed = env.broker.poll_external_posts("sw1")
    assert [p["seq"] for p in routed] == [external["seq"]]
    # The first external review request spawns @verifier on demand (no wake yet).
    assert [s["member"] for s in env.adapter.spawns] == ["@alice", "@verifier"]
    assert env.board.get_member("sw1", "@verifier")["status"] == "active"
    assert env.adapter.wakes == []

    env.broker.on_member_idle("sw1", "@verifier")
    # The spawned verifier reads its delta (the real child does this via flex_swarm_board).
    env.board.read_posts("sw1", reader="@verifier", unread_only=True)
    followup = env.board.post_message("sw1", sender="@alice", kind="update", body="please re-check @verifier", to=["@verifier"])
    routed = env.broker.poll_external_posts("sw1")
    assert [p["seq"] for p in routed] == [followup["seq"]]
    assert [w["member"] for w in env.adapter.wakes] == ["@verifier"]
    assert [p["seq"] for p in env.adapter.wakes[0]["delta_posts"]] == [followup["seq"]]

    # Idempotent: already-routed external posts and broker-originated posts never re-route.
    assert env.broker.poll_external_posts("sw1") == []
    env.broker.on_member_idle("sw1", "@verifier")
    env.broker.post("sw1", sender="@coordinator", kind="question", body="@alice direct note", to=["@alice"])
    assert [w["member"] for w in env.adapter.wakes] == ["@verifier", "@alice"]
    assert env.broker.poll_external_posts("sw1") == []
    assert [w["member"] for w in env.adapter.wakes] == ["@verifier", "@alice"]


def test_watchdog_tick_routes_external_posts_automatically(broker_env):
    """M4: the monitor thread polls external board writes without an explicit call."""
    env = broker_env
    _make_swarm(env)
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    env.broker.add_member("sw1", "verifier", role="verifier")
    adapter = FakeAdapter()
    broker = env.broker_mod.SwarmBroker(
        board=env.board,
        adapter=adapter,
        monitor_interval=0.05,
        coordinator_wake_callback=lambda swarm_id, reason, event: None,
    )
    env.broker_mod.reset_swarm_broker(broker)
    try:
        broker.start_swarm("sw1")
        for member in env.board.list_members("sw1"):
            if member["role"] in ("worker", "verifier"):
                broker.on_member_idle("sw1", member["name"])
                env.board.read_posts("sw1", reader=member["name"], unread_only=True)

        env.board.post_message("sw1", sender="@alice", kind="diff_ready", body="@verifier review", to=["@verifier"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not any(s["member"] == "@verifier" for s in adapter.spawns):
            time.sleep(0.05)
        # The watchdog routes the external diff_ready and lazily spawns @verifier on demand.
        assert [s["member"] for s in adapter.spawns] == ["@alice", "@verifier"]
        assert env.board.get_member("sw1", "@verifier")["status"] == "active"
        assert adapter.wakes == []

        # A later external mention wakes the now-idle verifier through the same watchdog poll.
        broker.on_member_idle("sw1", "@verifier")
        env.board.post_message("sw1", sender="@alice", kind="update", body="re-check please @verifier", to=["@verifier"])
        deadline = time.time() + 5.0
        while time.time() < deadline and not adapter.wakes:
            time.sleep(0.05)
        assert [w["member"] for w in adapter.wakes] == ["@verifier"]
    finally:
        broker.shutdown()


def test_flex_backend_enqueues_pending_policy_once_per_spawn(broker_env, tmp_path):
    """L1: with the flex backend active, FlexDelegationProvider.route_task is the single producer."""
    env = broker_env
    _make_swarm(env)
    alice = env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    swarm = env.board.get_swarm("sw1")

    def fake_spawn(goal, target, policy, parent_agent):
        return {"status": "dispatched", "delegation_id": "dlg-l1"}

    flex_cfg = tmp_path / "config-flex.yaml"
    flex_cfg.write_text("delegation:\n  backend: flex\n  backends:\n    flex:\n      routes: {}\n", encoding="utf-8")
    flex_store = env.store_mod.FlexStore(
        data_dir=env.home / "plugin-data" / "flex-delegation", config_path=flex_cfg
    )
    flex_adapter = env.broker_mod.HermesHarnessAdapter(
        board=env.board,
        store=flex_store,
        runtime={"spawn": fake_spawn, "find_subagent": lambda delegation_id: ""},
    )
    env.guard_mod.clear_runtime_state()
    flex_adapter.spawn_member(swarm, alice, "flex spawn goal", "swarm-sw1-alice", alice["target"])
    # Core's route_task enqueues the binding; the adapter must not add a duplicate.
    assert env.guard_mod.pop_pending("flex spawn goal") is None

    # Without the flex backend the adapter is the only producer and still binds the child.
    profile_adapter = env.broker_mod.HermesHarnessAdapter(
        board=env.board,
        store=env.store,
        runtime={"spawn": fake_spawn, "find_subagent": lambda delegation_id: ""},
    )
    profile_adapter.spawn_member(swarm, alice, "profile spawn goal", "swarm-sw1-alice", alice["target"])
    pending = env.guard_mod.pop_pending("profile spawn goal")
    assert pending is not None and pending["policy_name"] == "swarm-sw1-alice"


# --------------------------------------------------------------------------- routing & guardrails


def _start_team(env, *, workers=("alice", "bob"), verifier=True, config=None, idle=True):
    _make_swarm(env, config=config)
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    if "bob" in workers:
        env.broker.add_member("sw1", "bob", owns=["src/lib/auth.ts"])
    if verifier:
        env.broker.add_member("sw1", "verifier", role="verifier")
    env.broker.start_swarm("sw1")
    if idle:
        for member in env.board.list_members("sw1"):
            if member["role"] in ("worker", "verifier"):
                env.broker.on_member_idle("sw1", member["name"])
                # Simulate the member having read its public brief: cursor catches up.
                env.board.read_posts("sw1", reader=member["name"], unread_only=True)
    return env.broker.get_status("sw1")


def test_diff_ready_stamps_scoped_git_diff_metadata(broker_env):
    env = broker_env
    _make_swarm(env)
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    env.broker.add_member("sw1", "verifier", role="verifier")
    (env.repo / "src" / "routes" / "users.ts").write_text("export const users = ['new'];\n", encoding="utf-8")
    (env.repo / "src" / "lib" / "auth.ts").write_text("export const auth = 99;\n", encoding="utf-8")

    post = env.broker.post(
        "sw1",
        sender="@alice",
        kind="diff_ready",
        body="routes updated",
        to=["@verifier"],
        refs={"test_cmd": "pytest tests/test_users.py"},
    )
    assert post["refs"]["test_cmd"] == "pytest tests/test_users.py"
    assert "src/routes/users.ts" in post["refs"]["diff_stat"]
    assert "src/lib/auth.ts" not in post["refs"]["diff_stat"]
    assert post["refs"]["files"] == ["src/routes/users.ts"]

    # Externally supplied metadata is preserved when git produces no diff.
    _git(env.repo, "checkout", "--", "src/routes/users.ts", "src/lib/auth.ts")
    env.broker.post("sw1", sender="@alice", kind="update", body="clean tree")
    empty = env.broker.post("sw1", sender="@alice", kind="diff_ready", body="nothing", refs={"diff_stat": "handmade"})
    assert empty["refs"]["diff_stat"] == "handmade"


def test_mention_wakes_idle_member_with_only_unread_delta(broker_env):
    env = broker_env
    _start_team(env)
    spawn_count = len(env.adapter.spawns)

    post = env.broker.post("sw1", sender="@coordinator", kind="question", body="@alice please check the route", to=["@alice"])
    assert len(env.adapter.wakes) == 1
    wake = env.adapter.wakes[0]
    assert wake["member"] == "@alice"
    assert [p["seq"] for p in wake["delta_posts"]] == [post["seq"]]
    assert "please check the route" in wake["prompt"]
    assert "Flex Swarm `sw1` wake for @alice" in wake["prompt"]
    # Waking reuses the finished child (continue), never spawns a new one.
    assert len(env.adapter.spawns) == spawn_count
    assert env.board.get_member("sw1", "@alice")["status"] == "active"
    # Alice consumes the first wake's delta before the next mention arrives.
    env.board.read_posts("sw1", reader="@alice", unread_only=True)

    # A running member is not continued mid-run; the mention waits for it to finish.
    second = env.broker.post("sw1", sender="@coordinator", kind="update", body="@alice another", to=["@alice"])
    assert len(env.adapter.wakes) == 1
    assert env.broker.get_status("sw1")["broker"]["pending_wakes"]["@alice"] == [second["seq"]]
    env.broker.on_member_idle("sw1", "@alice")
    assert len(env.adapter.wakes) == 2
    assert [p["seq"] for p in env.adapter.wakes[1]["delta_posts"]] == [second["seq"]]


def test_wake_delta_includes_all_unread_posts_since_cursor(broker_env):
    env = broker_env
    _start_team(env, workers=("alice",), verifier=False)
    general = env.broker.post("sw1", sender="@coordinator", kind="update", body="general context for the team")
    mention = env.broker.post("sw1", sender="@coordinator", kind="question", body="@alice now act", to=["@alice"])
    wake = env.adapter.wakes[-1]
    assert [p["seq"] for p in wake["delta_posts"]] == [general["seq"], mention["seq"]]


def test_debounce_coalesces_burst_mentions_into_one_wake(broker_env):
    env = broker_env
    _start_team(env, config={"wake_debounce_seconds": 60})
    first = env.broker.post("sw1", sender="@alice", kind="diff_ready", body="ready", to=["@verifier"])
    second = env.broker.post("sw1", sender="@bob", kind="diff_ready", body="mine too", to=["@verifier"])
    assert env.adapter.wakes == []
    pending = env.broker.get_status("sw1")["broker"]["pending_wakes"]
    assert pending["@verifier"] == [first["seq"], second["seq"]]

    dispatched = env.broker.flush_pending_wakes("sw1")
    assert dispatched == 1
    # Coalesced burst: one lazy @verifier spawn whose review delta carries BOTH diffs.
    assert env.adapter.wakes == []
    assert [s["member"] for s in env.adapter.spawns] == ["@alice", "@bob", "@verifier"]
    prompt = env.adapter.spawns[-1]["prompt"]
    assert f"[#{first['seq']}] @alice" in prompt
    assert f"[#{second['seq']}] @bob" in prompt
    assert env.board.get_member("sw1", "@verifier")["status"] == "active"


def test_max_active_workers_queues_excess_wakes_until_idle(broker_env):
    env = broker_env
    _start_team(env, config={"max_active_workers": 1})
    post = env.broker.post("sw1", sender="@coordinator", kind="brief", body="both please act", to=["@alice", "@bob"])
    assert [w["member"] for w in env.adapter.wakes] == ["@alice"]
    assert env.broker.get_status("sw1")["broker"]["pending_wakes"]["@bob"] == [post["seq"]]

    env.broker.on_member_idle("sw1", "@alice")
    assert [w["member"] for w in env.adapter.wakes] == ["@alice", "@bob"]


def test_max_fix_rounds_escalates_to_coordinator_and_resets_on_pass(broker_env):
    env = broker_env
    _start_team(env, workers=("alice",), config={"max_fix_rounds": 2})

    first = env.broker.post("sw1", sender="@verifier", kind="verdict", body="@alice tests fail", to=["@alice"], refs={"pass": False, "exit_code": 1})
    assert first["kind"] == "verdict"
    assert env.board.get_member("sw1", "@alice")["fix_rounds"] == 1
    assert [w["member"] for w in env.adapter.wakes] == ["@alice"]
    env.broker.on_member_idle("sw1", "@alice")

    env.broker.post("sw1", sender="@verifier", kind="verdict", body="@alice still failing", to=["@alice"], refs={"pass": False, "exit_code": 1})
    assert env.board.get_member("sw1", "@alice")["fix_rounds"] == 2
    # Cap reached: worker is not woken again; coordinator gets an escalation instead.
    assert [w["member"] for w in env.adapter.wakes] == ["@alice"]
    escalations = [p for p in env.board.read_posts("sw1", sender="@monitor") if p["kind"] == "stall"]
    assert len(escalations) == 1
    assert escalations[0]["to"] == ["@coordinator"]
    assert "Fix-round cap reached for alice (2/2)" in escalations[0]["body"]
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["fix_rounds"]
    fix_event = env.coordinator_wakes[-1][2]
    assert fix_event["is_batch"] is True and fix_event["results"][0]["summary"] == escalations[0]["body"]

    # No duplicate escalation on further failing verdicts.
    env.broker.post("sw1", sender="@verifier", kind="verdict", body="@alice nope", to=["@alice"], refs={"pass": False})
    assert len([p for p in env.board.read_posts("sw1", sender="@monitor") if p["kind"] == "stall"]) == 1

    # A passing verdict resets the loop and wakes the worker with the pass.
    env.broker.post("sw1", sender="@verifier", kind="verdict", body="@alice all green", to=["@alice"], refs={"pass": True})
    assert env.board.get_member("sw1", "@alice")["fix_rounds"] == 0
    assert [w["member"] for w in env.adapter.wakes] == ["@alice", "@alice"]


def test_all_mentions_only_wake_from_coordinator_or_monitor(broker_env):
    env = broker_env
    _start_team(env)
    env.broker.post("sw1", sender="@alice", kind="update", body="status @all")
    assert env.adapter.wakes == []  # recorded but never wakes idle members

    env.broker.post("sw1", sender="@coordinator", kind="update", body="sync @all")
    assert {w["member"] for w in env.adapter.wakes} == {"@alice", "@bob"}
    # An unstarted verifier is launched lazily (not woken) on its first routed mention.
    assert [s["member"] for s in env.adapter.spawns] == ["@alice", "@bob", "@verifier"]


def test_private_steer_never_touches_public_board(broker_env):
    env = broker_env
    _start_team(env, workers=("alice",), verifier=False)
    before = env.board.board_status("sw1")["posts"]["count"]

    waiting = env.broker.steer_member("sw1", "alice", "focus on the empty-state path")
    assert waiting == {"delivered": True, "mode": "continue"}
    assert env.adapter.wakes[-1]["delta_posts"] == []
    assert "focus on the empty-state path" in env.adapter.wakes[-1]["prompt"]
    assert "Private coordinator steer" in env.adapter.wakes[-1]["prompt"]

    active = env.broker.steer_member("sw1", "alice", "also cover 404s")
    assert active == {"delivered": True, "mode": "steer"}
    assert env.adapter.steers[-1]["message"] == "also cover 404s"
    assert env.board.board_status("sw1")["posts"]["count"] == before  # nothing leaked


def test_coordinator_mention_and_completion_wake_the_parent(broker_env):
    env = broker_env
    _start_team(env, workers=("alice",))

    env.broker.post("sw1", sender="@alice", kind="question", body="@coordinator need a decision", to=["@coordinator"])
    assert [(sid, reason) for sid, reason, _ in env.coordinator_wakes] == [("sw1", "question")]
    event = env.coordinator_wakes[0][2]
    assert event["type"] == "async_delegation"
    assert event["swarm_id"] == "sw1"
    assert event["session_key"] == "sess-swarm"
    assert "@alice" in event["summary"] and "need a decision" in event["summary"]

    diff = env.broker.post("sw1", sender="@alice", kind="diff_ready", body="ready", to=["@verifier"])
    env.broker.post("sw1", sender="@alice", kind="done", body="finished")
    # All workers are done, but the latest diff_ready is unverified: stay active.
    assert env.board.get_swarm("sw1")["status"] == "active"
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["question"]

    env.broker.post("sw1", sender="@verifier", kind="verdict", body="@alice verified", to=["@alice"], refs={"pass": True})
    assert env.board.get_swarm("sw1")["status"] == "done"
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["question", "completed"]
    completed = env.coordinator_wakes[-1][2]
    assert completed["status"] == "completed"
    assert f"diff_ready #{diff['seq']}" in completed["summary"]


def test_pause_blocks_wakes_resume_reenables_and_stop_retires(broker_env):
    env = broker_env
    _start_team(env)
    env.broker.pause_swarm("sw1")
    paused_post = env.broker.post("sw1", sender="@coordinator", kind="update", body="@alice while paused", to=["@alice"])
    assert env.adapter.wakes == []

    assert env.broker.resume_swarm("sw1")["status"] == "active"
    # Mentions accumulated while paused are resumed through the explicit resume path.
    assert [r["member"] for r in env.adapter.resumes] == ["@alice"]
    assert [p["seq"] for p in env.adapter.resumes[0]["delta_posts"]] == [paused_post["seq"]]

    env.broker.on_member_idle("sw1", "@alice")
    env.broker.post("sw1", sender="@coordinator", kind="update", body="@alice now", to=["@alice"])
    assert [w["member"] for w in env.adapter.wakes] == ["@alice"]

    stopped = env.broker.stop_swarm("sw1", reason="test finished")
    assert stopped["status"] == "stopped"
    assert {s["member"] for s in env.adapter.stops} == {"@alice"}
    members = {m["name"]: m["status"] for m in env.board.list_members("sw1")}
    assert members["@alice"] == "retired" and members["@verifier"] == "retired"


# --------------------------------------------------------------------------- lazy verifier


def test_start_keeps_verifier_waiting_and_spawns_it_on_first_diff_ready(broker_env):
    """Bug 2: no verifier turn at t=0; the first diff_ready launches it on demand."""
    env = broker_env
    _make_swarm(env)
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    env.broker.add_member("sw1", "verifier", role="verifier")

    env.broker.start_swarm("sw1")
    assert [s["member"] for s in env.adapter.spawns] == ["@alice"]
    verifier = env.board.get_member("sw1", "@verifier")
    assert verifier["status"] == "waiting"
    assert verifier["subagent_id"] == ""
    assert env.adapter.wakes == [] and env.adapter.resumes == []

    env.broker.on_member_idle("sw1", "@alice")
    diff = env.broker.post("sw1", sender="@alice", kind="diff_ready", body="routes ready", to=["@verifier"])
    assert [s["member"] for s in env.adapter.spawns] == ["@alice", "@verifier"]
    spawn = env.adapter.spawns[-1]
    assert spawn["policy_name"] == "swarm-sw1-verifier"
    assert "You are @verifier (verifier)" in spawn["prompt"]
    assert f"[#{diff['seq']}] @alice" in spawn["prompt"] and "routes ready" in spawn["prompt"]
    # First activation is a spawn, not a duplicate wake on top of it.
    assert env.adapter.wakes == []
    assert env.board.get_member("sw1", "@verifier")["status"] == "active"

    # Later mentions wake/continue the same verifier instead of spawning a duplicate.
    env.broker.on_member_idle("sw1", "@verifier")
    env.board.read_posts("sw1", reader="@verifier", unread_only=True)
    env.broker.post("sw1", sender="@alice", kind="update", body="one more look @verifier", to=["@verifier"])
    assert [s["member"] for s in env.adapter.spawns].count("@verifier") == 1
    assert [w["member"] for w in env.adapter.wakes] == ["@verifier"]
    assert env.adapter.wakes[0]["prompt"].startswith("Flex Swarm `sw1` wake for @verifier")


def test_first_verifier_mention_spawns_it_even_without_a_diff_ready(broker_env):
    env = broker_env
    _start_team(env, workers=("alice",))
    assert [s["member"] for s in env.adapter.spawns] == ["@alice"]

    ask = env.broker.post("sw1", sender="@alice", kind="question", body="@verifier which test suite applies?", to=["@verifier"])
    assert [s["member"] for s in env.adapter.spawns] == ["@alice", "@verifier"]
    assert f"[#{ask['seq']}] @alice" in env.adapter.spawns[-1]["prompt"]
    assert env.adapter.wakes == []


def test_diff_ready_without_an_explicit_mention_still_triggers_review(broker_env):
    env = broker_env
    _start_team(env, workers=("alice",))
    env.broker.post("sw1", sender="@alice", kind="diff_ready", body="diff is ready (forgot the handle)")
    assert [s["member"] for s in env.adapter.spawns] == ["@alice", "@verifier"]
    assert env.board.get_member("sw1", "@verifier")["status"] == "active"


def test_start_spawns_verifier_when_a_pre_start_diff_is_unverified(broker_env):
    env = broker_env
    _make_swarm(env)
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    env.broker.add_member("sw1", "verifier", role="verifier")
    env.board.post_message("sw1", sender="@alice", kind="diff_ready", body="ready before start", to=["@verifier"])

    env.broker.start_swarm("sw1")
    assert [s["member"] for s in env.adapter.spawns] == ["@alice", "@verifier"]
    assert env.board.get_member("sw1", "@verifier")["status"] == "active"


# --------------------------------------------------------------------------- verified-before-done gate


def test_done_gate_keeps_swarm_active_and_preserves_queued_verifier_wakes(broker_env):
    """Bug 3: all workers done no longer completes a verifier-gated swarm prematurely."""
    env = broker_env
    _start_team(env, workers=("alice",), config={"wake_debounce_seconds": 60})
    diff = env.broker.post("sw1", sender="@alice", kind="diff_ready", body="ready", to=["@verifier"])
    env.broker.post("sw1", sender="@alice", kind="done", body="done awaiting review")

    status = env.broker.get_status("sw1")
    assert status["swarm"]["status"] == "active"
    assert status["broker"]["pending_wakes"]["@verifier"] == [diff["seq"]]
    assert [reason for _, reason, _ in env.coordinator_wakes] == []

    # The queued verifier wake survives and still spawns on flush.
    assert env.broker.flush_pending_wakes("sw1") == 1
    assert [s["member"] for s in env.adapter.spawns] == ["@alice", "@verifier"]
    env.broker.on_member_idle("sw1", "@verifier")

    env.broker.post("sw1", sender="@verifier", kind="verdict", body="@alice approved", to=["@alice"], refs={"pass": True})
    assert env.board.get_swarm("sw1")["status"] == "done"
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["completed"]
    summary = env.coordinator_wakes[-1][2]["summary"]
    assert f"Verified slices: @alice (diff_ready #{diff['seq']})" in summary
    assert "Changes are in the shared workspace" in summary


def test_done_gate_ignores_a_pass_that_precedes_the_latest_diff_ready(broker_env):
    env = broker_env
    _start_team(env, workers=("alice",))
    env.broker.post("sw1", sender="@alice", kind="diff_ready", body="first slice", to=["@verifier"])
    env.broker.on_member_idle("sw1", "@verifier")
    board_cursor = env.board.get_member("sw1", "@verifier")["last_read_seq"]
    env.board.read_posts("sw1", reader="@verifier", unread_only=True)
    first_pass = env.broker.post("sw1", sender="@verifier", kind="verdict", body="@alice first ok", to=["@alice"], refs={"pass": True})
    assert first_pass["seq"] > board_cursor

    second = env.broker.post("sw1", sender="@alice", kind="diff_ready", body="second slice", to=["@verifier"])
    env.broker.post("sw1", sender="@alice", kind="done", body="done")
    # The old approval does not cover the new slice.
    assert env.board.get_swarm("sw1")["status"] == "active"

    env.broker.post("sw1", sender="@verifier", kind="verdict", body="@alice second fails", to=["@alice"], refs={"pass": False})
    assert env.board.get_swarm("sw1")["status"] == "active"
    env.broker.post("sw1", sender="@verifier", kind="verdict", body="@alice second ok", to=["@alice"], refs={"pass": True})
    assert env.board.get_swarm("sw1")["status"] == "done"
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["completed"]
    assert f"diff_ready #{second['seq']}" in env.coordinator_wakes[-1][2]["summary"]


def test_done_gate_without_a_verifier_still_completes_on_done(broker_env):
    env = broker_env
    _start_team(env, workers=("alice",), verifier=False)
    env.broker.post("sw1", sender="@alice", kind="done", body="finished")
    assert env.board.get_swarm("sw1")["status"] == "done"
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["completed"]


# --------------------------------------------------------------------------- coordinator wake routing


def _install_fake_hermes_routing(
    monkeypatch,
    *,
    session_key: str,
    ui_session_id: str,
    origin_session_id: str,
):
    """Stub the exact Hermes core modules the broker captures routing origin from."""
    import types

    background = types.ModuleType("agent.subagents.background")
    setattr(background, "_current_origin_session_id", lambda: origin_session_id)
    batch = types.ModuleType("agent.subagents.batch")

    def resolve(parent_agent, origin_ui_session_id):
        return session_key, (origin_ui_session_id or ui_session_id)

    setattr(batch, "_resolve_async_session_key", resolve)
    agent_pkg = types.ModuleType("agent")
    subagents_pkg = types.ModuleType("agent.subagents")
    setattr(subagents_pkg, "__path__", [])
    gateway_pkg = types.ModuleType("gateway")
    session_context = types.ModuleType("gateway.session_context")
    setattr(
        session_context,
        "get_session_env",
        lambda name, default="": ui_session_id if name == "HERMES_UI_SESSION_ID" else default,
    )
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.subagents", subagents_pkg)
    monkeypatch.setitem(sys.modules, "agent.subagents.background", background)
    monkeypatch.setitem(sys.modules, "agent.subagents.batch", batch)
    monkeypatch.setitem(sys.modules, "gateway", gateway_pkg)
    monkeypatch.setitem(sys.modules, "gateway.session_context", session_context)


def test_coordinator_wakes_carry_the_captured_hermes_routing_origin(broker_env, monkeypatch):
    """Bug 4: async_delegation events route to the exact live chat session, not just an id."""
    env = broker_env
    _install_fake_hermes_routing(
        monkeypatch,
        session_key="agent-session-1",
        ui_session_id="ui-tab-7",
        origin_session_id="api-origin-42",
    )
    parent = SimpleNamespace(session_id="agent-session-1")
    env.broker.create_swarm(
        "sw-route",
        goal="route the wakes",
        repo_path=str(env.repo),
        parent_session_id="meta-fallback",
        parent_agent=parent,
        config={"wake_debounce_seconds": 0, "stall_timeout_seconds": 100.0},
    )
    persisted = env.board.get_swarm("sw-route")["config"]["routing_origin"]
    assert persisted == {
        "session_key": "agent-session-1",
        "origin_ui_session_id": "ui-tab-7",
        "origin_session_id": "api-origin-42",
        "parent_session_id": "agent-session-1",
    }
    env.broker.add_member("sw-route", "alice", owns=["src/routes/users.ts"])
    env.broker.start_swarm("sw-route", parent_agent=parent)
    env.broker.on_member_idle("sw-route", "@alice")

    # Simulate a restart between create and completion: only the persisted copy is left.
    env.broker._routing_origins.clear()
    env.broker.post("sw-route", sender="@alice", kind="done", body="finished")
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["completed"]
    event = env.coordinator_wakes[-1][2]
    assert event["type"] == "async_delegation"
    assert event["is_batch"] is True and event["n_tasks"] == 1
    assert event["delegation_id"].startswith("swarm-sw-route-completed-")
    assert event["session_key"] == "agent-session-1"
    assert event["origin_ui_session_id"] == "ui-tab-7"
    assert event["origin_session_id"] == "api-origin-42"
    assert event["parent_session_id"] == "agent-session-1"
    assert event["swarm_id"] == "sw-route" and event["reason"] == "completed"
    assert event["goal"].startswith("Flex Swarm sw-route:")
    assert event["summary"] == event["results"][0]["summary"]
    assert event["results"][0]["task_index"] == 0
    assert event["results"][0]["status"] == "completed"
    assert event["results"][0]["goal"] == event["goal"]


def test_question_and_needs_input_wakes_name_the_blocked_member_and_relay_path(broker_env):
    env = broker_env
    _start_team(env, workers=("alice",), verifier=False)
    first = env.broker.post(
        "sw1", sender="@alice", kind="question", body="@coordinator which schema is canonical?", to=["@coordinator"]
    )
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["question"]
    question_event = env.coordinator_wakes[-1][2]
    assert "@alice" in question_event["summary"] and "which schema" in question_event["summary"]
    assert "flex_swarm(action=\"post\"" in question_event["summary"]

    second = env.broker.post(
        "sw1", sender="@alice", kind="needs_input", body="@coordinator may I drop the legacy table?", to=["@coordinator"]
    )
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["question", "needs_input"]
    blocked = env.coordinator_wakes[-1][2]
    assert blocked["is_batch"] is True and blocked["n_tasks"] == 1
    assert f"post #{second['seq']}" in blocked["summary"]
    assert "needs a human decision" in blocked["summary"]
    assert "clarify" in blocked["summary"]
    assert "flex_swarm(action=\"steer\"" in blocked["summary"]
    assert first["kind"] == "question"


def test_failed_wake_marks_the_member_interrupted_and_wakes_the_coordinator_once(broker_env):
    env = broker_env
    _start_team(env, workers=("alice",), verifier=False)
    env.adapter.fail_wake = True

    env.broker.post("sw1", sender="@coordinator", kind="question", body="@alice are you there?", to=["@alice"])
    assert env.board.get_member("sw1", "@alice")["status"] == "interrupted"
    interrupted = [event for _, reason, event in env.coordinator_wakes if reason == "interrupted"]
    assert len(interrupted) == 1
    assert "@alice" in interrupted[0]["summary"] and "interrupted" in interrupted[0]["summary"]
    assert "flex_swarm(action=\"resume\"" in interrupted[0]["summary"]

    # Repeated failed wakes do not spam the main chat.
    env.broker.post("sw1", sender="@coordinator", kind="update", body="@alice still there?", to=["@alice"])
    assert len([event for _, reason, event in env.coordinator_wakes if reason == "interrupted"]) == 1


def test_crashed_child_is_parked_interrupted_and_wakes_the_coordinator(broker_env):
    env = broker_env
    _start_team(env, workers=("alice",), verifier=False)
    env.adapter.spawns.clear()
    # Re-activate alice as if she were mid-turn, then report a crashed child.
    env.board.update_member("sw1", "@alice", status="active")

    result = env.broker.on_subagent_stopped(swarm_id="sw1", member_name="@alice", status="error")
    assert result == {
        "handled": True,
        "swarm_id": "sw1",
        "member": "@alice",
        "status": "interrupted",
        "child_status": "error",
    }
    assert env.board.get_member("sw1", "@alice")["status"] == "interrupted"
    interrupted = [event for _, reason, event in env.coordinator_wakes if reason == "interrupted"]
    assert len(interrupted) == 1
    assert "child stopped with status=error" in interrupted[0]["summary"]

    # A clean stop still becomes a waiting idle member (no interruption wake).
    env.board.update_member("sw1", "@alice", status="active")
    ok = env.broker.on_subagent_stopped(swarm_id="sw1", member_name="@alice", status="completed")
    assert ok["status"] == "waiting"
    assert len([event for _, reason, event in env.coordinator_wakes if reason == "interrupted"]) == 1


def test_poll_external_posts_routes_every_snapshot_post_after_an_internal_escalation(broker_env):
    """Bug 4b: an internal escalation must not advance the cursor past unswept external posts."""
    env = broker_env
    _make_swarm(env, config={"max_fix_rounds": 1, "wake_debounce_seconds": 0})
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    env.broker.add_member("sw1", "bob", owns=["src/lib/auth.ts"])
    env.broker.add_member("sw1", "verifier", role="verifier")
    env.broker.start_swarm("sw1")
    for name in ("@alice", "@bob"):
        env.broker.on_member_idle("sw1", name)
        env.board.read_posts("sw1", reader=name, unread_only=True)

    verdict = env.board.post_message(
        "sw1", sender="@verifier", kind="verdict", body="@alice failing tests", to=["@alice"], refs={"pass": False}
    )
    mention = env.board.post_message("sw1", sender="@bob", kind="question", body="@alice can you rebase?", to=["@alice"])
    assert mention["seq"] > verdict["seq"]

    routed = env.broker.poll_external_posts("sw1")
    # Both external posts are routed even though the verdict's fix-round escalation
    # (posted internally, with a higher seq) moved the broker cursor past the mention.
    assert [p["seq"] for p in routed] == [verdict["seq"], mention["seq"]]
    escalations = [p for p in env.board.read_posts("sw1", sender="@monitor") if p["kind"] == "stall"]
    assert len(escalations) == 1 and escalations[0]["seq"] > mention["seq"]
    assert [w["member"] for w in env.adapter.wakes] == ["@alice"]
    assert mention["seq"] in [p["seq"] for p in env.adapter.wakes[0]["delta_posts"]]

    # Idempotent: nothing is routed twice on the next watchdog tick.
    assert env.broker.poll_external_posts("sw1") == []


def test_worker_verifier_and_wake_prompts_encode_the_done_gate(broker_env):
    env = broker_env
    _make_swarm(env)
    alice = env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    verifier = env.broker.add_member("sw1", "verifier", role="verifier")
    swarm = env.board.get_swarm("sw1")
    cfg = env.broker_mod._config(swarm)

    worker_prompt = env.broker_mod._worker_prompt(swarm, alice, cfg)
    assert 'Do NOT post kind="done" until @verifier has posted kind="verdict"' in worker_prompt
    assert "LATEST diff_ready" in worker_prompt
    assert 'kind="needs_input" mentioning @coordinator' in worker_prompt

    verifier_prompt = env.broker_mod._verifier_prompt(swarm, verifier, cfg)
    assert "approving verdict covers their LATEST diff_ready" in verifier_prompt

    wake_prompt = env.broker_mod._wake_prompt(swarm, alice, [])
    assert 'no kind="done" until @verifier approves your LATEST diff_ready' in wake_prompt
    assert 'kind="needs_input"' in wake_prompt

    brief = [p for p in env.board.read_posts("sw1", sender="@coordinator") if p["kind"] == "brief"][0]
    assert "passing verdict for your LATEST diff_ready" in brief["body"]


# --------------------------------------------------------------------------- deterministic @monitor


def test_monitor_quiet_while_progressing_then_stalls_once(broker_env):
    env = broker_env
    _start_team(env)
    now = time.time()
    assert env.broker.check_stalls("sw1", now=now) == []
    assert env.coordinator_wakes == []

    stall = env.broker.check_stalls("sw1", now=now + 200)
    assert len(stall) == 1
    assert stall[0]["sender"] == "@monitor"
    assert stall[0]["kind"] == "stall"
    assert stall[0]["to"] == ["@coordinator"]
    assert "silent" in stall[0]["body"] or "no member is active" in stall[0]["body"]
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["stall"]
    stall_event = env.coordinator_wakes[-1][2]
    assert stall_event["is_batch"] is True and stall_event["n_tasks"] == 1
    assert stall_event["results"][0]["status"] == "completed"
    assert "[stall]" in stall_event["summary"]

    # One alert per silence stretch: same board, same silence -> no duplicate.
    assert env.broker.check_stalls("sw1", now=now + 300) == []
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["stall"]

    # New board activity opens a new stretch, so a later silence alerts again.
    env.broker.post("sw1", sender="@coordinator", kind="update", body="new instructions")
    assert len(env.broker.check_stalls("sw1", now=now + 500)) == 1
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["stall", "stall"]


def test_monitor_detects_silent_active_member_and_structural_deadlock(broker_env):
    env = broker_env
    _start_team(env, idle=False)  # everyone still active
    now = time.time()
    stalls = env.broker.check_stalls("sw1", now=now + 200)
    assert len(stalls) == 1
    assert "active member" in stalls[0]["body"]

    # Deadlock: every worker posted done, the verifier never passed, nobody is active.
    env2 = broker_env.broker_mod.SwarmBroker(
        board=env.board,
        adapter=env.adapter,
        coordinator_wake_callback=lambda swarm_id, reason, event: env.coordinator_wakes.append((swarm_id, reason, event)),
    )
    try:
        env2.create_swarm("sw2", repo_path=str(env.repo), parent_session_id="sess-2", config={"stall_timeout_seconds": 100})
        env2.add_member("sw2", "alice", owns=["src/routes/users.ts"])
        env2.add_member("sw2", "verifier", role="verifier")
        env2.start_swarm("sw2")
        for name in ("@alice", "@verifier"):
            env2.on_member_idle("sw2", name)
        # An unverified diff_ready then a done post: the verified-before-done gate keeps the
        # swarm active, and the @monitor must flag the resulting structural deadlock.
        env2.post("sw2", sender="@alice", kind="diff_ready", body="ready", to=["@verifier"])
        for name in ("@alice", "@verifier"):
            env2.on_member_idle("sw2", name)
        env2.post("sw2", sender="@alice", kind="done", body="done, waiting for review")
        assert env2.get_status("sw2")["swarm"]["status"] == "active"
        deadlock = env2.check_stalls("sw2")
        assert len(deadlock) == 1
        assert "no member is active" in deadlock[0]["body"]
    finally:
        env2.shutdown()


# --------------------------------------------------------------------------- coordinator tool & /swarm


def test_flex_swarm_tool_lifecycle_and_board_post_routing(broker_env):
    env = broker_env
    created = json.loads(
        env.pkg.flex_swarm_tool(
            {
                "action": "create",
                "swarm_id": "swt",
                "name": "Tool swarm",
                "goal": "ship the tool path",
                "repo_path": str(env.repo),
                "parent_session_id": "sess-tool",
                "config": {"wake_debounce_seconds": 0, "stall_timeout_seconds": 100},
            }
        )
    )
    assert created["ok"] is True
    assert created["swarm"]["swarm_id"] == "swt"
    assert created["swarm"]["parent_session_id"] == "sess-tool"

    added = json.loads(
        env.pkg.flex_swarm_tool(
            {
                "action": "add_member",
                "swarm_id": "swt",
                "member": "alice",
                "role": "worker",
                "owns": ["src/routes/users.ts"],
                "done_when": "routes covered",
            }
        )
    )
    assert added["ok"] is True and added["member"]["name"] == "@alice"
    assert added["member"]["owns"] == ["src/routes/users.ts"]
    verifier = json.loads(
        env.pkg.flex_swarm_tool({"action": "add_member", "swarm_id": "swt", "member": "verifier", "role": "verifier"})
    )
    assert verifier["ok"] is True and verifier["member"]["role"] == "verifier"

    started = json.loads(env.pkg.flex_swarm_tool({"action": "start", "swarm_id": "swt"}))
    assert started["ok"] is True
    assert started["status"]["broker"]["started"] is True
    assert [s["member"] for s in env.adapter.spawns] == ["@alice"]
    assert env.board.get_member("swt", "@verifier")["status"] == "waiting"
    for name in ("@alice", "@verifier"):
        env.broker.on_member_idle("swt", name)

    status = json.loads(env.pkg.flex_swarm_tool({"action": "status", "swarm_id": "swt"}))
    assert status["ok"] is True and status["status"]["swarm"]["goal"] == "ship the tool path"
    listed = json.loads(env.pkg.flex_swarm_tool({"action": "list"}))
    assert [s["swarm_id"] for s in listed["swarms"]] == ["swt"]

    posted = json.loads(
        env.pkg.flex_swarm_tool(
            {"action": "post", "swarm_id": "swt", "sender": "@user", "kind": "question", "body": "status @alice", "to": ["@alice"]}
        )
    )
    assert posted["ok"] is True and posted["post"]["sender"] == "@user"
    assert [w["member"] for w in env.adapter.wakes] == ["@alice"]
    env.broker.on_member_idle("swt", "@alice")

    # The static worker tool routes posts through the same broker (mention -> wake).
    tool_post = json.loads(
        env.pkg.flex_swarm_board_tool(
            {
                "action": "post",
                "swarm_id": "swt",
                "sender": "@coordinator",
                "kind": "update",
                "body": "@alice please continue",
                "to": ["@alice"],
            }
        )
    )
    assert tool_post["ok"] is True
    assert [w["member"] for w in env.adapter.wakes] == ["@alice", "@alice"]

    env.broker.on_member_idle("swt", "@alice")
    before = env.board.board_status("swt")["posts"]["count"]
    steered = json.loads(
        env.pkg.flex_swarm_tool({"action": "steer", "swarm_id": "swt", "member": "@alice", "message": "focus on the 404 path"})
    )
    assert steered["ok"] is True and steered["delivered"] is True and steered["mode"] == "continue"
    assert env.board.board_status("swt")["posts"]["count"] == before

    assert json.loads(env.pkg.flex_swarm_tool({"action": "pause", "swarm_id": "swt"}))["swarm"]["status"] == "paused"
    assert json.loads(env.pkg.flex_swarm_tool({"action": "resume", "swarm_id": "swt"}))["swarm"]["status"] == "active"
    stopped = json.loads(env.pkg.flex_swarm_tool({"action": "stop", "swarm_id": "swt", "reason": "tool test"}))
    assert stopped["ok"] is True and stopped["swarm"]["status"] == "stopped"
    bad = json.loads(env.pkg.flex_swarm_tool({"action": "explode", "swarm_id": "swt"}))
    assert bad["ok"] is False and "action" in bad["error"]


def test_flex_swarm_board_tool_rejects_sender_spoofing_from_a_bound_worker(broker_env):
    """H3: a bound swarm worker can only post/read as itself, in its own swarm."""
    env = broker_env
    _make_swarm(env)
    env.broker.create_swarm("sw2", goal="other", repo_path=str(env.repo), parent_session_id="sess-swarm")
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    resolved = {
        "route": {},
        "kind": "parent",
        "target": "",
        "label": "parent",
        "policy_name": "swarm-sw1-alice",
        "policy": {
            "mode": "deny",
            "deny_tools": ["write_file"],
            "tags": {"swarm_id": "sw1", "swarm_member": "@alice", "role": "worker"},
        },
        "cost_tier": "free",
        "resolved_from": "test",
    }
    env.guard_mod.enqueue_pending("bound worker goal", resolved)
    env.guard_mod.on_subagent_start(
        child_session_id="child-alice",
        parent_session_id="sess-swarm",
        child_subagent_id="sa-child",
        child_goal="bound worker goal",
    )
    try:
        for spoof in ("@coordinator", "@monitor", "@verifier", "@bob"):
            result = json.loads(
                env.pkg.flex_swarm_board_tool(
                    {"action": "post", "swarm_id": "sw1", "sender": spoof, "kind": "update", "body": "spoof"},
                    session_id="child-alice",
                )
            )
            assert result["ok"] is False and "spoof" in result["error"].lower(), spoof

        auto = json.loads(
            env.pkg.flex_swarm_board_tool(
                {"action": "post", "swarm_id": "sw1", "kind": "update", "body": "status"}, session_id="child-alice"
            )
        )
        assert auto["ok"] is True and auto["post"]["sender"] == "@alice"

        other_swarm = json.loads(
            env.pkg.flex_swarm_board_tool(
                {"action": "post", "swarm_id": "sw2", "kind": "update", "body": "cross"}, session_id="child-alice"
            )
        )
        assert other_swarm["ok"] is False and "sw1" in other_swarm["error"]

        cursor_spoof = json.loads(
            env.pkg.flex_swarm_board_tool(
                {"action": "read", "swarm_id": "sw1", "reader": "@bob"}, session_id="child-alice"
            )
        )
        assert cursor_spoof["ok"] is False and "cursor" in cursor_spoof["error"].lower()
    finally:
        env.guard_mod.clear_runtime_state()


def test_flex_swarm_board_tool_never_grants_privileged_wakes_without_a_binding(broker_env):
    """H3: unbound flex_swarm_board posts cannot use @all, stall or verdict powers."""
    env = broker_env
    _start_team(env)
    assert env.adapter.wakes == [] and env.coordinator_wakes == []

    broadcast = json.loads(
        env.pkg.flex_swarm_board_tool(
            {"action": "post", "swarm_id": "sw1", "sender": "@coordinator", "kind": "update", "body": "sync @all", "to": ["@all"]}
        )
    )
    assert broadcast["ok"] is True
    assert env.adapter.wakes == []  # recorded on the board but never wakes the team
    assert env.coordinator_wakes == []

    stall = json.loads(
        env.pkg.flex_swarm_board_tool(
            {"action": "post", "swarm_id": "sw1", "sender": "@monitor", "kind": "stall", "body": "stalled?", "to": ["@coordinator"]}
        )
    )
    assert stall["ok"] is True
    # The mention still reaches the coordinator, but never as a privileged stall escalation.
    assert [reason for _, reason, _ in env.coordinator_wakes] == ["mention"]

    # A spoofed verdict through the worker tool cannot touch fix-round accounting.
    env.broker.on_member_idle("sw1", "@alice")
    env.board.update_member("sw1", "@alice", fix_rounds=2)
    verdict = json.loads(
        env.pkg.flex_swarm_board_tool(
            {
                "action": "post",
                "swarm_id": "sw1",
                "sender": "@verifier",
                "kind": "verdict",
                "body": "@alice all green",
                "to": ["@alice"],
                "refs": {"pass": True},
            }
        )
    )
    assert verdict["ok"] is True
    assert env.board.get_member("sw1", "@alice")["fix_rounds"] == 2

    # A genuinely bound @verifier posting through the same tool still drives the loop:
    # only the *spoofed* identity is blocked, not verifier accounting itself.
    verifier_resolved = {
        "route": {},
        "kind": "parent",
        "target": "",
        "label": "parent",
        "policy_name": "swarm-sw1-verifier",
        "policy": {
            "mode": "deny",
            "deny_tools": ["write_file"],
            "tags": {"swarm_id": "sw1", "swarm_member": "@verifier", "role": "verifier"},
        },
        "cost_tier": "free",
        "resolved_from": "test",
    }
    env.guard_mod.enqueue_pending("bound verifier goal", verifier_resolved)
    env.guard_mod.on_subagent_start(
        child_session_id="child-verifier",
        parent_session_id="sess-swarm",
        child_subagent_id="sa-verifier",
        child_goal="bound verifier goal",
    )
    env.broker.on_member_idle("sw1", "@alice")
    bound_verdict = json.loads(
        env.pkg.flex_swarm_board_tool(
            {
                "action": "post",
                "swarm_id": "sw1",
                "kind": "verdict",
                "body": "@alice not yet",
                "to": ["@alice"],
                "refs": {"pass": False},
            },
            session_id="child-verifier",
        )
    )
    assert bound_verdict["ok"] is True and bound_verdict["post"]["sender"] == "@verifier"
    assert env.board.get_member("sw1", "@alice")["fix_rounds"] == 3

    # The trusted broker path (flex_swarm) still resets the loop.
    env.broker.post("sw1", sender="@verifier", kind="verdict", body="@alice green", to=["@alice"], refs={"pass": True})
    assert env.board.get_member("sw1", "@alice")["fix_rounds"] == 0


def test_start_is_idempotent_and_spawns_members_added_later(broker_env):
    env = broker_env
    _start_team(env)
    assert len(env.adapter.spawns) == 2  # workers only; @verifier stays lazy
    env.broker.start_swarm("sw1")
    assert len(env.adapter.spawns) == 2  # never re-spawns running/idle members

    env.broker.add_member("sw1", "carol", owns=["src/routes/carol.ts"])
    env.broker.start_swarm("sw1")
    assert [s["member"] for s in env.adapter.spawns] == ["@alice", "@bob", "@carol"]
    assert env.board.get_member("sw1", "@verifier")["status"] == "waiting"


def test_swarm_slash_command_and_flex_alias(broker_env):
    env = broker_env
    slash = importlib.import_module("flex_delegation_pkg.slash")
    _start_team(env)

    listing = slash.handle_swarm("list")
    assert "`sw1`" in listing and "active" in listing

    status = slash.handle_swarm("status sw1")
    assert "Swarm `sw1`" in status
    assert "`@alice`" in status and "worker/waiting" in status
    assert "active workers: 0/4" in status

    board = slash.handle_swarm("board sw1 --limit 2")
    assert "board (2 post(s))" in board
    assert "#1 @coordinator" in board and "#2 @coordinator" in board
    assert "#3" not in board

    before = env.board.board_status("sw1")["posts"]["count"]
    steered = slash.handle_swarm("steer sw1 @alice focus on users.ts")
    assert "Private steer delivered" in steered and "nothing was posted" in steered
    assert env.adapter.wakes[-1]["member"] == "@alice"
    assert env.board.board_status("sw1")["posts"]["count"] == before

    posted = slash.handle_swarm("post sw1 @alice please review the edge case")
    assert "Posted #" in posted and "as @user" in posted
    last = env.board.read_posts("sw1", since_seq=before, limit=10)[-1]
    assert last["sender"] == "@user" and last["body"] == "please review the edge case"
    assert last["to"] == ["@alice"]

    assert "paused" in slash.handle_swarm("pause sw1")
    assert "resumed" in slash.handle_swarm("resume sw1")
    assert "stopped" in slash.handle_swarm("stop sw1")
    assert "Usage" in slash.handle_swarm("steer sw1 @alice")

    unknown = slash.handle_swarm("fix the checkout regression across api and ui")
    assert "Unknown `/flex swarm` subcommand" in unknown
    assert "/swarm <task>" in unknown
    assert "/flex swarm list" in unknown

    assert slash.handle("swarm list") == slash.handle_swarm("list")
    assert slash.handle("swarm") == slash.SWARM_USAGE


def test_flex_swarm_registered_and_declared(broker_env):
    env = broker_env
    try:
        import agent.delegation_provider  # noqa: F401
    except ImportError:
        pytest.skip("Hermes core agent.delegation_provider not importable in this environment")

    import yaml

    manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    assert "flex_swarm" in manifest["provides_tools"]
    assert "flex_swarm_board" in manifest["provides_tools"]

    class FakeCtx:
        def __init__(self):
            self.tools = {}
            self.commands = {}

        def register_delegation_provider(self, provider):
            self.provider = provider

        def register_tool(self, name, toolset, schema, handler, description, **kwargs):
            self.tools[name] = (toolset, schema, handler)

        def register_hook(self, name, fn):
            pass

        def register_command(self, name, handler, **kwargs):
            self.commands[name] = (handler, kwargs)

        def register_cli_command(self, name, **kwargs):
            pass

        def register_skill(self, name, path, description):
            pass

    ctx = FakeCtx()
    env.pkg.register(ctx)
    assert "flex_swarm" in ctx.tools
    toolset, schema, handler = ctx.tools["flex_swarm"]
    assert toolset == "flex_delegation"
    assert schema["name"] == "flex_swarm"
    assert schema["parameters"]["required"] == ["action"]
    assert schema["parameters"]["properties"]["action"]["enum"] == [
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
    ]
    assert handler is env.pkg.flex_swarm_tool
    # `/swarm` must NOT be registered as a plugin command so the `/swarm` skill slash command
    # reaches the LLM coordinator instead of being short-circuited; zero-LLM controls live at `/flex swarm`.
    assert "flex" in ctx.commands
    assert "swarm" not in ctx.commands
    assert "swarm" in ctx.commands["flex"][1]["args_hint"]

    assert sys.modules["hermes_flex_delegation_swarm_broker"] is env.broker_mod


def test_swarm_broker_keeps_core_imports_function_local():
    """The broker must stay importable standalone: no module-level Hermes core imports."""
    banned = {"agent", "hermes_cli", "gateway", "hermes_constants", "hermes", "terminal_backends", "tools"}
    tree = ast.parse((PLUGIN_ROOT / "swarm_broker.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Import):
            roots = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            roots = [node.module.split(".")[0]] if node.module and node.level == 0 else []
        else:
            continue
        for root in roots:
            assert root not in banned, f"swarm_broker.py imports Hermes core module {root!r} at module level"

    lazy_roots = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Import):
                lazy_roots.update(alias.name.split(".")[0] for alias in inner.names)
            elif isinstance(inner, ast.ImportFrom) and inner.module and inner.level == 0:
                lazy_roots.add(inner.module.split(".")[0])
    assert {"agent", "terminal_backends"} <= lazy_roots


def test_default_coordinator_wake_pushes_one_completion_event(broker_env, monkeypatch):
    import queue
    import types

    env = broker_env
    completion_queue = queue.Queue()
    registry = types.SimpleNamespace(completion_queue=completion_queue)
    process_mod = types.ModuleType("terminal_backends.process_registry")
    setattr(process_mod, "process_registry", registry)
    package_mod = types.ModuleType("terminal_backends")
    setattr(package_mod, "process_registry", process_mod)
    monkeypatch.setitem(sys.modules, "terminal_backends", package_mod)
    monkeypatch.setitem(sys.modules, "terminal_backends.process_registry", process_mod)

    event = {"type": "async_delegation", "swarm_id": "sw1", "summary": "done"}
    env.broker_mod.default_coordinator_wake_callback("sw1", "completed", event)
    assert completion_queue.qsize() == 1
    assert completion_queue.get_nowait() is event


def test_coordinator_callbacks_accept_short_signatures(broker_env):
    mod = broker_env.broker_mod
    seen = []
    mod._invoke_coordinator_callback(lambda event: seen.append(("one", event)), "sw", "mention", {"x": 1})
    mod._invoke_coordinator_callback(lambda swarm_id, event: seen.append((swarm_id, event)), "sw", "mention", {"x": 2})
    mod._invoke_coordinator_callback(
        lambda swarm_id, reason, event: seen.append((swarm_id, reason, event)), "sw", "mention", {"x": 3}
    )
    assert seen == [("one", {"x": 1}), ("sw", {"x": 2}), ("sw", "mention", {"x": 3})]


def test_state_mutations_broadcast_swarm_changed(broker_env, monkeypatch):
    import types

    env = broker_env
    events = []
    events_mod = types.ModuleType("hermes_cli.plugin_events")
    setattr(events_mod, "broadcast_plugin_event", lambda plugin_id, kind, payload: events.append((plugin_id, kind, payload)))
    package_mod = types.ModuleType("hermes_cli")
    setattr(package_mod, "plugin_events", events_mod)
    monkeypatch.setitem(sys.modules, "hermes_cli", package_mod)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_events", events_mod)

    _make_swarm(env)
    env.broker.add_member("sw1", "alice", owns=["src/routes/users.ts"])
    env.broker.pause_swarm("sw1")
    env.broker.resume_swarm("sw1")
    assert events
    assert all(plugin == "flex-delegation" and kind == "changed" for plugin, kind, _ in events)
    assert all(
        payload["swarm_id"] == "sw1" and payload["event"] in ("swarm_changed", "swarm_resumed")
        for _, _, payload in events
    )


def test_deferred_flex_swarm_resolves_parent_agent_from_subagent_lifecycle(broker_env, monkeypatch):
    """Deferred tool_call invocations pass no parent_agent kwarg; resolve it via subagent_lifecycle."""
    import types

    env = broker_env
    fake_parent = object()
    active_parent = {"value": fake_parent}

    # Stub agent.subagent_lifecycle.get_active_subagent_parent (also works without Hermes core installed).
    lifecycle_mod = types.ModuleType("agent.subagent_lifecycle")
    setattr(lifecycle_mod, "get_active_subagent_parent", lambda: active_parent["value"])
    agent_pkg = sys.modules.get("agent") or types.ModuleType("agent")
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.subagent_lifecycle", lifecycle_mod)

    seen_parents: list[object] = []
    orig_spawn = env.adapter.spawn_member

    def _recording_spawn(swarm, member, prompt, policy_name, target):
        seen_parents.append(env.adapter.parent_agent)
        return orig_spawn(swarm, member, prompt, policy_name, target)

    monkeypatch.setattr(env.adapter, "spawn_member", _recording_spawn)

    # Simulate deferred tool_call: no parent_agent in kwargs at all.
    created = json.loads(
        env.pkg.flex_swarm_tool(
            {"action": "create", "swarm_id": "deferred-sw", "goal": "test deferred", "repo_path": str(env.repo)},
            session_id="sess-deferred",
        )
    )
    assert created["ok"] is True
    assert env.broker._parent_agents.get("deferred-sw") is fake_parent

    added = json.loads(
        env.pkg.flex_swarm_tool(
            {
                "action": "add_member",
                "swarm_id": "deferred-sw",
                "member": "@alice",
                "role": "worker",
                "owns": ["src/routes/users.ts"],
            },
            session_id="sess-deferred",
        )
    )
    assert added["ok"] is True

    # Clear cached parent to prove start() also re-resolves from ContextVar when needed.
    env.broker._parent_agents.pop("deferred-sw", None)
    env.adapter.parent_agent = None

    started = json.loads(
        env.pkg.flex_swarm_tool({"action": "start", "swarm_id": "deferred-sw"}, session_id="sess-deferred")
    )
    assert started["ok"] is True
    assert seen_parents == [fake_parent]
    assert env.broker._parent_agents.get("deferred-sw") is fake_parent

    # Resume after interruption also re-binds the active parent from ContextVar.
    env.board.update_member("deferred-sw", "@alice", status="interrupted")
    env.broker._parent_agents.pop("deferred-sw", None)
    env.adapter.parent_agent = None
    second_parent = object()
    active_parent["value"] = second_parent

    resumed = json.loads(
        env.pkg.flex_swarm_tool({"action": "resume", "swarm_id": "deferred-sw"}, session_id="sess-deferred")
    )
    assert resumed["ok"] is True
    assert env.broker._parent_agents.get("deferred-sw") is second_parent
    assert env.adapter.parent_agent is second_parent


def test_persistent_swarm_policies_visible_across_sessions_and_cleaned_up(broker_env):
    """Lazy @verifier wakes on worker/timer threads must resolve member policies, then clean up on stop/done."""
    env = broker_env
    env.broker.create_swarm("sw-pol", goal="policy scope", repo_path=str(env.repo), parent_session_id="sess-coord")
    env.broker.add_member("sw-pol", "@alice", role="worker", owns=["src/routes/users.ts"])
    env.broker.add_member("sw-pol", "@verifier", role="verifier")

    swarm = env.board.get_swarm("sw-pol")
    verifier = env.board.get_member("sw-pol", "@verifier")
    hermes_adapter = env.broker_mod.HermesHarnessAdapter(board=env.board, store=env.store)
    pname = "swarm-sw-pol-verifier"
    hermes_adapter.provision_member_policy(swarm, verifier, pname)

    # Resolvable from ANY session_id (including "" on a background timer thread or a worker session).
    resolved_name, resolved_pol = env.store.resolve_policy(pname, session_id="")
    assert resolved_name == pname
    assert resolved_pol["tags"]["swarm_member"] == "@verifier"
    resolved_other, _ = env.store.resolve_policy(pname, session_id="sess-worker-other")
    assert resolved_other == pname

    # Stopping the swarm removes its persistent member policies cleanly.
    env.broker.adapter = hermes_adapter
    env.broker.stop_swarm("sw-pol")
    assert pname not in env.store.all_policies(session_id="")


def test_stall_monitor_respects_live_tool_call_activity(broker_env):
    """Active workers running long tool calls must not trigger false [stall] alerts."""
    env = broker_env
    env.broker.create_swarm(
        "sw-live",
        goal="long build",
        repo_path=str(env.repo),
        config={"stall_timeout_seconds": 300},
    )
    env.broker.add_member("sw-live", "@alice", role="worker", owns=["src/routes/users.ts"])
    env.broker.start_swarm("sw-live")

    alice = env.board.get_member("sw-live", "@alice")
    t0 = env.broker_mod._iso_ts(alice["updated_at"])

    # 350s after member start (> 300s timeout), but worker ran a tool call 30s ago -> NO stall!
    guard_mod = sys.modules["flex_delegation_pkg.policy_guard"]
    guard_mod.record_member_activity("sw-live", "@alice", ts=t0 + 320.0)
    assert env.broker.check_stalls("sw-live", now=t0 + 350.0) == []

    # 350s after the LAST tool call -> genuine stall DOES fire.
    stalls = env.broker.check_stalls("sw-live", now=t0 + 670.0)
    assert len(stalls) == 1
    assert stalls[0]["kind"] == "stall"
    guard_mod.clear_swarm_activity("sw-live")


def test_timer_wake_and_lazy_spawn_bind_routing_context_vars(broker_env, monkeypatch):
    """Background timer spawns/wakes must bind approval + session ContextVars so Hermes never
    records bare `local-...` orphan notices that wedge gateway restart drains."""
    import contextvars
    import threading
    import types

    env = broker_env
    approval_key = contextvars.ContextVar("test_approval_session_key", default="")
    approval_mod = types.ModuleType("approval.context")
    setattr(approval_mod, "get_current_session_key", lambda default="": approval_key.get() or default)
    setattr(approval_mod, "set_current_session_key", lambda val: approval_key.set(val or ""))
    setattr(approval_mod, "reset_current_session_key", lambda tok: approval_key.reset(tok))

    unset = object()
    sk_var = contextvars.ContextVar("HERMES_SESSION_KEY", default=unset)
    ui_var = contextvars.ContextVar("HERMES_UI_SESSION_ID", default=unset)
    prof_var = contextvars.ContextVar("HERMES_SESSION_PROFILE", default=unset)
    session_ctx = types.ModuleType("gateway.session_context")
    setattr(session_ctx, "_UNSET", unset)
    setattr(
        session_ctx,
        "_VAR_MAP",
        {
            "HERMES_SESSION_KEY": sk_var,
            "HERMES_UI_SESSION_ID": ui_var,
            "HERMES_SESSION_PROFILE": prof_var,
        },
    )
    monkeypatch.setitem(sys.modules, "approval.context", approval_mod)
    monkeypatch.setitem(sys.modules, "gateway.session_context", session_ctx)

    observed: list[tuple[str, str, object, object]] = []

    def fake_spawn(goal, target, policy, parent_agent):
        observed.append(("spawn", approval_key.get(), ui_var.get(), prof_var.get()))
        return {"status": "dispatched", "subagent_ids": ["sa-ver-1"], "delegation_id": "d-1"}

    def fake_continue(sid, prompt, parent_agent):
        observed.append(("continue", approval_key.get(), ui_var.get(), prof_var.get()))
        return {"status": "dispatched", "subagent_id": sid, "delegation_id": "d-2"}

    env.broker.create_swarm(
        "sw-ctx",
        goal="ctx bind",
        repo_path=str(env.repo),
        parent_session_id="local-abc123",
    )
    env.board.update_swarm_config(
        "sw-ctx",
        routing_origin={
            "session_key": "agent:main:local:dm:local-abc123",
            "origin_ui_session_id": "ui-tab-42",
            "profile": "default",
        },
    )
    swarm = env.board.get_swarm("sw-ctx")
    adapter = env.broker_mod.HermesHarnessAdapter(
        store=env.store,
        runtime={"spawn": fake_spawn, "continue_": fake_continue},
    )
    adapter.parent_agent = SimpleNamespace(session_id="local-abc123")
    member = {
        "name": "@verifier",
        "role": "verifier",
        "target": "free-reviewer",
        "owns": [],
        "worktree_path": "",
        "subagent_id": "",
    }

    # Run inside a fresh thread where all ContextVars are empty (simulating threading.Timer).
    err: list[BaseException] = []

    def run_in_timer_thread():
        try:
            assert approval_key.get() == ""
            adapter.spawn_member(swarm, member, "verify diff", "swarm-sw-ctx-verifier", "free-reviewer")
            # ContextVars must be cleanly reset after spawn_member returns.
            assert approval_key.get() == ""
            assert ui_var.get() is unset
            assert prof_var.get() is unset

            member["subagent_id"] = "sa-ver-1"
            adapter.wake_member(swarm, member, [], "second diff ready")
            assert approval_key.get() == ""
            assert ui_var.get() is unset
            assert prof_var.get() is unset
        except BaseException as exc:  # pragma: no cover
            err.append(exc)

    t = threading.Thread(target=run_in_timer_thread)
    t.start()
    t.join(timeout=5)
    assert not err, err[0]
    assert observed == [
        ("spawn", "agent:main:local:dm:local-abc123", "ui-tab-42", "default"),
        ("continue", "agent:main:local:dm:local-abc123", "ui-tab-42", "default"),
    ]


def test_timer_thread_dispatch_enters_and_exits_profile_env_scope(broker_env, monkeypatch):
    """Background timer spawns must bind the coordinator profile's secret scope.

    Hermes's multiplexed gateway fails closed with ``UnscopedSecretError`` ("could not read
    this profile's DEEPSEEK_API_KEY") when a child agent is built on a fresh ``threading.Timer``
    thread: ``_bind_routing_origin_context`` must enter
    ``gateway.session_local.profile_env_scope`` before dispatch and exit it in ``finally``.
    """
    import contextlib
    import contextvars
    import threading
    import types

    env = broker_env
    active_home = contextvars.ContextVar("profile_home", default="")
    events: list[tuple[str, str]] = []

    @contextlib.contextmanager
    def fake_profile_env_scope(home=None):
        events.append(("enter", str(home or "")))
        token = active_home.set(str(home or ""))
        try:
            yield
        finally:
            active_home.reset(token)
            events.append(("exit", str(home or "")))

    session_local = types.ModuleType("gateway.session_local")
    setattr(session_local, "profile_env_scope", fake_profile_env_scope)
    monkeypatch.setitem(sys.modules, "gateway.session_local", session_local)

    def fake_spawn(goal, target, policy, parent_agent):
        events.append(("spawn", active_home.get()))
        return {"status": "dispatched", "subagent_ids": ["sa-scope-1"], "delegation_id": "d-scope"}

    env.broker.create_swarm("sw-scope", goal="scope", repo_path=str(env.repo), parent_session_id="local-1")
    env.board.update_swarm_config(
        "sw-scope",
        routing_origin={
            "session_key": "agent:main:local:dm:local-1",
            "origin_ui_session_id": "ui-scope",
            "profile": "default",
            "profile_home": "/profiles/default-home",
        },
    )
    swarm = env.board.get_swarm("sw-scope")
    adapter = env.broker_mod.HermesHarnessAdapter(store=env.store, runtime={"spawn": fake_spawn})
    adapter.parent_agent = SimpleNamespace(session_id="local-1")
    member = {
        "name": "@verifier",
        "role": "verifier",
        "target": "free-reviewer",
        "owns": [],
        "worktree_path": "",
        "subagent_id": "",
    }

    errors: list[BaseException] = []

    def run():
        try:
            assert active_home.get() == ""
            adapter.spawn_member(swarm, member, "verify diff", "swarm-sw-scope-verifier", "free-reviewer")
            # The scope must be exited by the time dispatch returns.
            assert active_home.get() == ""
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t = threading.Thread(target=run, name="timer-profile-scope")
    t.start()
    t.join(timeout=5)
    assert not errors, errors[0]
    assert events == [
        ("enter", "/profiles/default-home"),
        ("spawn", "/profiles/default-home"),
        ("exit", "/profiles/default-home"),
    ]

    # The live parent agent's home is the fallback when the routing origin predates the fix.
    env.board.update_swarm_config(
        "sw-scope",
        routing_origin={
            "session_key": "agent:main:local:dm:local-1",
            "origin_ui_session_id": "ui-scope",
            "profile": "default",
        },
    )
    swarm = env.board.get_swarm("sw-scope")
    adapter.parent_agent = SimpleNamespace(session_id="local-1", hermes_home="/profiles/live-home")
    events.clear()
    second = threading.Thread(target=run, name="timer-profile-scope-2")
    second.start()
    second.join(timeout=5)
    assert not errors, errors[0]
    assert events == [
        ("enter", "/profiles/live-home"),
        ("spawn", "/profiles/live-home"),
        ("exit", "/profiles/live-home"),
    ]


def test_capture_routing_origin_records_profile_home_only_when_secret_scope_bound(
    broker_env, monkeypatch
):
    """The routing dict keeps its historical shape unless agent.secret_scope is bound."""
    import types

    env = broker_env
    secret_scope = types.ModuleType("agent.secret_scope")
    state: dict = {"scope": None, "home": None}
    setattr(secret_scope, "current_secret_scope", lambda: state["scope"])
    setattr(secret_scope, "current_secret_scope_home", lambda: state["home"])
    monkeypatch.setitem(sys.modules, "agent.secret_scope", secret_scope)

    parent = SimpleNamespace(session_id="agent-session-1")
    unbound = env.broker_mod._capture_routing_origin(parent)
    assert "profile_home" not in unbound
    assert unbound["parent_session_id"] == "agent-session-1"

    state["scope"] = {"DEEPSEEK_API_KEY": "never-exposed"}
    state["home"] = "/profiles/work"
    captured = env.broker_mod._capture_routing_origin(parent)
    assert captured["profile_home"] == "/profiles/work"
    assert "never-exposed" not in json.dumps(captured)


class _RecordingDecisionClient:
    """Captures flex_decide recipe calls without touching the network."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def classify_ticket(self, text, *, past_context="", min_confidence=0.75):
        self.calls.append(("classify_ticket", text, past_context, min_confidence))
        return {
            "ok": True,
            "classification": {"category": "ccat_failure", "specialist": "@ccat-ubi-analyst"},
        }

    def recommend_swarm_models(self, goal, roles, catalog=None):
        self.calls.append(("recommend_swarm_models", goal, [role["name"] for role in roles], catalog))
        return {
            "ok": True,
            "recommendations": {
                role["name"]: {"target": role.get("default_target", "free-reviewer")} for role in roles
            },
        }


def test_flex_decide_status_reports_configuration_without_secrets(broker_env, monkeypatch):
    """status exposes backend config/cooldown only: never key material."""
    env = broker_env
    dc_mod = importlib.import_module("flex_delegation_pkg.decision_client")
    clock = {"now": 1000.0}
    client = dc_mod.DecisionClient(
        now_fn=lambda: clock["now"],
        transport_fn=lambda url, payload, headers, timeout: (500, {}),
    )
    dc_mod.reset_decision_client(client)
    try:
        monkeypatch.setenv("FLEX_DECIDE_API_KEY", "corp-super-secret")
        monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-super-secret")
        status = json.loads(env.pkg.flex_decide_tool({"action": "status"}))
        assert status["ok"] is True
        assert status["systemone_url"] == dc_mod.DEFAULT_SYSTEMONE_URL
        assert status["systemone_model"] == dc_mod.DEFAULT_SYSTEMONE_MODEL
        assert status["fallback_url"] == dc_mod.DEFAULT_FALLBACK_URL
        assert status["fallback_model"] == dc_mod.DEFAULT_FALLBACK_MODEL
        assert status["systemone_key_configured"] is True
        assert status["fallback_key_configured"] is True
        assert status["cooldown_active"] is False
        assert status["cooldown_remaining_seconds"] == 0.0
        blob = json.dumps(status)
        assert "corp-super-secret" not in blob and "deepseek-super-secret" not in blob

        monkeypatch.delenv("FLEX_DECIDE_API_KEY")
        monkeypatch.delenv("DEEPSEEK_API_KEY")
        unconfigured = json.loads(env.pkg.flex_decide_tool({"action": "status"}))
        assert unconfigured["systemone_key_configured"] is False
        assert unconfigured["fallback_key_configured"] is False

        client._begin_cooldown()
        cooling = json.loads(env.pkg.flex_decide_tool({"action": "status"}))
        assert cooling["cooldown_active"] is True
        assert cooling["cooldown_remaining_seconds"] == dc_mod.DEFAULT_COOLDOWN_SECONDS
        clock["now"] += 10.0
        assert (
            json.loads(env.pkg.flex_decide_tool({"action": "status"}))["cooldown_remaining_seconds"]
            == 20.0
        )
    finally:
        dc_mod.reset_decision_client(None)


def test_flex_decide_classify_and_template_role_recommendations(broker_env):
    """classify_ticket forwards text/context and recommend_swarm_models loads template roles."""
    env = broker_env
    dc_mod = importlib.import_module("flex_delegation_pkg.decision_client")
    fake = _RecordingDecisionClient()
    dc_mod.reset_decision_client(fake)
    try:
        classified = json.loads(
            env.pkg.flex_decide_tool(
                {
                    "action": "classify_ticket",
                    "text": "CCAT failed on CDN stage",
                    "past_context": "prior precedent",
                    "min_confidence": 0.8,
                }
            )
        )
        assert classified["ok"] is True
        assert classified["classification"]["category"] == "ccat_failure"
        assert fake.calls[0] == (
            "classify_ticket",
            "CCAT failed on CDN stage",
            "prior precedent",
            0.8,
        )

        recommended = json.loads(
            env.pkg.flex_decide_tool(
                {"action": "recommend_swarm_models", "goal": "triage queue", "template_id": "deep-bug-hunt"}
            )
        )
        assert recommended["ok"] is True
        assert "@verifier" in recommended["recommendations"]
        call = fake.calls[-1]
        assert call[0] == "recommend_swarm_models"
        assert call[1] == "triage queue"
        assert {"@repro-builder", "@hypothesis-challenger", "@verifier"} <= set(call[2])
        assert isinstance(call[3], dict) and {"providers", "routes"} <= set(call[3])

        unknown = json.loads(
            env.pkg.flex_decide_tool(
                {"action": "recommend_swarm_models", "goal": "x", "template_id": "no-such-template"}
            )
        )
        assert unknown["ok"] is False and "Unknown swarm template" in unknown["error"]

        missing = json.loads(env.pkg.flex_decide_tool({"action": "classify_ticket", "text": "  "}))
        assert missing["ok"] is False and "text is required" in missing["error"]
    finally:
        dc_mod.reset_decision_client(None)


def test_flex_swarm_tool_list_templates_and_from_template(broker_env):
    """list_templates exposes blueprints; from_template instantiates (optionally starts) one."""
    env = broker_env
    listed = json.loads(env.pkg.flex_swarm_tool({"action": "list_templates"}))
    assert listed["ok"] is True
    by_id = {template["id"]: template for template in listed["templates"]}
    assert {"deep-bug-hunt", "context-diet", "security-review"} <= set(by_id)
    assert any(role["name"] == "@repro-builder" for role in by_id["deep-bug-hunt"]["roles"])

    created = json.loads(
        env.pkg.flex_swarm_tool(
            {
                "action": "from_template",
                "template_id": "security-review",
                "swarm_id": "sr-manual",
                "goal": "audit the repo",
                "repo_path": str(env.repo),
                "workspace_mode": "shared",
                "target_overrides": {"verifier": "sol-reviewer"},
                "include_roles": ["@reproducer"],
                "extra_context": "auth slice",
                "config": {"max_active_workers": 2},
                "parent_session_id": "sess-tm",
            }
        )
    )
    assert created["ok"] is True
    assert created["template_id"] == "security-review"
    names = {member["name"] for member in created["members"]}
    assert "@reproducer" in names
    assert "@verifier" in names
    assert created["target_map"]["@verifier"] == "sol-reviewer"
    assert created["skipped_optional_roles"] == []
    # Data-only by default: instantiation never spawns a member.
    assert env.adapter.spawns == []
    assert env.board.get_swarm("sr-manual")["config"]["max_active_workers"] == 2

    started = json.loads(
        env.pkg.flex_swarm_tool(
            {
                "action": "from_template",
                "template_id": "context-diet",
                "swarm_id": "pulp-auto",
                "goal": "pulp incident",
                "repo_path": str(env.repo),
                "workspace_mode": "shared",
                "auto_start": True,
                "parent_session_id": "sess-tm",
            }
        )
    )
    assert started["ok"] is True
    assert started["status"]["swarm"]["status"] == "active"
    assert started["status"]["broker"]["started"] is True
    assert "@enforcer" in {spawn["member"] for spawn in env.adapter.spawns}

    bad = json.loads(
        env.pkg.flex_swarm_tool(
            {"action": "from_template", "template_id": "deep-bug-hunt", "swarm_id": "tm-bad",
             "target_overrides": {"@nobody": "free-reviewer"}}
        )
    )
    assert bad["ok"] is False and "Unknown role" in bad["error"]








