"""REST backend behaviour tests for the Flex Swarm endpoints (Ticket T5).

The router is loaded by file path exactly like Hermes does, so these tests also
prove that ``dashboard/plugin_api.py`` resolves the process-wide swarm broker /
board singletons registered by the plugin package (a swarm created through the
package broker must be visible through the REST surface).
"""
from __future__ import annotations

import importlib
import importlib.util
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PREFIX = "/api/plugins/flex-delegation"


# --------------------------------------------------------------------------- helpers


def _load_router_module():
    sys.modules.pop("hermes_dashboard_plugin_flex_delegation", None)
    spec = importlib.util.spec_from_file_location(
        "hermes_dashboard_plugin_flex_delegation", ROOT / "dashboard" / "plugin_api.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_dashboard_plugin_flex_delegation"] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeAdapter:
    """In-process harness adapter: records actions, never touches Hermes runtime."""

    def __init__(self):
        self.spawns: list[dict] = []
        self.wakes: list[dict] = []
        self.steers: list[dict] = []
        self.stops: list[dict] = []

    def spawn_member(self, swarm, member, prompt, policy_name, target):
        self.spawns.append({"member": member["name"], "target": target})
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
def api(hermes_env):
    home, pkg, store_mod, _ = hermes_env
    # Share the store singleton exactly like Hermes does, then load the router by path.
    sys.modules["hermes_flex_delegation_store"] = store_mod
    mod = _load_router_module()
    app = FastAPI()
    app.include_router(mod.router, prefix=PREFIX)

    broker_mod = importlib.import_module("flex_delegation_pkg.swarm_broker")
    board = broker_mod.get_board_store()
    adapter = FakeAdapter()
    # A no-op coordinator wake keeps the test process free of Hermes core imports
    # (the real callback reaches into the gateway's process registry).
    broker = broker_mod.SwarmBroker(
        board=board,
        adapter=adapter,
        coordinator_wake_callback=lambda swarm_id, reason, event: None,
    )
    broker_mod.reset_swarm_broker(broker)
    return SimpleNamespace(
        client=TestClient(app),
        home=home,
        pkg=pkg,
        mod=mod,
        broker=broker,
        board=board,
        adapter=adapter,
    )


def _create_swarm(api, swarm_id: str = "sw1", *, repo_path: str = "", workspace_mode: str = "shared", **kwargs):
    api.broker.create_swarm(
        swarm_id,
        name=f"Swarm {swarm_id}",
        goal=kwargs.pop("goal", "Ship the feature"),
        repo_path=repo_path,
        workspace_mode=workspace_mode,
        parent_session_id="sess-api",
        config={"wake_debounce_seconds": 0, "stall_timeout_seconds": 1000.0},
        **kwargs,
    )


def _capture_events(monkeypatch) -> list[tuple[str, str, dict]]:
    events: list[tuple[str, str, dict]] = []
    pkg_mod = types.ModuleType("hermes_cli")
    pkg_mod.__path__ = []  # mark as a package so submodule import works
    events_mod = types.ModuleType("hermes_cli.plugin_events")
    events_mod.broadcast_plugin_event = lambda plugin, kind, payload: events.append((plugin, kind, dict(payload or {})))
    pkg_mod.plugin_events = events_mod
    monkeypatch.setitem(sys.modules, "hermes_cli", pkg_mod)
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_events", events_mod)
    return events


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed in {repo}: {proc.stderr or proc.stdout}")
    return proc


def _git_out(repo: Path, *args: str) -> str:
    return _git(repo, *args).stdout.strip()


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "api.py").write_text("VALUE = 1\n", encoding="utf-8")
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


# --------------------------------------------------------------------------- tests


def test_state_list_and_detail_share_the_package_broker_singleton(api):
    _create_swarm(api, "sw1")
    api.broker.add_member("sw1", "alice", owns=["src/api.py"])
    api.broker.add_member("sw1", "verifier", role="verifier")
    api.broker.post(
        "sw1", sender="@coordinator", kind="brief", body="Alice owns src/api.py", to=["@alice", "@verifier"]
    )

    # A swarm created through the package broker is visible through GET /state:
    # the path-loaded router resolved the same process-wide singletons.
    state = api.client.get(f"{PREFIX}/state").json()
    assert [s["swarm_id"] for s in state["swarms"]] == ["sw1"]
    assert state["swarms"][0]["status"] == "active"
    assert state["swarms"][0]["workspace_mode"] == "shared"

    listed = api.client.get(f"{PREFIX}/swarms")
    assert listed.status_code == 200
    assert [s["swarm_id"] for s in listed.json()["swarms"]] == ["sw1"]

    detail = api.client.get(f"{PREFIX}/swarms/sw1")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["swarm"]["goal"] == "Ship the feature"
    assert body["swarm"]["status"] == "active"
    names = {m["name"] for m in body["members"]}
    assert {"@coordinator", "@monitor", "@alice", "@verifier"} <= names
    assert body["post_count"] == body["posts"]["count"] >= 3
    assert isinstance(body["graph"]["nodes"], list)
    assert any(n["id"] == "@alice" for n in body["graph"]["nodes"])
    assert any(e["source"] == "@coordinator" and e["target"] == "@alice" for e in body["graph"]["edges"])
    assert body["broker"]["config"]["max_fix_rounds"] == 3
    assert "integration" not in body

    missing = api.client.get(f"{PREFIX}/swarms/does-not-exist")
    assert missing.status_code == 404
    invalid = api.client.get(f"{PREFIX}/swarms/bad!id")
    assert invalid.status_code == 400


def test_swarm_detail_enriches_members_with_resolved_model_metadata(api):
    _create_swarm(api, "sw1")
    api.broker.add_member("sw1", "alice", owns=["src/api.py"])  # default worker preset
    api.broker.add_member("sw1", "bob", target="alias:glm", owns=["src/other.py"])
    api.broker.add_member("sw1", "carol", target="profile:deepseek", owns=["src/third.py"])
    api.broker.add_member("sw1", "verifier", role="verifier")

    body = api.client.get(f"{PREFIX}/swarms/sw1").json()
    members = {m["name"]: m for m in body["members"]}
    # Every row carries the graph-card enrichment keys, coordinator/monitor included.
    for member in body["members"]:
        assert {"resolved_model", "resolved_provider", "model_label"} <= set(member)

    # Default worker target resolves through the recommended preset into the catalog.
    alice = members["@alice"]
    assert alice["target"] == "fast-worker"
    assert alice["resolved_model"]
    assert alice["resolved_provider"]
    assert alice["model_label"] == "fast-worker"

    # A config.yaml model alias keeps its short alias name.
    bob = members["@bob"]
    assert bob["resolved_model"] == "glm-5-3"
    assert bob["resolved_provider"] == "custom:openrouter"
    assert bob["model_label"] == "glm"

    # Profiles expose the profile name instead of a model id.
    carol = members["@carol"]
    assert carol["resolved_model"] == ""
    assert carol["resolved_provider"] == ""
    assert carol["model_label"] == "deepseek"

    verifier = members["@verifier"]
    assert verifier["resolved_model"]
    assert verifier["resolved_provider"]
    assert verifier["model_label"] == "astra-reviewer"

    # Coordinator/monitor run on the parent model unless explicitly targeted.
    assert members["@coordinator"]["model_label"] == "parent"
    assert members["@monitor"]["model_label"] == "parent"
    assert members["@coordinator"]["resolved_model"] == ""
    assert "resolved_model" not in body["swarm"]


def test_board_read_filters_and_reader_is_read_only(api):
    _create_swarm(api, "sw1")
    api.broker.add_member("sw1", "alice", owns=["src/api.py"])
    p1 = api.broker.post("sw1", sender="@coordinator", kind="brief", body="Kickoff @alice", to=["@alice"])
    p2 = api.broker.post("sw1", sender="@alice", kind="update", body="Working on it", refs={"diff_stat": "1 file changed"})
    p3 = api.broker.post("sw1", sender="@alice", kind="diff_ready", body="Ready for review", to=["@verifier"])

    board = api.client.get(f"{PREFIX}/swarms/sw1/board")
    assert board.status_code == 200, board.text
    payload = board.json()
    seqs = [p["seq"] for p in payload["posts"]]
    assert seqs == sorted(seqs)
    assert payload["last_seq"] == max(seqs) == p3["seq"]
    diff_post = next(p for p in payload["posts"] if p["seq"] == p2["seq"])
    assert diff_post["refs"]["diff_stat"] == "1 file changed"

    since = api.client.get(f"{PREFIX}/swarms/sw1/board", params={"since_seq": p1["seq"]}).json()
    assert all(p["seq"] > p1["seq"] for p in since["posts"])
    assert p1["seq"] not in {p["seq"] for p in since["posts"]}

    by_sender = api.client.get(f"{PREFIX}/swarms/sw1/board", params={"sender": "@alice"}).json()
    assert {p["seq"] for p in by_sender["posts"]} == {p2["seq"], p3["seq"]}

    mentioned = api.client.get(f"{PREFIX}/swarms/sw1/board", params={"mention": "@alice"}).json()
    assert mentioned["posts"]
    assert all("@alice" in p["to"] for p in mentioned["posts"])
    assert p1["seq"] in {p["seq"] for p in mentioned["posts"]}

    limited = api.client.get(f"{PREFIX}/swarms/sw1/board", params={"limit": 1}).json()
    assert len(limited["posts"]) == 1
    assert limited["posts"][0]["seq"] == min(seqs)

    # A UI read never consumes the member's unread cursor (workers must keep their delta).
    cursor_before = api.board.get_member("sw1", "alice")["last_read_seq"]
    as_reader = api.client.get(f"{PREFIX}/swarms/sw1/board", params={"reader": "@alice"})
    assert as_reader.status_code == 200
    assert api.board.get_member("sw1", "alice")["last_read_seq"] == cursor_before

    unknown_reader = api.client.get(f"{PREFIX}/swarms/sw1/board", params={"reader": "@nobody"})
    assert unknown_reader.status_code == 404
    unknown_swarm = api.client.get(f"{PREFIX}/swarms/nope/board")
    assert unknown_swarm.status_code == 404
    negative = api.client.get(f"{PREFIX}/swarms/sw1/board", params={"since_seq": -1})
    assert negative.status_code == 422


def test_public_post_endpoint_posts_as_user_and_broadcasts(api, monkeypatch):
    events = _capture_events(monkeypatch)
    _create_swarm(api, "sw1")
    api.broker.add_member("sw1", "alice", owns=["src/api.py"])

    res = api.client.post(
        f"{PREFIX}/swarms/sw1/post",
        json={"body": "Please add tests @alice", "to": ["@alice"], "kind": "question"},
    )
    assert res.status_code == 200, res.text
    post = res.json()["post"]
    assert post["sender"] == "@user"
    assert post["kind"] == "question"
    assert post["body"] == "Please add tests @alice"
    assert "@alice" in post["to"]

    board = api.board.read_posts("sw1", limit=200)
    assert board[-1]["seq"] == post["seq"]
    assert board[-1]["sender"] == "@user"
    assert [e for e in events if e[2].get("event") == "swarm_posted" and e[2].get("swarm_id") == "sw1"]

    empty = api.client.post(f"{PREFIX}/swarms/sw1/post", json={"body": "   "})
    assert empty.status_code == 400
    bad_kind = api.client.post(f"{PREFIX}/swarms/sw1/post", json={"body": "hi", "kind": "nope"})
    assert bad_kind.status_code == 400
    unknown = api.client.post(f"{PREFIX}/swarms/nope/post", json={"body": "hi"})
    assert unknown.status_code == 404


def test_private_steer_delivers_off_board(api, monkeypatch):
    events = _capture_events(monkeypatch)
    _create_swarm(api, "sw1")
    api.broker.add_member("sw1", "alice", owns=["src/api.py"])
    api.broker.start_swarm("sw1")
    before = [p["seq"] for p in api.board.read_posts("sw1", limit=500)]

    secret = "private hint: use the v2 endpoint"
    res = api.client.post(
        f"{PREFIX}/swarms/sw1/members/alice/steer", json={"message": secret}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["delivered"] is True and body["mode"] == "steer"
    assert api.adapter.steers and api.adapter.steers[-1] == {"member": "@alice", "message": secret}

    # The steer must never leak onto the shared board.
    after = api.board.read_posts("sw1", limit=500)
    assert [p["seq"] for p in after] == before
    assert all(secret not in str(p.get("body") or "") for p in after)
    assert [e for e in events if e[2].get("event") == "swarm_steered" and e[2].get("swarm_id") == "sw1"]

    empty = api.client.post(f"{PREFIX}/swarms/sw1/members/alice/steer", json={"message": ""})
    assert empty.status_code == 400
    unknown_member = api.client.post(
        f"{PREFIX}/swarms/sw1/members/nobody/steer", json={"message": "hi"}
    )
    assert unknown_member.status_code == 404


def test_pause_resume_stop_lifecycle_and_events(api, monkeypatch):
    events = _capture_events(monkeypatch)
    _create_swarm(api, "sw1")
    api.broker.add_member("sw1", "alice", owns=["src/api.py"])
    api.broker.start_swarm("sw1")

    paused = api.client.post(f"{PREFIX}/swarms/sw1/pause")
    assert paused.status_code == 200, paused.text
    assert paused.json()["swarm"]["status"] == "paused"
    assert [e for e in events if e[2].get("event") == "swarm_paused"]

    resumed = api.client.post(f"{PREFIX}/swarms/sw1/resume")
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "active"
    assert resumed.json()["resumed"] == []
    assert [e for e in events if e[2].get("event") == "swarm_resumed"]

    stopped = api.client.post(f"{PREFIX}/swarms/sw1/stop", json={"reason": "demo over"})
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["swarm"]["status"] == "stopped"
    members = {m["name"]: m for m in api.board.list_members("sw1")}
    assert members["@alice"]["status"] == "retired"
    assert members["@monitor"]["status"] == "retired"
    assert members["@coordinator"]["status"] != "retired"
    assert api.adapter.stops and api.adapter.stops[-1]["reason"] == "demo over"
    assert [e for e in events if e[2].get("event") == "swarm_stopped"]

    terminal = api.client.post(f"{PREFIX}/swarms/sw1/resume")
    assert terminal.status_code == 400

    missing = api.client.post(f"{PREFIX}/swarms/nope/pause")
    assert missing.status_code == 404


def test_integrate_endpoint_merges_worker_branches(api, tmp_path, monkeypatch):
    repo = _make_repo(tmp_path)
    root = (tmp_path / "worktrees").resolve()
    monkeypatch.setenv("FLEX_SWARM_WORKTREES_ROOT", str(root))
    _create_swarm(api, "sw1", repo_path=str(repo), workspace_mode="worktree")
    alice = api.broker.add_member("sw1", "alice", owns=["src/api.py"])
    _commit_in_worktree(Path(alice["worktree_path"]), "src/api.py", "VALUE = 2\n", "alice change")
    main_before = _git_out(repo, "rev-parse", "HEAD")

    res = api.client.post(f"{PREFIX}/swarms/sw1/integrate", json={"base_ref": "HEAD"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True
    assert body["integration_branch"] == "swarm/sw1"
    assert [m["member"] for m in body["merged"]] == ["@alice"]
    assert _git_out(repo, "rev-parse", "HEAD") == main_before
    assert _git_out(repo, "rev-parse", "swarm/sw1")

    detail = api.client.get(f"{PREFIX}/swarms/sw1").json()
    assert detail["integration"]["branch"] == "swarm/sw1"
    assert detail["integration"]["commit"] == body["integration_commit"]

    bad_members = api.client.post(f"{PREFIX}/swarms/sw1/integrate", json={"members": "not-a-list"})
    assert bad_members.status_code == 400

    _create_swarm(api, "shared1")
    no_branches = api.client.post(f"{PREFIX}/swarms/shared1/integrate", json={})
    assert no_branches.status_code == 400


def test_gc_endpoint_previews_then_applies(api, tmp_path, monkeypatch):
    events = _capture_events(monkeypatch)
    repo = _make_repo(tmp_path)
    root = (tmp_path / "worktrees").resolve()
    monkeypatch.setenv("FLEX_SWARM_WORKTREES_ROOT", str(root))
    _create_swarm(api, "sw1", repo_path=str(repo), workspace_mode="worktree")
    alice = api.broker.add_member("sw1", "alice", owns=["src/api.py"])
    wt = Path(alice["worktree_path"])
    api.broker.stop_swarm("sw1")
    assert wt.is_dir()

    dry = api.client.post(f"{PREFIX}/swarms/gc", json={"apply": False})
    assert dry.status_code == 200, dry.text
    preview = dry.json()
    assert preview["ok"] is True and preview["dry_run"] is True
    assert preview["reclaimable_bytes"] > 0
    assert {Path(p).resolve() for p in (e["path"] for e in preview["candidates"])} == {wt.resolve()}
    assert wt.is_dir()

    applied = api.client.post(f"{PREFIX}/swarms/gc", json={"apply": True})
    assert applied.status_code == 200, applied.text
    done = applied.json()
    assert done["ok"] is True and done["dry_run"] is False
    assert done["reclaimed_bytes"] > 0
    assert {Path(e["path"]).resolve() for e in done["removed"]} == {wt.resolve()}
    assert not wt.exists()
    assert [e for e in events if e[2].get("event") == "swarm_gc"]
