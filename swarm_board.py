"""Harness-agnostic SQLite (WAL) Shared Board store for Flex Swarm.

Per-swarm board databases live under ``<swarms-root>/<swarm-id>/board.db`` with a
lightweight ``index.json`` registry listing active and historical swarms. This
module has ZERO imports from Hermes core runtime internals (``agent.*``,
``hermes_cli.*``) so external harnesses (Claude Code, Codex, Pi) can
import and run it standalone against the exact same board.

Swarms root resolution order:
  1. explicit ``base_dir`` constructor argument,
  2. ``FLEX_SWARM_DATA_DIR`` environment variable,
  3. the plugin's ``get_data_dir()`` / "swarms" when imported inside the
     flex-delegation package (honors ``HERMES_FLEX_DELEGATION_DIR``),
  4. ``$HERMES_HOME/plugin-data/flex-delegation/swarms`` when standalone,
  5. ``~/.hermes/plugin-data/flex-delegation/swarms`` fallback.
"""
from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

try:  # Inside the flex-delegation package (Hermes plugin context).
    from .store import get_data_dir as _package_data_dir
except ImportError:  # Standalone script / external-harness context: env resolution only.
    _package_data_dir = None  # type: ignore[assignment]

SWARM_STATUSES = ("active", "paused", "verifying", "done", "stopped")
WORKSPACE_MODES = ("shared", "worktree")
MEMBER_ROLES = ("coordinator", "worker", "verifier", "monitor")
MEMBER_STATUSES = ("active", "waiting", "interrupted", "retired")
POST_KINDS = ("brief", "update", "question", "needs_input", "diff_ready", "verdict", "stall", "done")
DEFAULT_HARNESS = "hermes"
RESERVED_MEMBER_NAMES = ("all",)  # '@all' is the broadcast mention, never a member
INDEX_VERSION = 1

_ID_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
# @name mentions: '@' must not be glued to a word char (alice@example.com) and must not be
# followed by '/' (scoped npm/Go packages like @vitejs/plugin-vue, @ui-sdk/vue) or ':'
# (editor/context tags like @file:foo/bar).
_MENTION_RE = re.compile(r"(?<![\w@])@([a-zA-Z0-9][a-zA-Z0-9._-]{0,63})(?![/:])")
# Sentence punctuation glued to a handle ("@verifier.", "@present-tests,") is not part
# of the member name: strip it so a mention never creates a phantom board/graph node.
_MENTION_TRAILING_PUNCT = ".,;:!?)]}>'\"`"


class SwarmBoardError(ValueError):
    """Actionable error raised by the Flex Swarm Shared Board store."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _generation_owner_pid(generation: Any) -> int:
    """Leading PID of an ``owner_generation`` token (``<pid>-<uuid8>``), or 0."""
    head = str(generation or "").strip().split("-", 1)[0]
    try:
        return int(head)
    except (TypeError, ValueError):
        return 0


def _pid_is_alive(pid: int) -> bool:
    """True when ``pid`` resolves on this host (signal 0 probe; EPERM still counts)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _generation_owner_is_alive(generation: Any) -> bool:
    return _pid_is_alive(_generation_owner_pid(generation))


def _validate_swarm_id(raw: Any) -> str:
    val = str(raw or "").strip()
    if not val or len(val) > 64 or not val[0].isalnum() or any(c not in _ID_CHARS for c in val):
        raise SwarmBoardError(f"Invalid swarm_id {val!r}: use 1-64 chars matching [a-zA-Z0-9._-], starting alphanumeric.")
    return val


def _normalize_member_name(raw: Any, *, allow_reserved: bool = False) -> str:
    val = str(raw or "").strip()
    if not val:
        raise SwarmBoardError("Member/sender name must be a non-empty string.")
    if not val.startswith("@"):
        val = "@" + val
    body = val[1:]
    if not body or len(body) > 64 or not body[0].isalnum() or any(c not in _ID_CHARS for c in body):
        raise SwarmBoardError(f"Invalid member name {val!r}: use '@' plus 1-64 chars matching [a-zA-Z0-9._-], starting alphanumeric.")
    if not allow_reserved and body.lower() in RESERVED_MEMBER_NAMES:
        raise SwarmBoardError(f"Member name {val!r} is reserved for broadcast mentions.")
    return val


def _strip_mention_punctuation(raw: Any) -> str:
    """Drop sentence punctuation glued to the end of an @handle (``@verifier.`` -> ``@verifier``)."""
    return str(raw or "").strip().rstrip(_MENTION_TRAILING_PUNCT)


def _normalize_mention(raw: Any) -> str:
    """Normalize one mention for the graph: punctuation-stripped, leading ``@``, or ``""``."""
    text = _strip_mention_punctuation(raw)
    if not text:
        return ""
    try:
        return _normalize_member_name(text, allow_reserved=True)
    except SwarmBoardError:
        return ""


def default_swarms_root() -> Path:
    """Resolve the default swarms root (see module docstring for precedence)."""
    env = os.environ.get("FLEX_SWARM_DATA_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    if _package_data_dir is not None:
        return Path(_package_data_dir()) / "swarms"
    home = os.environ.get("HERMES_HOME", "").strip()
    if home:
        return Path(home).expanduser() / "plugin-data" / "flex-delegation" / "swarms"
    return Path.home() / ".hermes" / "plugin-data" / "flex-delegation" / "swarms"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS swarm (
    swarm_id         TEXT PRIMARY KEY,
    name             TEXT NOT NULL DEFAULT '',
    goal             TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'active',
    workspace_mode   TEXT NOT NULL DEFAULT 'shared',
    repo_path        TEXT NOT NULL DEFAULT '',
    parent_session_id TEXT NOT NULL DEFAULT '',
    config_json      TEXT NOT NULL DEFAULT '{}',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS members (
    name           TEXT PRIMARY KEY,
    role           TEXT NOT NULL DEFAULT 'worker',
    status         TEXT NOT NULL DEFAULT 'active',
    target         TEXT NOT NULL DEFAULT '',
    cost_tier      TEXT NOT NULL DEFAULT 'unknown',
    harness        TEXT NOT NULL DEFAULT 'hermes',
    owns_json      TEXT NOT NULL DEFAULT '[]',
    brief          TEXT NOT NULL DEFAULT '',
    subagent_id    TEXT NOT NULL DEFAULT '',
    worktree_path  TEXT NOT NULL DEFAULT '',
    branch         TEXT NOT NULL DEFAULT '',
    owner_generation TEXT NOT NULL DEFAULT '',
    last_read_seq  INTEGER NOT NULL DEFAULT 0,
    fix_rounds     INTEGER NOT NULL DEFAULT 0,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
    seq       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    sender    TEXT NOT NULL,
    to_json   TEXT NOT NULL DEFAULT '[]',
    kind      TEXT NOT NULL,
    body      TEXT NOT NULL DEFAULT '',
    refs_json TEXT NOT NULL DEFAULT '{}'
);
"""


def _ensure_additive_columns(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the first board schema, never rewriting old rows.

    ``owner_generation`` records which gateway/broker process last made a member
    ``active`` so startup reconciliation can tell stale rows from live ones
    without a second table. Existing ``board.db`` files gain it with the column
    default (empty string), which is treated as stale by recovery.
    """
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(members)").fetchall()}
    if "owner_generation" not in columns:
        try:
            conn.execute("ALTER TABLE members ADD COLUMN owner_generation TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError as exc:
            # Another process may have migrated the board between our PRAGMA and ALTER.
            if "duplicate column" not in str(exc).lower():
                raise
    conn.commit()


def build_mention_graph(
    posts: Iterable[Mapping[str, Any]],
    member_names: Iterable[str] = (),
) -> dict[str, Any]:
    """Directed sender -> target mention aggregation (pure; normalizes stored handles).

    ``to`` lists written by older boards (or by external harnesses) may carry glued
    sentence punctuation; normalizing here keeps the Desktop Graph free of phantom
    ``@verifier.`` nodes even when posts bypass :meth:`SwarmBoardStore.post`.
    """
    names = {str(n) for n in (member_names or ()) if str(n)}
    post_counts: dict[str, int] = {}
    edges: dict[tuple[str, str], dict[str, Any]] = {}
    for p in posts:
        sender = _normalize_mention(p.get("sender")) or str(p.get("sender") or "")
        post_counts[sender] = post_counts.get(sender, 0) + 1
        seen_targets: set[str] = set()
        for raw in p.get("to") or ():
            target = _normalize_mention(raw)
            if not target or target in seen_targets:
                continue
            seen_targets.add(target)
            key = (sender, target)
            edge = edges.setdefault(key, {"count": 0, "kinds": set()})
            edge["count"] += 1
            edge["kinds"].add(str(p.get("kind") or ""))
    node_ids = set(names) | set(post_counts) | {target for (_, target) in edges}
    nodes = [{"id": n, "label": n, "posts": post_counts.get(n, 0)} for n in sorted(node_ids)]
    edge_list = [
        {"source": src, "target": dst, "count": e["count"], "kinds": sorted(e["kinds"])}
        for (src, dst), e in sorted(edges.items())
    ]
    return {"nodes": nodes, "edges": edge_list}


class SwarmBoardStore:
    """Thread-safe, multi-process SQLite (WAL) Shared Board store.

    One board database per swarm; ``index.json`` is a lightweight registry that
    self-heals from the on-disk ``<swarm-id>/board.db`` files (which are
    authoritative). Connections are cached per swarm and guarded by an RLock;
    cross-process access relies on WAL mode plus a busy timeout.
    """

    def __init__(self, base_dir: Optional[Path] = None) -> None:
        self._base_dir = Path(base_dir).expanduser() if base_dir is not None else None
        self._lock = threading.RLock()
        self._conns: dict[str, sqlite3.Connection] = {}

    # ---- layout -----------------------------------------------------------

    @property
    def swarms_dir(self) -> Path:
        return self._base_dir if self._base_dir is not None else default_swarms_root()

    @property
    def index_path(self) -> Path:
        return self.swarms_dir / "index.json"

    def _board_path(self, swarm_id: str) -> Path:
        return self.swarms_dir / swarm_id / "board.db"

    def close(self) -> None:
        with self._lock:
            for conn in self._conns.values():
                try:
                    conn.close()
                except Exception:
                    pass
            self._conns.clear()

    # ---- connections ------------------------------------------------------

    def _conn(self, swarm_id: str, *, create: bool = False) -> sqlite3.Connection:
        sid = _validate_swarm_id(swarm_id)
        conn = self._conns.get(sid)
        if conn is not None:
            return conn
        path = self._board_path(sid)
        if not create and not path.is_file():
            raise SwarmBoardError(f"Unknown swarm {sid!r} (no board at {path}).")
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.executescript(_SCHEMA)
        _ensure_additive_columns(conn)
        conn.commit()
        self._conns[sid] = conn
        return conn

    # ---- row mappers ------------------------------------------------------

    @staticmethod
    def _swarm_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["config"] = json.loads(d.pop("config_json") or "{}")
        except json.JSONDecodeError:
            d["config"] = {}
        return d

    @staticmethod
    def _member_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["owns"] = json.loads(d.pop("owns_json") or "[]")
        except json.JSONDecodeError:
            d["owns"] = []
        return d

    @staticmethod
    def _post_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["to"] = json.loads(d.pop("to_json") or "[]")
        except json.JSONDecodeError:
            d["to"] = []
        try:
            d["refs"] = json.loads(d.pop("refs_json") or "{}")
        except json.JSONDecodeError:
            d["refs"] = {}
        return d

    # ---- swarm lifecycle --------------------------------------------------

    def create_swarm(
        self,
        swarm_id: str,
        *,
        name: str = "",
        goal: str = "",
        workspace_mode: str = "shared",
        repo_path: str = "",
        parent_session_id: str = "",
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        sid = _validate_swarm_id(swarm_id)
        ws_mode = str(workspace_mode or "shared").strip().lower()
        if ws_mode not in WORKSPACE_MODES:
            raise SwarmBoardError(f"Invalid workspace_mode {ws_mode!r}: use one of {', '.join(WORKSPACE_MODES)}.")
        cfg = dict(config) if isinstance(config, Mapping) else {}
        now = _now_iso()
        with self._lock:
            conn = self._conn(sid, create=True)
            try:
                conn.execute(
                    "INSERT INTO swarm (swarm_id, name, goal, status, workspace_mode, repo_path, parent_session_id, config_json, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        sid,
                        str(name or ""),
                        str(goal or ""),
                        "active",
                        ws_mode,
                        str(repo_path or ""),
                        str(parent_session_id or ""),
                        json.dumps(cfg, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                raise SwarmBoardError(f"Swarm {sid!r} already exists.") from exc
            meta = self.get_swarm(sid)
            self._refresh_index_entry(sid)
            return meta

    def get_swarm(self, swarm_id: str) -> dict[str, Any]:
        with self._lock:
            sid = _validate_swarm_id(swarm_id)
            row = self._conn(sid).execute("SELECT * FROM swarm WHERE swarm_id=?", (sid,)).fetchone()
            if row is None:
                raise SwarmBoardError(f"Swarm {sid!r} has a board but no metadata row.")
            return self._swarm_row_to_dict(row)

    def set_swarm_status(self, swarm_id: str, status: str) -> dict[str, Any]:
        sid = _validate_swarm_id(swarm_id)
        val = str(status or "").strip().lower()
        if val not in SWARM_STATUSES:
            raise SwarmBoardError(f"Invalid swarm status {val!r}: use one of {', '.join(SWARM_STATUSES)}.")
        with self._lock:
            conn = self._conn(sid)
            cur = conn.execute("UPDATE swarm SET status=?, updated_at=? WHERE swarm_id=?", (val, _now_iso(), sid))
            conn.commit()
            if cur.rowcount != 1:
                raise SwarmBoardError(f"Unknown swarm {sid!r}.")
            self._refresh_index_entry(sid)
            return self.get_swarm(sid)

    def update_swarm_config(self, swarm_id: str, **updates: Any) -> dict[str, Any]:
        """Merge top-level keys into the swarm's persisted ``config`` JSON.

        Used by the broker to record durable integration metadata (integration
        branch, commit, cleaned worktrees) without schema churn.
        """
        if not updates:
            raise SwarmBoardError("update_swarm_config needs at least one key.")
        sid = _validate_swarm_id(swarm_id)
        with self._lock:
            conn = self._conn(sid)
            row = conn.execute("SELECT config_json FROM swarm WHERE swarm_id=?", (sid,)).fetchone()
            if row is None:
                raise SwarmBoardError(f"Unknown swarm {sid!r}.")
            try:
                cfg = json.loads(row["config_json"] or "{}")
            except json.JSONDecodeError:
                cfg = {}
            if not isinstance(cfg, dict):
                cfg = {}
            cfg.update(updates)
            conn.execute(
                "UPDATE swarm SET config_json=?, updated_at=? WHERE swarm_id=?",
                (json.dumps(cfg, ensure_ascii=False), _now_iso(), sid),
            )
            conn.commit()
            self._refresh_index_entry(sid)
            return self.get_swarm(sid)

    def list_swarms(self) -> list[dict[str, Any]]:
        """List active + historical swarms; heals the index from disk when needed."""
        with self._lock:
            index = self._load_index()
            entries: dict[str, dict[str, Any]] = {
                str(k): v
                for k, v in index.get("swarms", {}).items()
                if isinstance(v, dict) and isinstance(v.get("swarm_id"), str)
            }
            healed = False
            root = self.swarms_dir
            if root.is_dir():
                for child in sorted(root.iterdir()):
                    sid = child.name
                    if sid in entries or not child.is_dir() or not (child / "board.db").is_file():
                        continue
                    try:
                        entries[sid] = self._index_entry(sid)
                        healed = True
                    except SwarmBoardError:
                        continue  # unreadable board; keep it out of the listing
            if healed:
                self._save_index(entries)
            ordered = sorted(entries.values(), key=lambda e: (str(e.get("created_at") or ""), str(e.get("swarm_id") or "")))
            return copy.deepcopy(ordered)

    # ---- members ----------------------------------------------------------

    def add_member(
        self,
        swarm_id: str,
        name: str,
        *,
        role: str = "worker",
        status: str = "active",
        target: str = "",
        cost_tier: str = "unknown",
        harness: str = DEFAULT_HARNESS,
        owns: Iterable[str] = (),
        brief: str = "",
        subagent_id: str = "",
        worktree_path: str = "",
        branch: str = "",
        owner_generation: str = "",
    ) -> dict[str, Any]:
        """Register or replace a member (upsert: omitted fields reset to defaults)."""
        sid = _validate_swarm_id(swarm_id)
        norm = _normalize_member_name(name)
        r = str(role or "worker").strip().lower()
        if r not in MEMBER_ROLES:
            raise SwarmBoardError(f"Invalid member role {r!r}: use one of {', '.join(MEMBER_ROLES)}.")
        st = str(status or "active").strip().lower()
        if st not in MEMBER_STATUSES:
            raise SwarmBoardError(f"Invalid member status {st!r}: use one of {', '.join(MEMBER_STATUSES)}.")
        owns_list = [str(x).strip() for x in (owns or ()) if str(x).strip()]
        now = _now_iso()
        with self._lock:
            conn = self._conn(sid)
            conn.execute(
                "INSERT INTO members (name, role, status, target, cost_tier, harness, owns_json, brief, subagent_id, worktree_path, branch, owner_generation, last_read_seq, fix_rounds, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,0,?) "
                "ON CONFLICT(name) DO UPDATE SET role=excluded.role, status=excluded.status, target=excluded.target, "
                "cost_tier=excluded.cost_tier, harness=excluded.harness, owns_json=excluded.owns_json, brief=excluded.brief, "
                "subagent_id=excluded.subagent_id, worktree_path=excluded.worktree_path, branch=excluded.branch, "
                "owner_generation=excluded.owner_generation, updated_at=excluded.updated_at",
                (
                    norm,
                    r,
                    st,
                    str(target or ""),
                    str(cost_tier or "unknown").strip().lower() or "unknown",
                    str(harness or DEFAULT_HARNESS).strip() or DEFAULT_HARNESS,
                    json.dumps(owns_list, ensure_ascii=False),
                    str(brief or ""),
                    str(subagent_id or ""),
                    str(worktree_path or ""),
                    str(branch or ""),
                    str(owner_generation or ""),
                    now,
                ),
            )
            conn.commit()
            self._refresh_index_entry(sid)
            return self.get_member(sid, norm)

    def get_member(self, swarm_id: str, name: str) -> dict[str, Any]:
        with self._lock:
            norm = _normalize_member_name(name)
            row = self._conn(swarm_id).execute("SELECT * FROM members WHERE name=?", (norm,)).fetchone()
            if row is None:
                raise SwarmBoardError(f"Unknown member {norm!r} in swarm {swarm_id!r}.")
            return self._member_row_to_dict(row)

    def list_members(self, swarm_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn(swarm_id).execute("SELECT * FROM members ORDER BY name").fetchall()
            return [self._member_row_to_dict(r) for r in rows]

    _MEMBER_FIELDS = (
        "role",
        "status",
        "target",
        "cost_tier",
        "harness",
        "owns",
        "brief",
        "subagent_id",
        "worktree_path",
        "branch",
        "owner_generation",
        "last_read_seq",
        "fix_rounds",
    )

    def update_member(self, swarm_id: str, name: str, **fields: Any) -> dict[str, Any]:
        sid = _validate_swarm_id(swarm_id)
        norm = _normalize_member_name(name)
        if not fields:
            raise SwarmBoardError("update_member needs at least one field.")
        unknown = set(fields) - set(self._MEMBER_FIELDS)
        if unknown:
            raise SwarmBoardError(f"Unknown member fields: {', '.join(sorted(unknown))}.")
        if "role" in fields and str(fields["role"] or "").strip().lower() not in MEMBER_ROLES:
            raise SwarmBoardError(f"Invalid member role {fields['role']!r}: use one of {', '.join(MEMBER_ROLES)}.")
        if "status" in fields and str(fields["status"] or "").strip().lower() not in MEMBER_STATUSES:
            raise SwarmBoardError(f"Invalid member status {fields['status']!r}: use one of {', '.join(MEMBER_STATUSES)}.")
        for int_field in ("last_read_seq", "fix_rounds"):
            if int_field in fields:
                try:
                    fields[int_field] = max(0, int(fields[int_field]))
                except (TypeError, ValueError) as exc:
                    raise SwarmBoardError(f"Member field {int_field} must be a non-negative integer.") from exc

        sets: list[str] = []
        params: list[Any] = []
        for key, val in fields.items():
            if key == "owns":
                sets.append("owns_json=?")
                params.append(json.dumps([str(x).strip() for x in (val or ()) if str(x).strip()], ensure_ascii=False))
            elif key in ("last_read_seq", "fix_rounds"):
                sets.append(f"{key}=?")
                params.append(int(val))
            else:
                sets.append(f"{key}=?")
                params.append(str(val or ""))
        sets.append("updated_at=?")
        params.append(_now_iso())
        params.append(norm)
        with self._lock:
            conn = self._conn(sid)
            cur = conn.execute(f"UPDATE members SET {', '.join(sets)} WHERE name=?", params)
            conn.commit()
            if cur.rowcount != 1:
                raise SwarmBoardError(f"Unknown member {norm!r} in swarm {sid!r}.")
            self._refresh_index_entry(sid)
            return self.get_member(sid, norm)

    def interrupt_stale_members(
        self,
        swarm_id: str,
        current_generation: str,
        *,
        protect_live_pids: bool = True,
    ) -> list[str]:
        """Atomically mark members left ``active`` by a prior process as ``interrupted``.

        A member is stale when its persisted ``owner_generation`` is empty (boards
        written before generations existed) or differs from ``current_generation``.
        When ``protect_live_pids`` is set (the default), a generation whose leading
        PID still resolves on this host is never interrupted: another long-lived
        process (a live gateway, the Desktop plugin host) may own that member, and
        its active work must not be falsely marked interrupted.
        The stale check and the guarded UPDATE run inside one ``BEGIN IMMEDIATE``
        transaction so a concurrent ``_activate_member`` cannot slip between them.
        Subagent ids are deliberately preserved: an explicit resume can still
        ``continue_subagent`` them.
        """
        sid = _validate_swarm_id(swarm_id)
        generation = str(current_generation or "").strip()
        with self._lock:
            conn = self._conn(sid)
            # End any implicit transaction so BEGIN IMMEDIATE is our own boundary.
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    "SELECT name, owner_generation FROM members WHERE status='active' ORDER BY name"
                ).fetchall()
                names: list[str] = []
                generations: list[str] = []
                for row in rows:
                    owner = str(row["owner_generation"] or "")
                    if owner == generation:
                        continue
                    if protect_live_pids and _generation_owner_is_alive(owner):
                        continue
                    names.append(str(row["name"]))
                    generations.append(owner)
                if names:
                    now = _now_iso()
                    conn.executemany(
                        "UPDATE members SET status='interrupted', updated_at=? "
                        "WHERE name=? AND status='active' AND COALESCE(owner_generation,'')=?",
                        [(now, name, owner) for name, owner in zip(names, generations)],
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            if names:
                try:
                    self._refresh_index_entry(sid)
                except OSError:
                    pass  # a read-only index must not hide the committed status change
            return names

    # ---- posts ------------------------------------------------------------

    @staticmethod
    def _merge_mentions(
        body: str,
        to: Iterable[str],
        *,
        known_members: Optional[Mapping[str, str]] = None,
    ) -> list[str]:
        merged: list[str] = []
        for raw in to or ():
            # Explicit targets routinely arrive as "@verifier." / "@present-tests," from
            # prose or CLI parsing: strip the glued punctuation before validating.
            text = _strip_mention_punctuation(raw)
            if not text:
                continue
            norm = _normalize_member_name(text, allow_reserved=True)
            if known_members is not None and norm.lower() in known_members:
                norm = known_members[norm.lower()]
            if norm not in merged:
                merged.append(norm)
        for name in _MENTION_RE.findall(body or ""):
            name = name.rstrip(_MENTION_TRAILING_PUNCT)
            if not name:
                continue
            norm = "@" + name
            # When the swarm has registered members, body prose mentions only match
            # registered handles (plus built-in broadcast/system roles) so scoped packages
            # or code decorators like @vitejs/plugin-vue or @dataclass never ping ghosts.
            if known_members is not None:
                canonical = known_members.get(norm.lower())
                if canonical is None:
                    continue
                norm = canonical
            if norm not in merged:
                merged.append(norm)
        return merged

    def post(
        self,
        swarm_id: str,
        sender: str,
        kind: str,
        body: str = "",
        to: Optional[Iterable[str]] = None,
        refs: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Append a post; @name mentions in the body merge into the explicit ``to`` list."""
        sid = _validate_swarm_id(swarm_id)
        sender_norm = _normalize_member_name(sender)
        k = str(kind or "").strip().lower()
        if k not in POST_KINDS:
            raise SwarmBoardError(f"Invalid post kind {k!r}: use one of {', '.join(POST_KINDS)}.")
        body_text = str(body or "")
        refs_obj = dict(refs) if isinstance(refs, Mapping) else {}
        now = _now_iso()
        with self._lock:
            conn = self._conn(sid)
            member_rows = conn.execute("SELECT name FROM members").fetchall()
            known_members: Optional[dict[str, str]] = None
            if member_rows:
                known_members = {
                    "@all": "@all",
                    "@coordinator": "@coordinator",
                    "@monitor": "@monitor",
                    "@user": "@user",
                }
                for row in member_rows:
                    mname = str(row["name"] or "").strip()
                    if mname:
                        known_members[mname.lower()] = mname
            merged = self._merge_mentions(body_text, to or (), known_members=known_members)
            cur = conn.execute(
                "INSERT INTO posts (ts, sender, to_json, kind, body, refs_json) VALUES (?,?,?,?,?,?)",
                (now, sender_norm, json.dumps(merged, ensure_ascii=False), k, body_text, json.dumps(refs_obj, ensure_ascii=False)),
            )
            conn.commit()
            self._refresh_index_entry(sid)
            return {
                "seq": int(cur.lastrowid or 0),
                "ts": now,
                "sender": sender_norm,
                "to": merged,
                "kind": k,
                "body": body_text,
                "refs": refs_obj,
            }

    def read_posts(
        self,
        swarm_id: str,
        *,
        reader: Optional[str] = None,
        since_seq: int = 0,
        sender: Optional[str] = None,
        mention: Optional[str] = None,
        unread_only: bool = False,
        advance_cursor: bool = True,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Read posts (ascending seq) with filters; optionally advance the reader's cursor.

        With ``reader`` set and ``unread_only=True`` only posts past the member's
        ``last_read_seq`` are returned. The ``sender``/``mention`` filters are applied
        in SQL *before* ``limit`` so a filtered page always contains matching rows.

        The reader cursor only moves on an unfiltered, contiguous read from the
        cursor (no ``sender``/``mention`` filter, ``since_seq`` not beyond the
        cursor): filtered or deliberately skipped reads must never mark unseen
        posts as read. It advances monotonically, only to the highest seq actually
        returned.
        """
        sid = _validate_swarm_id(swarm_id)
        reader_norm = _normalize_member_name(reader) if str(reader or "").strip() else None
        sender_norm = _normalize_member_name(sender, allow_reserved=True) if str(sender or "").strip() else None
        mention_norm = _normalize_member_name(mention, allow_reserved=True) if str(mention or "").strip() else None
        floor = max(0, int(since_seq or 0))
        with self._lock:
            conn = self._conn(sid)
            cursor = 0
            if reader_norm is not None:
                row = conn.execute("SELECT last_read_seq FROM members WHERE name=?", (reader_norm,)).fetchone()
                if row is None:
                    raise SwarmBoardError(f"Unknown member {reader_norm!r} in swarm {sid!r}.")
                cursor = int(row["last_read_seq"])
                if unread_only:
                    floor = max(floor, cursor)
            clauses = ["seq > ?"]
            params: list[Any] = [floor]
            if sender_norm is not None:
                clauses.append("sender = ?")
                params.append(sender_norm)
            if mention_norm is not None:
                # Apply the mention filter in SQL so LIMIT pages over matching rows only.
                # instr() is exact substring matching: no LIKE wildcard surprises in names.
                clauses.append("instr(to_json, ?) > 0")
                params.append(f'"{mention_norm}"')
            params.append(max(1, int(limit or 200)))
            rows = [
                self._post_row_to_dict(r)
                for r in conn.execute(f"SELECT * FROM posts WHERE {' AND '.join(clauses)} ORDER BY seq LIMIT ?", params).fetchall()
            ]
            if mention_norm is not None:
                rows = [p for p in rows if mention_norm in p["to"]]
            contiguous = floor <= cursor
            if (
                advance_cursor
                and reader_norm is not None
                and rows
                and sender_norm is None
                and mention_norm is None
                and contiguous
            ):
                new_cursor = max(int(p["seq"]) for p in rows)
                if new_cursor > cursor:
                    conn.execute(
                        "UPDATE members SET last_read_seq=MAX(last_read_seq, ?), updated_at=? WHERE name=?",
                        (new_cursor, _now_iso(), reader_norm),
                    )
                    conn.commit()
            return rows

    def post_message(
        self,
        swarm_id: str,
        sender: str,
        kind: str,
        body: str = "",
        to: Optional[Iterable[str]] = None,
        refs: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Alias for :meth:`post` for external harness adapters (flex-swarm-mcp, DSH workers)."""
        return self.post(swarm_id, sender=sender, kind=kind, body=body, to=to, refs=refs)

    def mention_graph(self, swarm_id: str) -> dict[str, Any]:
        """Directed sender -> target mention aggregation for the Desktop Graph view."""
        sid = _validate_swarm_id(swarm_id)
        with self._lock:
            conn = self._conn(sid)
            member_names = {str(r["name"]) for r in conn.execute("SELECT name FROM members").fetchall()}
            posts = [self._post_row_to_dict(r) for r in conn.execute("SELECT * FROM posts ORDER BY seq").fetchall()]
        return build_mention_graph(posts, member_names)

    def board_status(self, swarm_id: str) -> dict[str, Any]:
        """Swarm metadata, member registry, and post statistics."""
        sid = _validate_swarm_id(swarm_id)
        with self._lock:
            meta = self.get_swarm(sid)
            members = self.list_members(sid)
            conn = self._conn(sid)
            totals = conn.execute("SELECT COUNT(*) AS n, COALESCE(MAX(seq), 0) AS last_seq FROM posts").fetchone()
            last_ts_row = conn.execute("SELECT ts FROM posts ORDER BY seq DESC LIMIT 1").fetchone()
            by_kind = {
                str(r["kind"]): int(r["n"]) for r in conn.execute("SELECT kind, COUNT(*) AS n FROM posts GROUP BY kind ORDER BY kind").fetchall()
            }
            return {
                "swarm": meta,
                "members": members,
                "posts": {
                    "count": int(totals["n"]),
                    "last_seq": int(totals["last_seq"]),
                    "last_ts": str(last_ts_row["ts"]) if last_ts_row is not None else "",
                    "by_kind": by_kind,
                },
                "board_path": str(self._board_path(sid)),
            }

    # ---- registry index ---------------------------------------------------

    def _load_index(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"version": INDEX_VERSION, "swarms": {}}
        if not isinstance(raw, dict) or not isinstance(raw.get("swarms"), dict):
            return {"version": INDEX_VERSION, "swarms": {}}
        return raw

    def _save_index(self, swarms: Mapping[str, Any]) -> None:
        self.swarms_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.index_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"version": INDEX_VERSION, "swarms": dict(swarms)}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.index_path)

    def _index_entry(self, sid: str) -> dict[str, Any]:
        """Build the registry entry for a swarm from its authoritative board.db."""
        conn = self._conn(sid)
        meta = self.get_swarm(sid)
        member_count = int(conn.execute("SELECT COUNT(*) FROM members").fetchone()[0])
        post_count = int(conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0])
        return {
            "swarm_id": sid,
            "name": meta["name"],
            "goal": meta["goal"],
            "status": meta["status"],
            "workspace_mode": meta["workspace_mode"],
            "repo_path": meta["repo_path"],
            "parent_session_id": meta["parent_session_id"],
            "created_at": meta["created_at"],
            "updated_at": meta["updated_at"],
            "member_count": member_count,
            "post_count": post_count,
            "board_path": str(self._board_path(sid)),
        }

    def _refresh_index_entry(self, sid: str) -> None:
        with self._lock:  # RLock: safe under an outer hold
            index = self._load_index()
            swarms = {
                str(k): v
                for k, v in index.get("swarms", {}).items()
                if isinstance(v, dict) and isinstance(v.get("swarm_id"), str)
            }
            swarms[sid] = self._index_entry(sid)
            self._save_index(swarms)


_DEFAULT_BOARD: Optional[SwarmBoardStore] = None
_BOARD_LOCK = threading.Lock()


def get_board_store() -> SwarmBoardStore:
    global _DEFAULT_BOARD
    with _BOARD_LOCK:
        if _DEFAULT_BOARD is None:
            _DEFAULT_BOARD = SwarmBoardStore()
        return _DEFAULT_BOARD


def reset_board_store(store: Optional[SwarmBoardStore] = None) -> None:
    """Test helper to swap or clear the process-wide default SwarmBoardStore."""
    global _DEFAULT_BOARD
    with _BOARD_LOCK:
        _DEFAULT_BOARD = store
