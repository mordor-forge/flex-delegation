"""Behavior tests for Flex Swarm crash recovery and explicit resume (Ticket T4).

Seam 1 (per the Flex Swarm spec): a real SQLite Shared Board plus in-process
brokers. Process 1 launches a swarm; a brand new broker (fresh process
generation, empty in-memory session policies) reads the same ``board.db``.
Startup reconciliation must mark stale ``active`` members ``interrupted`` with
ZERO adapter calls, and ``/swarm resume`` must explicitly resume only the
unfinished members.
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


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


class RecordingAdapter:
    """Records every harness action; asserts recovery never dispatches silently."""

    def __init__(self, tag: str, policy_provisioner=None):
        self.tag = tag
        self.policy_provisioner = policy_provisioner
        self.spawns: list[dict] = []
        self.wakes: list[dict] = []
        self.resumes: list[dict] = []
        self.steers: list[dict] = []
        self.stops: list[dict] = []
        self.policy_calls: list[dict] = []
        self.resume_modes: dict[str, str] = {}

    def ensure_member_policy(self, swarm, member, policy_name):
        self.policy_calls.append({"swarm_id": swarm["swarm_id"], "member": member["name"], "policy": policy_name})
        if self.policy_provisioner is not None:
            return self.policy_provisioner.provision_member_policy(swarm, member, policy_name)
        return {"name": policy_name}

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
        return {
            "subagent_id": f"{self.tag}-spawn-{member['name'][1:]}-{len(self.spawns)}",
            "status": "dispatched",
        }

    def wake_member(self, swarm, member, delta_posts, prompt):
        self.wakes.append(
            {
                "swarm_id": swarm["swarm_id"],
                "member": member["name"],
                "delta_posts": list(delta_posts),
                "prompt": prompt,
            }
        )
        return {"subagent_id": member.get("subagent_id") or f"{self.tag}-wake-{member['name'][1:]}", "status": "dispatched"}

    def resume_member(self, swarm, member, delta_posts, prompt):
        self.resumes.append(
            {
                "swarm_id": swarm["swarm_id"],
                "member": member["name"],
                "delta_posts": list(delta_posts),
                "prompt": prompt,
            }
        )
        return {
            "subagent_id": f"{self.tag}-resume-{member['name'][1:]}",
            "status": "dispatched",
            "mode": self.resume_modes.get(member["name"], "continue"),
        }

    def steer_member(self, swarm, member, message):
        self.steers.append({"swarm_id": swarm["swarm_id"], "member": member["name"], "message": message})
        return {"delivered": True, "mode": "steer"}

    def stop_member(self, swarm, member, reason):
        self.stops.append({"swarm_id": swarm["swarm_id"], "member": member["name"], "reason": reason})
        return True


@pytest.fixture()
def recovery_env(hermes_env, tmp_path):
    home, pkg, store_mod, guard_mod = hermes_env
    board_mod = importlib.import_module("flex_delegation_pkg.swarm_board")
    broker_mod = importlib.import_module("flex_delegation_pkg.swarm_broker")
    recovery_mod = importlib.import_module("flex_delegation_pkg.swarm_recovery")
    repo = make_repo(tmp_path)
    board = board_mod.get_board_store()
    adapter1 = RecordingAdapter("gen1")
    broker1 = broker_mod.SwarmBroker(
        board=board,
        adapter=adapter1,
        generation="gen-1",
        coordinator_wake_callback=lambda swarm_id, reason, event: None,
    )
    adapter2 = RecordingAdapter("gen2")
    adapter2.policy_provisioner = broker_mod.HermesHarnessAdapter(board=board, store=store_mod.get_store())
    broker2 = broker_mod.SwarmBroker(
        board=board,
        adapter=adapter2,
        generation="gen-2",
        coordinator_wake_callback=lambda swarm_id, reason, event: None,
    )
    broker_mod.reset_swarm_broker(broker1)
    yield SimpleNamespace(
        home=home,
        pkg=pkg,
        store=store_mod.get_store(),
        store_mod=store_mod,
        guard_mod=guard_mod,
        repo=repo,
        board=board,
        board_mod=board_mod,
        broker_mod=broker_mod,
        recovery=recovery_mod,
        adapter1=adapter1,
        adapter2=adapter2,
        broker1=broker1,
        broker2=broker2,
    )
    broker1.shutdown()
    broker2.shutdown()
    broker_mod.reset_swarm_broker(None)


def seed_process1(env, swarm_id: str = "sw1"):
    """Process 1: four workers launched; @a running, @b waiting with an unread mention,
    @c waiting with no unread posts, @d retired."""
    b = env.broker1
    b.create_swarm(
        swarm_id,
        name="Restart swarm",
        goal="Survive a gateway restart and resume only unfinished work",
        repo_path=str(env.repo),
        parent_session_id="sess-restart",
        config={"wake_debounce_seconds": 0, "stall_timeout_seconds": 100.0},
    )
    specs = [
        ("a", ["src/routes/users.ts"], "Implement the users route end to end."),
        ("b", ["src/lib/auth.ts"], "Harden the auth middleware and cover the edge case."),
        ("c", ["src/routes/admin.ts"], "Finish the admin route."),
        ("d", ["tests/test_users.py"], "Add regression tests."),
    ]
    for name, owns, brief in specs:
        b.add_member(swarm_id, name, role="worker", owns=owns, brief=brief)
    spawns_before = len(env.adapter1.spawns)
    b.start_swarm(swarm_id)
    assert [s["member"] for s in env.adapter1.spawns[spawns_before:]] == [f"@{name}" for name, _, _ in specs]

    for member in env.board.list_members(swarm_id):
        if member["role"] in ("worker", "verifier"):
            b.on_member_idle(swarm_id, member["name"])
    # Every member read its public brief before the incident.
    for name in ("@a", "@b", "@c", "@d"):
        env.board.read_posts(swarm_id, reader=name, unread_only=True)

    # Process 1 was still running @a when the gateway died; @d had already finished.
    env.board.update_member(swarm_id, "@a", status="active", owner_generation="gen-1")
    env.board.update_member(swarm_id, "@d", status="retired")
    mention = env.board.post(
        swarm_id,
        sender="@coordinator",
        kind="question",
        body="@b please confirm the auth edge case before you finish",
        to=["@b"],
    )
    return mention


def _members(env, swarm_id="sw1"):
    return {m["name"]: m for m in env.board.list_members(swarm_id)}


def _install_plugin_event_capture(monkeypatch):
    import types

    events = []
    events_mod = types.ModuleType("hermes_cli.plugin_events")
    events_mod.broadcast_plugin_event = lambda plugin_id, kind, payload: events.append((plugin_id, kind, payload))
    package_mod = types.ModuleType("hermes_cli")
    package_mod.plugin_events = events_mod
    monkeypatch.setitem(sys.modules, "hermes_cli", package_mod)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_events", events_mod)
    return events


# --------------------------------------------------------------------------- startup reconciliation


def test_startup_reconciliation_marks_only_stale_active_members_interrupted(recovery_env):
    env = recovery_env
    seed_process1(env)
    env.broker1.shutdown()  # process death

    before = _members(env)
    assert before["@a"]["status"] == "active"
    assert before["@a"]["owner_generation"] == "gen-1"
    assert before["@a"]["subagent_id"]
    assert before["@b"]["status"] == "waiting"
    assert before["@c"]["status"] == "waiting"
    assert before["@d"]["status"] == "retired"
    posts_before = env.board.board_status("sw1")["posts"]["count"]

    summary = env.recovery.reconcile_startup(env.board, "gen-2")
    assert summary["reconciled_swarms"] == ["sw1"]
    assert summary["interrupted_members"] == {"sw1": ["@a"]}

    after = _members(env)
    assert after["@a"]["status"] == "interrupted"
    assert after["@a"]["subagent_id"] == before["@a"]["subagent_id"]  # kept for continue_subagent
    assert after["@b"]["status"] == "waiting"
    assert after["@c"]["status"] == "waiting"
    assert after["@d"]["status"] == "retired"

    # Zero boot-time spend: reconciliation has no adapter and makes no dispatch calls.
    assert env.adapter2.spawns == [] and env.adapter2.wakes == [] and env.adapter2.resumes == []
    assert env.adapter2.policy_calls == []

    # One deterministic @monitor note records the restart without waking anyone.
    notices = env.board.read_posts("sw1", since_seq=posts_before, limit=10)
    assert len(notices) == 1
    notice = notices[0]
    assert notice["sender"] == "@monitor"
    assert notice["kind"] == "update"
    assert notice["to"] == ["@coordinator", "@a"]
    assert "@a" in notice["body"] and "interrupted" in notice["body"]
    assert "resume" in notice["body"].lower()

    # Idempotent: a second reconciliation neither re-interrupts nor duplicates the notice.
    again = env.recovery.reconcile_startup(env.board, "gen-2")
    assert again == {"reconciled_swarms": [], "interrupted_members": {}}
    assert env.board.board_status("sw1")["posts"]["count"] == posts_before + 1
    assert _members(env)["@a"]["status"] == "interrupted"


def test_reconcile_skips_terminal_swarms_and_can_skip_the_notice(recovery_env):
    env = recovery_env
    seed_process1(env, "sw-done")
    env.board.set_swarm_status("sw-done", "done")
    seed_process1(env, "sw-live")
    env.broker1.shutdown()
    posts_before = env.board.board_status("sw-live")["posts"]["count"]

    summary = env.recovery.reconcile_startup(env.board, "gen-2", post_notice=False)
    assert summary["interrupted_members"] == {"sw-live": ["@a"]}
    assert summary["reconciled_swarms"] == ["sw-live"]
    # Terminal swarms are never touched, even with a stale active member.
    assert _members(env, "sw-done")["@a"]["status"] == "active"
    assert env.board.board_status("sw-live")["posts"]["count"] == posts_before


def test_reconcile_never_interrupts_members_owned_by_a_live_pid(recovery_env):
    """H1: a second process's reconcile skips members whose owner PID is still alive."""
    env = recovery_env
    seed_process1(env)
    env.broker1.shutdown()
    # A live process on this host owns the active member (our own PID stands in for it).
    env.board.update_member("sw1", "@a", status="active", owner_generation=f"{os.getpid()}-deadbeef")
    summary = env.broker2.reconcile_startup(post_notice=False)
    assert summary == {"reconciled_swarms": [], "interrupted_members": {}}
    assert _members(env)["@a"]["status"] == "active"

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=60)
    env.board.update_member("sw1", "@a", status="active", owner_generation=f"{dead.pid}-deadbeef")
    summary = env.broker2.reconcile_startup(post_notice=False)
    assert summary["interrupted_members"] == {"sw1": ["@a"]}
    assert _members(env)["@a"]["status"] == "interrupted"


# --------------------------------------------------------------------------- resume planning


def test_plan_resume_selects_interrupted_and_unread_waiting_members_only(recovery_env):
    env = recovery_env
    mention = seed_process1(env)
    env.broker1.shutdown()
    env.recovery.reconcile_startup(env.board, "gen-2", post_notice=False)

    cursors_before = {name: m["last_read_seq"] for name, m in _members(env).items()}
    plan = env.recovery.plan_resume(env.board, "sw1")
    assert plan["swarm_id"] == "sw1"
    assert plan["swarm_status"] == "active"
    assert [row["name"] for row in plan["members"]] == ["@a", "@b"]

    a, b = plan["members"]
    assert a["status"] == "interrupted" and a["reason"] == "interrupted"
    assert [p["seq"] for p in a["delta_posts"]] == [mention["seq"]]
    assert a["unread_mentions"] == []  # general delta, not a mention of @a
    assert b["status"] == "waiting" and b["reason"] == "unread_mentions"
    assert [p["seq"] for p in b["delta_posts"]] == [mention["seq"]]
    assert b["unread_mentions"] == [mention["seq"]]

    skipped = {row["name"]: row["reason"] for row in plan["skipped"]}
    assert skipped == {"@c": "waiting without unread mentions", "@d": "retired"}
    assert "@coordinator" not in skipped and "@monitor" not in skipped

    # Planning is a read: no cursor advanced and nothing posted.
    assert {name: m["last_read_seq"] for name, m in _members(env).items()} == cursors_before


def test_plan_resume_all_mention_only_counts_from_coordinator_or_monitor(recovery_env):
    env = recovery_env
    env.broker1.create_swarm(
        "all-swarm",
        goal="all mention privilege",
        repo_path=str(env.repo),
        parent_session_id="sess-all",
        config={"wake_debounce_seconds": 0},
    )
    env.broker1.add_member("all-swarm", "x", owns=["src/lib/auth.ts"])
    env.board.update_member("all-swarm", "@x", status="waiting")
    env.board.read_posts("all-swarm", reader="@x", unread_only=True)

    env.board.post("all-swarm", sender="@user", kind="update", body="@all please wake", to=["@all"])
    plan = env.recovery.plan_resume(env.board, "all-swarm")
    assert plan["members"] == []

    wake = env.board.post("all-swarm", sender="@monitor", kind="update", body="@all status check", to=["@all"])
    plan = env.recovery.plan_resume(env.board, "all-swarm")
    assert [row["name"] for row in plan["members"]] == ["@x"]
    assert wake["seq"] in [p["seq"] for p in plan["members"][0]["delta_posts"]]


# --------------------------------------------------------------------------- explicit resume


def test_execute_resume_reprovisions_policies_and_never_wakes_finished_members(recovery_env, monkeypatch):
    env = recovery_env
    mention = seed_process1(env)
    env.broker1.shutdown()
    env.store.clear_session("sess-restart")  # session policies lived only in Process 1's memory
    with pytest.raises(env.store_mod.FlexDelegationError):
        env.store.resolve_policy("swarm-sw1-a", session_id="sess-restart")

    env.recovery.reconcile_startup(env.board, "gen-2")
    events = _install_plugin_event_capture(monkeypatch)
    cursor_before = _members(env)["@b"]["last_read_seq"]

    summary = env.broker2.resume_swarm("sw1")
    assert summary["swarm_id"] == "sw1"
    assert summary["status"] == "active"
    assert summary["resumed"] == ["@a", "@b"]
    assert summary["mode_by_member"] == {"@a": "continue", "@b": "continue"}
    assert {row["name"]: row["reason"] for row in summary["skipped"]} == {
        "@c": "waiting without unread mentions",
        "@d": "retired",
    }

    # Only the unfinished members were dispatched, each through resume_member.
    assert [r["member"] for r in env.adapter2.resumes] == ["@a", "@b"]
    assert env.adapter2.spawns == [] and env.adapter2.wakes == []
    # Both members' ownership jails were re-provisioned in this process generation.
    assert {c["member"]: c["policy"] for c in env.adapter2.policy_calls} == {
        "@a": "swarm-sw1-a",
        "@b": "swarm-sw1-b",
    }
    assert env.store.resolve_policy("swarm-sw1-a", session_id="sess-restart")[1]["allow_write_paths"] == [
        "src/routes/users.ts"
    ]
    assert env.store.resolve_policy("swarm-sw1-b", session_id="sess-restart")[1]["allow_write_paths"] == [
        "src/lib/auth.ts"
    ]

    resumes = {r["member"]: r for r in env.adapter2.resumes}
    assert "Implement the users route end to end." in resumes["@a"]["prompt"]
    assert "restart" in resumes["@a"]["prompt"].lower()
    assert "please confirm the auth edge case" in resumes["@b"]["prompt"]
    assert [p["seq"] for p in resumes["@b"]["delta_posts"]][0] == mention["seq"]

    members = _members(env)
    assert members["@a"]["status"] == "active"
    assert members["@a"]["owner_generation"] == "gen-2"
    assert members["@a"]["subagent_id"] == "gen2-resume-a"
    assert members["@b"]["status"] == "active"
    assert members["@b"]["owner_generation"] == "gen-2"
    assert members["@b"]["subagent_id"] == "gen2-resume-b"
    assert members["@c"]["status"] == "waiting"
    assert members["@d"]["status"] == "retired"
    # The adapter owns delivering the delta; the member's own read cursor is untouched.
    assert members["@b"]["last_read_seq"] == cursor_before

    # The broker is live again: watchdog running and both members wake-eligible later.
    assert "sw1" in env.broker2._started
    assert {"@a", "@b"} <= env.broker2._spawned["sw1"]
    assert env.broker2._monitor_thread is not None
    assert ("flex-delegation", "changed", {"event": "swarm_resumed", "swarm_id": "sw1"}) in events


def test_resume_keeps_verifier_waiting_until_a_diff_ready_needs_review(recovery_env):
    """Bug 2: an interrupted/waiting verifier is only resumed for an unverified diff."""
    env = recovery_env
    b = env.broker1
    b.create_swarm(
        "sw-lazy",
        goal="lazy verifier resume",
        repo_path=str(env.repo),
        parent_session_id="sess-lazy",
        config={"wake_debounce_seconds": 0, "stall_timeout_seconds": 100.0},
    )
    b.add_member("sw-lazy", "alice", owns=["src/routes/users.ts"], brief="Implement users.")
    b.add_member("sw-lazy", "verifier", role="verifier")
    b.start_swarm("sw-lazy")
    assert [s["member"] for s in env.adapter1.spawns] == ["@alice"]  # lazy verifier
    b.on_member_idle("sw-lazy", "@alice")
    env.board.read_posts("sw-lazy", reader="@alice", unread_only=True)

    # Even with an unread @verifier mention, no diff exists yet -> stay waiting.
    env.board.post("sw-lazy", sender="@alice", kind="question", body="@verifier which suite?", to=["@verifier"])
    env.board.update_member("sw-lazy", "@verifier", status="interrupted")
    plan = env.recovery.plan_resume(env.board, "sw-lazy")
    assert "@verifier" not in [row["name"] for row in plan["members"]]
    reasons = {row["name"]: row["reason"] for row in plan["skipped"]}
    assert "no unverified diff_ready" in reasons["@verifier"]

    # A real (unverified) diff_ready re-arms the verifier for resume.
    diff = env.board.post("sw-lazy", sender="@alice", kind="diff_ready", body="ready", to=["@verifier"])
    plan = env.recovery.plan_resume(env.board, "sw-lazy")
    rows = {row["name"]: row for row in plan["members"]}
    assert rows["@verifier"]["status"] == "interrupted"
    assert diff["seq"] in [p["seq"] for p in rows["@verifier"]["delta_posts"]]

    # A verifier that already read the diff but idled without a verdict is still a resume
    # candidate: the unverified slice (not the unread cursor) is what matters.
    env.board.read_posts("sw-lazy", reader="@verifier", unread_only=True)
    env.board.update_member("sw-lazy", "@verifier", status="waiting")
    plan = env.recovery.plan_resume(env.board, "sw-lazy")
    rows = {row["name"]: row for row in plan["members"]}
    assert rows["@verifier"]["reason"] == "unverified_diff_ready"
    assert rows["@verifier"]["status"] == "waiting"

    # An approving verdict for the latest diff parks it again (lazy, 0 tokens).
    env.board.post("sw-lazy", sender="@verifier", kind="verdict", body="@alice ok", to=["@alice"], refs={"pass": True})
    plan = env.recovery.plan_resume(env.board, "sw-lazy")
    assert "@verifier" not in [row["name"] for row in plan["members"]]
    reasons = {row["name"]: row["reason"] for row in plan["skipped"]}
    assert "no unverified diff_ready" in reasons["@verifier"]

    # execute_resume proves it never dispatches the verifier and parks it at `waiting`.
    env.board.update_member("sw-lazy", "@verifier", status="interrupted")
    summary = env.recovery.execute_resume(env.broker1, "sw-lazy")
    assert "@verifier" not in summary["resumed"]
    assert all(row["member"] != "@verifier" for row in env.adapter1.resumes)
    parked = env.board.get_member("sw-lazy", "@verifier")
    assert parked["status"] == "waiting"
    assert parked["subagent_id"] == ""


def test_execute_resume_does_resume_a_verifier_with_an_unverified_diff(recovery_env):
    env = recovery_env
    b = env.broker1
    b.create_swarm(
        "sw-review",
        goal="resume the reviewer",
        repo_path=str(env.repo),
        parent_session_id="sess-review",
        config={"wake_debounce_seconds": 0},
    )
    b.add_member("sw-review", "alice", owns=["src/routes/users.ts"], brief="Implement users.")
    b.add_member("sw-review", "verifier", role="verifier")
    env.board.read_posts("sw-review", reader="@alice", unread_only=True)
    env.board.post("sw-review", sender="@alice", kind="diff_ready", body="ready", to=["@verifier"])
    env.board.update_member("sw-review", "@verifier", status="interrupted")
    env.broker1.shutdown()

    summary = env.broker2.resume_swarm("sw-review")
    assert "@verifier" in summary["resumed"]
    assert [row["member"] for row in env.adapter2.resumes] == ["@verifier"]
    assert "review" in env.adapter2.resumes[0]["prompt"].lower()
    member = env.board.get_member("sw-review", "@verifier")
    assert member["status"] == "active"
    assert member["owner_generation"] == "gen-2"


def test_resume_prompts_encode_the_done_gate_and_needs_input(recovery_env):
    env = recovery_env
    env.broker1.create_swarm(
        "sw-prompt",
        goal="prompt contract",
        repo_path=str(env.repo),
        parent_session_id="sess-prompt",
    )
    env.broker1.add_member("sw-prompt", "alice", owns=["src/routes/users.ts"], brief="Implement users.")
    env.broker1.add_member("sw-prompt", "verifier", role="verifier")
    swarm = env.board.get_swarm("sw-prompt")
    alice = env.board.get_member("sw-prompt", "@alice")
    verifier = env.board.get_member("sw-prompt", "@verifier")

    worker_prompt = env.recovery._resume_prompt(env.board, swarm, alice, [], "a test")
    assert 'Do NOT post kind="done" until @verifier approves your LATEST diff_ready' in worker_prompt
    assert 'kind="needs_input" mentioning @coordinator' in worker_prompt

    verifier_prompt = env.recovery._resume_prompt(env.board, swarm, verifier, [], "a test")
    assert "approving verdict covers their LATEST diff_ready" in verifier_prompt


def test_resume_swarm_activates_a_paused_swarm(recovery_env):
    env = recovery_env
    seed_process1(env)
    env.broker1.shutdown()
    env.recovery.reconcile_startup(env.board, "gen-2", post_notice=False)
    env.board.set_swarm_status("sw1", "paused")

    summary = env.broker2.resume_swarm("sw1")
    assert summary["status"] == "active"
    assert summary["resumed"] == ["@a", "@b"]
    assert env.board.get_swarm("sw1")["status"] == "active"


def test_resume_never_duplicates_a_live_member_of_the_current_generation(recovery_env):
    env = recovery_env
    seed_process1(env)  # @a is still active under generation gen-1
    adapter = RecordingAdapter("same-gen")
    broker = env.broker_mod.SwarmBroker(
        board=env.board,
        adapter=adapter,
        generation="gen-1",
        coordinator_wake_callback=lambda swarm_id, reason, event: None,
    )
    try:
        summary = broker.resume_swarm("sw1")
        assert summary["resumed"] == ["@b"]
        assert summary["mode_by_member"] == {"@b": "continue"}
        skipped = {row["name"]: row["reason"] for row in summary["skipped"]}
        assert skipped["@a"] == "active"
        assert all(row["member"] != "@a" for row in adapter.resumes)
        assert _members(env)["@a"]["status"] == "active"
        assert _members(env)["@b"]["status"] == "active"
    finally:
        broker.shutdown()


def test_terminal_swarms_reject_resume_through_broker_tool_and_slash(recovery_env):
    env = recovery_env
    env.broker1.create_swarm(
        "sw-terminal",
        goal="already finished",
        repo_path=str(env.repo),
        parent_session_id="sess-terminal",
    )
    env.broker1.add_member("sw-terminal", "a", owns=["src/routes/users.ts"])
    env.board.set_swarm_status("sw-terminal", "done")
    env.broker1.shutdown()
    env.broker_mod.reset_swarm_broker(env.broker2)

    with pytest.raises(env.store_mod.FlexDelegationError, match="done"):
        env.broker2.resume_swarm("sw-terminal")
    assert env.adapter2.resumes == [] and env.adapter2.spawns == []

    tool = json.loads(env.pkg.flex_swarm_tool({"action": "resume", "swarm_id": "sw-terminal"}))
    assert tool["ok"] is False
    assert "done" in tool["error"]

    slash = importlib.import_module("flex_delegation_pkg.slash")
    output = slash.handle_swarm("resume sw-terminal")
    assert output.startswith("swarm:") and "done" in output

    env.board.set_swarm_status("sw-terminal", "stopped")
    with pytest.raises(env.store_mod.FlexDelegationError, match="stopped"):
        env.broker2.resume_swarm("sw-terminal")

    # Explicit opt-in allows an inspection-only resume summary, still with no dispatch.
    allowed = env.recovery.execute_resume(env.broker2, "sw-terminal", allow_terminal=True)
    assert allowed["resumed"] == [] and allowed["status"] == "stopped"
    assert env.adapter2.resumes == [] and env.adapter2.spawns == [] and env.adapter2.wakes == []


def test_flex_swarm_tool_and_slash_expose_the_rich_resume_summary(recovery_env):
    env = recovery_env
    seed_process1(env, "sw-tool")
    seed_process1(env, "sw-slash")
    env.broker1.shutdown()
    env.recovery.reconcile_startup(env.board, "gen-2", post_notice=False)
    env.broker_mod.reset_swarm_broker(env.broker2)

    tool = json.loads(env.pkg.flex_swarm_tool({"action": "resume", "swarm_id": "sw-tool"}))
    assert tool["ok"] is True
    payload = tool["swarm"]
    assert payload["resumed"] == ["@a", "@b"]
    assert payload["mode_by_member"] == {"@a": "continue", "@b": "continue"}
    assert {row["name"] for row in payload["skipped"]} == {"@c", "@d"}

    slash = importlib.import_module("flex_delegation_pkg.slash")
    output = slash.handle_swarm("resume sw-slash")
    assert "Swarm `sw-slash` resumed" in output
    resumed_line = next(line for line in output.splitlines() if line.startswith("Resumed:"))
    assert "@a" in resumed_line and "@b" in resumed_line
    assert "@c" not in resumed_line and "@d" not in resumed_line
    skipped_line = next(line for line in output.splitlines() if line.startswith("Skipped:"))
    assert "@c" in skipped_line and "@d" in skipped_line


# --------------------------------------------------------------------------- Hermes adapter fallback


def test_hermes_adapter_resume_continues_when_possible_else_respawns(recovery_env):
    env = recovery_env
    env.broker1.create_swarm(
        "adapter-swarm",
        goal="resume me",
        repo_path=str(env.repo),
        parent_session_id="sess-adapter",
        config={"wake_debounce_seconds": 0},
    )
    env.broker1.add_member("adapter-swarm", "a", owns=["src/routes/users.ts"], brief="Implement users.")
    env.board.update_member(
        "adapter-swarm",
        "@a",
        status="interrupted",
        subagent_id="sa-old",
        owner_generation="gen-1",
    )
    swarm = env.board.get_swarm("adapter-swarm")
    member = env.board.get_member("adapter-swarm", "@a")
    env.store.clear_session("sess-adapter")
    resume_prompt = "Resume @a on adapter-swarm. Original brief: Implement users."

    # continue_subagent says the child is no longer resumable -> clean re-spawn.
    continue_calls: list[tuple] = []
    spawn_calls: list[dict] = []

    def continue_unresumable(subagent_id, message, parent_agent):
        continue_calls.append((subagent_id, message))
        return json.dumps(
            {"error": "No finished subagent 'sa-old' in this conversation's spawn tree can be continued. Spawn a new task instead."}
        )

    def fake_spawn(goal, target, policy, parent_agent):
        spawn_calls.append({"goal": goal, "target": target, "policy": policy})
        return json.dumps({"status": "dispatched", "delegation_id": "dlg-new"})

    adapter = env.broker_mod.HermesHarnessAdapter(
        board=env.board,
        store=env.store,
        runtime={"continue_": continue_unresumable, "spawn": fake_spawn, "find_subagent": lambda d: "sa-new" if d == "dlg-new" else ""},
    )
    result = adapter.resume_member(swarm, member, [], resume_prompt)
    assert result["mode"] == "respawn"
    assert result["status"] == "dispatched" and result["subagent_id"] == "sa-new"
    assert continue_calls and continue_calls[0][0] == "sa-old"
    assert len(spawn_calls) == 1
    assert spawn_calls[0]["goal"] == resume_prompt
    assert spawn_calls[0]["policy"] == "swarm-adapter-swarm-a"
    # The fallback re-provisioned the ownership jail before spawning.
    policy = env.store.resolve_policy("swarm-adapter-swarm-a", session_id="sess-adapter")[1]
    assert policy["allow_write_paths"] == ["src/routes/users.ts"]

    # A resumable child continues on its own conversation without spawning a duplicate.
    adapter2 = env.broker_mod.HermesHarnessAdapter(
        board=env.board,
        store=env.store,
        runtime={
            "continue_": lambda subagent_id, message, parent_agent: json.dumps(
                {"status": "dispatched", "delegation_id": "dlg-continue", "subagent_id": "sa-old"}
            ),
            "spawn": lambda *args: pytest.fail("resumable child must not be re-spawned"),
            "find_subagent": lambda delegation_id: "sa-old",
        },
    )
    next_member = env.board.get_member("adapter-swarm", "@a")
    result = adapter2.resume_member(swarm, next_member, [], resume_prompt)
    assert result["mode"] == "continue"
    assert result["status"] == "dispatched" and result["subagent_id"] == "sa-old"

    # No stored subagent id at all: skip continue and respawn with the resume brief.
    env.board.update_member("adapter-swarm", "@a", subagent_id="")
    adapter3 = env.broker_mod.HermesHarnessAdapter(
        board=env.board,
        store=env.store,
        runtime={
            "continue_": lambda *args: pytest.fail("empty subagent_id must not call continue_subagent"),
            "spawn": fake_spawn,
            "find_subagent": lambda delegation_id: "sa-new",
        },
    )
    spawn_calls.clear()
    result = adapter3.resume_member(swarm, env.board.get_member("adapter-swarm", "@a"), [], resume_prompt)
    assert result["mode"] == "respawn"
    assert len(spawn_calls) == 1


def test_resumed_continuation_rebinds_the_member_jail_by_subagent_id(recovery_env):
    """A durable continue reports the child's ORIGINAL goal; the policy must still bind.

    Pending policy items are now matched by subagent id first, so a gateway-restart
    resume cannot leave the continued child outside its ownership jail.
    """
    env = recovery_env
    env.broker1.create_swarm(
        "jail-swarm",
        goal="jail a resumed child",
        repo_path=str(env.repo),
        parent_session_id="sess-jail",
        config={"wake_debounce_seconds": 0},
    )
    env.broker1.add_member("jail-swarm", "a", owns=["src/routes/users.ts"])
    swarm = env.board.get_swarm("jail-swarm")
    member = env.board.get_member("jail-swarm", "@a")
    adapter = env.broker_mod.HermesHarnessAdapter(board=env.board, store=env.store)
    adapter.provision_member_policy(swarm, member, "swarm-jail-swarm-a")
    policy_name, policy = env.store.resolve_policy("swarm-jail-swarm-a", session_id="sess-jail")
    resolved = {
        "policy_name": policy_name,
        "policy": policy,
        "target": "",
        "kind": "parent",
        "label": "parent",
        "route": {},
        "cost_tier": "unknown",
    }
    env.guard_mod.clear_runtime_state()
    # The adapter's resume brief is NOT the goal continue_subagent rebuilds with.
    env.guard_mod.enqueue_pending("Flex Swarm resume brief for @a", resolved, subagent_id="sa-resumed")
    env.guard_mod.on_subagent_start(
        parent_session_id="sess-jail",
        child_session_id="child-sess",
        child_subagent_id="sa-resumed",
        child_goal="the durable original goal",
    )
    blocked = env.guard_mod.on_pre_tool_call(
        session_id="child-sess",
        tool_name="write_file",
        args={"path": str(env.repo / "src" / "lib" / "auth.ts")},
    )
    assert blocked and blocked.get("action") == "block" and "allow_write_paths" in blocked["message"]
    assert (
        env.guard_mod.on_pre_tool_call(
            session_id="child-sess",
            tool_name="write_file",
            args={"path": str(env.repo / "src" / "routes" / "users.ts")},
        )
        is None
    )
    env.guard_mod.clear_runtime_state()


# --------------------------------------------------------------------------- wiring & schema


class _FakeCtx:
    """Recording plugin context; enough surface for ``register()``."""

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


_GATEWAY_MODULES = (
    "hermes_cli.plugin_host",
    "hermes_cli.plugin_host_child",
    "hermes_cli.plugin_events",
    "hermes_cli.tui_gateway",
    "hermes_cli.gateway",
    "hermes_cli.gateway_server",
    "tui_gateway",
    "gateway",
)
_GATEWAY_ENV = (
    "HERMES_SWARM_RECONCILE_ON_START",
    "HERMES_GATEWAY_SESSION",
    "HERMES_TUI_GATEWAY_URL",
    "HERMES_SINGLE_QUERY_SESSION",
    "HERMES_CRON_SESSION",
)


def test_register_reconciles_stale_members_without_any_spend(recovery_env, monkeypatch):
    pytest.importorskip("agent.delegation_provider")
    env = recovery_env
    seed_process1(env)
    env.broker1.shutdown()
    env.store.clear_session("sess-restart")
    env.broker_mod.reset_swarm_broker(env.broker2)
    # Reconciliation is a gateway-only boot step; enable it explicitly here.
    monkeypatch.setenv("HERMES_SWARM_RECONCILE_ON_START", "1")

    ctx = _FakeCtx()
    env.pkg.register(ctx)
    assert _members(env)["@a"]["status"] == "interrupted"
    assert env.adapter2.spawns == [] and env.adapter2.wakes == [] and env.adapter2.resumes == []
    assert "flex_swarm" in ctx.tools


def test_register_skips_swarm_reconciliation_outside_a_gateway_process(recovery_env, monkeypatch):
    """H1: a plain CLI plugin load must never interrupt a live gateway's members."""
    pytest.importorskip("agent.delegation_provider")
    env = recovery_env
    seed_process1(env)
    env.broker1.shutdown()
    env.store.clear_session("sess-restart")
    env.broker_mod.reset_swarm_broker(env.broker2)
    for name in _GATEWAY_ENV:
        monkeypatch.delenv(name, raising=False)
    for module in _GATEWAY_MODULES:
        monkeypatch.delitem(sys.modules, module, raising=False)
    assert env.pkg._is_gateway_process() is False

    ctx = _FakeCtx()
    env.pkg.register(ctx)
    assert _members(env)["@a"]["status"] == "active"  # untouched
    assert env.adapter2.spawns == [] and env.adapter2.wakes == [] and env.adapter2.resumes == []

    # A gateway marker flips the gate (and therefore the boot reconciliation).
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    assert env.pkg._is_gateway_process() is True
    env.pkg.register(ctx)
    assert _members(env)["@a"]["status"] == "interrupted"

    # A short-lived cron/one-shot marker wins over a shared plugin-host module marker.
    monkeypatch.delenv("HERMES_GATEWAY_SESSION", raising=False)
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_host", object())
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    assert env.pkg._is_gateway_process() is False


def test_old_board_schema_gains_owner_generation_additively(recovery_env):
    env = recovery_env
    base = env.home / "plugin-data" / "flex-delegation" / "swarms"
    legacy = env.board_mod.SwarmBoardStore(base_dir=base / "legacy-root")
    legacy.create_swarm("legacy", goal="old schema")
    legacy.add_member("legacy", "a", status="active")
    legacy.close()

    db_path = base / "legacy-root" / "legacy" / "board.db"
    con = sqlite3.connect(db_path)
    try:
        con.execute("ALTER TABLE members DROP COLUMN owner_generation")
        con.commit()
        columns = {row[1] for row in con.execute("PRAGMA table_info(members)").fetchall()}
        assert "owner_generation" not in columns
    finally:
        con.close()

    reopened = env.board_mod.SwarmBoardStore(base_dir=base / "legacy-root")
    try:
        member = reopened.get_member("legacy", "@a")
        assert member["status"] == "active" and member["owner_generation"] == ""
        reopened.update_member("legacy", "@a", owner_generation="gen-migrated")
        assert reopened.get_member("legacy", "@a")["owner_generation"] == "gen-migrated"

        summary = env.recovery.reconcile_startup(reopened, "gen-new", post_notice=False)
        assert summary["interrupted_members"] == {"legacy": ["@a"]}
    finally:
        reopened.close()
