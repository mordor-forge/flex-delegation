"""Behavior tests for Flex Swarm opt-in worktree mode, local integration merges,
and the deterministic worktree gardener (``gc``).

Seam 1 per the Flex Swarm spec: real ``tmp_path`` git repositories, the real
SQLite Shared Board, real ``policy_guard`` policies, and an injected fake
``HarnessAdapter`` so no Hermes runtime or real ``~/worktrees`` directory is
ever touched.
"""
from __future__ import annotations

import importlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- helpers


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed in {repo}: {proc.stderr or proc.stdout}")
    return proc


def _git_out(repo: Path, *args: str) -> str:
    return _git(repo, *args).stdout.strip()


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src" / "routes").mkdir(parents=True)
    (repo / "src" / "lib").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src" / "routes" / "users.ts").write_text("export const users = [];\n", encoding="utf-8")
    (repo / "src" / "routes" / "admin.ts").write_text("export const admin = [];\n", encoding="utf-8")
    (repo / "src" / "lib" / "auth.ts").write_text("export const auth = 1;\n", encoding="utf-8")
    (repo / "tests" / "test_users.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "swarm@example.com")
    _git(repo, "config", "user.name", "Swarm Tests")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "initial")
    return repo


def _commit_in_worktree(worktree: Path, rel_path: str, content: str, message: str) -> str:
    target = Path(worktree) / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(Path(worktree), "add", "-A")
    _git(Path(worktree), "commit", "-qm", message)
    return _git_out(Path(worktree), "rev-parse", "HEAD")


def _worktree_entries(repo: Path) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in _git_out(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            current = {"path": line[len("worktree ") :]}
            entries.append(current)
        elif line.startswith("branch ") and current:
            current["branch"] = line[len("branch ") :]
        elif line == "detached" and current:
            current["branch"] = ""
    return entries


def _make_wave_worktree(env, campaign_id: str = "c1", slot: str = "slot1") -> Path:
    path = env.root / env.repo.name / f"wave-{campaign_id}-{slot}"
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(env.repo, "worktree", "add", "-q", "-b", f"wave/{campaign_id}/{slot}", str(path), "HEAD")
    return path


class FakeWaveEngine:
    """Minimal WaveEngine read surface used by the gardener."""

    def __init__(self, campaigns=None, states=None):
        self._campaigns = list(campaigns or [])
        self._states = dict(states or {})

    def list_campaigns(self):
        return list(self._campaigns)

    def status(self, campaign_id):
        return {"state": dict(self._states.get(campaign_id) or {})}


class FakeAdapter:
    """Records every harness action so worktree wiring is observable in-process."""

    def __init__(self):
        self.spawns = []
        self.wakes = []
        self.steers = []
        self.stops = []

    def spawn_member(self, swarm, member, prompt, policy_name, target):
        self.spawns.append({"swarm": swarm, "member": member["name"], "prompt": prompt, "policy": policy_name, "target": target})
        return {"subagent_id": f"sa-{swarm['swarm_id']}-{member['name'][1:]}", "status": "dispatched"}

    def wake_member(self, swarm, member, delta_posts, prompt):
        self.wakes.append({"member": member["name"], "prompt": prompt})
        return {"subagent_id": member.get("subagent_id") or "sa-wake", "status": "dispatched"}

    def resume_member(self, swarm, member, delta_posts, prompt):
        return self.wake_member(swarm, member, delta_posts, prompt)

    def steer_member(self, swarm, member, message):
        self.steers.append({"member": member["name"], "message": message})
        return {"delivered": True, "mode": "steer"}

    def stop_member(self, swarm, member, reason):
        self.stops.append({"member": member["name"], "reason": reason})
        return True


@pytest.fixture()
def worktree_env(hermes_env, tmp_path, monkeypatch):
    home, pkg, store_mod, guard_mod = hermes_env
    repo = make_repo(tmp_path)
    root = (tmp_path / "worktrees").resolve()
    monkeypatch.setenv("FLEX_SWARM_WORKTREES_ROOT", str(root))
    broker_mod = importlib.import_module("flex_delegation_pkg.swarm_broker")
    worktree_mod = importlib.import_module("flex_delegation_pkg.swarm_worktree")
    board = broker_mod.get_board_store()
    adapter = FakeAdapter()
    coordinator_wakes: list[tuple[str, str, dict]] = []
    broker = broker_mod.SwarmBroker(
        board=board,
        adapter=adapter,
        coordinator_wake_callback=lambda swarm_id, reason, event: coordinator_wakes.append((swarm_id, reason, event)),
        worktrees_root=str(root),
    )
    broker_mod.reset_swarm_broker(broker)
    yield SimpleNamespace(
        home=home,
        pkg=pkg,
        store=store_mod.get_store(),
        store_mod=store_mod,
        guard_mod=guard_mod,
        repo=repo,
        root=root,
        main_sha=_git_out(repo, "rev-parse", "HEAD"),
        board=board,
        broker_mod=broker_mod,
        worktree_mod=worktree_mod,
        adapter=adapter,
        broker=broker,
        coordinator_wakes=coordinator_wakes,
    )
    broker.shutdown()


def _create_worktree_swarm(env, swarm_id: str = "sw1", *, workers=(("alice", ["src/routes/users.ts"]), ("bob", ["src/lib/auth.ts"])), verifier: bool = False):
    env.broker.create_swarm(
        swarm_id,
        name=f"Swarm {swarm_id}",
        goal="Worktree integration test",
        repo_path=str(env.repo),
        workspace_mode="worktree",
        parent_session_id="sess-wt",
        config={"wake_debounce_seconds": 0, "stall_timeout_seconds": 1000.0},
    )
    added = {}
    for name, owns in workers:
        added[name] = env.broker.add_member(swarm_id, name, owns=owns)
    if verifier:
        added["verifier"] = env.broker.add_member(swarm_id, "verifier", role="verifier")
    return added


def _finish_swarm(env, swarm_id: str) -> None:
    env.board.set_swarm_status(swarm_id, "done")
    for member in env.board.list_members(swarm_id):
        if member["role"] in ("worker", "verifier"):
            env.board.update_member(swarm_id, member["name"], status="retired")


# --------------------------------------------------------------------------- provisioning


def test_provision_member_worktree_creates_branch_and_isolated_tree(worktree_env):
    env = worktree_env
    result = env.worktree_mod.provision_member_worktree(env.repo, "sw1", "@alice", worktrees_root=env.root)

    path = Path(result["worktree_path"])
    assert path == env.root / env.repo.name / "swarm-sw1-alice"
    assert result["branch"] == "swarm-member/sw1/alice"
    assert path.is_dir()
    assert _git_out(path, "rev-parse", "--abbrev-ref", "HEAD") == result["branch"]
    assert _git_out(env.repo, "rev-parse", "HEAD") == env.main_sha
    assert _git_out(env.repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git_out(env.repo, "status", "--porcelain") == ""

    # Edits in the isolated worktree never leak into the user's main working tree.
    (path / "src" / "routes" / "users.ts").write_text("export const users = ['wt'];\n", encoding="utf-8")
    assert "['wt']" not in (env.repo / "src" / "routes" / "users.ts").read_text(encoding="utf-8")

    # Provisioning is idempotent and returns the same worktree/branch.
    again = env.worktree_mod.provision_member_worktree(env.repo, "sw1", "@alice", worktrees_root=env.root)
    assert again == result
    assert len(_worktree_entries(env.repo)) == 2  # main tree + alice

    # The env-var override drives the default root (no explicit argument).
    env_override = env.worktree_mod.provision_member_worktree(env.repo, "sw1", "@bob")
    assert Path(env_override["worktree_path"]) == env.root / env.repo.name / "swarm-sw1-bob"
    assert env_override["branch"] == "swarm-member/sw1/bob"


def test_provision_rejects_non_repo_and_bad_ids(worktree_env):
    env = worktree_env
    plain = env.root / "not-a-repo"
    plain.mkdir(parents=True)
    with pytest.raises(env.worktree_mod.WorktreeError):
        env.worktree_mod.provision_member_worktree(plain, "sw1", "alice", worktrees_root=env.root)
    with pytest.raises(env.worktree_mod.WorktreeError):
        env.worktree_mod.provision_member_worktree(env.repo, "../escape", "alice", worktrees_root=env.root)


# --------------------------------------------------------------------------- broker wiring & jails


def test_worktree_mode_provisions_members_and_jails_policies(worktree_env):
    env = worktree_env
    added = _create_worktree_swarm(env, "wtx", workers=(("alice", ["src/routes/users.ts"]),), verifier=True)
    alice = added["alice"]
    expected_path = str(env.root / env.repo.name / "swarm-wtx-alice")
    assert alice["worktree_path"] == expected_path
    assert alice["branch"] == "swarm-member/wtx/alice"
    assert Path(expected_path).is_dir()

    # @verifier inspects worktrees/repo read-only and never gets its own branch.
    verifier = env.board.get_member("wtx", "@verifier")
    assert verifier["worktree_path"] == "" and verifier["branch"] == ""

    # Starting the swarm keeps the same worktree and tells the worker to commit there.
    env.broker.start_swarm("wtx")
    spawn = next(s for s in env.adapter.spawns if s["member"] == "@alice")
    assert expected_path in spawn["prompt"]
    assert "swarm-member/wtx/alice" in spawn["prompt"]
    assert "git add -A && git commit" in spawn["prompt"]
    assert env.board.get_member("wtx", "@alice")["worktree_path"] == expected_path
    assert len(_worktree_entries(env.repo)) == 2  # main + alice only (no verifier worktree)

    # Worker policy: writes/workdir/shell jail at the worktree root, ownership inside it.
    adapter = env.broker_mod.HermesHarnessAdapter(board=env.board, store=env.store)
    swarm = env.board.get_swarm("wtx")
    member = env.board.get_member("wtx", "@alice")
    adapter.provision_member_policy(swarm, member, "swarm-wtx-alice")
    policy = env.store.resolve_policy("swarm-wtx-alice", session_id="sess-wt")[1]
    jail = str(Path(expected_path).resolve())
    assert policy["writable_roots"] == [jail]
    assert policy["workdir_roots"] == [jail]
    assert policy["shell_write_jail"] == [jail]
    assert policy["allow_write_paths"] == ["src/routes/users.ts"]
    assert env.guard_mod.evaluate_path_policy(policy, "write_file", {"path": str(Path(jail) / "src/routes/users.ts")}) is None
    blocked_repo = env.guard_mod.evaluate_path_policy(policy, "write_file", {"path": str(env.repo / "src/routes/users.ts")})
    assert blocked_repo and "writable_roots" in blocked_repo
    # Terminal must run inside the worktree; the shared repo is out of bounds.
    assert env.guard_mod.evaluate_path_policy(policy, "terminal", {"workdir": jail, "command": "pytest -q"}) is None
    assert env.guard_mod.evaluate_path_policy(policy, "terminal", {"workdir": str(env.repo), "command": "pytest -q"})

    # Verifier policy: read/test in repo + worker worktrees, shell writes jailed everywhere.
    adapter.provision_member_policy(swarm, verifier, "swarm-wtx-verifier")
    vpolicy = env.store.resolve_policy("swarm-wtx-verifier", session_id="sess-wt")[1]
    assert vpolicy["writable_roots"] == []
    assert jail in vpolicy["shell_write_jail"] and str(env.repo) in vpolicy["shell_write_jail"]
    assert env.guard_mod.evaluate_tool_policy(vpolicy, "write_file")
    assert env.guard_mod.evaluate_path_policy(vpolicy, "terminal", {"workdir": jail, "command": "pytest -q"}) is None
    assert env.guard_mod.evaluate_path_policy(vpolicy, "terminal", {"workdir": jail, "command": "sed -i 's/a/b/' src/routes/users.ts"})


def test_shared_mode_members_get_no_worktree(worktree_env):
    env = worktree_env
    env.broker.create_swarm(
        "shared1",
        goal="shared",
        repo_path=str(env.repo),
        workspace_mode="shared",
        parent_session_id="sess-wt",
        config={"wake_debounce_seconds": 0},
    )
    member = env.broker.add_member("shared1", "alice", owns=["src/routes/users.ts"])
    assert member["worktree_path"] == "" and member["branch"] == ""
    assert len(_worktree_entries(env.repo)) == 1
    # Integration is a worktree-mode operation: shared swarms have no worker branches.
    with pytest.raises(env.broker_mod.SwarmBoardError):
        env.broker.integrate_swarm("shared1")


# --------------------------------------------------------------------------- integration


def test_integrate_merges_worker_branches_without_touching_main(worktree_env):
    env = worktree_env
    alice = env.worktree_mod.provision_member_worktree(env.repo, "sw1", "@alice", worktrees_root=env.root)
    bob = env.worktree_mod.provision_member_worktree(env.repo, "sw1", "@bob", worktrees_root=env.root)
    alice_commit = _commit_in_worktree(
        Path(alice["worktree_path"]), "src/routes/users.ts", "export const users = ['alice'];\n", "alice change"
    )
    bob_commit = _commit_in_worktree(
        Path(bob["worktree_path"]), "src/routes/new.ts", "export const fresh = true;\n", "bob change"
    )

    result = env.worktree_mod.integrate_swarm_branches(env.repo, "sw1", [alice, bob], worktrees_root=env.root)

    assert result["ok"] is True
    assert result["integration_branch"] == "swarm/sw1"
    assert [m["member"] for m in result["merged"]] == ["@alice", "@bob"]
    assert [m["commit"] for m in result["merged"]] == [
        _git_out(env.repo, "rev-parse", "swarm-member/sw1/alice"),
        _git_out(env.repo, "rev-parse", "swarm-member/sw1/bob"),
    ]
    assert set(result["cleaned_worktrees"]) == {alice["worktree_path"], bob["worktree_path"]}

    # main and the user's working tree are byte-for-byte untouched.
    assert _git_out(env.repo, "rev-parse", "HEAD") == env.main_sha
    assert _git_out(env.repo, "rev-parse", "main") == env.main_sha
    assert _git_out(env.repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git_out(env.repo, "status", "--porcelain") == ""
    assert "alice" not in (env.repo / "src" / "routes" / "users.ts").read_text(encoding="utf-8")

    # The local integration branch contains both commits and both files.
    assert _git_out(env.repo, "show", "swarm/sw1:src/routes/users.ts").strip() == "export const users = ['alice'];"
    assert _git_out(env.repo, "show", "swarm/sw1:src/routes/new.ts").strip() == "export const fresh = true;"
    subjects = _git_out(env.repo, "log", "--format=%s", "main..swarm/sw1")
    assert "alice change" in subjects and "bob change" in subjects
    assert alice_commit in _git_out(env.repo, "rev-list", "swarm/sw1")
    assert bob_commit in _git_out(env.repo, "rev-list", "swarm/sw1")

    # Clean merged worktrees are pruned; worker branches survive; staging is gone.
    assert not Path(alice["worktree_path"]).exists()
    assert not Path(bob["worktree_path"]).exists()
    remaining = {entry["path"] for entry in _worktree_entries(env.repo)}
    assert remaining == {str(env.repo)}
    assert _git(env.repo, "rev-parse", "--verify", "refs/heads/swarm-member/sw1/alice", check=False).returncode == 0
    assert _git(env.repo, "rev-parse", "--verify", "refs/heads/swarm-member/sw1/bob", check=False).returncode == 0
    assert not (env.root / env.repo.name / "swarm-sw1-integration").exists()
    # Nothing is ever pushed and no remote is configured.
    assert _git_out(env.repo, "remote") == ""


def test_reintegration_refuses_to_reset_user_commits_on_the_integration_branch(worktree_env):
    """H5: a re-run must never silently discard commits the user added to swarm/<id>."""
    env = worktree_env
    alice = env.worktree_mod.provision_member_worktree(env.repo, "sw5", "@alice", worktrees_root=env.root)
    _commit_in_worktree(Path(alice["worktree_path"]), "src/routes/users.ts", "export const users = ['a'];\n", "alice change")
    first = env.worktree_mod.integrate_swarm_branches(env.repo, "sw5", [alice], worktrees_root=env.root)
    assert first["ok"] is True

    # A safe re-run (branch tip is exactly our recorded integration commit) still works.
    again = env.worktree_mod.integrate_swarm_branches(env.repo, "sw5", [alice], worktrees_root=env.root)
    assert again["ok"] is True

    # The user commits directly on the local integration branch (e.g. a hand fix).
    user_wt = env.root / env.repo.name / "swarm-user-edit"
    _git(env.repo, "worktree", "add", "-q", str(user_wt), "swarm/sw5")
    user_sha = _commit_in_worktree(user_wt, "notes/user-fix.txt", "hand fix\n", "user hand fix")
    _git(env.repo, "worktree", "remove", "--force", str(user_wt))

    with pytest.raises(env.worktree_mod.WorktreeError, match="force_reset"):
        env.worktree_mod.integrate_swarm_branches(env.repo, "sw5", [alice], worktrees_root=env.root)
    # Fail closed: the user's commit is still the branch tip and intact.
    assert _git_out(env.repo, "rev-parse", "swarm/sw5") == user_sha
    assert _git_out(env.repo, "show", "swarm/sw5:notes/user-fix.txt").strip() == "hand fix"

    # force_reset keeps the discarded work in a backup ref before resetting.
    forced = env.worktree_mod.integrate_swarm_branches(
        env.repo, "sw5", [alice], worktrees_root=env.root, force_reset=True
    )
    assert forced["ok"] is True
    backup_ref = forced["backup_ref"]
    assert backup_ref.startswith("swarm-backup/sw5-")
    assert _git_out(env.repo, "rev-parse", f"refs/heads/{backup_ref}") == user_sha
    assert _git_out(env.repo, "show", f"{backup_ref}:notes/user-fix.txt").strip() == "hand fix"
    # The reset branch no longer carries the hand fix, but still carries alice's change.
    assert "['a']" in _git_out(env.repo, "show", "swarm/sw5:src/routes/users.ts")


def test_integration_refuses_to_delete_a_foreign_directory_at_the_staging_path(worktree_env):
    """L3: a plain directory at the staging path is never rmtree'd blindly."""
    env = worktree_env
    alice = env.worktree_mod.provision_member_worktree(env.repo, "sw6", "@alice", worktrees_root=env.root)
    _commit_in_worktree(Path(alice["worktree_path"]), "src/routes/users.ts", "export const users = ['a'];\n", "alice change")
    staging = env.root / env.repo.name / "swarm-sw6-integration"
    staging.mkdir(parents=True)
    sentinel = staging / "precious.txt"
    sentinel.write_text("do not delete\n", encoding="utf-8")

    with pytest.raises(env.worktree_mod.WorktreeError, match="[Rr]efus"):
        env.worktree_mod.integrate_swarm_branches(env.repo, "sw6", [alice], worktrees_root=env.root)
    assert sentinel.is_file() and sentinel.read_text(encoding="utf-8") == "do not delete\n"


def test_diff_ready_stamps_committed_worktree_changes(worktree_env):
    """M2: worktree mode stamps committed branch changes (plus later uncommitted edits)."""
    env = worktree_env
    added = _create_worktree_swarm(env, "dt1", workers=(("alice", ["src/routes/users.ts"]),), verifier=False)
    alice_wt = Path(added["alice"]["worktree_path"])
    _commit_in_worktree(alice_wt, "src/routes/users.ts", "export const users = ['committed'];\n", "alice committed")

    post = env.broker.post("dt1", sender="@alice", kind="diff_ready", body="committed change")
    assert "src/routes/users.ts" in post["refs"]["diff_stat"]
    assert post["refs"]["files"] == ["src/routes/users.ts"]

    # Uncommitted edits in the same worktree are still reported alongside the commits.
    (alice_wt / "src" / "routes" / "users.ts").write_text("export const users = ['wip'];\n", encoding="utf-8")
    pending = env.broker.post("dt1", sender="@alice", kind="diff_ready", body="wip change")
    assert "src/routes/users.ts" in pending["refs"]["diff_stat"]
    assert pending["refs"]["files"] == ["src/routes/users.ts"]


def test_integrate_skips_empty_and_unapproved_branches(worktree_env):
    env = worktree_env
    alice = env.worktree_mod.provision_member_worktree(env.repo, "sw2", "@alice", worktrees_root=env.root)
    bob = env.worktree_mod.provision_member_worktree(env.repo, "sw2", "@bob", worktrees_root=env.root)
    _commit_in_worktree(Path(alice["worktree_path"]), "src/routes/users.ts", "export const users = ['a'];\n", "alice change")
    _commit_in_worktree(Path(bob["worktree_path"]), "src/lib/auth.ts", "export const auth = 2;\n", "bob change")

    result = env.worktree_mod.integrate_swarm_branches(
        env.repo,
        "sw2",
        [alice, {"name": "@bob", "branch": bob["branch"], "worktree_path": bob["worktree_path"], "approved": False}],
        worktrees_root=env.root,
    )
    assert result["ok"] is True
    assert [m["member"] for m in result["merged"]] == ["@alice"]
    assert {"member": "@bob", "branch": bob["branch"], "reason": "not_approved"} in result["skipped"]
    assert Path(bob["worktree_path"]).exists()  # unmerged worktree is never removed

    # A branch with no commits beyond the base is reported as empty, not merged.
    env.worktree_mod.provision_member_worktree(env.repo, "sw2", "@carol", worktrees_root=env.root)
    empty = env.worktree_mod.integrate_swarm_branches(env.repo, "sw2", ["@carol"], worktrees_root=env.root)
    assert empty["ok"] is True and empty["merged"] == []
    assert {"member": "@carol", "branch": "swarm-member/sw2/carol", "reason": "empty"} in empty["skipped"]


def test_integrate_conflict_aborts_cleanly_and_preserves_everything(worktree_env):
    env = worktree_env
    alice = env.worktree_mod.provision_member_worktree(env.repo, "sw3", "@alice", worktrees_root=env.root)
    bob = env.worktree_mod.provision_member_worktree(env.repo, "sw3", "@bob", worktrees_root=env.root)
    alice_sha = _commit_in_worktree(Path(alice["worktree_path"]), "src/routes/users.ts", "export const users = ['alice'];\n", "alice change")
    bob_sha = _commit_in_worktree(Path(bob["worktree_path"]), "src/routes/users.ts", "export const users = ['bob'];\n", "bob change")

    result = env.worktree_mod.integrate_swarm_branches(env.repo, "sw3", [alice, bob], worktrees_root=env.root)

    assert result["ok"] is False
    assert result["conflict"] is True
    assert result["conflicting_member"] == "@bob"
    assert result["conflicting_branch"] == bob["branch"]
    assert result["conflicting_files"] == ["src/routes/users.ts"]
    assert [m["member"] for m in result["merged"]] == ["@alice"]

    # Repo, main branch, worker branches, and worker worktrees all survive intact.
    assert _git_out(env.repo, "rev-parse", "HEAD") == env.main_sha
    assert _git_out(env.repo, "status", "--porcelain") == ""
    assert not (env.repo / ".git" / "MERGE_HEAD").exists()
    assert Path(alice["worktree_path"]).is_dir() and Path(bob["worktree_path"]).is_dir()
    assert _git_out(env.repo, "rev-parse", "swarm-member/sw3/alice") == alice_sha
    assert _git_out(env.repo, "rev-parse", "swarm-member/sw3/bob") == bob_sha
    assert _git_out(Path(alice["worktree_path"]), "rev-parse", "HEAD") == alice_sha
    assert _git_out(Path(bob["worktree_path"]), "rev-parse", "HEAD") == bob_sha
    # Staging worktree is gone; only main + the two workers remain registered.
    assert not (env.root / env.repo.name / "swarm-sw3-integration").exists()
    assert {entry["path"] for entry in _worktree_entries(env.repo)} == {
        str(env.repo),
        str(Path(alice["worktree_path"]).resolve()),
        str(Path(bob["worktree_path"]).resolve()),
    }


def test_broker_integrate_conflict_pauses_and_posts_coordinator_escalation(worktree_env):
    env = worktree_env
    _create_worktree_swarm(env)
    alice = env.board.get_member("sw1", "@alice")
    bob = env.board.get_member("sw1", "@bob")
    _commit_in_worktree(Path(alice["worktree_path"]), "src/routes/users.ts", "export const users = ['alice'];\n", "alice change")
    _commit_in_worktree(Path(bob["worktree_path"]), "src/routes/users.ts", "export const users = ['bob'];\n", "bob change")

    result = env.broker.integrate_swarm("sw1")

    assert result["ok"] is False and result["conflict"] is True
    assert result["conflicting_files"] == ["src/routes/users.ts"]
    post = env.board.read_posts("sw1", limit=500)[-1]
    assert post["kind"] == "update"
    assert "@coordinator" in post["to"]
    assert "Integration conflict" in post["body"] and "src/routes/users.ts" in post["body"]
    assert "swarm-member/sw1/bob" in post["body"]
    assert post["refs"]["conflicting_files"] == ["src/routes/users.ts"]
    assert env.board.get_swarm("sw1")["status"] == "paused"
    assert env.coordinator_wakes[-1][0] == "sw1" and env.coordinator_wakes[-1][1] == "integration_conflict"
    # Worker worktrees/branches remain usable for the fix loop.
    assert Path(alice["worktree_path"]).is_dir() and Path(bob["worktree_path"]).is_dir()


def test_broker_integrate_success_posts_summary_and_persists_metadata(worktree_env):
    env = worktree_env
    _create_worktree_swarm(env)
    alice = env.board.get_member("sw1", "@alice")
    bob = env.board.get_member("sw1", "@bob")
    _commit_in_worktree(Path(alice["worktree_path"]), "src/routes/users.ts", "export const users = ['alice'];\n", "alice change")
    _commit_in_worktree(Path(bob["worktree_path"]), "src/lib/auth.ts", "export const auth = 2;\n", "bob change")

    result = env.broker.integrate_swarm("sw1")

    assert result["ok"] is True
    assert result["integration_branch"] == "swarm/sw1"
    post = env.board.read_posts("sw1", limit=500)[-1]
    assert post["kind"] == "update"
    assert "@coordinator" in post["to"]
    assert "integrated 2 worker branch(es)" in post["body"]
    assert "Nothing was pushed" in post["body"]
    assert post["refs"]["integration_branch"] == "swarm/sw1"
    assert post["refs"]["merged"] == ["swarm-member/sw1/alice", "swarm-member/sw1/bob"]
    assert len(post["refs"]["cleaned_worktrees"]) == 2
    meta = env.board.get_swarm("sw1")
    assert meta["config"]["integration"]["branch"] == "swarm/sw1"
    assert meta["config"]["integration"]["commit"] == result["integration_commit"]
    assert meta["config"]["integration"]["merged"] == ["swarm-member/sw1/alice", "swarm-member/sw1/bob"]
    assert env.coordinator_wakes[-1][1] == "integrated"
    # Integration does not silently mark a swarm with live workers as done.
    assert meta["status"] == "active"


# --------------------------------------------------------------------------- gc


def test_gc_dry_run_previews_then_apply_reclaims_swarm_and_wave_worktrees(worktree_env):
    env = worktree_env
    _create_worktree_swarm(env, "done1", workers=(("alice", ["src/routes/users.ts"]), ("bob", ["src/lib/auth.ts"])))
    _finish_swarm(env, "done1")
    alice_wt = Path(env.board.get_member("done1", "@alice")["worktree_path"])
    bob_wt = Path(env.board.get_member("done1", "@bob")["worktree_path"])
    wave_wt = _make_wave_worktree(env)
    (env.root / env.repo.name / "notes").mkdir(parents=True, exist_ok=True)
    broken = env.root / env.repo.name / "swarm-broken-nope"
    broken.mkdir()

    # Default root comes from FLEX_SWARM_WORKTREES_ROOT when not passed.
    dry = env.worktree_mod.gc_worktrees(board_store=env.board, wave_engine=FakeWaveEngine())
    assert dry["dry_run"] is True
    assert dry["worktrees_root"] == str(env.root)
    assert dry["reclaimed_bytes"] == 0
    assert dry["reclaimable_bytes"] > 0
    paths = {entry["path"] for entry in dry["candidates"]}
    assert paths == {str(alice_wt), str(bob_wt), str(wave_wt)}
    assert {entry["kind"] for entry in dry["candidates"]} == {"swarm", "wave"}
    assert all(entry["size_bytes"] > 0 for entry in dry["candidates"])
    assert alice_wt.is_dir() and bob_wt.is_dir() and wave_wt.is_dir()
    # Non-candidate directories are ignored entirely.
    assert str(env.root / env.repo.name / "notes") not in paths
    assert not any("notes" in entry["path"] for entry in dry["skipped"])
    # Candidate-looking directories that are not git worktrees are reported, never removed.
    assert [(entry["path"], entry["reason"]) for entry in dry["skipped"]] == [(str(broken), "not_a_worktree")]

    applied = env.worktree_mod.gc_worktrees(
        worktrees_root=env.root, board_store=env.board, wave_engine=FakeWaveEngine(), apply=True
    )
    assert applied["dry_run"] is False
    assert {entry["path"] for entry in applied["removed"]} == {str(alice_wt), str(bob_wt), str(wave_wt)}
    assert applied["reclaimed_bytes"] == dry["reclaimable_bytes"] == sum(entry["size_bytes"] for entry in applied["removed"])
    assert not alice_wt.exists() and not bob_wt.exists() and not wave_wt.exists()
    assert {entry["path"] for entry in _worktree_entries(env.repo)} == {str(env.repo)}
    # Branches are kept after worktree removal (work is never destroyed by gc).
    assert _git(env.repo, "rev-parse", "--verify", "refs/heads/swarm-member/done1/alice", check=False).returncode == 0
    assert _git(env.repo, "rev-parse", "--verify", "refs/heads/wave/c1/slot1", check=False).returncode == 0


def test_gc_never_touches_active_swarm_worktrees_even_with_force(worktree_env):
    env = worktree_env
    added = _create_worktree_swarm(env, "live1", workers=(("alice", ["src/routes/users.ts"]),))
    alice_wt = Path(added["alice"]["worktree_path"])
    # Name-prefix protection also covers a worktree whose member row lost its path.
    orphan = env.root / env.repo.name / "swarm-live1-orphan"
    _git(env.repo, "worktree", "add", "-q", "-b", "swarm-member/live1/orphan", str(orphan), "HEAD")

    dry = env.worktree_mod.gc_worktrees(worktrees_root=env.root, board_store=env.board, wave_engine=FakeWaveEngine())
    reasons = {entry["path"]: entry["reason"] for entry in dry["skipped"]}
    assert reasons[str(alice_wt)] == "active_swarm"
    assert reasons[str(orphan)] == "active_swarm"
    assert dry["candidates"] == []

    forced = env.worktree_mod.gc_worktrees(
        worktrees_root=env.root, board_store=env.board, wave_engine=FakeWaveEngine(), apply=True, force=True
    )
    assert forced["removed"] == []
    assert alice_wt.is_dir() and orphan.is_dir()

    # Once the swarm is finished and workers retired, the same worktrees are collectable.
    _finish_swarm(env, "live1")
    dry_done = env.worktree_mod.gc_worktrees(worktrees_root=env.root, board_store=env.board, wave_engine=FakeWaveEngine())
    assert {entry["path"] for entry in dry_done["candidates"]} == {str(alice_wt), str(orphan)}


def test_gc_never_touches_active_wave_slots_even_with_force(worktree_env):
    env = worktree_env
    env.root.mkdir(parents=True, exist_ok=True)
    wave_wt = _make_wave_worktree(env, "c9", "slot1")
    orphan = _make_wave_worktree(env, "c9", "orphan")
    running = FakeWaveEngine(
        [{"campaign_id": "c9", "status": "running"}],
        {"c9": {"slots": {"slot1": {"worktree": str(wave_wt)}}}},
    )

    dry = env.worktree_mod.gc_worktrees(worktrees_root=env.root, board_store=env.board, wave_engine=running)
    reasons = {entry["path"]: entry["reason"] for entry in dry["skipped"]}
    assert reasons[str(wave_wt)] == "active_wave"
    assert reasons[str(orphan)] == "active_wave"  # prefix protection without a recorded slot path
    forced = env.worktree_mod.gc_worktrees(
        worktrees_root=env.root, board_store=env.board, wave_engine=running, apply=True, force=True
    )
    assert forced["removed"] == [] and wave_wt.is_dir() and orphan.is_dir()

    # A finished campaign releases its worktrees for safe cleanup.
    finished = FakeWaveEngine([{"campaign_id": "c9", "status": "verified"}], {"c9": {}})
    applied = env.worktree_mod.gc_worktrees(
        worktrees_root=env.root, board_store=env.board, wave_engine=finished, apply=True
    )
    assert {entry["path"] for entry in applied["removed"]} == {str(wave_wt), str(orphan)}
    assert not wave_wt.exists() and not orphan.exists()


def test_gc_refuses_dirty_worktrees_unless_forced(worktree_env):
    env = worktree_env
    added = _create_worktree_swarm(env, "dirty1", workers=(("alice", ["src/routes/users.ts"]),))
    _finish_swarm(env, "dirty1")
    alice_wt = Path(added["alice"]["worktree_path"])
    (alice_wt / "wip.txt").write_text("uncommitted work\n", encoding="utf-8")

    dry = env.worktree_mod.gc_worktrees(worktrees_root=env.root, board_store=env.board, wave_engine=FakeWaveEngine())
    assert dry["candidates"] == []
    assert [(entry["path"], entry["reason"]) for entry in dry["skipped"]] == [(str(alice_wt), "dirty")]

    safe = env.worktree_mod.gc_worktrees(
        worktrees_root=env.root, board_store=env.board, wave_engine=FakeWaveEngine(), apply=True
    )
    assert safe["removed"] == [] and alice_wt.is_dir()

    forced = env.worktree_mod.gc_worktrees(
        worktrees_root=env.root, board_store=env.board, wave_engine=FakeWaveEngine(), apply=True, force=True
    )
    assert [entry["path"] for entry in forced["removed"]] == [str(alice_wt)]
    assert forced["reclaimed_bytes"] > 0
    assert not alice_wt.exists()


def test_gc_refuses_unmerged_worktrees_unless_forced_and_keeps_branch(worktree_env):
    env = worktree_env
    added = _create_worktree_swarm(env, "unmerged1", workers=(("alice", ["src/routes/users.ts"]),))
    _finish_swarm(env, "unmerged1")
    alice_wt = Path(added["alice"]["worktree_path"])
    sha = _commit_in_worktree(alice_wt, "src/routes/users.ts", "export const users = ['unmerged'];\n", "wip commit")

    dry = env.worktree_mod.gc_worktrees(worktrees_root=env.root, board_store=env.board, wave_engine=FakeWaveEngine())
    assert dry["candidates"] == []
    assert [(entry["path"], entry["reason"]) for entry in dry["skipped"]] == [(str(alice_wt), "unmerged")]

    safe = env.worktree_mod.gc_worktrees(
        worktrees_root=env.root, board_store=env.board, wave_engine=FakeWaveEngine(), apply=True
    )
    assert safe["removed"] == [] and alice_wt.is_dir()

    forced = env.worktree_mod.gc_worktrees(
        worktrees_root=env.root, board_store=env.board, wave_engine=FakeWaveEngine(), apply=True, force=True
    )
    assert [entry["path"] for entry in forced["removed"]] == [str(alice_wt)]
    assert not alice_wt.exists()
    # Removing the worktree never deletes the branch or its unmerged commit.
    assert _git_out(env.repo, "rev-parse", "swarm-member/unmerged1/alice") == sha


def test_gc_treats_worktree_merged_into_local_swarm_branch_as_safe(worktree_env):
    env = worktree_env
    alice = env.worktree_mod.provision_member_worktree(env.repo, "merged1", "@alice", worktrees_root=env.root)
    _commit_in_worktree(Path(alice["worktree_path"]), "src/routes/users.ts", "export const users = ['merged'];\n", "merged change")
    # Integrate but simulate the coordinator not having removed the worktree yet by
    # re-creating it on the same branch after integration cleanup.
    result = env.worktree_mod.integrate_swarm_branches(env.repo, "merged1", [alice], worktrees_root=env.root)
    assert result["ok"] is True
    rebuilt = env.root / env.repo.name / "swarm-merged1-alice"
    _git(env.repo, "worktree", "add", "-q", str(rebuilt), alice["branch"])
    try:
        dry = env.worktree_mod.gc_worktrees(
            worktrees_root=env.root, board_store=env.board, wave_engine=FakeWaveEngine()
        )
        assert str(rebuilt) in {entry["path"] for entry in dry["candidates"]}
        assert "unmerged" not in {entry["reason"] for entry in dry["skipped"] if entry["path"] == str(rebuilt)}
    finally:
        _git(env.repo, "worktree", "remove", "--force", str(rebuilt), check=False)


# --------------------------------------------------------------------------- tool & slash surfaces


def test_flex_swarm_tool_integrate_and_gc(worktree_env):
    env = worktree_env
    created = json.loads(
        env.pkg.flex_swarm_tool(
            {
                "action": "create",
                "swarm_id": "swt",
                "goal": "tool worktree test",
                "repo_path": str(env.repo),
                "workspace_mode": "worktree",
            }
        )
    )
    assert created["ok"] is True and created["swarm"]["workspace_mode"] == "worktree"
    assert json.loads(env.pkg.flex_swarm_tool({"action": "add_member", "swarm_id": "swt", "member": "alice", "owns": ["src/routes/users.ts"]}))["ok"]
    assert json.loads(env.pkg.flex_swarm_tool({"action": "add_member", "swarm_id": "swt", "member": "bob", "owns": ["src/lib/auth.ts"]}))["ok"]
    alice = env.board.get_member("swt", "@alice")
    bob = env.board.get_member("swt", "@bob")
    assert alice["worktree_path"] and bob["worktree_path"]
    _commit_in_worktree(Path(alice["worktree_path"]), "src/routes/users.ts", "export const users = ['tool'];\n", "alice change")
    _commit_in_worktree(Path(bob["worktree_path"]), "src/lib/auth.ts", "export const auth = 7;\n", "bob change")

    integrated = json.loads(env.pkg.flex_swarm_tool({"action": "integrate", "swarm_id": "swt"}))
    assert integrated["ok"] is True
    assert integrated["integration"]["ok"] is True
    assert integrated["integration"]["integration_branch"] == "swarm/swt"
    assert integrated["integration"]["post"]["kind"] == "update"
    assert _git(env.repo, "rev-parse", "--verify", "refs/heads/swarm/swt", check=False).returncode == 0

    # A finished swarm worktree is previewed then removed through the tool.
    _create_worktree_swarm(env, "stale1", workers=(("carol", ["src/routes/admin.ts"]),))
    _finish_swarm(env, "stale1")
    carol_wt = env.board.get_member("stale1", "@carol")["worktree_path"]
    preview = json.loads(env.pkg.flex_swarm_tool({"action": "gc", "worktrees_root": str(env.root)}))
    assert preview["ok"] is True and preview["gc"]["dry_run"] is True
    assert carol_wt in {entry["path"] for entry in preview["gc"]["candidates"]}
    applied = json.loads(
        env.pkg.flex_swarm_tool({"action": "gc", "apply": True, "worktrees_root": str(env.root)})
    )
    assert applied["ok"] is True and applied["gc"]["dry_run"] is False
    assert carol_wt in {entry["path"] for entry in applied["gc"]["removed"]}
    assert not Path(carol_wt).exists()

    schema = env.pkg.FLEX_SWARM_SCHEMA["parameters"]["properties"]
    assert {"integrate", "gc"} <= set(schema["action"]["enum"])
    assert {"members", "base_ref", "apply", "force", "worktrees_root"} <= set(schema)


def test_swarm_slash_integrate_and_gc(worktree_env):
    env = worktree_env
    slash = importlib.import_module("flex_delegation_pkg.slash")
    _create_worktree_swarm(env)
    alice = env.board.get_member("sw1", "@alice")
    bob = env.board.get_member("sw1", "@bob")
    _commit_in_worktree(Path(alice["worktree_path"]), "src/routes/users.ts", "export const users = ['slash'];\n", "alice change")
    _commit_in_worktree(Path(bob["worktree_path"]), "src/lib/auth.ts", "export const auth = 11;\n", "bob change")

    integrated = slash.handle_swarm("integrate sw1")
    assert "Integrated 2 branch(es)" in integrated
    assert "swarm/sw1" in integrated and "Nothing was pushed" in integrated
    status = slash.handle_swarm("status sw1")
    assert "Integration: `swarm/sw1`" in status
    assert "worktree `" in status and "swarm-member/sw1/alice" in status

    stale = env.root / env.repo.name / "swarm-stale-slash"
    env.root.joinpath(env.repo.name).mkdir(parents=True, exist_ok=True)
    _git(env.repo, "worktree", "add", "-q", "-b", "swarm-member/stale/slash", str(stale), "HEAD")
    preview = slash.handle_swarm("gc")
    assert "dry run — nothing deleted" in preview
    assert str(stale) in preview and "Reclaimable" in preview
    assert stale.is_dir()

    applied = slash.handle_swarm("gc --apply")
    assert "Removed 1 worktree(s)" in applied
    assert not stale.exists()

    assert "Usage" in slash.handle_swarm("integrate")
    assert "Unknown option" in slash.handle_swarm("gc --explode")
    assert slash.handle("swarm gc") == slash.handle_swarm("gc")
    assert "integrate" in slash.SWARM_USAGE and "gc" in slash.SWARM_USAGE
