"""Behavior tests for the Flex Swarm Shared Board: SQLite WAL store, cursors, mention graph,
and the harness-agnostic boundary (no Hermes core imports)."""
from __future__ import annotations

import ast
import importlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def swarm_env(hermes_env):
    home, pkg, store_mod, guard_mod = hermes_env
    swarm_mod = sys.modules["flex_delegation_pkg.swarm_board"]
    board = swarm_mod.get_board_store()
    return home, pkg, swarm_mod, board


# --------------------------------------------------------------------------- store core


def test_create_swarm_initializes_wal_board_and_registry(swarm_env):
    home, _, swarm_mod, board = swarm_env
    base = home / "plugin-data" / "flex-delegation" / "swarms"

    meta = board.create_swarm(
        "sw-1",
        name="Board core",
        goal="Ship the shared board",
        repo_path="/tmp/repo",
        parent_session_id="sess-42",
        config={"max_active_workers": 4},
    )
    assert meta["swarm_id"] == "sw-1"
    assert meta["name"] == "Board core"
    assert meta["goal"] == "Ship the shared board"
    assert meta["status"] == "active"
    assert meta["workspace_mode"] == "shared"
    assert meta["repo_path"] == "/tmp/repo"
    assert meta["parent_session_id"] == "sess-42"
    assert meta["config"] == {"max_active_workers": 4}
    datetime.fromisoformat(meta["created_at"])  # ISO-8601 UTC
    datetime.fromisoformat(meta["updated_at"])

    db_path = base / "sw-1" / "board.db"
    assert db_path.is_file()
    con = sqlite3.connect(db_path)
    try:
        mode = con.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        con.close()
    assert mode.lower() == "wal"

    assert (base / "index.json").is_file()
    listed = board.list_swarms()
    assert [e["swarm_id"] for e in listed] == ["sw-1"]
    assert listed[0]["name"] == "Board core"
    assert listed[0]["status"] == "active"
    assert listed[0]["board_path"] == str(db_path)

    with pytest.raises(swarm_mod.SwarmBoardError, match="already exists"):
        board.create_swarm("sw-1")
    with pytest.raises(swarm_mod.SwarmBoardError, match="swarm_id"):
        board.create_swarm("bad id!")
    with pytest.raises(swarm_mod.SwarmBoardError, match="workspace_mode"):
        board.create_swarm("sw-2", workspace_mode="teleport")
    with pytest.raises(swarm_mod.SwarmBoardError, match="Unknown swarm"):
        board.get_swarm("missing")


def test_post_records_monotonic_seq_mentions_and_refs(swarm_env):
    _, _, swarm_mod, board = swarm_env
    board.create_swarm("sw-1")
    board.add_member("sw-1", "coordinator", role="coordinator")
    board.add_member("sw-1", "alice", role="worker")
    board.add_member("sw-1", "bob", role="verifier")

    p1 = board.post(
        "sw-1",
        sender="@coordinator",
        kind="brief",
        body="@alice you own store.py; coordinate with @bob",
        to=["@alice"],
        refs={"files": ["store.py"]},
    )
    p2 = board.post("sw-1", sender="alice", kind="update", body="done; mail me at alice@example.com")
    p3 = board.post(
        "sw-1",
        sender="@bob",
        kind="diff_ready",
        body="",
        to=["bob"],
        refs={"files": ["a.py"], "diff_stat": "1 file changed", "exit_code": 0},
    )

    assert [p1["seq"], p2["seq"], p3["seq"]] == [1, 2, 3]
    assert p1["sender"] == "@coordinator"
    assert p1["to"] == ["@alice", "@bob"]  # explicit to first, then body mentions, deduped
    assert p1["refs"] == {"files": ["store.py"]}
    assert p2["sender"] == "@alice"  # normalized with leading @
    assert p2["to"] == []  # alice@example.com must NOT count as a mention
    assert p3["to"] == ["@bob"]  # explicit target normalized
    assert p3["refs"] == {"files": ["a.py"], "diff_stat": "1 file changed", "exit_code": 0}
    for p in (p1, p2, p3):
        ts = datetime.fromisoformat(p["ts"])
        offset = ts.utcoffset()
        assert offset is not None and offset.total_seconds() == 0  # UTC

    # @all broadcast mention extracted from body.
    p4 = board.post("sw-1", sender="@alice", kind="done", body="wrapped up, @all")
    assert p4["to"] == ["@all"]

    with pytest.raises(swarm_mod.SwarmBoardError, match="kind"):
        board.post("sw-1", "@alice", "gossip", "psst")
    with pytest.raises(swarm_mod.SwarmBoardError, match="Unknown swarm"):
        board.post("missing", "@alice", "update", "x")
    with pytest.raises(swarm_mod.SwarmBoardError, match="sender"):
        board.post("sw-1", "", "update", "x")


def test_post_strips_trailing_punctuation_from_mentions_and_targets(swarm_env):
    """Regression: '@verifier.' / '@present-tests,' must never become phantom board members."""
    _, _, swarm_mod, board = swarm_env
    board.create_swarm("sw-1")
    board.add_member("sw-1", "coordinator", role="coordinator")
    board.add_member("sw-1", "alice", role="worker")
    board.add_member("sw-1", "bob", role="worker")
    board.add_member("sw-1", "verifier", role="verifier")

    post = board.post(
        "sw-1",
        sender="@coordinator",
        kind="update",
        body="thanks @verifier. and @bob; cc @alice!",
        to=["@present-tests,", "@verifier."],
    )
    assert post["to"] == ["@present-tests", "@verifier", "@bob", "@alice"]
    assert "@verifier." not in post["to"]
    assert "@bob;" not in post["to"]

    # needs_input is a first-class post kind (worker asks the human via @coordinator).
    assert "needs_input" in swarm_mod.POST_KINDS
    question = board.post(
        "sw-1",
        sender="@alice",
        kind="needs_input",
        body="May I delete the legacy table? @coordinator.",
        to=["@coordinator:"],
    )
    assert question["kind"] == "needs_input"
    assert question["to"] == ["@coordinator"]  # explicit target and body mention dedupe after stripping

    graph = board.mention_graph("sw-1")
    node_ids = {n["id"] for n in graph["nodes"]}
    assert node_ids == {"@coordinator", "@alice", "@bob", "@verifier", "@present-tests"}
    assert not any(node.endswith((".", ",", ";", ":", "!", "?")) for node in node_ids)
    assert {"source": "@coordinator", "target": "@verifier", "count": 1, "kinds": ["update"]} in graph["edges"]

    # build_mention_graph normalizes defensively even for rows written before the fix.
    legacy = swarm_mod.build_mention_graph(
        [
            {"seq": 1, "sender": "@alice", "kind": "needs_input", "to": ["@verifier.", "@bob,", "@verifier"]},
            {"seq": 2, "sender": "@verifier.", "kind": "verdict", "to": ["@alice!"]},
        ],
        {"@alice", "@bob", "@verifier"},
    )
    assert {n["id"] for n in legacy["nodes"]} == {"@alice", "@bob", "@verifier"}
    assert legacy["edges"] == [
        {"source": "@alice", "target": "@bob", "count": 1, "kinds": ["needs_input"]},
        {"source": "@alice", "target": "@verifier", "count": 1, "kinds": ["needs_input"]},
        {"source": "@verifier", "target": "@alice", "count": 1, "kinds": ["verdict"]},
    ]


def test_read_posts_filters_and_cursor_advancement(swarm_env):
    _, _, swarm_mod, board = swarm_env
    board.create_swarm("sw-1")
    board.add_member("sw-1", "alice", role="worker")
    board.add_member("sw-1", "bob", role="worker")

    board.post("sw-1", "@coordinator", "brief", "kickoff @alice", to=["@alice"])  # 1
    board.post("sw-1", "@bob", "update", "wip")  # 2
    board.post("sw-1", "@alice", "question", "how do I do this @bob?")  # 3
    board.post("sw-1", "@coordinator", "verdict", "looks good @alice")  # 4

    # Unread delta from cursor 0 is the whole board.
    unread = board.read_posts("sw-1", reader="@alice", unread_only=True)
    assert [p["seq"] for p in unread] == [1, 2, 3, 4]
    assert board.get_member("sw-1", "@alice")["last_read_seq"] == 4

    # Cursor advanced: nothing new until another post lands.
    assert board.read_posts("sw-1", reader="@alice", unread_only=True) == []

    board.post("sw-1", "@bob", "update", "more")  # 5
    # advance_cursor=False peeks without consuming.
    peek = board.read_posts("sw-1", reader="@alice", unread_only=True, advance_cursor=False)
    assert [p["seq"] for p in peek] == [5]
    assert [p["seq"] for p in board.read_posts("sw-1", reader="@alice", unread_only=True)] == [5]

    # since_seq / sender / mention filters.
    assert [p["seq"] for p in board.read_posts("sw-1", since_seq=4)] == [5]
    assert [p["seq"] for p in board.read_posts("sw-1", sender="@bob")] == [2, 5]
    assert [p["seq"] for p in board.read_posts("sw-1", mention="@bob")] == [3]

    # Cursor never moves backwards on filtered reads that return older posts.
    board.read_posts("sw-1", reader="@alice", sender="@bob", advance_cursor=True)
    assert board.get_member("sw-1", "@alice")["last_read_seq"] == 5
    board.post("sw-1", "@coordinator", "done", "wrap @alice")  # 6
    assert [p["seq"] for p in board.read_posts("sw-1", reader="@alice", unread_only=True)] == [6]

    # limit caps the oldest-first slice.
    assert [p["seq"] for p in board.read_posts("sw-1", since_seq=0, limit=2)] == [1, 2]

    with pytest.raises(swarm_mod.SwarmBoardError, match="Unknown member"):
        board.read_posts("sw-1", reader="@ghost", unread_only=True)


def test_read_posts_mention_filter_applies_before_limit(swarm_env):
    """M6: a mention page must contain matching posts, not the oldest non-matching slice."""
    _, _, swarm_mod, board = swarm_env
    board.create_swarm("sw-1")
    board.add_member("sw-1", "alice", role="worker")
    for i in range(5):
        board.post("sw-1", "@bob", "update", f"noise {i}")  # 1..5, none mention @alice
    first = board.post("sw-1", "@coordinator", "question", "for @alice", to=["@alice"])  # 6
    second = board.post("sw-1", "@coordinator", "question", "again @alice", to=["@alice"])  # 7

    page = board.read_posts("sw-1", mention="@alice", limit=2, advance_cursor=False)
    assert [p["seq"] for p in page] == [first["seq"], second["seq"]]

    # Unread + mention + a one-row page returns the first matching unread post, not [].
    unread = board.read_posts("sw-1", reader="@alice", mention="@alice", unread_only=True, limit=1)
    assert [p["seq"] for p in unread] == [first["seq"]]

    # Mentions are exact: an underscore in a member name never matches a sibling.
    board.add_member("sw-1", "a_b", role="worker")
    board.add_member("sw-1", "axb", role="worker")
    underscore = board.post("sw-1", "@coordinator", "question", "for @a_b", to=["@a_b"])
    board.post("sw-1", "@coordinator", "question", "for @axb", to=["@axb"])
    matched = board.read_posts("sw-1", mention="@a_b", limit=5, advance_cursor=False)
    assert [p["seq"] for p in matched] == [underscore["seq"]]


def test_read_posts_never_advances_cursor_on_filtered_or_jumped_reads(swarm_env):
    """M1/M5: only an unfiltered contiguous unread window may move the reader cursor."""
    _, _, swarm_mod, board = swarm_env
    board.create_swarm("sw-1")
    board.add_member("sw-1", "alice", role="worker")
    board.post("sw-1", "@coordinator", "brief", "kickoff @alice", to=["@alice"])  # 1
    board.post("sw-1", "@bob", "update", "wip")  # 2
    board.post("sw-1", "@coordinator", "question", "ping @alice", to=["@alice"])  # 3
    board.post("sw-1", "@bob", "update", "more")  # 4

    # Filtered reads return rows but must never consume the cursor past unseen posts.
    assert len(board.read_posts("sw-1", reader="@alice", sender="@bob", advance_cursor=True)) == 2
    assert len(board.read_posts("sw-1", reader="@alice", mention="@alice", advance_cursor=True)) == 2
    assert board.get_member("sw-1", "@alice")["last_read_seq"] == 0

    # A deliberate since_seq jump is not a contiguous read from the cursor either.
    board.read_posts("sw-1", reader="@alice", since_seq=4, advance_cursor=True)
    assert board.get_member("sw-1", "@alice")["last_read_seq"] == 0

    # A paged unfiltered unread read advances only through the rows it actually returned.
    page = board.read_posts("sw-1", reader="@alice", unread_only=True, limit=2)
    assert [p["seq"] for p in page] == [1, 2]
    assert board.get_member("sw-1", "@alice")["last_read_seq"] == 2
    page = board.read_posts("sw-1", reader="@alice", unread_only=True, limit=2)
    assert [p["seq"] for p in page] == [3, 4]
    assert board.get_member("sw-1", "@alice")["last_read_seq"] == 4


def test_interrupt_stale_members_uses_one_immediate_transaction(swarm_env):
    """L4: the stale check and the guarded UPDATE share one BEGIN IMMEDIATE transaction."""
    _, _, swarm_mod, board = swarm_env
    board.create_swarm("sw-1")
    board.add_member("sw-1", "alice", status="active")
    board.update_member("sw-1", "@alice", owner_generation="gen-old")
    conn = board._conn("sw-1")
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        names = board.interrupt_stale_members("sw-1", "gen-new")
    finally:
        conn.set_trace_callback(None)
    assert names == ["@alice"]
    sql = [s.strip().upper() for s in statements if s and s.strip()]
    begin = next(i for i, s in enumerate(sql) if s.startswith("BEGIN IMMEDIATE"))
    select = next(i for i, s in enumerate(sql) if s.startswith("SELECT NAME") and "STATUS='ACTIVE'" in s)
    update = next(i for i, s in enumerate(sql) if s.startswith("UPDATE MEMBERS"))
    assert begin < select < update


def test_interrupt_stale_members_skips_a_generation_whose_pid_is_alive(swarm_env):
    """H1 double protection: a live owner PID is never falsely interrupted."""
    _, _, swarm_mod, board = swarm_env
    board.create_swarm("sw-1")
    board.add_member("sw-1", "alice", status="active")
    board.update_member("sw-1", "@alice", owner_generation=f"{os.getpid()}-deadbeef")
    assert board.interrupt_stale_members("sw-1", "gen-other-process") == []
    assert board.get_member("sw-1", "@alice")["status"] == "active"

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=60)
    board.update_member("sw-1", "@alice", owner_generation=f"{dead.pid}-deadbeef")
    assert board.interrupt_stale_members("sw-1", "gen-other-process") == ["@alice"]
    assert board.get_member("sw-1", "@alice")["status"] == "interrupted"


def test_member_registry_normalization_and_updates(swarm_env):
    _, _, swarm_mod, board = swarm_env
    board.create_swarm("sw-1")
    m = board.add_member(
        "sw-1",
        "alice",
        role="worker",
        target="deepseek-v4.1-flash-worker",
        cost_tier="free",
        owns=["flex-delegation/store.py"],
        brief="Owns the store",
    )
    assert m["name"] == "@alice"  # normalized with leading @
    assert m["role"] == "worker"
    assert m["status"] == "active"
    assert m["target"] == "deepseek-v4.1-flash-worker"
    assert m["cost_tier"] == "free"
    assert m["harness"] == "hermes"
    assert m["owns"] == ["flex-delegation/store.py"]
    assert m["brief"] == "Owns the store"
    assert m["last_read_seq"] == 0
    assert m["fix_rounds"] == 0

    assert board.add_member("sw-1", "@bob", role="verifier")["name"] == "@bob"
    assert [m["name"] for m in board.list_members("sw-1")] == ["@alice", "@bob"]

    upd = board.update_member("sw-1", "alice", status="waiting", fix_rounds=2)
    assert upd["status"] == "waiting"
    assert upd["fix_rounds"] == 2
    assert upd["owns"] == ["flex-delegation/store.py"]  # untouched fields preserved

    # Re-adding upserts: provided fields replace, omitted fields reset to defaults.
    again = board.add_member("sw-1", "alice", role="worker", target="glm-5.3-worker")
    assert again["target"] == "glm-5.3-worker"
    assert again["owns"] == []

    with pytest.raises(swarm_mod.SwarmBoardError, match="role"):
        board.add_member("sw-1", "eve", role="intern")
    with pytest.raises(swarm_mod.SwarmBoardError, match="status"):
        board.update_member("sw-1", "alice", status="sleeping")
    with pytest.raises(swarm_mod.SwarmBoardError, match="reserved"):
        board.add_member("sw-1", "all")
    with pytest.raises(swarm_mod.SwarmBoardError, match="Unknown member"):
        board.update_member("sw-1", "ghost", status="waiting")
    with pytest.raises(swarm_mod.SwarmBoardError, match="Unknown swarm"):
        board.add_member("nope", "alice")


def test_mention_graph_directed_counts(swarm_env):
    _, _, swarm_mod, board = swarm_env
    board.create_swarm("sw-1")
    board.add_member("sw-1", "coordinator", role="coordinator")
    board.add_member("sw-1", "alice", role="worker")
    board.add_member("sw-1", "bob", role="verifier")

    board.post("sw-1", "@coordinator", "brief", "@alice do the store")  # 1
    board.post("sw-1", "@coordinator", "update", "@alice status?")  # 2
    board.post("sw-1", "@alice", "question", "@bob how?")  # 3
    board.post("sw-1", "@bob", "done", "finished, @all")  # 4

    g = board.mention_graph("sw-1")
    nodes = {n["id"]: n for n in g["nodes"]}
    assert set(nodes) == {"@coordinator", "@alice", "@bob", "@all"}
    assert nodes["@coordinator"]["posts"] == 2
    assert nodes["@alice"]["posts"] == 1
    assert nodes["@bob"]["posts"] == 1
    assert nodes["@all"]["posts"] == 0

    assert g["edges"] == [
        {"source": "@alice", "target": "@bob", "count": 1, "kinds": ["question"]},
        {"source": "@bob", "target": "@all", "count": 1, "kinds": ["done"]},
        {"source": "@coordinator", "target": "@alice", "count": 2, "kinds": ["brief", "update"]},
    ]


def test_board_status_and_swarm_lifecycle(swarm_env):
    home, _, swarm_mod, board = swarm_env
    base = home / "plugin-data" / "flex-delegation" / "swarms"
    board.create_swarm("sw-1", name="One", goal="g1")
    board.create_swarm("sw-2", name="Two", goal="g2")
    board.add_member("sw-1", "alice", role="worker")
    board.post("sw-1", "@coordinator", "brief", "go")
    board.post("sw-1", "@alice", "update", "wip")

    st = board.board_status("sw-1")
    assert st["swarm"]["swarm_id"] == "sw-1"
    assert st["swarm"]["status"] == "active"
    assert [m["name"] for m in st["members"]] == ["@alice"]
    assert st["posts"]["count"] == 2
    assert st["posts"]["last_seq"] == 2
    assert st["posts"]["last_ts"]
    assert st["posts"]["by_kind"] == {"brief": 1, "update": 1}
    assert st["board_path"] == str(base / "sw-1" / "board.db")

    paused = board.set_swarm_status("sw-1", "paused")
    assert paused["status"] == "paused"
    assert board.get_swarm("sw-1")["status"] == "paused"

    board.set_swarm_status("sw-2", "done")
    listed = board.list_swarms()
    assert [e["swarm_id"] for e in listed] == ["sw-1", "sw-2"]
    by_id = {e["swarm_id"]: e for e in listed}
    assert by_id["sw-1"]["status"] == "paused"
    assert by_id["sw-2"]["status"] == "done"  # historical swarms stay listed
    assert by_id["sw-1"]["post_count"] == 2
    assert by_id["sw-1"]["member_count"] == 1

    with pytest.raises(swarm_mod.SwarmBoardError, match="status"):
        board.set_swarm_status("sw-1", "cancelled")

    # Registry self-heals if the index is lost (board.db files are authoritative).
    (base / "index.json").unlink()
    healed = board.list_swarms()
    assert {e["swarm_id"] for e in healed} == {"sw-1", "sw-2"}
    assert healed[0]["post_count"] == 2


def test_data_dir_resolution_env_overrides(swarm_env, tmp_path, monkeypatch):
    home, _, swarm_mod, _ = swarm_env
    # Package context: get_data_dir() (HERMES_FLEX_DELEGATION_DIR) drives the default root.
    assert swarm_mod.SwarmBoardStore().swarms_dir == home / "plugin-data" / "flex-delegation" / "swarms"
    # FLEX_SWARM_DATA_DIR wins when set (standalone harness entrypoint contract).
    custom = tmp_path / "custom-swarms"
    monkeypatch.setenv("FLEX_SWARM_DATA_DIR", str(custom))
    assert swarm_mod.SwarmBoardStore().swarms_dir == custom


# --------------------------------------------------------------------------- plugin tool


def test_flex_swarm_board_tool_roundtrip(swarm_env):
    _, pkg, swarm_mod, board = swarm_env
    board.create_swarm("sw-1", name="Tool swarm", goal="g")
    board.add_member("sw-1", "alice", role="worker")

    posted = json.loads(
        pkg.flex_swarm_board_tool(
            {
                "action": "post",
                "swarm_id": "sw-1",
                "sender": "@coordinator",
                "kind": "brief",
                "body": "@alice own the store",
                "to": ["@alice"],
                "refs": {"files": ["store.py"]},
            }
        )
    )
    assert posted["ok"] is True
    assert posted["post"]["seq"] == 1
    assert posted["post"]["to"] == ["@alice"]
    assert posted["post"]["refs"] == {"files": ["store.py"]}

    read = json.loads(
        pkg.flex_swarm_board_tool({"action": "read", "swarm_id": "sw-1", "reader": "alice", "unread_only": True})
    )
    assert read["ok"] is True
    assert read["count"] == 1
    assert read["posts"][0]["seq"] == 1
    # The tool drives the exact same store: cursor advanced for the member.
    assert board.get_member("sw-1", "@alice")["last_read_seq"] == 1

    status = json.loads(pkg.flex_swarm_board_tool({"action": "status", "swarm_id": "sw-1"}))
    assert status["ok"] is True
    assert status["status"]["swarm"]["swarm_id"] == "sw-1"
    assert status["status"]["posts"]["count"] == 1
    assert status["status"]["members"][0]["name"] == "@alice"

    # Errors come back as actionable JSON, never tracebacks.
    bad = json.loads(
        pkg.flex_swarm_board_tool({"action": "post", "swarm_id": "sw-1", "sender": "@alice", "kind": "gossip", "body": "x"})
    )
    assert bad["ok"] is False and "kind" in bad["error"]
    missing = json.loads(pkg.flex_swarm_board_tool({"action": "read", "swarm_id": "ghost"}))
    assert missing["ok"] is False and "Unknown swarm" in missing["error"]
    unknown = json.loads(pkg.flex_swarm_board_tool({"action": "explode", "swarm_id": "sw-1"}))
    assert unknown["ok"] is False and "action" in unknown["error"]


def test_flex_swarm_board_registered_and_declared(swarm_env):
    _, pkg, swarm_mod, _ = swarm_env
    try:
        import agent.delegation_provider  # noqa: F401
    except ImportError:
        pytest.skip("Hermes core agent.delegation_provider not importable in this environment")

    import yaml

    manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    assert "flex_swarm_board" in manifest["provides_tools"]

    class FakeCtx:
        def __init__(self):
            self.tools = {}

        def register_delegation_provider(self, provider):
            self.provider = provider

        def register_tool(self, name, toolset, schema, handler, description, **kwargs):
            self.tools[name] = (toolset, schema, handler)

        def register_hook(self, name, fn):
            pass

        def register_command(self, name, handler, **kwargs):
            pass

        def register_cli_command(self, name, **kwargs):
            pass

        def register_skill(self, name, path, description):
            pass

    ctx = FakeCtx()
    pkg.register(ctx)
    assert "flex_swarm_board" in ctx.tools
    toolset, schema, handler = ctx.tools["flex_swarm_board"]
    assert toolset == "flex_delegation"
    assert schema["name"] == "flex_swarm_board"
    assert schema["parameters"]["properties"]["action"]["enum"] == ["post", "read", "status"]
    assert schema["parameters"]["required"] == ["action", "swarm_id"]
    assert handler is pkg.flex_swarm_board_tool

    # Module singleton shared with dashboard/plugin_api.py (loaded by path).
    assert sys.modules["hermes_flex_delegation_swarm_board"] is swarm_mod


# --------------------------------------------------------------------------- MCP stdio server


def test_mcp_dispatch_initialize_list_call(swarm_env):
    _, _, swarm_mod, board = swarm_env
    mcp = importlib.import_module("flex_delegation_pkg.swarm_mcp")
    board.create_swarm("sw-mcp")
    board.add_member("sw-mcp", "alice", role="worker")

    init = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, board)
    assert init["id"] == 1
    assert init["result"]["serverInfo"]["name"] == "flex-swarm-mcp"
    assert "tools" in init["result"]["capabilities"]

    listed = mcp.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, board)
    assert [t["name"] for t in listed["result"]["tools"]] == ["board_post", "board_read", "board_status"]

    called = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "board_post", "arguments": {"swarm_id": "sw-mcp", "sender": "@coordinator", "kind": "brief", "body": "hi @alice", "to": ["@alice"]}},
        },
        board,
    )
    assert called["result"]["isError"] is False
    assert json.loads(called["result"]["content"][0]["text"])["post"]["seq"] == 1

    # Notifications never produce responses; unknown method/tool fail with JSON-RPC errors.
    assert mcp.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}, board) is None
    assert mcp.handle_message({"jsonrpc": "2.0", "id": 4, "method": "no/such"}, board)["error"]["code"] == -32601
    assert mcp.handle_message({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "nope", "arguments": {}}}, board)["error"]["code"] == -32602

    # Tool-level errors come back as isError results with actionable text.
    bad = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "board_post", "arguments": {"swarm_id": "sw-mcp", "sender": "@alice", "kind": "gossip", "body": "x"}},
        },
        board,
    )
    assert bad["result"]["isError"] is True
    assert "kind" in json.loads(bad["result"]["content"][0]["text"])["error"]


def _mcp_subprocess(base_dir, payload: bytes) -> bytes:
    env = dict(os.environ)
    env["FLEX_SWARM_DATA_DIR"] = str(base_dir)
    proc = subprocess.Popen(
        [sys.executable, str(PLUGIN_ROOT / "swarm_mcp.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    out, err = proc.communicate(payload, timeout=60)
    assert proc.returncode == 0, f"swarm_mcp.py failed: {err.decode('utf-8', 'replace')}"
    return out


def _parse_framed_output(data: bytes) -> list[dict]:
    messages = []
    i = 0
    while i < len(data):
        while i < len(data) and data[i : i + 1] in (b" ", b"\t", b"\r", b"\n"):
            i += 1
        if i >= len(data):
            break
        head_end, sep = -1, 0
        for terminator, sep_len in ((b"\r\n\r\n", 4), (b"\n\n", 2)):
            idx = data.find(terminator, i)
            if idx != -1 and (head_end == -1 or idx < head_end):
                head_end, sep = idx, sep_len
        assert head_end != -1, "missing Content-Length header in response"
        length = None
        for line in data[i:head_end].decode("utf-8", "replace").splitlines():
            if line.lower().startswith("content-length:"):
                length = int(line.split(":", 1)[1].strip())
        assert length is not None
        messages.append(json.loads(data[head_end + sep : head_end + sep + length]))
        i = head_end + sep + length
    return messages


def test_swarm_mcp_stdio_roundtrip_newline_delimited(swarm_env):
    home, _, swarm_mod, board = swarm_env
    base = home / "plugin-data" / "flex-delegation" / "swarms"
    board.create_swarm("sw-mcp", name="MCP swarm")
    board.add_member("sw-mcp", "alice", role="worker")

    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "board_post", "arguments": {"swarm_id": "sw-mcp", "sender": "@coordinator", "kind": "brief", "body": "hello @alice", "to": ["@alice"]}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "board_read", "arguments": {"swarm_id": "sw-mcp", "reader": "@alice", "unread_only": True}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "board_status", "arguments": {"swarm_id": "sw-mcp"}}},
    ]
    out = _mcp_subprocess(base, b"".join(json.dumps(m).encode() + b"\n" for m in lines))
    responses = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert [r["id"] for r in responses] == [1, 2, 3, 4, 5]  # the notification produced no response

    assert responses[0]["result"]["serverInfo"]["name"] == "flex-swarm-mcp"
    assert [t["name"] for t in responses[1]["result"]["tools"]] == ["board_post", "board_read", "board_status"]

    posted = json.loads(responses[2]["result"]["content"][0]["text"])
    assert posted["ok"] is True and posted["post"]["seq"] == 1 and posted["post"]["to"] == ["@alice"]

    read = json.loads(responses[3]["result"]["content"][0]["text"])
    assert read["count"] == 1 and read["posts"][0]["seq"] == 1

    status = json.loads(responses[4]["result"]["content"][0]["text"])
    assert status["status"]["posts"]["count"] == 1

    # The subprocess wrote the exact same board the in-process store reads.
    assert board.get_member("sw-mcp", "@alice")["last_read_seq"] == 1
    assert board.board_status("sw-mcp")["posts"]["count"] == 1


def test_swarm_mcp_stdio_roundtrip_content_length_framing(swarm_env):
    home, _, swarm_mod, board = swarm_env
    base = home / "plugin-data" / "flex-delegation" / "swarms"
    board.create_swarm("sw-framed", name="Framed swarm")

    def frame(msg: dict) -> bytes:
        body = json.dumps(msg).encode()
        return b"Content-Length: %d\r\n\r\n%s" % (len(body), body)

    requests = b"".join(
        [
            frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            frame({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "board_post", "arguments": {"swarm_id": "sw-framed", "sender": "@coordinator", "kind": "update", "body": "framed hello"}}}),
            frame({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "board_status", "arguments": {"swarm_id": "sw-framed"}}}),
        ]
    )
    out = _mcp_subprocess(base, requests)
    responses = _parse_framed_output(out)
    assert [r["id"] for r in responses] == [1, 2, 3]  # replies mirror the client's framing
    assert json.loads(responses[1]["result"]["content"][0]["text"])["post"]["seq"] == 1
    assert json.loads(responses[2]["result"]["content"][0]["text"])["status"]["posts"]["count"] == 1


# --------------------------------------------------------------------------- standalone CLI


def _run_cli(base_dir, *argv):
    env = dict(os.environ)
    env["FLEX_SWARM_DATA_DIR"] = str(base_dir)
    return subprocess.run(
        [sys.executable, str(PLUGIN_ROOT / "swarm_cli.py"), *argv],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def test_swarm_cli_post_read_status_list(swarm_env):
    home, _, swarm_mod, board = swarm_env
    base = home / "plugin-data" / "flex-delegation" / "swarms"
    board.create_swarm("sw-cli", name="CLI swarm", goal="g")
    board.add_member("sw-cli", "alice", role="worker")

    post = _run_cli(
        base,
        "post", "sw-cli",
        "--sender", "@coordinator",
        "--kind", "brief",
        "--body", "hello @alice",
        "--to", "@alice",
        "--refs-json", '{"files": ["a.py"]}',
    )
    assert post.returncode == 0, post.stderr
    payload = json.loads(post.stdout)
    assert payload["ok"] is True
    assert payload["post"]["seq"] == 1
    assert payload["post"]["to"] == ["@alice"]
    assert payload["post"]["refs"] == {"files": ["a.py"]}

    read = _run_cli(base, "read", "sw-cli", "--reader", "@alice", "--unread-only")
    assert read.returncode == 0, read.stderr
    rpayload = json.loads(read.stdout)
    assert rpayload["count"] == 1 and rpayload["posts"][0]["seq"] == 1
    # The CLI drove the exact same board: cursor advanced in-process.
    assert board.get_member("sw-cli", "@alice")["last_read_seq"] == 1

    status = _run_cli(base, "status", "sw-cli")
    assert status.returncode == 0, status.stderr
    spayload = json.loads(status.stdout)
    assert spayload["status"]["swarm"]["swarm_id"] == "sw-cli"
    assert spayload["status"]["posts"]["count"] == 1

    listing = _run_cli(base, "list")
    assert listing.returncode == 0, listing.stderr
    entries = json.loads(listing.stdout)["swarms"]
    assert [e["swarm_id"] for e in entries] == ["sw-cli"]
    assert entries[0]["post_count"] == 1

    # --no-advance peeks without consuming; the next read still sees the post.
    _run_cli(base, "post", "sw-cli", "--sender", "@bob", "--kind", "update", "--body", "second @alice")
    peek = _run_cli(base, "read", "sw-cli", "--reader", "@alice", "--unread-only", "--no-advance")
    assert json.loads(peek.stdout)["count"] == 1
    assert board.get_member("sw-cli", "@alice")["last_read_seq"] == 1
    consumed = _run_cli(base, "read", "sw-cli", "--reader", "@alice", "--unread-only")
    assert json.loads(consumed.stdout)["count"] == 1
    assert board.get_member("sw-cli", "@alice")["last_read_seq"] == 2

    # Filters and exit codes.
    filtered = _run_cli(base, "read", "sw-cli", "--sender", "@bob")
    assert [p["seq"] for p in json.loads(filtered.stdout)["posts"]] == [2]
    mentioned = _run_cli(base, "read", "sw-cli", "--mention", "@alice")
    assert [p["seq"] for p in json.loads(mentioned.stdout)["posts"]] == [1, 2]

    bad = _run_cli(base, "post", "sw-cli", "--sender", "@alice", "--kind", "gossip", "--body", "x")
    assert bad.returncode == 1
    assert "kind" in bad.stderr
    missing = _run_cli(base, "status", "ghost")
    assert missing.returncode == 1
    assert "Unknown swarm" in missing.stderr


# --------------------------------------------------------------------------- harness-agnostic boundary


def test_swarm_modules_have_no_hermes_core_imports():
    """swarm_*.py must stay importable by external harnesses with no Hermes runtime.

    swarm_broker.py is the one module allowed FUNCTION-LOCAL core imports (the Hermes
    adapter lazily imports agent.subagents at call time so plugin validation and external
    harnesses never need Hermes at import). Module-level core imports stay banned there too.
    """
    banned = {"agent", "hermes_cli", "gateway", "hermes_constants", "hermes"}
    files = sorted(PLUGIN_ROOT.glob("swarm_*.py"))
    assert files, "expected at least flex-delegation/swarm_board.py"
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        nodes = list(tree.body) if path.name == "swarm_broker.py" else list(ast.walk(tree))
        for node in nodes:
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue  # plugin-local relative imports are fine
                roots = [node.module.split(".")[0]] if node.module else []
            else:
                continue
            for root in roots:
                assert root not in banned, f"{path.name} imports Hermes core module {root!r}"


def test_mentions_ignore_scoped_packages_and_unregistered_handles(swarm_env):
    """Scoped packages (@vitejs/plugin-vue, @ui-sdk/vue), @file: refs, and unknown @tokens stay out of `to`."""
    _, _, _, board = swarm_env
    board.create_swarm("sw-pkg")
    board.add_member("sw-pkg", "coordinator", role="coordinator")
    board.add_member("sw-pkg", "web", role="worker")
    board.add_member("sw-pkg", "verifier", role="verifier")

    post = board.post(
        "sw-pkg",
        "@web",
        "diff_ready",
        "Updated @vitejs/plugin-vue, @ui-sdk/vue, @file:src/App.vue and @dataclass; ready for @verifier.",
    )
    assert post["to"] == ["@verifier"]

    g = board.mention_graph("sw-pkg")
    node_ids = {n["id"] for n in g["nodes"]}
    assert "@vitejs" not in node_ids
    assert "@ui-sdk" not in node_ids
    assert "@file" not in node_ids
    assert "@dataclass" not in node_ids
    assert "@verifier" in node_ids

