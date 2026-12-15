"""Deterministic zero-token Swarm Broker and Hermes harness adapter for Flex Swarm.

The broker is the autonomous event loop between the Shared Board and a harness:
it routes @mentions, coalesces wake bursts, enforces worker/fix-round guardrails,
stamps scoped diff metadata, and runs a zero-LLM-token @monitor watchdog.

``HarnessAdapter`` is the only boundary a harness must implement. The v1
``HermesHarnessAdapter`` resolves members through :class:`FlexStore`, provisions
per-member ``policy_guard`` jails (session scope), and dispatches through
``agent.subagents``. Hermes runtime imports are deliberately function-local so
the module stays importable standalone (external harnesses, plugin validation)
and never rebinds Hermes core at import time.
"""
from __future__ import annotations

import inspect
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional

from . import swarm_worktree
from .policy_guard import enqueue_pending
from .store import BACKEND_NAME, RECOMMENDED_PRESETS, FlexDelegationError, PLUGIN_ID, get_store
from .swarm_board import SwarmBoardError, SwarmBoardStore, get_board_store
from .swarm_recovery import _has_unverified_diff_ready, new_process_generation

logger = logging.getLogger(__name__)

# One token per gateway process boot; every broker instance in this process shares
# it, so a second in-process broker cannot mistake the first's live members for
# stale ones. Tests inject explicit generations to simulate a restart.
_PROCESS_GENERATION = new_process_generation()

DEFAULT_CONFIG: dict[str, Any] = {
    "max_active_workers": 4,
    "max_fix_rounds": 3,
    "wake_debounce_seconds": 3.0,
    "stall_timeout_seconds": 300.0,
    "default_worker_target": "fast-worker",
    "default_verifier_target": "astra-reviewer",
}

MEMBER_DENIED_TOOLS = ("flex_swarm", "flex_wave", "flex_delegation", "delegate_task")
VERIFIER_DENIED_TOOLS = ("write_file", "patch", *MEMBER_DENIED_TOOLS)
# subagent_stop statuses that mean the child did NOT finish its work cleanly.
_CHILD_FAILURE_STOP_STATUSES = ("error", "failed", "interrupted", "timeout", "timed_out", "cancelled", "canceled", "killed", "crashed")
_MONITOR_INTERVAL_MIN = 1.0
_MONITOR_INTERVAL_MAX = 30.0
_BRIEF_BODY_LIMIT = 600


class HarnessAdapter:
    """Minimal harness boundary the broker drives.

    Implementations must be synchronous dispatchers (Hermes dispatches children
    in the background) and must never block on child completion.
    """

    parent_agent: Any = None

    def spawn_member(self, swarm: dict[str, Any], member: dict[str, Any], prompt: str, policy_name: str, target: str) -> dict[str, Any]:
        raise NotImplementedError

    def wake_member(self, swarm: dict[str, Any], member: dict[str, Any], delta_posts: list[dict[str, Any]], prompt: str) -> dict[str, Any]:
        raise NotImplementedError

    def steer_member(self, swarm: dict[str, Any], member: dict[str, Any], message: str) -> dict[str, Any]:
        raise NotImplementedError

    def stop_member(self, swarm: dict[str, Any], member: dict[str, Any], reason: str) -> bool:
        raise NotImplementedError

    def resume_member(self, swarm: dict[str, Any], member: dict[str, Any], delta_posts: list[dict[str, Any]], prompt: str) -> dict[str, Any]:
        raise NotImplementedError

    def ensure_member_policy(self, swarm: dict[str, Any], member: dict[str, Any], policy_name: str) -> dict[str, Any]:
        """Re-provision the member's tool/path policy for this process (no-op by default).

        Session-scoped policies live in memory and vanish across a gateway
        restart; adapters that own a policy store override this so an explicit
        resume never dispatches a child without its ownership jail.
        """
        return {}


def _iso_ts(value: Any) -> float:
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):
        return 0.0


def _wall_now(value: Any = None) -> float:
    """Injectable wall-clock timestamp: ``None`` (now), float/int, ISO string, or datetime."""
    if value is None:
        return time.time()
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            pass
    try:
        return float(value)
    except (TypeError, ValueError):
        return time.time()


def _invoke_coordinator_callback(
    callback: Callable[..., Any], swarm_id: str, reason: str, event: dict[str, Any]
) -> None:
    """Call a coordinator wake callback with 3/2/1 positional args, whichever it accepts."""
    try:
        params = list(inspect.signature(callback).parameters.values())
    except (TypeError, ValueError):
        callback(swarm_id, reason, event)
        return
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        callback(swarm_id, reason, event)
        return
    positional = [
        p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 3:
        callback(swarm_id, reason, event)
    elif len(positional) == 2:
        callback(swarm_id, event)
    else:
        callback(event)


def _member_policy_name(swarm_id: str, member_name: str) -> str:
    raw = f"swarm-{swarm_id}-{str(member_name or '').lstrip('@')}"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
    return safe[:64] or f"swarm-{swarm_id}"


def _config(swarm: Mapping[str, Any]) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    raw = swarm.get("config")
    if isinstance(raw, Mapping):
        cfg.update({k: v for k, v in raw.items() if v is not None})
    try:
        cfg["max_active_workers"] = max(1, int(cfg.get("max_active_workers", 4)))
    except (TypeError, ValueError):
        cfg["max_active_workers"] = 4
    try:
        cfg["max_fix_rounds"] = max(1, int(cfg.get("max_fix_rounds", 3)))
    except (TypeError, ValueError):
        cfg["max_fix_rounds"] = 3
    try:
        cfg["wake_debounce_seconds"] = max(0.0, float(cfg.get("wake_debounce_seconds", 3.0)))
    except (TypeError, ValueError):
        cfg["wake_debounce_seconds"] = 3.0
    try:
        cfg["stall_timeout_seconds"] = max(0.0, float(cfg.get("stall_timeout_seconds", 300.0)))
    except (TypeError, ValueError):
        cfg["stall_timeout_seconds"] = 300.0
    cfg["default_worker_target"] = str(cfg.get("default_worker_target") or DEFAULT_CONFIG["default_worker_target"])
    cfg["default_verifier_target"] = str(cfg.get("default_verifier_target") or DEFAULT_CONFIG["default_verifier_target"])
    return cfg


def _verdict_passed(post: Mapping[str, Any]) -> bool:
    """Deterministic pass/fail read of a ``verdict`` post (refs first, body markers second)."""
    refs = post.get("refs") or {}
    if isinstance(refs, Mapping):
        if refs.get("pass") is True:
            return True
        if refs.get("pass") is False:
            return False
        for key in ("status", "verdict", "result"):
            val = str(refs.get(key) or "").strip().lower()
            if val in ("pass", "passed", "ok", "approve", "approved", "success"):
                return True
            if val in ("fail", "failed", "reject", "rejected", "changes"):
                return False
        if "exit_code" in refs:
            try:
                return int(refs["exit_code"]) == 0
            except (TypeError, ValueError):
                return False
    body = str(post.get("body") or "").lower()
    if "[pass]" in body or "verdict: pass" in body:
        return True
    if "[fail]" in body or "verdict: fail" in body or "changes requested" in body:
        return False
    return False


def _latest_diff_ready_seq(posts: Iterable[Mapping[str, Any]], worker_name: str) -> int:
    """Highest ``diff_ready`` seq posted by ``worker_name`` (0 when it never posted one)."""
    latest = 0
    for p in posts:
        if str(p.get("sender") or "") != worker_name or str(p.get("kind") or "") != "diff_ready":
            continue
        try:
            latest = max(latest, int(p.get("seq") or 0))
        except (TypeError, ValueError):
            continue
    return latest


def _worker_verdict_passed(posts: Iterable[Mapping[str, Any]], verifier_names: set[str], worker_name: str) -> bool:
    """True when the worker's verification gate is satisfied.

    A worker that never posted ``diff_ready`` has nothing to verify (vacuous pass).
    Otherwise the LATEST verdict from a verifier that targeted the worker *after* its
    latest ``diff_ready`` seq must be a pass: a stale approval of an older diff never
    unlocks a newer, unreviewed slice.
    """
    list_posts = list(posts)
    latest_diff = _latest_diff_ready_seq(list_posts, worker_name)
    if latest_diff <= 0:
        return True
    last: Optional[Mapping[str, Any]] = None
    for p in list_posts:
        try:
            seq = int(p.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        if seq <= latest_diff:
            continue
        if (
            str(p.get("sender") or "") in verifier_names
            and str(p.get("kind") or "") == "verdict"
            and worker_name in (p.get("to") or ())
        ):
            last = p
    return bool(last is not None and _verdict_passed(last))


def _unverified_workers(
    posts: Iterable[Mapping[str, Any]], verifier_names: set[str], worker_names: Iterable[str]
) -> list[str]:
    """Workers with a ``diff_ready`` whose latest slice has no subsequent passing verdict."""
    list_posts = list(posts)
    return [
        name
        for name in worker_names
        if _latest_diff_ready_seq(list_posts, name) > 0
        and not _worker_verdict_passed(list_posts, verifier_names, name)
    ]


def _render_posts(posts: Iterable[Mapping[str, Any]], *, body_limit: int = _BRIEF_BODY_LIMIT) -> str:
    lines: list[str] = []
    for p in posts:
        to = ", ".join(p.get("to") or ()) or "-"
        body = " ".join(str(p.get("body") or "").split())
        if len(body) > body_limit:
            body = body[:body_limit].rstrip() + "…"
        refs = p.get("refs") or {}
        ref_bits = []
        if isinstance(refs, Mapping):
            if refs.get("files"):
                ref_bits.append(f"files={refs['files']}")
            if refs.get("diff_stat"):
                ref_bits.append(f"diff_stat={str(refs['diff_stat']).splitlines()[0]}")
            if refs.get("test_cmd"):
                ref_bits.append(f"test_cmd={refs['test_cmd']}")
        suffix = f" [{' ; '.join(ref_bits)}]" if ref_bits else ""
        lines.append(f"[#{p.get('seq')}] {p.get('sender')} → {to} ({p.get('kind')}): {body}{suffix}")
    return "\n".join(lines) or "(no unread posts)"


def _worker_prompt(swarm: Mapping[str, Any], member: Mapping[str, Any], cfg: Mapping[str, Any]) -> str:
    swarm_id = swarm["swarm_id"]
    name = member["name"]
    owns = ", ".join(f"`{p}`" for p in (member.get("owns") or ())) or "(none declared — coordinate before editing)"
    workspace = ""
    if str(member.get("worktree_path") or "").strip():
        workspace = (
            f"Isolated workspace: git worktree `{member['worktree_path']}` on branch `{member.get('branch') or ''}`. "
            "Edit and test only there, then commit your work (`git add -A && git commit -m \"...\"`); "
            "the coordinator merges your branch into the local integration branch.\n"
        )
    return (
        f"You are {name} ({member.get('role', 'worker')}) on Flex Swarm `{swarm_id}`.\n"
        f"Team goal: {swarm.get('goal') or '(none)'}\n"
        f"Your ownership (the ONLY paths you may edit): {owns}\n"
        f"Target route: `{member.get('target') or cfg.get('default_worker_target')}`\n"
        f"{workspace}"
        "Read any file in the repo. Write only inside your owned paths; sibling ownership is enforced by a hard policy jail.\n"
        f"Board: flex_swarm_board(action=\"read\", swarm_id=\"{swarm_id}\", reader=\"{name}\", unread_only=True).\n"
        "When your change is ready for review, post kind=\"diff_ready\" mentioning @verifier with a short summary; "
        "the broker automatically stamps your scoped git diff.\n"
        "Do NOT post kind=\"done\" until @verifier has posted kind=\"verdict\" with refs {\"pass\": true} for your "
        "LATEST diff_ready. A passing verdict on an older diff does not count; after a failing verdict, fix the code and "
        "post a new diff_ready. Only after the approving verdict do you post kind=\"done\" mentioning @coordinator.\n"
        "If you need a human decision or permission (ambiguous requirement, missing credentials, scope change), post "
        "kind=\"needs_input\" mentioning @coordinator with the exact question, then exit and wait for the relayed answer.\n"
        "Exit after posting and wait for a wake."
    )


def _verifier_prompt(swarm: Mapping[str, Any], member: Mapping[str, Any], cfg: Mapping[str, Any]) -> str:
    swarm_id = swarm["swarm_id"]
    name = member["name"]
    return (
        f"You are {name} (verifier) on Flex Swarm `{swarm_id}`.\n"
        f"Team goal: {swarm.get('goal') or '(none)'}\n"
        f"Target route: `{member.get('target') or cfg.get('default_verifier_target')}`\n"
        "You are read-and-test-only: never edit files. Inspect the workers' scoped diffs in diff_ready posts, run the "
        "project's tests (pytest / npm test / git diff / git status), and post kind=\"verdict\" to the owning worker "
        "and @coordinator with refs {\"pass\": true|false, \"exit_code\": <n>, \"test_cmd\": \"...\"}.\n"
        "The workers must not post kind=\"done\" until your approving verdict covers their LATEST diff_ready; review "
        "every pending diff_ready before you exit, and re-review after each new diff.\n"
        f"Board: flex_swarm_board(action=\"read\", swarm_id=\"{swarm_id}\", reader=\"{name}\", unread_only=True).\n"
        "Exit after posting; the broker wakes you only when a worker needs review."
    )


def _wake_prompt(swarm: Mapping[str, Any], member: Mapping[str, Any], posts: Iterable[Mapping[str, Any]]) -> str:
    swarm_id = swarm["swarm_id"]
    name = member["name"]
    delta = list(posts)
    return (
        f"Flex Swarm `{swarm_id}` wake for {name} ({member.get('role', 'worker')}).\n"
        f"Team goal: {swarm.get('goal') or '(none)'}\n"
        f"Unread board delta ({len(delta)} post(s)):\n{_render_posts(delta)}\n"
        f"Read the full board with flex_swarm_board(action=\"read\", swarm_id=\"{swarm_id}\", reader=\"{name}\", "
        "unread_only=True), then continue your assigned work. Stay inside your owned paths; exit after posting.\n"
        "Reminder: no kind=\"done\" until @verifier approves your LATEST diff_ready; ask @coordinator via "
        "kind=\"needs_input\" if a human decision blocks you."
    )


class HermesHarnessAdapter(HarnessAdapter):
    """v1 adapter: FlexStore routing + session-scoped policy_guard jails + agent.subagents."""

    def __init__(
        self,
        board: Optional[SwarmBoardStore] = None,
        *,
        store: Any = None,
        runtime: Optional[Mapping[str, Callable[..., Any]]] = None,
    ) -> None:
        self.board = board or get_board_store()
        self._store = store
        self._runtime = dict(runtime or {})
        self.parent_agent: Any = None
        self._goals: dict[tuple[str, str], str] = {}
        self._resolved: dict[tuple[str, str], dict[str, Any]] = {}
        self._delegations: dict[tuple[str, str], str] = {}
        self._subagents: dict[tuple[str, str], str] = {}

    # ---- store / runtime seams -------------------------------------------

    def _flex_store(self):
        if self._store is None:
            self._store = get_store()
        return self._store

    def _rt(self, key: str) -> Callable[..., Any]:
        fn = self._runtime.get(key)
        if callable(fn):
            return fn
        return getattr(self, f"_rt_{key}")

    def _parent_profile_home(self) -> Optional[str]:
        """The coordinator agent's own profile home when the harness exposes one."""
        try:
            home = getattr(self.parent_agent, "hermes_home", None)
        except Exception:  # pragma: no cover - exotic parent agent objects
            return None
        return str(home) if home else None

    # ---- policy provisioning --------------------------------------------

    def provision_member_policy(self, swarm: Mapping[str, Any], member: Mapping[str, Any], policy_name: str) -> dict[str, Any]:
        """Define (session scope) the ownership jail for one swarm member."""
        swarm_id = str(swarm["swarm_id"])
        role = str(member.get("role") or "worker")
        repo = str(swarm.get("repo_path") or "").strip()
        owns = [str(p).strip() for p in (member.get("owns") or ()) if str(p).strip()]
        members = self.board.list_members(swarm_id)
        siblings = [m for m in members if m["name"] != member["name"] and m["role"] in ("worker", "verifier")]
        sibling_owns = sorted({p for m in siblings for p in (m.get("owns") or ()) if str(p).strip()})
        tags = {
            "swarm": swarm_id,
            "member": str(member["name"]),
            "role": role,
            # Explicit swarm identity lets the subagent_start/stop hooks resolve the
            # member deterministically (idle transition + subagent_id persistence)
            # without parsing prompt text or scanning every board.
            "swarm_id": swarm_id,
            "swarm_member": str(member["name"]),
        }
        worktree_mode = str(swarm.get("workspace_mode") or "shared").strip().lower() == "worktree"
        worktree_path = str(member.get("worktree_path") or "").strip()
        worker_worktrees = sorted(
            {
                str(Path(str(m.get("worktree_path"))).resolve())
                for m in members
                if m.get("role") == "worker" and str(m.get("worktree_path") or "").strip()
            }
        )

        if role == "verifier":
            # In worktree mode @verifier may inspect/run tests in the shared repo and in
            # every worker worktree, but shell writes stay jailed everywhere.
            verifier_jail = [repo] if repo else []
            if worktree_mode:
                verifier_jail += worker_worktrees
            data: dict[str, Any] = {
                "description": f"Flex Swarm verifier {member['name']} on {swarm_id}: read-and-test-only.",
                "mode": "deny",
                "deny_tools": list(VERIFIER_DENIED_TOOLS),
                "writable_roots": [],
                "allow_write_paths": [],
                "deny_write_paths": sibling_owns,
                "shell_write_jail": verifier_jail,
                "allow_nesting": False,
                "free_only_nesting": True,
                "tags": tags,
            }
        else:
            if worktree_mode and worktree_path:
                jail_root = str(Path(worktree_path).resolve())
                writable_roots = [jail_root]
                workdir_roots = [jail_root]
                shell_write_jail = [jail_root]
                description = (
                    f"Flex Swarm worker {member['name']} on {swarm_id}: isolated worktree "
                    f"{jail_root} ({member.get('branch') or 'branch'}), writes jailed to owns."
                )
            else:
                writable_roots = [repo] if repo else []
                workdir_roots = []
                shell_write_jail = [repo] if repo else []
                description = (
                    f"Flex Swarm worker {member['name']} on {swarm_id}: unrestricted reads, writes jailed to owns."
                )
            data = {
                "description": description,
                "mode": "deny",
                "deny_tools": list(MEMBER_DENIED_TOOLS),
                "writable_roots": writable_roots,
                "allow_write_paths": owns,
                "deny_write_paths": sibling_owns,
                "workdir_roots": workdir_roots,
                "shell_write_jail": shell_write_jail,
                "allow_nesting": False,
                "free_only_nesting": True,
                "tags": tags,
            }
            if not owns:
                # No declared ownership means no file edits (never an accidental whole-repo jailbreak).
                data["deny_tools"] = list(MEMBER_DENIED_TOOLS) + ["write_file", "patch"]
        # Persist swarm member policies so lazy @verifier wakes, background debounce timers,
        # worker tool-call threads, and post-restart resumes always resolve the policy
        # regardless of which session_id is active on the calling thread. Cleaned up on
        # stop_swarm(), swarm completion, and gc_worktrees(apply=True).
        return self._flex_store().define_policy(policy_name, data, scope="persistent")

    def cleanup_swarm_policies(self, swarm_id: str) -> list[str]:
        """Remove persistent/session member policies created for ``swarm_id``."""
        prefix = f"swarm-{swarm_id}-"
        store = self._flex_store()
        removed: list[str] = []
        try:
            doc = store.load_persistent()
            names = [str(n) for n in (doc.get("policies") or {}) if str(n).startswith(prefix)]
        except Exception:
            names = []
        for pname in names:
            try:
                if store.delete_policy(pname, scope="persistent"):
                    removed.append(pname)
            except Exception:
                logger.debug("flex-swarm: failed deleting policy %s", pname, exc_info=True)
        return removed

    def ensure_member_policy(self, swarm: Mapping[str, Any], member: Mapping[str, Any], policy_name: str) -> dict[str, Any]:
        """Re-define the session-scoped jail after a gateway restart (memory is gone)."""
        return self.provision_member_policy(swarm, member, policy_name)

    # ---- target resolution ----------------------------------------------

    def resolve_member_target(
        self,
        swarm: Mapping[str, Any],
        member: Mapping[str, Any],
        *,
        requested: Optional[str] = None,
        policy: Optional[str] = None,
    ) -> dict[str, Any]:
        """Resolve a member target through FlexStore, falling back cleanly to ``parent``."""
        cfg = _config(swarm)
        role = str(member.get("role") or "worker")
        raw_requested = str(requested if requested is not None else member.get("target") or "").strip()
        default = cfg["default_verifier_target"] if role == "verifier" else cfg["default_worker_target"]
        candidates = [raw_requested, default]
        if role == "verifier":
            candidates.append("astra-reviewer")
        else:
            candidates += ["fast-worker", "hydrogen-worker", "code-worker"]
        # If a recommended preset was never seeded, fall back to its free catalog route
        # directly (never silently onto a paid parent model).
        for preset_name in list(candidates):
            preset = RECOMMENDED_PRESETS.get(preset_name)
            if not preset:
                continue
            provider = str(preset.get("provider") or "").removeprefix("custom:")
            model = str(preset.get("model") or "")
            if provider and model:
                candidates.append(f"{provider}/{model}")
        session_id = str(swarm.get("parent_session_id") or "")
        seen: set[str] = set()
        for candidate in candidates:
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            try:
                return self._flex_store().resolve_target(candidate, session_id=session_id, policy=policy)
            except FlexDelegationError:
                continue
        # Explicit parent route keeps the member runnable on the coordinator's own model.
        policy_name, policy_obj = self._flex_store().resolve_policy(policy, session_id=session_id)
        return {
            "route": {},
            "kind": "parent",
            "target": "",
            "label": "parent",
            "policy_name": policy_name,
            "policy": policy_obj,
            "cost_tier": "unknown",
            "resolved_from": "fallback",
        }

    # ---- HarnessAdapter --------------------------------------------------

    def spawn_member(self, swarm: dict[str, Any], member: dict[str, Any], prompt: str, policy_name: str, target: str) -> dict[str, Any]:
        self.provision_member_policy(swarm, member, policy_name)
        resolved = self.resolve_member_target(swarm, member, requested=target, policy=policy_name)
        key = (str(swarm["swarm_id"]), str(member["name"]))
        self._goals[key] = prompt
        self._resolved[key] = resolved
        # With `delegation.backend: flex`, Hermes core calls FlexDelegationProvider.route_task
        # for this exact goal right before building the child, and that enqueues the policy
        # binding. Enqueueing here too would leave a stale duplicate behind.
        if not self._flex_backend_active():
            enqueue_pending(prompt, resolved)
        try:
            with _bind_routing_origin_context(swarm, profile_home=self._parent_profile_home()):
                raw = self._rt("spawn")(prompt, resolved.get("target", ""), policy_name, self.parent_agent)
        except Exception as exc:  # pragma: no cover - runtime failure is surfaced to the broker
            return {"subagent_id": "", "status": "error", "error": f"{type(exc).__name__}: {exc}"}
        return self._dispatch_result(raw, swarm, member, spawn=True)

    def _flex_backend_active(self) -> bool:
        """True when Hermes core will route this spawn through our provider (single enqueue)."""
        try:
            return str(self._flex_store().active_delegation_backend() or "").strip().lower() == BACKEND_NAME
        except Exception:  # pragma: no cover - config read is best-effort
            return False

    def wake_member(self, swarm: dict[str, Any], member: dict[str, Any], delta_posts: list[dict[str, Any]], prompt: str) -> dict[str, Any]:
        key = (str(swarm["swarm_id"]), str(member["name"]))
        sid = self._subagent_id(key, member)
        if not sid:
            return {"subagent_id": "", "status": "unavailable", "error": "member has no finished subagent to continue"}
        goal = self._goals.get(key) or _worker_prompt(swarm, member, _config(swarm))
        resolved = self._resolved.get(key)
        if resolved is None:
            policy_name = _member_policy_name(str(swarm["swarm_id"]), str(member["name"]))
            self.provision_member_policy(swarm, member, policy_name)
            resolved = self.resolve_member_target(swarm, member, policy=policy_name)
            self._resolved[key] = resolved
        enqueue_pending(goal, resolved, subagent_id=sid)
        try:
            with _bind_routing_origin_context(swarm, profile_home=self._parent_profile_home()):
                raw = self._rt("continue_")(sid, prompt, self.parent_agent)
        except Exception as exc:  # pragma: no cover
            return {"subagent_id": sid, "status": "error", "error": f"{type(exc).__name__}: {exc}"}
        result = self._dispatch_result(raw, swarm, member, spawn=False)
        if not result.get("subagent_id"):
            result["subagent_id"] = sid
        if result.get("status") in ("dispatched", "running", "completed"):
            self._subagents[key] = str(result.get("subagent_id") or sid)
        return result

    def resume_member(self, swarm: dict[str, Any], member: dict[str, Any], delta_posts: list[dict[str, Any]], prompt: str) -> dict[str, Any]:
        """Resume an interrupted/waiting member: durable continue first, re-spawn fallback.

        ``continue_subagent`` is Hermes's durable resume path (it survives a
        gateway restart through ``resumable_subagents``). When the record is
        missing/expired/unresumable, or the member never stored a subagent id,
        fall back to ``spawn_member`` with the same resume brief: the original
        assignment, recent board summary and unread delta built by recovery.
        """
        key = (str(swarm["swarm_id"]), str(member["name"]))
        policy_name = _member_policy_name(str(swarm["swarm_id"]), str(member["name"]))
        # Session-scoped jails are gone after a restart: always re-provision before dispatch.
        self.provision_member_policy(swarm, member, policy_name)
        sid = self._subagent_id(key, member)
        last_error = ""
        if sid:
            goal = self._goals.get(key) or prompt
            resolved = self._resolved.get(key)
            if resolved is None:
                resolved = self.resolve_member_target(swarm, member, policy=policy_name)
                self._resolved[key] = resolved
            enqueue_pending(goal, resolved, subagent_id=sid)
            try:
                with _bind_routing_origin_context(swarm, profile_home=self._parent_profile_home()):
                    raw = self._rt("continue_")(sid, prompt, self.parent_agent)
            except Exception as exc:  # pragma: no cover - runtime failure is surfaced
                raw = {"error": f"{type(exc).__name__}: {exc}"}
            result = self._dispatch_result(raw, swarm, member, spawn=False)
            error = str(result.get("error") or "")
            if result.get("status") != "error" and (result.get("subagent_id") or sid):
                result["subagent_id"] = str(result.get("subagent_id") or sid)
                result["mode"] = "continue"
                result["resume_fallback"] = False
                self._subagents[key] = result["subagent_id"]
                return result
            if "still running" in error.lower():
                # Already live in this process: treat as resumed, never duplicate it.
                return {"subagent_id": sid, "status": "running", "mode": "continue", "resume_fallback": False}
            last_error = error or str(result.get("status") or "continue failed")

        fallback = self.spawn_member(swarm, member, prompt, policy_name, str(member.get("target") or ""))
        fallback["mode"] = "respawn" if fallback.get("status") not in ("error", "rejected") else "failed"
        fallback["resume_fallback"] = True
        if last_error:
            fallback["resume_error"] = last_error
        return fallback

    def steer_member(self, swarm: dict[str, Any], member: dict[str, Any], message: str) -> dict[str, Any]:
        key = (str(swarm["swarm_id"]), str(member["name"]))
        sid = self._subagent_id(key, member)
        if not sid:
            return {"delivered": False, "mode": "unavailable", "error": "member has no live subagent"}
        try:
            delivered = bool(self._rt("steer")(sid, message, self.parent_agent))
        except Exception as exc:  # pragma: no cover
            return {"delivered": False, "mode": "steer", "error": f"{type(exc).__name__}: {exc}"}
        return {"delivered": delivered, "mode": "steer" if delivered else "missed"}

    def stop_member(self, swarm: dict[str, Any], member: dict[str, Any], reason: str) -> bool:
        key = (str(swarm["swarm_id"]), str(member["name"]))
        sid = self._subagent_id(key, member)
        if not sid:
            return False
        try:
            return bool(self._rt("stop")(sid))
        except Exception:  # pragma: no cover
            return False

    # ---- dispatch plumbing ----------------------------------------------

    def _subagent_id(self, key: tuple[str, str], member: Mapping[str, Any]) -> str:
        sid = self._subagents.get(key) or str(member.get("subagent_id") or "").strip()
        if sid:
            return sid
        delegation_id = self._delegations.get(key, "")
        if delegation_id:
            try:
                found = str(self._rt("find_subagent")(delegation_id) or "")
            except Exception:  # pragma: no cover
                found = ""
            if found:
                self._subagents[key] = found
                return found
        return ""

    def _dispatch_result(self, raw: Any, swarm: Mapping[str, Any], member: Mapping[str, Any], *, spawn: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if isinstance(raw, Mapping):
            payload = dict(raw)
        elif isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                payload = parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                payload = {"summary": raw}
        if payload.get("error"):
            return {
                "subagent_id": "",
                "status": "error",
                "error": str(payload.get("error")),
                "delegation_id": str(payload.get("delegation_id") or ""),
            }
        key = (str(swarm["swarm_id"]), str(member["name"]))
        delegation_id = str(payload.get("delegation_id") or payload.get("id") or "").strip()
        if delegation_id:
            self._delegations[key] = delegation_id
        # delegate_task answers with `subagent_ids: [...]` (one per task); the singular
        # key is only a fallback for other harness payloads.
        subagent_id = ""
        raw_ids = payload.get("subagent_ids")
        if isinstance(raw_ids, (list, tuple)) and raw_ids:
            subagent_id = str(raw_ids[0] or "").strip()
        if not subagent_id:
            subagent_id = str(payload.get("subagent_id") or "").strip()
        if not subagent_id:
            try:
                subagent_id = str(self._rt("find_subagent")(delegation_id) or "") if delegation_id else ""
            except Exception:  # pragma: no cover
                subagent_id = ""
        if subagent_id:
            self._subagents[key] = subagent_id
        status = str(payload.get("status") or "dispatched")
        if status == "rejected":
            status = "error"
        return {
            "subagent_id": subagent_id,
            "status": status,
            "delegation_id": delegation_id,
            **({"error": payload["error"]} if payload.get("error") else {}),
        }

    # ---- default Hermes runtime (lazy core imports) ----------------------

    def _rt_spawn(self, goal: str, target: str, policy: str, parent_agent: Any) -> Any:
        from agent.subagents.spawn import delegate_task

        parent = parent_agent if parent_agent is not None else _resolve_active_parent_agent()
        task: dict[str, Any] = {"goal": goal, "policy": policy}
        if target:
            task["target"] = target
        return delegate_task(tasks=[task], background=True, parent_agent=parent)

    def _rt_continue_(self, subagent_id: str, message: str, parent_agent: Any) -> Any:
        from agent.subagents.continuation import continue_subagent

        parent = parent_agent if parent_agent is not None else _resolve_active_parent_agent()
        return continue_subagent(subagent_id, message, parent, background=True)

    def _rt_steer(self, subagent_id: str, message: str, parent_agent: Any) -> bool:
        from agent.subagents.registry import steer_subagent

        return steer_subagent(subagent_id, message)

    def _rt_stop(self, subagent_id: str) -> bool:
        from agent.subagents.registry import interrupt_subagent

        return interrupt_subagent(subagent_id)

    def _rt_find_subagent(self, delegation_id: str) -> str:
        if not delegation_id:
            return ""
        try:
            from agent.subagents.registry import list_active_subagents

            for record in list_active_subagents():
                if str(record.get("delegation_id") or "") == delegation_id:
                    return str(record.get("subagent_id") or "")
            # Finished children are retained (with their delegation id) so a later wake can
            # still continue the same conversation instead of spawning a duplicate.
            from agent.subagents.registry import _active_subagents_lock, _recent_subagents

            with _active_subagents_lock:
                for subagent_id, record in _recent_subagents.items():
                    if str(record.get("delegation_id") or "") == delegation_id:
                        return str(subagent_id)
        except Exception:  # pragma: no cover - registry is best-effort outside Hermes
            return ""
        return ""


def _resolve_active_parent_agent() -> Any:
    """Return the active Hermes AIAgent bound to this turn's ContextVar, if any.

    Hermes wraps every agent turn (direct and deferred ``tool_call`` dispatches)
    in ``agent.subagent_lifecycle.bind_subagent_parent(self)``, whereas plugin
    tool handlers do not receive ``parent_agent`` in ``kwargs``. Function-local
    import keeps ``swarm_broker`` importable outside Hermes core.
    """
    try:
        from agent.subagent_lifecycle import get_active_subagent_parent

        return get_active_subagent_parent()
    except Exception:  # pragma: no cover - outside Hermes core
        return None


def _hermes_core_module(module_name: str) -> Any:
    """Return a loaded Hermes core module, importing it only inside a booted runtime.

    Importing Hermes modules from a plain interpreter can execute hermes_bootstrap's
    launch/dependency hook, which re-execs the process. Only allow that when this
    process already booted Hermes (``hermes_bootstrap`` is loaded); otherwise the
    caller falls back to the durable session metadata. In a live gateway the modules
    are normally already in ``sys.modules`` anyway.
    """
    module = sys.modules.get(module_name)
    if module is not None:
        return module
    if "hermes_bootstrap" not in sys.modules:
        return None
    try:
        import importlib

        return importlib.import_module(module_name)
    except Exception:  # pragma: no cover - outside Hermes core
        return None


def _bound_profile_home() -> str:
    """The profile home stamped on the live Hermes secret scope, or "" when none is bound.

    Only an explicitly bound ``agent.secret_scope`` (a gateway/Desktop turn serving a
    specific profile) proves which profile home this turn's credentials came from; the
    process env alone proves nothing, so standalone harnesses never record a home here.
    """
    secret_scope = _hermes_core_module("agent.secret_scope")
    if secret_scope is None:
        return ""
    try:
        if secret_scope.current_secret_scope() is None:
            return ""
        return str(secret_scope.current_secret_scope_home() or "").strip()
    except Exception:  # pragma: no cover - outside Hermes core
        return ""


def _capture_routing_origin(parent_agent: Any) -> dict[str, str]:
    """Capture the live Hermes routing origin so a wake reaches the exact chat session.

    Mirrors Hermes's own async-delegation contract (``agent.subagents.batch._capture_origin``
    / ``_resolve_async_session_key``): the wake session key, the Desktop UI session id, the
    raw origin session id, and the durable parent session id. Captured while the coordinator
    turn is active because child-agent construction clobbers the session ContextVars.
    All imports stay function-local so this module remains standalone-importable.
    """
    origin_session_id = ""
    background = _hermes_core_module("agent.subagents.background")
    if background is not None:
        try:
            origin_session_id = str(background._current_origin_session_id() or "")
        except Exception:  # pragma: no cover - outside Hermes core
            origin_session_id = ""
    origin_ui_session_id = ""
    profile = ""
    session_context = _hermes_core_module("gateway.session_context")
    if session_context is not None:
        try:
            origin_ui_session_id = str(session_context.get_session_env("HERMES_UI_SESSION_ID", "") or "")
            profile = str(session_context.get_session_env("HERMES_SESSION_PROFILE", "") or "")
        except Exception:  # pragma: no cover - outside Hermes core
            origin_ui_session_id = ""
            profile = ""
    parent_session_id = str(getattr(parent_agent, "session_id", "") or "")
    session_key = ""
    batch = _hermes_core_module("agent.subagents.batch")
    if batch is not None:
        try:
            session_key, origin_ui_session_id = batch._resolve_async_session_key(parent_agent, origin_ui_session_id)
            session_key = str(session_key or "")
            origin_ui_session_id = str(origin_ui_session_id or "")
        except Exception:  # pragma: no cover - outside Hermes core
            session_key = parent_session_id
    result = {
        "session_key": session_key or parent_session_id,
        "origin_ui_session_id": origin_ui_session_id,
        "origin_session_id": origin_session_id or parent_session_id,
        "parent_session_id": parent_session_id,
    }
    if profile:
        result["profile"] = profile
    # Only an explicitly bound Hermes secret scope proves the profile home; without one
    # the routing dict keeps its historical shape (tests and external harnesses rely on it).
    profile_home = _bound_profile_home()
    if profile_home:
        result["profile_home"] = profile_home
    return result


def _enter_profile_env_scope(profile_home: Optional[str]) -> Optional[Any]:
    """Enter Hermes's per-profile secret scope on this thread, or None outside Hermes.

    Hermes's multiplexed gateway serves each profile's credentials through
    ``agent.secret_scope``; a fresh ``threading.Timer`` thread has no ContextVar scope
    bound, so building the child agent there raises ``UnscopedSecretError`` ("Hermes
    could not read this profile's API_KEY ... internal profile-scoping bug").
    Re-binding the coordinator profile's scope around dispatch fixes it. The caller
    must exit the returned manager in a ``finally``. ``profile_home=None`` lets
    ``profile_env_scope`` default to the active gateway home. Function-local import
    keeps this module standalone-importable.
    """
    session_local = _hermes_core_module("gateway.session_local")
    if session_local is None:
        return None
    factory = getattr(session_local, "profile_env_scope", None)
    if not callable(factory):
        return None
    try:
        manager = factory(profile_home)
        manager.__enter__()
    except ImportError:  # pragma: no cover - partial Hermes installs
        return None
    except Exception:  # pragma: no cover - scope setup must never block a wake
        return None
    return manager


@contextmanager
def _bind_routing_origin_context(
    swarm: Mapping[str, Any], *, profile_home: Optional[str] = None
) -> Iterator[None]:
    """Re-bind the coordinator's captured routing ContextVars on background timer threads.

    Broker debounce timers and lazy-verifier wakes run on fresh ``threading.Timer``
    threads where ``approval.context`` and ``gateway.session_context`` ContextVars are
    empty. Without this binding, ``agent.subagents.batch._resolve_async_session_key``
    falls back to the bare ``parent_agent.session_id`` (``local-...`` without
    ``agent:main:local:dm:``), producing undeliverable ``pending`` rows in
    ``async_delegations`` that stay queued and block ``hermes gateway restart`` /
    ``hermes update`` drains.

    The same threads also start with no ``agent.secret_scope`` bound, which makes the
    multiplexed gateway fail closed with ``UnscopedSecretError`` when the child agent
    reads its profile credentials. Entering ``gateway.session_local.profile_env_scope``
    for the coordinator's profile home fixes that; it is a no-op when a scope is
    already bound (a normal in-turn dispatch) and cleanly skipped outside Hermes.
    """
    cfg = swarm.get("config") if isinstance(swarm, Mapping) else None
    routing = cfg.get("routing_origin") if isinstance(cfg, Mapping) else None
    routing_map: Mapping[str, Any] = routing if isinstance(routing, Mapping) else {}
    session_key = str(routing_map.get("session_key") or "").strip()
    ui_sid = str(routing_map.get("origin_ui_session_id") or "").strip()
    profile = str(routing_map.get("profile") or "").strip()
    # Persisted routing origin wins, then the live parent agent's own home, then None
    # (profile_env_scope(None) defaults to the active gateway home). Never guessed.
    home = str(routing_map.get("profile_home") or profile_home or "").strip() or None

    scope_manager = _enter_profile_env_scope(home)

    approval_mod = _hermes_core_module("approval.context")
    approval_token = None
    if approval_mod is not None and session_key:
        try:
            current = str(approval_mod.get_current_session_key(default="") or "").strip()
            if not current or (session_key.startswith("agent:") and not current.startswith("agent:")):
                approval_token = approval_mod.set_current_session_key(session_key)
        except Exception:  # pragma: no cover - outside Hermes core
            approval_token = None

    ctx_tokens: list[tuple[Any, Any]] = []
    session_ctx = _hermes_core_module("gateway.session_context")
    if session_ctx is not None:
        var_map = getattr(session_ctx, "_VAR_MAP", None)
        unset = getattr(session_ctx, "_UNSET", None)
        if isinstance(var_map, Mapping):
            for env_name, val in (
                ("HERMES_SESSION_KEY", session_key),
                ("HERMES_UI_SESSION_ID", ui_sid),
                ("HERMES_SESSION_PROFILE", profile),
            ):
                if not val:
                    continue
                cvar = var_map.get(env_name)
                if cvar is None:
                    continue
                try:
                    cur = cvar.get()
                    if cur is unset or not str(cur or "").strip():
                        ctx_tokens.append((cvar, cvar.set(val)))
                except Exception:  # pragma: no cover
                    pass
    try:
        yield
    finally:
        for cvar, tok in reversed(ctx_tokens):
            try:
                cvar.reset(tok)
            except Exception:  # pragma: no cover
                pass
        if approval_token is not None and approval_mod is not None:
            try:
                approval_mod.reset_current_session_key(approval_token)
            except Exception:  # pragma: no cover
                pass
        if scope_manager is not None:
            try:
                scope_manager.__exit__(None, None, None)
            except Exception:  # pragma: no cover - exit must never mask dispatch errors
                pass


def default_coordinator_wake_callback(swarm_id: str, reason: str, event: dict[str, Any]) -> None:
    """Push one ``type="async_delegation"`` completion event onto Hermes's queue when available."""
    try:  # Hermes runtime, function-local so external harnesses can import this module.
        from terminal_backends.process_registry import process_registry  # type: ignore
    except Exception:
        try:
            from tools.process_registry import process_registry  # type: ignore
        except Exception:
            return
    queue = getattr(process_registry, "completion_queue", None)
    if queue is not None:
        try:
            queue.put(event)
        except Exception:  # pragma: no cover - queue is best-effort
            logger.debug("flex-swarm: completion queue put failed", exc_info=True)


class SwarmBroker:
    """Deterministic zero-token event broker for one or more Shared Boards."""

    def __init__(
        self,
        board: Optional[SwarmBoardStore] = None,
        adapter: Optional[HarnessAdapter] = None,
        *,
        coordinator_wake_callback: Optional[Callable[[str, str, dict[str, Any]], None]] = None,
        monitor_interval: Optional[float] = None,
        worktrees_root: Optional[str] = None,
        generation: Optional[str] = None,
    ) -> None:
        self.board = board or get_board_store()
        self.adapter: HarnessAdapter = adapter or HermesHarnessAdapter(board=self.board)
        self.coordinator_wake_callback = coordinator_wake_callback or default_coordinator_wake_callback
        self._monitor_interval = monitor_interval
        self._worktrees_root = str(worktrees_root) if worktrees_root is not None else None
        # Stamped onto members when they become active so startup reconciliation can
        # distinguish this process's live rows from rows left by a dead process.
        self.generation = str(generation or _PROCESS_GENERATION)
        self._lock = threading.RLock()
        # swarm_id -> member_name -> {"posts": {seq: post}, "due": monotonic, "timer": Timer|None}
        self._pending: dict[str, dict[str, dict[str, Any]]] = {}
        self._started: set[str] = set()
        self._spawned: dict[str, set[str]] = {}
        self._parent_agents: dict[str, Any] = {}
        # Live Hermes routing origin captured on create/start/resume so coordinator wakes
        # land on the exact Desktop/gateway chat session (mirrors async delegation routing).
        self._routing_origins: dict[str, dict[str, str]] = {}
        self._escalated: dict[str, set[str]] = {}
        self._stall_seq: dict[str, int] = {}
        self._completed: set[str] = set()
        self._coordinator_events: dict[str, int] = {}
        self._last_error: dict[str, str] = {}
        # Last board seq this broker routed per swarm. External harnesses (flex-swarm-mcp,
        # external harnesses) write straight to board.db, so the watchdog polls past this cursor.
        self._last_routed_seq: dict[str, int] = {}
        self._monitor_thread: Optional[threading.Thread] = None
        self._monitor_stop = threading.Event()

    # ---- lifecycle -------------------------------------------------------

    def create_swarm(
        self,
        swarm_id: str,
        *,
        name: str = "",
        goal: str = "",
        repo_path: str = "",
        workspace_mode: str = "shared",
        parent_session_id: str = "",
        config: Optional[Mapping[str, Any]] = None,
        parent_agent: Any = None,
    ) -> dict[str, Any]:
        cfg = dict(DEFAULT_CONFIG)
        if isinstance(config, Mapping):
            cfg.update({k: v for k, v in config.items() if v is not None})
        repo = str(repo_path or "").strip() or os.getcwd()
        self.board.create_swarm(
            swarm_id,
            name=name,
            goal=goal,
            workspace_mode=workspace_mode,
            repo_path=repo,
            parent_session_id=parent_session_id or "",
            config=cfg,
        )
        self.board.add_member(swarm_id, "coordinator", role="coordinator", status="waiting")
        self.board.add_member(swarm_id, "monitor", role="monitor", status="waiting")
        resolved_parent = parent_agent if parent_agent is not None else _resolve_active_parent_agent()
        if resolved_parent is not None:
            self._parent_agents[swarm_id] = resolved_parent
            self._remember_routing_origin(swarm_id, resolved_parent)
        self._broadcast(swarm_id)
        return self.board.get_swarm(swarm_id)

    def add_member(
        self,
        swarm_id: str,
        name: str,
        *,
        role: str = "worker",
        owns: Iterable[str] = (),
        target: Optional[str] = None,
        brief: str = "",
        done_when: str = "",
    ) -> dict[str, Any]:
        meta = self.board.get_swarm(swarm_id)
        cfg = _config(meta)
        role_norm = str(role or "worker").strip().lower()
        if role_norm not in ("worker", "verifier", "coordinator", "monitor"):
            raise SwarmBoardError(f"Invalid member role {role_norm!r}: use worker, verifier, coordinator, or monitor.")
        if isinstance(owns, str):
            owns = [p.strip() for p in owns.split(",") if p.strip()]
        owns_list = [str(p).strip() for p in (owns or ()) if str(p).strip()]
        if role_norm == "verifier":
            default_target = cfg["default_verifier_target"]
        elif role_norm == "worker":
            default_target = cfg["default_worker_target"]
        else:
            default_target = ""
        chosen_target = str(target if target is not None else default_target).strip() or default_target
        cost_tier = "unknown"
        preset = RECOMMENDED_PRESETS.get(chosen_target)
        if preset:
            cost_tier = str(preset.get("cost_tier") or "unknown")
        if chosen_target:
            try:
                resolved = get_store().resolve_target(chosen_target, session_id=str(meta.get("parent_session_id") or ""))
                cost_tier = str(resolved.get("cost_tier") or cost_tier)
            except FlexDelegationError:
                pass
        member = self.board.add_member(
            swarm_id,
            name,
            role=role_norm,
            status="waiting",
            target=chosen_target,
            cost_tier=cost_tier,
            owns=owns_list,
            brief=str(brief or ""),
        )
        if role_norm == "worker":
            member = self._provision_member_workspace(meta, member)
        if role_norm in ("worker", "verifier"):
            body = self._brief_body(meta, member, done_when=done_when)
            self.post(swarm_id, sender="@coordinator", kind="brief", body=body, to=[member["name"]])
        self._broadcast(swarm_id)
        return self.board.get_member(swarm_id, member["name"])

    def _brief_body(self, swarm: Mapping[str, Any], member: Mapping[str, Any], *, done_when: str = "") -> str:
        role = str(member.get("role") or "worker")
        members = self.board.list_members(str(swarm["swarm_id"]))
        siblings = [m for m in members if m["name"] != member["name"] and m["role"] in ("worker", "verifier")]
        sibling_owns = sorted({p for m in siblings for p in (m.get("owns") or ()) if str(p).strip()})
        target = str(member.get("target") or "")
        if role == "verifier":
            owns_text = "(read-only review — no write ownership)"
            must_not = (
                "every source path; worker-owned: " + ", ".join(f"`{p}`" for p in sibling_owns)
                if sibling_owns
                else "every source path"
            )
            done = done_when or (
                "each reviewed diff has a kind=\"verdict\" post with refs {\"pass\": true|false, \"exit_code\": n}"
            )
        else:
            owns_text = ", ".join(f"`{p}`" for p in (member.get("owns") or ())) or "(none declared — coordinate before editing)"
            must_not = (
                ", ".join(f"`{p}`" for p in sibling_owns) + " (plus every path outside your ✓ Owns)"
                if sibling_owns
                else "every path outside your ✓ Owns (no sibling owners declared yet)"
            )
            done = done_when or (
                "owned changes are implemented and tested; post kind=\"diff_ready\" for the verifier, and only "
                "after the verifier posts a passing verdict for your LATEST diff_ready post kind=\"done\" for the "
                "coordinator (use kind=\"needs_input\" mentioning the coordinator if a human decision blocks you)"
            )
        return (
            f"{member['name']} — {role} on `{swarm['swarm_id']}`. Target: `{target or '(parent)'}`.\n"
            f"✓ Owns: {owns_text}\n"
            f"× Must not touch: {must_not}\n"
            f"○ Done when: {done}"
        )

    def _provision_member_workspace(self, swarm: Mapping[str, Any], member: Mapping[str, Any]) -> dict[str, Any]:
        """Provision/persist the isolated git worktree for a worker in worktree mode.

        Coordinators, monitors and @verifier never get their own worktree: the
        verifier inspects the shared repo and every worker worktree read-only.
        Idempotent: an existing ``worktree_path``/``branch`` pair is reused.
        """
        if str(swarm.get("workspace_mode") or "shared").strip().lower() != "worktree":
            return dict(member)
        if str(member.get("role") or "worker") != "worker":
            return dict(member)
        if str(member.get("worktree_path") or "").strip() and str(member.get("branch") or "").strip():
            return dict(member)
        repo = str(swarm.get("repo_path") or "").strip()
        if not repo:
            raise SwarmBoardError(
                f"Swarm {swarm.get('swarm_id')!r} uses workspace_mode='worktree' but has no repo_path."
            )
        cfg = _config(swarm)
        info = swarm_worktree.provision_member_worktree(
            repo,
            str(swarm["swarm_id"]),
            str(member["name"]),
            base_ref=str(cfg.get("worktree_base_ref") or "HEAD"),
            worktrees_root=self._worktrees_root,
        )
        return self.board.update_member(
            str(swarm["swarm_id"]),
            str(member["name"]),
            worktree_path=str(info["worktree_path"]),
            branch=str(info["branch"]),
        )

    def start_swarm(self, swarm_id: str, *, parent_agent: Any = None) -> dict[str, Any]:
        meta = self.board.get_swarm(swarm_id)
        if meta["status"] in ("stopped", "done"):
            raise SwarmBoardError(f"Swarm {swarm_id!r} is {meta['status']}; cannot start it.")
        resolved_parent = parent_agent if parent_agent is not None else _resolve_active_parent_agent()
        if resolved_parent is not None:
            self._parent_agents[swarm_id] = resolved_parent
            self._remember_routing_origin(swarm_id, resolved_parent)
        self.board.set_swarm_status(swarm_id, "active")
        cfg = _config(meta)
        # A pre-start diff (a coordinator/demo posting before start) still needs review;
        # otherwise the verifier stays lazy until the first routed diff/mention.
        review_pending = _has_unverified_diff_ready(self.board, swarm_id)
        with self._lock:
            self._started.add(swarm_id)
            # Everything already on the board is pre-start history: adopt the current head
            # so the external-post poll only routes genuinely new external writes.
            self._last_routed_seq.setdefault(
                swarm_id, int(self.board.board_status(swarm_id)["posts"]["last_seq"])
            )
        for member in self.board.list_members(swarm_id):
            if member["role"] not in ("worker", "verifier") or member["status"] == "retired":
                continue
            if member["name"] in self._spawned.get(swarm_id, set()):
                continue
            if member["role"] == "verifier" and not review_pending:
                # Lazy verifier: no worker has posted a diff_ready yet, so a t=0 review
                # agent would only burn tokens reading an empty board. Stay `waiting`
                # (0 tokens); the first diff_ready/@verifier mention spawns it on demand.
                if str(member.get("status") or "") == "interrupted":
                    self.board.update_member(swarm_id, member["name"], status="waiting")
                continue
            policy_name = _member_policy_name(swarm_id, member["name"])
            target = str(member.get("target") or (cfg["default_verifier_target"] if member["role"] == "verifier" else cfg["default_worker_target"]))
            self._bind_parent(swarm_id)
            try:
                member = self._provision_member_workspace(meta, member)
                prompt = _verifier_prompt(meta, member, cfg) if member["role"] == "verifier" else _worker_prompt(meta, member, cfg)
                result = self.adapter.spawn_member(meta, member, prompt, policy_name, target)
            except Exception as exc:
                self._last_error[swarm_id] = f"spawn {member['name']}: {type(exc).__name__}: {exc}"
                self.board.update_member(swarm_id, member["name"], status="interrupted")
                self._notify_interrupted(swarm_id, member["name"], self._last_error[swarm_id])
                continue
            status = str(result.get("status") or "dispatched")
            if status in ("error", "rejected"):
                self._last_error[swarm_id] = f"spawn {member['name']}: {result.get('error') or status}"
                self.board.update_member(swarm_id, member["name"], status="interrupted")
                self._notify_interrupted(swarm_id, member["name"], self._last_error[swarm_id])
                continue
            self._activate_member(
                swarm_id,
                member["name"],
                subagent_id=str(result.get("subagent_id") or ""),
            )
        self._ensure_monitor()
        self.flush_pending_wakes(swarm_id)
        self._broadcast(swarm_id)
        return self.get_status(swarm_id)

    def pause_swarm(self, swarm_id: str) -> dict[str, Any]:
        meta = self.board.set_swarm_status(swarm_id, "paused")
        with self._lock:
            for entry in (self._pending.get(swarm_id) or {}).values():
                timer = entry.get("timer")
                if timer is not None:
                    timer.cancel()
                entry["timer"] = None
        self._broadcast(swarm_id)
        return meta

    def resume_swarm(self, swarm_id: str, *, parent_agent: Any = None) -> dict[str, Any]:
        """Explicitly resume unfinished members after a restart or a pause.

        Delegates to :func:`swarm_recovery.execute_resume`: re-provisions policy
        jails, continues resumable children (or cleanly re-spawns them), restarts
        the watchdog and returns the rich ``resumed``/``skipped`` summary.
        """
        resolved_parent = parent_agent if parent_agent is not None else _resolve_active_parent_agent()
        if resolved_parent is not None:
            self._parent_agents[swarm_id] = resolved_parent
            self._remember_routing_origin(swarm_id, resolved_parent)
        from .swarm_recovery import execute_resume

        return execute_resume(self, swarm_id)

    def stop_swarm(self, swarm_id: str, *, reason: str = "stopped by coordinator") -> dict[str, Any]:
        meta = self.board.get_swarm(swarm_id)
        self._bind_parent(swarm_id)
        for member in self.board.list_members(swarm_id):
            if member["role"] in ("worker", "verifier") and member["status"] == "active":
                try:
                    self.adapter.stop_member(meta, member, reason)
                except Exception:
                    logger.debug("flex-swarm: stop_member(%s) failed", member["name"], exc_info=True)
            if member["role"] != "coordinator" and member["status"] != "retired":
                self.board.update_member(swarm_id, member["name"], status="retired")
        with self._lock:
            self._cancel_pending_locked(swarm_id)
            self._escalated.pop(swarm_id, None)
        updated = self.board.set_swarm_status(swarm_id, "stopped")
        self._cleanup_swarm_policies(swarm_id)
        try:
            from . import policy_guard

            policy_guard.clear_swarm_activity(swarm_id)
        except Exception:
            pass
        # Safely prune any clean, already-merged worktrees belonging to this stopped swarm
        # (dirty or unmerged trees stay intact until explicit `gc --apply --force`).
        if str(meta.get("workspace_mode") or "shared").strip().lower() == "worktree":
            repo = str(meta.get("repo_path") or "").strip()
            if repo:
                try:
                    workers = [
                        dict(m)
                        for m in self.board.list_members(swarm_id)
                        if m.get("role") == "worker" and str(m.get("worktree_path") or "").strip()
                    ]
                    integ = f"swarm/{swarm_id}"
                    cleaned_wts = swarm_worktree._prune_merged_worktrees(Path(repo), workers, integ)
                    if cleaned_wts:
                        updated = dict(updated, cleaned_worktrees=cleaned_wts)
                except Exception:
                    logger.debug("flex-swarm: stop_swarm worktree prune skipped", exc_info=True)
        self._maybe_stop_monitor()
        self._broadcast(swarm_id)
        return updated

    def get_status(self, swarm_id: str) -> dict[str, Any]:
        status = self.board.board_status(swarm_id)
        meta = status["swarm"]
        with self._lock:
            pending = {
                name: sorted(entry["posts"])
                for name, entry in (self._pending.get(swarm_id) or {}).items()
                if entry.get("posts")
            }
            active_workers = sum(
                1 for m in status["members"] if m["role"] == "worker" and m["status"] == "active"
            )
            status["broker"] = {
                "started": swarm_id in self._started,
                "config": _config(meta),
                "pending_wakes": pending,
                "active_workers": active_workers,
                "stall_alerted": self._stall_seq.get(swarm_id),
                "coordinator_wakes": self._coordinator_events.get(swarm_id, 0),
                "last_error": self._last_error.get(swarm_id, ""),
            }
        return status

    def list_swarms(self) -> list[dict[str, Any]]:
        return self.board.list_swarms()

    # ---- crash recovery ---------------------------------------------------

    def reconcile_startup(self, *, post_notice: bool = True) -> dict[str, Any]:
        """Mark members left active by a previous process as interrupted (zero spend)."""
        from .swarm_recovery import reconcile_startup

        return reconcile_startup(self.board, self.generation, post_notice=post_notice)

    def _mark_started(self, swarm_id: str) -> None:
        with self._lock:
            self._started.add(swarm_id)

    def _activate_member(self, swarm_id: str, member_name: str, *, subagent_id: str = "") -> dict[str, Any]:
        """Mark a member active under this broker generation and make it wake-eligible."""
        fields: dict[str, Any] = {"status": "active", "owner_generation": self.generation}
        # Never erase a persisted resume handle just because a dispatch response had no id
        # (the subagent_start hook may already have persisted the real one).
        if str(subagent_id or "").strip():
            fields["subagent_id"] = str(subagent_id).strip()
        member = self.board.update_member(swarm_id, member_name, **fields)
        with self._lock:
            self._spawned.setdefault(swarm_id, set()).add(member["name"])
            # A recovered member may legitimately interrupt again later: re-arm the alert.
            self._escalated.get(swarm_id, set()).discard(f"interrupted:{member['name']}")
        return member

    def _forget_pending(self, swarm_id: str, member_name: str) -> None:
        """Drop a queued debounced wake for a member (explicit resume supersedes it)."""
        with self._lock:
            entry = (self._pending.get(swarm_id) or {}).pop(member_name, None)
            timer = entry.get("timer") if entry else None
            if timer is not None:
                timer.cancel()

    # ---- posting & routing ----------------------------------------------

    def post(
        self,
        swarm_id: str,
        sender: str,
        kind: str,
        body: str = "",
        to: Optional[Iterable[str]] = None,
        refs: Optional[Mapping[str, Any]] = None,
        *,
        route: bool = True,
        allow_privileged: bool = True,
        trusted_sender: Optional[str] = None,
    ) -> dict[str, Any]:
        """Append a board post (stamping scoped diffs) and route its mentions.

        ``allow_privileged=False`` is used by ``flex_swarm_board`` so an unbound or
        worker caller can never exercise coordinator/monitor-only routing powers
        (``@all`` broadcasts, ``kind="stall"`` escalations). ``trusted_sender`` binds
        the post to a verified child identity, which lets a genuinely bound
        ``@verifier`` still run fix-round accounting while a spoofed sender cannot.
        Privileged coordinator/monitor posts go through ``flex_swarm``/``SwarmBroker``.
        """
        meta = self.board.get_swarm(swarm_id)
        if isinstance(to, str):
            to = [to]
        refs_obj = dict(refs) if isinstance(refs, Mapping) else {}
        if str(kind or "").strip().lower() == "diff_ready":
            refs_obj = self._stamp_diff(meta, str(sender or ""), refs_obj)
        post = self.board.post(swarm_id, sender=sender, kind=kind, body=body, to=to, refs=refs_obj)
        if route:
            self._route_post(
                swarm_id,
                post,
                allow_privileged=allow_privileged,
                trusted_sender=str(trusted_sender or "").strip(),
            )
        # Anything we wrote ourselves counts as routed: the watchdog poll must never
        # re-route a broker-originated post (double wakes / duplicate accounting).
        with self._lock:
            self._last_routed_seq[swarm_id] = max(self._last_routed_seq.get(swarm_id, 0), int(post["seq"]))
        self._broadcast(swarm_id)
        return post

    def _stamp_diff(self, swarm: Mapping[str, Any], sender: str, refs: dict[str, Any]) -> dict[str, Any]:
        """Stamp scoped diff metadata for a ``diff_ready`` post.

        Shared mode reads ``git diff HEAD`` so BOTH staged and unstaged edits show up.
        Worktree mode reads the member's own worktree: committed branch changes against
        the merge base with the provisioning ref, plus any still-uncommitted edits.
        Untracked files are always included, scoped to the member's owned paths.
        """
        repo = str(swarm.get("repo_path") or "").strip()
        if not repo or not (Path(repo) / ".git").exists():
            return refs
        owns: list[str] = []
        member: dict[str, Any] = {}
        try:
            member = self.board.get_member(str(swarm["swarm_id"]), sender)
            owns = [str(p) for p in (member.get("owns") or ()) if str(p).strip()]
        except SwarmBoardError:
            owns = []

        def _git(cwd: str, *args: str) -> str:
            try:
                proc = subprocess.run(
                    ["git", *args],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                return proc.stdout.strip() if proc.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError):
                return ""

        pathspec = ["--", *owns] if owns else []
        cfg = _config(swarm)
        worktree_path = str(member.get("worktree_path") or "").strip()
        worktree_mode = str(swarm.get("workspace_mode") or "shared").strip().lower() == "worktree"

        stat_parts: list[str] = []
        files: list[str] = []
        untracked = ""
        if worktree_mode and worktree_path and Path(worktree_path).is_dir():
            cwd = worktree_path
            base_ref = str(cfg.get("worktree_base_ref") or "HEAD")
            base_sha = _git(repo, "rev-parse", "--verify", f"{base_ref}^{{commit}}")
            merge_base = _git(cwd, "merge-base", base_sha, "HEAD") if base_sha else ""
            head = _git(cwd, "rev-parse", "HEAD")
            if not merge_base or merge_base == head:
                # Same commit as HEAD means the branch has no commits yet; a missing merge
                # base (unrelated history) falls back to the parent commit.
                merge_base = "" if merge_base == head else _git(cwd, "rev-parse", "--verify", "HEAD~1")
            if merge_base:
                committed_stat = _git(cwd, "diff", "--stat", f"{merge_base}...HEAD", *pathspec)
                if committed_stat:
                    stat_parts.append(committed_stat)
                files += [line.strip() for line in _git(cwd, "diff", "--name-only", f"{merge_base}...HEAD", *pathspec).splitlines() if line.strip()]
            pending_stat = _git(cwd, "diff", "--stat", "HEAD", *pathspec)
            if pending_stat:
                stat_parts.append(pending_stat)
            files += [line.strip() for line in _git(cwd, "diff", "--name-only", "HEAD", *pathspec).splitlines() if line.strip()]
            untracked = _git(cwd, "ls-files", "--others", "--exclude-standard", *pathspec)
        else:
            # `git diff HEAD` covers staged (index) and unstaged working-tree edits both.
            pending_stat = _git(repo, "diff", "--stat", "HEAD", *pathspec)
            if pending_stat:
                stat_parts.append(pending_stat)
            files += [line.strip() for line in _git(repo, "diff", "--name-only", "HEAD", *pathspec).splitlines() if line.strip()]
            untracked = _git(repo, "ls-files", "--others", "--exclude-standard", *pathspec)

        files += [line.strip() for line in untracked.splitlines() if line.strip()]
        if stat_parts:
            refs["diff_stat"] = "\n".join(stat_parts)
        if files:
            refs["files"] = sorted(dict.fromkeys(files))
        return refs

    def _route_post(
        self,
        swarm_id: str,
        post: Mapping[str, Any],
        *,
        allow_privileged: bool = True,
        trusted_sender: str = "",
    ) -> None:
        with self._lock:
            if swarm_id not in self._started:
                return
            try:
                meta = self.board.get_swarm(swarm_id)
            except SwarmBoardError:
                return
            if meta["status"] not in ("active", "paused"):
                return
            paused = meta["status"] == "paused"
            cfg = _config(meta)
            members = {m["name"]: m for m in self.board.list_members(swarm_id)}
            sender = str(post.get("sender") or "")
            sender_member = members.get(sender)
            kind = str(post.get("kind") or "")
            targets: list[str] = []
            for raw in post.get("to") or ():
                target = str(raw or "").strip()
                if not target:
                    continue
                if target == "@all":
                    # Mention-storm guard: only privileged coordinator/monitor posts broadcast.
                    if not allow_privileged or sender not in ("@coordinator", "@monitor"):
                        continue
                    targets.extend(
                        m["name"]
                        for m in members.values()
                        if m["role"] in ("worker", "verifier") and m["status"] != "retired"
                    )
                    continue
                if not target.startswith("@"):
                    target = "@" + target
                targets.append(target)
            if kind == "diff_ready" and sender_member is not None and sender_member.get("role") == "worker":
                # A diff_ready is the review trigger even when the worker forgot to write
                # "@verifier": route it to every verifier so the lazy spawn/wake happens.
                targets.extend(
                    m["name"] for m in members.values() if m["role"] == "verifier" and m["status"] != "retired"
                )
            seen: set[str] = set()
            for name in targets:
                if name in seen or name == sender:
                    continue
                seen.add(name)
                member = members.get(name)
                if member is None or member["status"] == "retired":
                    continue
                if member["role"] == "coordinator":
                    if paused:
                        continue
                    if allow_privileged and sender == "@monitor" and kind == "stall":
                        reason = "stall"
                    elif kind == "needs_input":
                        reason = "needs_input"
                    elif kind == "question":
                        reason = "question"
                    else:
                        reason = "mention"
                    if reason in ("needs_input", "question"):
                        detail = (
                            f"{sender} is blocked and needs a human decision (kind={kind}, post #{post.get('seq')}): "
                            f"{post.get('body') or ''} Reply to the user in chat (or via clarify), then relay the "
                            f"answer back with flex_swarm(action=\"post\", swarm_id=\"{swarm_id}\", "
                            f"sender=\"@coordinator\", to=[\"{sender}\"], kind=\"update\", body=\"...\") or "
                            f"flex_swarm(action=\"steer\", swarm_id=\"{swarm_id}\", member=\"{sender}\", message=\"...\")."
                        )
                    else:
                        detail = f"{sender} mentioned @coordinator in #{post.get('seq')}: {post.get('body') or ''}"
                    self._wake_coordinator(swarm_id, reason, detail)
                    continue
                if member["role"] == "monitor":
                    continue
                # Fix-loop accounting is keyed on the verifier's ROLE, never its literal
                # name: a verifier may be named @qa, @reviewer, ... A worker tool post can
                # only claim its own identity (trusted_sender), so it cannot spoof one.
                is_verifier_verdict = (
                    sender_member is not None
                    and sender_member.get("role") == "verifier"
                    and str(post.get("kind") or "") == "verdict"
                    and (allow_privileged or (bool(trusted_sender) and trusted_sender == sender))
                )
                if is_verifier_verdict and member["role"] == "worker":
                    passed = _verdict_passed(post)
                    if passed:
                        self.board.update_member(swarm_id, name, fix_rounds=0)
                        self._escalated.get(swarm_id, set()).discard(name)
                    else:
                        rounds = int(member.get("fix_rounds") or 0) + 1
                        updated = self.board.update_member(swarm_id, name, fix_rounds=rounds)
                        if rounds >= cfg["max_fix_rounds"]:
                            escalated = self._escalated.setdefault(swarm_id, set())
                            if name not in escalated:
                                escalated.add(name)
                                notice = (
                                    f"Fix-round cap reached for {name.lstrip('@')} ({rounds}/{cfg['max_fix_rounds']}) after "
                                    f"a non-passing verdict from the verifier (#{post.get('seq')}). @coordinator must "
                                    "decide: narrow the task, adjust ownership, or take over. The broker will not "
                                    "wake the worker again for this fix loop."
                                )
                                escalation = self.post(
                                    swarm_id,
                                    sender="@monitor",
                                    kind="stall",
                                    body=notice,
                                    to=["@coordinator"],
                                    route=False,
                                )
                                self._stall_seq[swarm_id] = max(self._stall_seq.get(swarm_id, 0), int(escalation["seq"]))
                                self._wake_coordinator(swarm_id, "fix_rounds", notice)
                            continue
                        member = updated
                self._enqueue_wake_locked(swarm_id, member, post, cfg)
        self._maybe_complete(swarm_id)

    def _enqueue_wake_locked(self, swarm_id: str, member: Mapping[str, Any], post: Mapping[str, Any], cfg: Mapping[str, Any]) -> None:
        bucket = self._pending.setdefault(swarm_id, {})
        name = str(member["name"])
        entry = bucket.setdefault(name, {"posts": {}, "due": 0.0, "timer": None})
        entry["posts"][int(post["seq"])] = dict(post)
        debounce = float(cfg.get("wake_debounce_seconds") or 0.0)
        entry["due"] = time.monotonic() + max(0.0, debounce)
        timer = entry.get("timer")
        if timer is not None:
            timer.cancel()
            entry["timer"] = None
        if debounce <= 0:
            self._dispatch_wake_locked(swarm_id, name)
            return
        timer = threading.Timer(debounce, self._timer_fire, args=(swarm_id, name))
        timer.daemon = True
        entry["timer"] = timer
        timer.start()

    def _timer_fire(self, swarm_id: str, member_name: str) -> None:
        with self._lock:
            entry = (self._pending.get(swarm_id) or {}).get(member_name)
            if entry is None:
                return
            remaining = float(entry.get("due") or 0.0) - time.monotonic()
            if remaining > 0:
                timer = threading.Timer(remaining, self._timer_fire, args=(swarm_id, member_name))
                timer.daemon = True
                entry["timer"] = timer
                timer.start()
                return
            entry["timer"] = None
            self._dispatch_wake_locked(swarm_id, member_name)

    def _dispatch_wake_locked(self, swarm_id: str, member_name: str) -> int:
        bucket = self._pending.get(swarm_id) or {}
        entry = bucket.get(member_name)
        if entry is None or not entry.get("posts"):
            return 0
        try:
            member = self.board.get_member(swarm_id, member_name)
            meta = self.board.get_swarm(swarm_id)
        except SwarmBoardError:
            bucket.pop(member_name, None)
            return 0
        if member["status"] == "retired":
            bucket.pop(member_name, None)
            return 0
        if meta["status"] == "paused":
            return 0  # hold the queue; resume_swarm flushes it
        if meta["status"] != "active":
            bucket.pop(member_name, None)
            return 0
        cfg = _config(meta)
        lazy_verifier = (
            member["role"] == "verifier"
            and member_name not in self._spawned.get(swarm_id, set())
            and str(member.get("status") or "") in ("waiting", "interrupted")
        )
        if member_name not in self._spawned.get(swarm_id, set()) and not lazy_verifier:
            return 0  # not spawned yet: keep the delta queued until start_swarm runs
        # A running member already sees board posts in its own context; defer until it finishes.
        if member["status"] == "active":
            return 0
        if member["role"] == "worker":
            active_workers = sum(
                1 for m in self.board.list_members(swarm_id) if m["role"] == "worker" and m["status"] == "active"
            )
            if active_workers >= cfg["max_active_workers"]:
                return 0
        posts = [entry["posts"][seq] for seq in sorted(entry["posts"])]
        # The wake delta is everything unread since the member's board cursor (not just the
        # triggering mention), so one wake carries the full public context in order.
        cursor = int(member.get("last_read_seq") or 0)
        try:
            unread = self.board.read_posts(
                swarm_id,
                reader=member_name,
                since_seq=cursor,
                advance_cursor=False,
                limit=500,
            )
        except SwarmBoardError:
            unread = []
        unread = [p for p in unread if int(p.get("seq") or 0) > cursor and str(p.get("sender") or "") != member_name]
        if unread:
            posts = unread
        timer = entry.get("timer")
        if timer is not None:
            timer.cancel()
        bucket.pop(member_name, None)
        if lazy_verifier:
            return self._spawn_verifier_on_demand_locked(swarm_id, meta, member, cfg, posts)
        prompt = _wake_prompt(meta, member, posts)
        self._bind_parent(swarm_id)
        try:
            result = self.adapter.wake_member(meta, member, posts, prompt)
        except Exception as exc:
            self._last_error[swarm_id] = f"wake {member_name}: {type(exc).__name__}: {exc}"
            self.board.update_member(swarm_id, member_name, status="interrupted")
            self._notify_interrupted(swarm_id, member_name, self._last_error[swarm_id])
            return 0
        status = str(result.get("status") or "dispatched")
        if status in ("error", "unavailable", "rejected"):
            self._last_error[swarm_id] = f"wake {member_name}: {result.get('error') or status}"
            if status != "unavailable":
                self.board.update_member(swarm_id, member_name, status="interrupted")
            self._notify_interrupted(swarm_id, member_name, self._last_error[swarm_id])
            return 0
        self._activate_member(
            swarm_id,
            member_name,
            subagent_id=str(result.get("subagent_id") or member.get("subagent_id") or ""),
        )
        return 1

    def _spawn_verifier_on_demand_locked(
        self,
        swarm_id: str,
        meta: dict[str, Any],
        member: dict[str, Any],
        cfg: Mapping[str, Any],
        posts: Iterable[Mapping[str, Any]],
    ) -> int:
        """Lazy @verifier launch: spawn it the first time a diff/mention needs review.

        Called while ``self._lock`` is held. A successful spawn marks the verifier
        active (its own unread board read covers the triggering delta); a failure
        marks it interrupted and wakes the coordinator exactly once.
        """
        name = str(member["name"])
        prompt = _verifier_prompt(meta, member, cfg)
        delta = list(posts)
        if delta:
            prompt += f"\nReview request delta ({len(delta)} post(s)):\n{_render_posts(delta)}\n"
        policy_name = _member_policy_name(swarm_id, name)
        target = str(member.get("target") or cfg["default_verifier_target"])
        self._bind_parent(swarm_id)
        try:
            result = self.adapter.spawn_member(meta, member, prompt, policy_name, target)
        except Exception as exc:
            self._last_error[swarm_id] = f"spawn {name}: {type(exc).__name__}: {exc}"
            self.board.update_member(swarm_id, name, status="interrupted")
            self._notify_interrupted(swarm_id, name, self._last_error[swarm_id])
            return 0
        status = str(result.get("status") or "dispatched")
        if status in ("error", "rejected"):
            self._last_error[swarm_id] = f"spawn {name}: {result.get('error') or status}"
            self.board.update_member(swarm_id, name, status="interrupted")
            self._notify_interrupted(swarm_id, name, self._last_error[swarm_id])
            return 0
        self._activate_member(swarm_id, name, subagent_id=str(result.get("subagent_id") or ""))
        return 1

    def _notify_interrupted(self, swarm_id: str, member_name: str, detail: str) -> None:
        """One coordinator escalation per member interruption (never a wake storm)."""
        with self._lock:
            escalated = self._escalated.setdefault(swarm_id, set())
            key = f"interrupted:{member_name}"
            if key in escalated:
                return
            escalated.add(key)
        self._wake_coordinator(
            swarm_id,
            "interrupted",
            f"Member {member_name} on Flex Swarm `{swarm_id}` stopped and was marked interrupted: {detail}. "
            "Inspect the board, then resume it with flex_swarm(action=\"resume\", swarm_id="
            f"\"{swarm_id}\") or re-steer it. Tell the user when the failure needs human action (auth, quota, "
            "missing context).",
        )

    def flush_pending_wakes(self, swarm_id: Optional[str] = None) -> int:
        """Dispatch queued wakes immediately (deterministic tests / resume)."""
        dispatched = 0
        with self._lock:
            swarm_ids = [swarm_id] if swarm_id else sorted(self._pending)
            for sid in swarm_ids:
                for name in sorted(list((self._pending.get(sid) or {}).keys())):
                    dispatched += self._dispatch_wake_locked(sid, name)
        return dispatched

    def poll_external_posts(self, swarm_id: Optional[str] = None) -> list[dict[str, Any]]:
        """Route board posts written straight to ``board.db`` by external harnesses.

        ``flex-swarm-mcp`` / ``swarm_cli`` / external workers commit posts directly to
        the shared SQLite board, bypassing this broker's ``post()``. Each watchdog tick
        calls this to run normal mention routing and completion/verdict checks for every
        post past the last seq this broker routed. Broker-originated posts advance the
        same cursor, so nothing is ever routed twice. Idempotent; safe to call directly.
        """
        with self._lock:
            candidates = [swarm_id] if swarm_id else sorted(self._started)
        routed: list[dict[str, Any]] = []
        for sid in [s for s in candidates if s]:
            try:
                meta = self.board.get_swarm(sid)
            except (SwarmBoardError, OSError):
                continue
            if str(meta.get("status") or "") not in ("active", "paused"):
                continue
            with self._lock:
                if sid not in self._started:
                    continue
                last = self._last_routed_seq.get(sid)
            if last is None:
                # First observation of this swarm: adopt history without routing it.
                try:
                    head = int(self.board.board_status(sid)["posts"]["last_seq"])
                except (SwarmBoardError, OSError):
                    continue
                with self._lock:
                    self._last_routed_seq.setdefault(sid, head)
                continue
            try:
                posts = self.board.read_posts(sid, since_seq=last, advance_cursor=False, limit=10000)
            except (SwarmBoardError, OSError):
                continue
            # Snapshot cursor: every post in this page is new, even when routing an earlier
            # candidate writes a broker escalation that advances `_last_routed_seq` past the
            # rest of the page. Never re-compare against the live cursor (that skipped
            # external posts whenever an internal post landed mid-loop).
            snapshot_cursor = last
            for post in posts:
                seq = int(post.get("seq") or 0)
                if seq <= snapshot_cursor:
                    continue
                self._route_post(sid, post)
                with self._lock:
                    # Routing may have posted an escalation; never move the cursor backwards
                    # past a post this broker already wrote.
                    last = max(snapshot_cursor, seq, self._last_routed_seq.get(sid, 0))
                    self._last_routed_seq[sid] = last
                routed.append(post)
        return routed

    def on_member_idle(self, swarm_id: str, member_name: str, *, summary: str = "", status: str = "waiting") -> dict[str, Any]:
        """Mark a member finished/idle, free its worker slot, and flush queued wakes."""
        member = self.board.update_member(swarm_id, member_name, status=status)
        with self._lock:
            self._dispatch_wake_locked(swarm_id, member["name"])
            for name in sorted(list((self._pending.get(swarm_id) or {}).keys())):
                self._dispatch_wake_locked(swarm_id, name)
        self._maybe_complete(swarm_id)
        self._broadcast(swarm_id)
        return member

    def _resolve_swarm_member(
        self,
        *,
        swarm_id: str = "",
        member_name: str = "",
        subagent_id: str = "",
    ) -> tuple[str, str]:
        """Resolve ``(swarm_id, member_name)`` from swarm tags, then a subagent id."""
        with self._lock:
            started = sorted(self._started)
        if swarm_id:
            candidates = [swarm_id]
        else:
            try:
                candidates = started or [str(s.get("swarm_id") or "") for s in self.board.list_swarms()]
            except (SwarmBoardError, OSError):
                candidates = started
        candidates = [sid for sid in candidates if sid]
        if member_name:
            for sid in candidates:
                try:
                    member = self.board.get_member(sid, member_name)
                except (SwarmBoardError, OSError):
                    continue
                return sid, str(member["name"])
        wanted = str(subagent_id or "").strip()
        if wanted:
            for sid in candidates:
                try:
                    members = self.board.list_members(sid)
                except (SwarmBoardError, OSError):
                    continue
                for member in members:
                    if str(member.get("subagent_id") or "").strip() == wanted:
                        return sid, str(member["name"])
        return "", ""

    def on_subagent_stopped(
        self,
        *,
        swarm_id: str = "",
        member_name: str = "",
        subagent_id: str = "",
        child_session_id: str = "",
        tags: Optional[Mapping[str, Any]] = None,
        status: str = "",
    ) -> dict[str, Any]:
        """A spawned child stopped: resolve its swarm member, mark it idle, flush wakes.

        Hermes fires ``subagent_stop`` for every child; the policy tags stamped on a
        swarm member policy carry ``swarm_id``/``swarm_member`` so the transition is
        exact. Without tags (a resume after restart, an external harness) the member
        is matched by its persisted ``subagent_id`` across active swarms. Members that
        are not currently ``active`` are left untouched (idempotent on repeated stops).
        """
        tag_map = dict(tags or {})
        resolved_swarm = str(swarm_id or tag_map.get("swarm_id") or tag_map.get("swarm") or "").strip()
        resolved_name = str(member_name or tag_map.get("swarm_member") or tag_map.get("member") or "").strip()
        found_swarm, found_name = self._resolve_swarm_member(
            swarm_id=resolved_swarm,
            member_name=resolved_name,
            subagent_id=subagent_id,
        )
        if not found_swarm or not found_name:
            return {"handled": False, "reason": "unresolved", "child_session_id": str(child_session_id or "")}
        with self._lock:
            started = found_swarm in self._started
        if not started:
            return {"handled": False, "reason": "swarm_not_started", "swarm_id": found_swarm}
        try:
            member = self.board.get_member(found_swarm, found_name)
        except (SwarmBoardError, OSError):
            return {"handled": False, "reason": "missing_member", "swarm_id": found_swarm}
        if member["status"] != "active":
            return {
                "handled": False,
                "reason": f"status:{member['status']}",
                "swarm_id": found_swarm,
                "member": found_name,
            }
        child_status = str(status or "").strip().lower()
        if child_status in _CHILD_FAILURE_STOP_STATUSES:
            # A child that crashed/was interrupted must not look like a clean idle exit:
            # park it interrupted (resume is explicit) and wake the main chat once.
            updated = self.board.update_member(found_swarm, found_name, status="interrupted")
            self._notify_interrupted(
                found_swarm, found_name, f"child stopped with status={child_status or 'unknown'}"
            )
            self._broadcast(found_swarm)
            return {
                "handled": True,
                "swarm_id": found_swarm,
                "member": found_name,
                "status": updated["status"],
                "child_status": child_status,
            }
        updated = self.on_member_idle(found_swarm, found_name, summary=str(status or ""), status="waiting")
        return {"handled": True, "swarm_id": found_swarm, "member": found_name, "status": updated["status"]}

    def steer_member(self, swarm_id: str, member_name: str, message: str) -> dict[str, Any]:
        """Private off-board course correction: active -> steer, waiting -> continue."""
        text = str(message or "").strip()
        if not text:
            raise SwarmBoardError("Steer message must be non-empty.")
        meta = self.board.get_swarm(swarm_id)
        member = self.board.get_member(swarm_id, member_name)
        if member["status"] == "retired":
            return {"delivered": False, "mode": "retired"}
        if member["name"] not in self._spawned.get(swarm_id, set()):
            return {"delivered": False, "mode": "unstarted"}
        self._bind_parent(swarm_id)
        if member["status"] == "active":
            result = self.adapter.steer_member(meta, member, text)
            return {"delivered": bool(result.get("delivered")), "mode": str(result.get("mode") or "steer")}
        if member["status"] == "waiting":
            prompt = (
                f"Private coordinator steer for {member['name']} on Flex Swarm `{swarm_id}` (not posted to the board):\n"
                f"{text}\nContinue your assigned work; never write outside your owned paths."
            )
            result = self.adapter.wake_member(meta, member, [], prompt)
            status = str(result.get("status") or "")
            if status not in ("error", "unavailable", "rejected"):
                self._activate_member(
                    swarm_id,
                    member["name"],
                    subagent_id=str(result.get("subagent_id") or member.get("subagent_id") or ""),
                )
                self._broadcast(swarm_id)
                return {"delivered": True, "mode": "continue"}
            return {"delivered": False, "mode": "continue", "error": str(result.get("error") or status)}
        return {"delivered": False, "mode": str(member["status"])}

    # ---- worktree integration & gc --------------------------------------

    def integrate_swarm(
        self,
        swarm_id: str,
        members: Optional[Iterable[Any]] = None,
        base_ref: str = "HEAD",
        *,
        force_reset: bool = False,
    ) -> dict[str, Any]:
        """Merge worker branches into a local ``swarm/<id>`` branch (never pushes).

        With ``members=None`` every worker member that has a branch is merged in
        board order. A per-member ``approved=False`` (dict entries) skips that
        branch. Conflicts abort cleanly, pause the swarm, and post a conflict
        brief mentioning ``@coordinator``.

        Re-running integration fails closed when the user added commits to
        ``swarm/<id>`` that are not ours; ``force_reset=True`` saves the current
        tip as a ``swarm-backup/<id>-<timestamp>`` ref before resetting it.
        """
        meta = self.board.get_swarm(swarm_id)
        repo = str(meta.get("repo_path") or "").strip()
        if not repo:
            raise SwarmBoardError(f"Swarm {swarm_id!r} has no repo_path to integrate.")
        if members is None:
            chosen: list[dict[str, Any]] = [
                dict(m)
                for m in self.board.list_members(swarm_id)
                if m.get("role") == "worker" and str(m.get("branch") or "").strip()
            ]
        else:
            chosen = []
            for raw in members:
                if isinstance(raw, Mapping):
                    name = str(raw.get("name") or raw.get("member") or "").strip()
                    record: dict[str, Any] = dict(self.board.get_member(swarm_id, name)) if name else {}
                    record.update({k: v for k, v in raw.items() if v is not None})
                    if not name:
                        raise SwarmBoardError("integrate members entries need a name.")
                    chosen.append(record)
                else:
                    chosen.append(dict(self.board.get_member(swarm_id, str(raw))))

        if not chosen:
            raise SwarmBoardError(
                f"Swarm {swarm_id!r} has no worker branches to integrate; create it with "
                "workspace_mode='worktree' and add worker members first."
            )

        result = swarm_worktree.integrate_swarm_branches(
            repo,
            swarm_id,
            chosen,
            base_ref=str(base_ref or "HEAD"),
            worktrees_root=self._worktrees_root,
            force_reset=bool(force_reset),
        )

        if not result.get("ok"):
            if result.get("conflict"):
                files = ", ".join(str(f) for f in (result.get("conflicting_files") or ())) or "(unknown files)"
                body = (
                    f"Integration conflict on swarm `{swarm_id}` while merging "
                    f"`{result.get('conflicting_branch')}` ({result.get('conflicting_member')}). "
                    f"Conflicting files: {files}. The merge was aborted cleanly; the repository, worker "
                    f"branches, and worktrees are intact and nothing was pushed. Earlier merges "
                    f"({len(result.get('merged') or ())}) remain on local `{result.get('integration_branch')}`. "
                    "@coordinator: resolve the ownership overlap (or ask the worker to rebase) and re-run "
                    "integration."
                )
                post = self.post(
                    swarm_id,
                    sender="@monitor",
                    kind="update",
                    body=body,
                    to=["@coordinator"],
                    refs={
                        "conflicting_branch": result.get("conflicting_branch"),
                        "conflicting_member": result.get("conflicting_member"),
                        "conflicting_files": list(result.get("conflicting_files") or ()),
                        "integration_branch": result.get("integration_branch"),
                    },
                    route=False,
                )
                if self._safe_status(swarm_id) == "active":
                    self.board.set_swarm_status(swarm_id, "paused")
                self._wake_coordinator(swarm_id, "integration_conflict", body)
            else:
                body = (
                    f"Integration failed on swarm `{swarm_id}` at `{result.get('conflicting_branch')}`: "
                    f"{result.get('error')}. The repository and worker branches are intact; nothing was "
                    "pushed. @coordinator: inspect and retry integration."
                )
                post = self.post(
                    swarm_id,
                    sender="@monitor",
                    kind="update",
                    body=body,
                    to=["@coordinator"],
                    refs={"integration_branch": result.get("integration_branch")},
                    route=False,
                )
                self._wake_coordinator(swarm_id, "integration_failed", body)
            result["post"] = post
            self._broadcast(swarm_id)
            return result

        merged = list(result.get("merged") or ())
        cleaned = list(result.get("cleaned_worktrees") or ())
        try:
            self.board.update_swarm_config(
                swarm_id,
                integration={
                    "branch": result.get("integration_branch"),
                    "commit": result.get("integration_commit", ""),
                    "base_commit": result.get("base_commit", ""),
                    "merged": [m.get("branch") for m in merged],
                    "cleaned_worktrees": cleaned,
                    "integrated_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        except SwarmBoardError:
            logger.debug("flex-swarm: could not persist integration metadata", exc_info=True)

        merged_text = ", ".join(
            f"{m.get('member')} ({m.get('branch')} @ {str(m.get('commit') or '')[:10]})" for m in merged
        ) or "(nothing to merge)"
        body = (
            f"Flex Swarm `{swarm_id}` integrated {len(merged)} worker branch(es) into local "
            f"`{result.get('integration_branch')}` at {str(result.get('integration_commit') or '')[:10]}: "
            f"{merged_text}. Cleaned {len(cleaned)} merged worktree(s). Nothing was pushed and `main` "
            "was not modified. @coordinator: review the integration branch, then push/open a PR explicitly "
            "when ready."
        )
        post = self.post(
            swarm_id,
            sender="@monitor",
            kind="update",
            body=body,
            to=["@coordinator"],
            refs={
                "integration_branch": result.get("integration_branch"),
                "integration_commit": result.get("integration_commit"),
                "merged": [m.get("branch") for m in merged],
                "cleaned_worktrees": cleaned,
            },
            route=False,
        )
        live_workers = [
            m
            for m in self.board.list_members(swarm_id)
            if m.get("role") == "worker" and m.get("status") in ("active", "waiting", "interrupted")
        ]
        if self._safe_status(swarm_id) == "verifying" or (
            self._safe_status(swarm_id) == "active" and not live_workers
        ):
            self.board.set_swarm_status(swarm_id, "done")
        self._wake_coordinator(swarm_id, "integrated", body)
        result["post"] = post
        self._broadcast(swarm_id)
        return result

    def gc_worktrees(
        self,
        apply: bool = False,
        force: bool = False,
        worktrees_root: Optional[str] = None,
    ) -> dict[str, Any]:
        """Delegate to the deterministic worktree gardener (dry-run by default)."""
        from .wave_engine import get_wave_engine

        root = worktrees_root if worktrees_root is not None and str(worktrees_root).strip() else self._worktrees_root
        res = swarm_worktree.gc_worktrees(
            worktrees_root=root,
            board_store=self.board,
            wave_engine=get_wave_engine(),
            apply=bool(apply),
            force=bool(force),
        )
        if apply:
            cleaned_policies: list[str] = []
            for sw in self.board.list_swarms():
                if str(sw.get("status") or "") in ("done", "stopped"):
                    cleaned_policies.extend(self._cleanup_swarm_policies(str(sw["swarm_id"])))
            if cleaned_policies:
                res["cleaned_policies"] = cleaned_policies
        return res

    def _cleanup_swarm_policies(self, swarm_id: str) -> list[str]:
        fn = getattr(self.adapter, "cleanup_swarm_policies", None)
        if not callable(fn):
            return []
        try:
            res = fn(swarm_id)
            return [str(x) for x in res] if isinstance(res, (list, tuple, set)) else []
        except Exception:
            logger.debug("flex-swarm: cleanup_swarm_policies(%s) failed", swarm_id, exc_info=True)
            return []

    # ---- completion / coordinator wake ----------------------------------

    def _wake_coordinator(self, swarm_id: str, reason: str, detail: str = "") -> dict[str, Any]:
        try:
            meta = self.board.get_swarm(swarm_id)
        except SwarmBoardError:
            meta = {"swarm_id": swarm_id, "goal": "", "parent_session_id": ""}
        now = time.time()
        routing = self._routing_for(swarm_id, meta)
        fallback_parent = str(meta.get("parent_session_id") or "")
        session_key = str(routing.get("session_key") or fallback_parent)
        origin_ui_session_id = str(routing.get("origin_ui_session_id") or "")
        origin_session_id = str(routing.get("origin_session_id") or fallback_parent)
        parent_session_id = str(routing.get("parent_session_id") or fallback_parent)
        goal = f"Flex Swarm {swarm_id}: {meta.get('goal') or reason}"
        summary = detail or f"Flex Swarm {swarm_id}: {reason}"
        event = {
            "type": "async_delegation",
            "is_batch": True,
            "n_tasks": 1,
            "delegation_id": f"swarm-{swarm_id}-{reason}-{int(now)}",
            "results": [
                {
                    "task_index": 0,
                    "status": "completed",
                    "goal": goal,
                    "summary": summary,
                }
            ],
            "goals": [goal],
            "goal": goal,
            "summary": summary,
            "status": "completed",
            # The exact Hermes async-delegation routing contract: session_key routes back to
            # the originating gateway/Desktop chat, origin_ui_session_id pins the UI tab.
            "session_key": session_key,
            "origin_ui_session_id": origin_ui_session_id,
            "origin_session_id": origin_session_id,
            "parent_session_id": parent_session_id or None,
            "dispatched_at": now,
            "completed_at": now,
            "swarm_id": swarm_id,
            "swarm_event": reason,
            "reason": reason,
        }
        with self._lock:
            self._coordinator_events[swarm_id] = self._coordinator_events.get(swarm_id, 0) + 1
        try:
            _invoke_coordinator_callback(self.coordinator_wake_callback, swarm_id, reason, event)
        except Exception:  # pragma: no cover - callback is best-effort
            logger.debug("flex-swarm: coordinator wake callback failed", exc_info=True)
        return event

    def _completion_detail(self, swarm_id: str, members: list[dict[str, Any]], posts: list[dict[str, Any]]) -> str:
        """Actionable completion summary: what was verified and what is ready to integrate."""
        workers = [m for m in members if m["role"] == "worker" and m["status"] != "retired"]
        verifiers = [m for m in members if m["role"] == "verifier" and m["status"] != "retired"]
        verifier_names = {m["name"] for m in verifiers}
        done_senders = {str(p.get("sender") or "") for p in posts if str(p.get("kind") or "") == "done"}
        done_count = sum(1 for w in workers if w["name"] in done_senders)
        if verifiers:
            outcome = "every diff_ready slice has a passing @verifier verdict"
        else:
            outcome = "no verifier gate configured"
        parts = [f"Flex Swarm `{swarm_id}` finished: {done_count}/{len(workers)} worker(s) posted done and {outcome}."]
        verified = [
            (w["name"], _latest_diff_ready_seq(posts, w["name"]))
            for w in workers
            if _latest_diff_ready_seq(posts, w["name"]) > 0
            and _worker_verdict_passed(posts, verifier_names, w["name"])
        ]
        if verified:
            parts.append("Verified slices: " + ", ".join(f"{name} (diff_ready #{seq})" for name, seq in verified) + ".")
        branches = [m for m in workers if str(m.get("branch") or "").strip()]
        if branches:
            parts.append(
                "Branches ready to integrate: "
                + ", ".join(f"`{m['branch']}` ({m['name']})" for m in branches)
                + f". Keep them with flex_swarm(action=\"integrate\", swarm_id=\"{swarm_id}\") before gc; nothing was pushed."
            )
        else:
            parts.append(
                "Changes are in the shared workspace; review the diff and run the repository's real test suite before reporting."
            )
        parts.append("Reply to the user with what changed, the verification evidence, and any unresolved risks.")
        return " ".join(parts)

    def _maybe_complete(self, swarm_id: str) -> bool:
        with self._lock:
            if swarm_id not in self._started or swarm_id in self._completed:
                return False
            try:
                meta = self.board.get_swarm(swarm_id)
            except SwarmBoardError:
                return False
            if meta["status"] != "active":
                return False
            members = self.board.list_members(swarm_id)
            workers = [m for m in members if m["role"] == "worker" and m["status"] != "retired"]
            verifiers = [m for m in members if m["role"] == "verifier" and m["status"] != "retired"]
            if not workers:
                return False
            posts = self.board.read_posts(swarm_id, limit=10000)
            done_senders = {str(p.get("sender") or "") for p in posts if str(p.get("kind") or "") == "done"}
            if not all(m["name"] in done_senders for m in workers):
                return False
            if verifiers:
                # Verified-before-done gate: a done post is not proof when a worker's LATEST
                # diff_ready has no subsequent passing verdict. Keep the swarm active (and any
                # queued @verifier wake alive) so review can finish; never complete early.
                verifier_names = {m["name"] for m in verifiers}
                unverified = _unverified_workers(posts, verifier_names, [w["name"] for w in workers])
                if unverified:
                    return False
            detail = self._completion_detail(swarm_id, members, posts)
            self._completed.add(swarm_id)
            self._cancel_pending_locked(swarm_id)
            self.board.set_swarm_status(swarm_id, "done")
        self._cleanup_swarm_policies(swarm_id)
        try:
            from . import policy_guard

            policy_guard.clear_swarm_activity(swarm_id)
        except Exception:
            pass
        self._wake_coordinator(swarm_id, "completed", detail)
        self._maybe_stop_monitor()
        self._broadcast(swarm_id)
        return True

    # ---- deterministic @monitor -----------------------------------------

    def _member_live_activity_ts(self, swarm_id: str, member: Mapping[str, Any]) -> float:
        """Most recent live activity timestamp for an active member beyond board posts.

        Checks (1) tool-call timestamps recorded by ``policy_guard.on_pre_tool_call``,
        (2) Hermes's active subagent registry (``last_activity_at`` / ``updated_at`` /
        ``started_at``), and (3) live delegation transcript file mtimes when present.
        Prevents false ``[stall]`` notices while a worker is actively running tests or
        profiling without posting to the board.
        """
        best = 0.0
        mname = str(member.get("name") or "")
        try:
            from . import policy_guard

            best = max(best, float(policy_guard.get_member_last_activity(swarm_id, mname) or 0.0))
        except Exception:
            pass
        sid = str(member.get("subagent_id") or "").strip()
        deleg_id = ""
        deleg_map = getattr(self.adapter, "_delegations", None)
        if isinstance(deleg_map, Mapping):
            try:
                deleg_id = str(deleg_map.get((swarm_id, mname)) or "").strip()
            except Exception:
                deleg_id = ""
        if sid or deleg_id:
            try:
                from agent.subagents.registry import list_active_subagents

                for rec in list_active_subagents():
                    r_sid = str(rec.get("subagent_id") or "")
                    r_did = str(rec.get("delegation_id") or "")
                    if (sid and r_sid == sid) or (deleg_id and r_did == deleg_id):
                        if not deleg_id and r_did:
                            deleg_id = r_did
                        for key in ("last_activity_at", "updated_at", "last_tool_at"):
                            val = rec.get(key)
                            if isinstance(val, (int, float)) and val > best:
                                best = float(val)
                            elif isinstance(val, str) and val:
                                best = max(best, _iso_ts(val))
                        break
            except Exception:
                pass
        if deleg_id:
            try:
                home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")).expanduser()
                live_dir = home / "cache" / "delegation" / "live" / deleg_id
                if live_dir.is_dir():
                    for log_file in live_dir.glob("task-*.log"):
                        try:
                            best = max(best, float(log_file.stat().st_mtime))
                        except OSError:
                            continue
            except Exception:
                pass
        return best

    def check_stalls(self, swarm_id: Optional[str] = None, now: Optional[float] = None) -> list[dict[str, Any]]:
        """Zero-token stall detector; injectable ``now`` for deterministic unit tests."""
        now_wall = _wall_now(now)
        with self._lock:
            candidates = [swarm_id] if swarm_id else sorted(self._started)
        stalled: list[dict[str, Any]] = []
        for sid in candidates:
            if sid is None:
                continue
            try:
                meta = self.board.get_swarm(sid)
            except SwarmBoardError:
                continue
            with self._lock:
                if sid not in self._started:
                    continue
            if meta["status"] != "active":
                continue
            members = [m for m in self.board.list_members(sid) if m["role"] in ("worker", "verifier") and m["status"] != "retired"]
            if not members:
                continue
            status = self.board.board_status(sid)
            last_seq = int(status["posts"]["last_seq"])
            alerted_seq = self._stall_seq.get(sid)
            if alerted_seq is not None and last_seq <= alerted_seq:
                continue  # one alert per silence stretch
            cfg = _config(meta)
            timeout = float(cfg["stall_timeout_seconds"])
            active = [m for m in members if m["status"] == "active"]
            waiting = [m for m in members if m["status"] == "waiting"]
            member_last_ts = {
                m["name"]: max(
                    _iso_ts(m.get("updated_at")),
                    self._member_live_activity_ts(sid, m) if m["status"] == "active" else 0.0,
                )
                for m in members
            }
            last_activity = max(
                [_iso_ts(meta.get("updated_at"))]
                + ([_iso_ts(status["posts"]["last_ts"])] if status["posts"]["last_ts"] else [0.0])
                + list(member_last_ts.values())
            )
            silence = now_wall - last_activity
            with self._lock:
                has_pending = bool((self._pending.get(sid) or {}))
            posts = self.board.read_posts(sid, limit=10000)
            workers = [m for m in members if m["role"] == "worker"]
            verifiers = [m for m in members if m["role"] == "verifier"]
            done_senders = {str(p.get("sender") or "") for p in posts if str(p.get("kind") or "") == "done"}
            unverified = (
                _unverified_workers(posts, {v["name"] for v in verifiers}, [w["name"] for w in workers])
                if verifiers
                else []
            )
            structural_deadlock = bool(workers) and all(w["name"] in done_senders for w in workers) and bool(unverified)
            deadlock = not active and not has_pending and (silence > timeout or structural_deadlock)
            all_waiting_quiet = bool(waiting) and len(waiting) == len(members) and silence > timeout
            silent_active = any(now_wall - member_last_ts[m["name"]] > timeout for m in active)
            if not (deadlock or all_waiting_quiet or silent_active):
                continue
            if deadlock:
                why = "no member is active and no wake is pending"
            elif all_waiting_quiet:
                why = f"all members are waiting with unfinished work and the board has been silent for {silence:.0f}s"
            else:
                why = f"an active member has shown no activity for more than {timeout:.0f}s"
            body = (
                f"[stall] Flex Swarm `{sid}`: {why}. "
                f"Open work: {', '.join(m['name'].lstrip('@') + '/' + m['status'] for m in members) or 'none'}. "
                "Coordinate the next step (wake a worker, narrow ownership, or stop the swarm)."
            )
            post = self.post(sid, sender="@monitor", kind="stall", body=body, to=["@coordinator"])
            with self._lock:
                self._stall_seq[sid] = int(post["seq"])
            stalled.append(post)
        return stalled

    def _ensure_monitor(self) -> None:
        with self._lock:
            if self._monitor_thread is not None and self._monitor_thread.is_alive():
                return
            self._monitor_stop.clear()
            thread = threading.Thread(target=self._monitor_loop, name="flex-swarm-monitor", daemon=True)
            self._monitor_thread = thread
            thread.start()

    def _monitor_loop(self) -> None:
        interval = self._monitor_interval
        while not self._monitor_stop.wait(interval if interval is not None else 5.0):
            try:
                with self._lock:
                    has_active = any(
                        sid in self._started
                        and self._safe_status(sid) == "active"
                        for sid in list(self._started)
                    )
                if not has_active:
                    break
                # External harnesses (flex-swarm-mcp, DSH workers) write straight to
                # board.db; route anything new before deciding the swarm is quiet.
                self.poll_external_posts()
                self.check_stalls()
            except Exception:  # pragma: no cover - watchdog must never die loudly
                logger.debug("flex-swarm: monitor loop error", exc_info=True)
        with self._lock:
            self._monitor_thread = None

    def _safe_status(self, swarm_id: str) -> str:
        try:
            return str(self.board.get_swarm(swarm_id)["status"])
        except SwarmBoardError:
            return ""

    def _maybe_stop_monitor(self) -> None:
        with self._lock:
            if any(self._safe_status(sid) == "active" for sid in list(self._started)):
                return
        self._monitor_stop.set()

    def shutdown(self) -> None:
        """Test/teardown helper: cancel timers and stop the monitor thread."""
        self._monitor_stop.set()
        with self._lock:
            for sid in list(self._pending):
                self._cancel_pending_locked(sid)
        thread = self._monitor_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    # ---- plumbing --------------------------------------------------------

    def _remember_routing_origin(self, swarm_id: str, parent_agent: Any) -> None:
        """Capture + persist the live routing origin (in memory, then swarm config).

        The persisted copy survives a gateway restart, so a completion after
        ``/flex swarm resume`` still wakes the same chat instead of an empty session.
        """
        if parent_agent is None:
            return
        routing = _capture_routing_origin(parent_agent)
        if not any(routing.values()):
            return
        with self._lock:
            self._routing_origins[swarm_id] = dict(routing)
        try:
            self.board.update_swarm_config(swarm_id, routing_origin=routing)
        except (SwarmBoardError, OSError):
            logger.debug("flex-swarm: could not persist routing origin for %s", swarm_id, exc_info=True)

    def _routing_for(self, swarm_id: str, meta: Mapping[str, Any]) -> dict[str, str]:
        """Best routing origin for a wake: live capture first, persisted config second."""
        with self._lock:
            routing = dict(self._routing_origins.get(swarm_id) or {})
        if not routing:
            cfg = meta.get("config")
            if isinstance(cfg, Mapping):
                stored = cfg.get("routing_origin")
                if isinstance(stored, Mapping):
                    routing = {str(k): str(v or "") for k, v in stored.items()}
        return routing

    def _bind_parent(self, swarm_id: str) -> None:
        agent = self._parent_agents.get(swarm_id)
        if agent is None:
            agent = _resolve_active_parent_agent()
            if agent is not None:
                self._parent_agents[swarm_id] = agent
        if agent is not None and hasattr(self.adapter, "parent_agent"):
            try:
                self.adapter.parent_agent = agent
            except Exception:  # pragma: no cover
                pass

    def _cancel_pending_locked(self, swarm_id: str) -> None:
        for entry in (self._pending.get(swarm_id) or {}).values():
            timer = entry.get("timer")
            if timer is not None:
                timer.cancel()
        self._pending.pop(swarm_id, None)

    def _broadcast(self, swarm_id: str) -> None:
        if "hermes_cli.plugin_events" not in sys.modules:
            return
        try:
            from hermes_cli.plugin_events import broadcast_plugin_event

            broadcast_plugin_event(PLUGIN_ID, "changed", {"event": "swarm_changed", "swarm_id": swarm_id})
        except Exception:  # pragma: no cover - UI broadcast is best-effort
            pass


_DEFAULT_BROKER: Optional[SwarmBroker] = None
_BROKER_LOCK = threading.Lock()


def get_swarm_broker() -> SwarmBroker:
    global _DEFAULT_BROKER
    with _BROKER_LOCK:
        if _DEFAULT_BROKER is None:
            _DEFAULT_BROKER = SwarmBroker()
        return _DEFAULT_BROKER


def peek_swarm_broker() -> Optional[SwarmBroker]:
    """Return the existing process-wide broker without creating one (hook safety)."""
    with _BROKER_LOCK:
        return _DEFAULT_BROKER


def reset_swarm_broker(broker: Optional[SwarmBroker] = None) -> None:
    """Test helper: swap or clear the process-wide broker singleton."""
    global _DEFAULT_BROKER
    with _BROKER_LOCK:
        old = _DEFAULT_BROKER
        _DEFAULT_BROKER = broker
    if old is not None and old is not broker:
        old.shutdown()
