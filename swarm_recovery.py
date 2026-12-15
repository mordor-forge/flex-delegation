"""Crash/restart recovery and explicit resume for Flex Swarm (Ticket T4).

A gateway restart loses two things that live only in memory: the broker's
``_started``/``_spawned`` sets and the session-scoped ``policy_guard`` jails.
The Shared Board survives in SQLite. This module bridges the two:

* :func:`reconcile_startup` runs at broker/plugin registration, marks members
  left ``active`` by a previous process generation as ``interrupted`` and posts
  one deterministic ``@monitor`` note. It never touches a harness adapter, so a
  restart costs zero tokens.
* :func:`plan_resume` deterministically selects the members an explicit
  ``/swarm resume`` should wake: interrupted members plus waiting members with
  unread mentions. Retired members, coordinators and monitors never qualify.
* :func:`execute_resume` re-provisions each member's ownership jail in this
  process generation and dispatches through ``HarnessAdapter.resume_member``
  (durable ``continue_subagent`` with a clean re-spawn fallback).

Nothing here imports Hermes core; runtime events are emitted through a guarded
module lookup so the module stays usable by external harnesses.
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
import uuid
from typing import Any, Iterable, Mapping, Optional, cast

from .store import PLUGIN_ID, FlexDelegationError
from .swarm_board import SwarmBoardError

# Non-terminal swarms are the only ones startup reconciliation scans.
NON_TERMINAL_SWARM_STATUSES = ("active", "verifying", "paused")
TERMINAL_SWARM_STATUSES = ("done", "stopped")
# These roles are control-plane rows, never spawned children, so resume skips them.
RESUME_EXCLUDED_ROLES = ("coordinator", "monitor")
_POST_RENDER_LIMIT = 40
_BODY_RENDER_LIMIT = 400


def new_process_generation() -> str:
    """Opaque token identifying one gateway/broker process boot."""
    return f"{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _member_policy_name(swarm_id: str, member_name: str) -> str:
    raw = f"swarm-{swarm_id}-{str(member_name or '').lstrip('@')}"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
    return safe[:64] or f"swarm-{swarm_id}"


def _render_posts(posts: Iterable[Mapping[str, Any]]) -> str:
    lines: list[str] = []
    for post in posts:
        body = " ".join(str(post.get("body") or "").split())
        if len(body) > _BODY_RENDER_LIMIT:
            body = body[: _BODY_RENDER_LIMIT - 1].rstrip() + "…"
        targets = ", ".join(post.get("to") or ()) or "-"
        refs = post.get("refs") or {}
        suffix = ""
        if isinstance(refs, Mapping):
            bits = []
            if refs.get("files"):
                bits.append(f"files={refs['files']}")
            if refs.get("diff_stat"):
                bits.append(f"diff_stat={str(refs['diff_stat']).splitlines()[0]}")
            if refs.get("test_cmd"):
                bits.append(f"test_cmd={refs['test_cmd']}")
            suffix = f" [{' ; '.join(bits)}]" if bits else ""
        lines.append(f"[#{post.get('seq')}] {post.get('sender')} → {targets} ({post.get('kind')}): {body}{suffix}")
    return "\n".join(lines)


def _unread_delta(board_store: Any, swarm_id: str, member_name: str) -> list[dict[str, Any]]:
    """Unread posts for one member without advancing its cursor."""
    try:
        return board_store.read_posts(
            swarm_id,
            reader=member_name,
            unread_only=True,
            advance_cursor=False,
            limit=500,
        )
    except SwarmBoardError:
        return []


def _post_mentions(post: Mapping[str, Any], member_name: str) -> bool:
    """True when ``post`` is an unread mention of ``member_name`` worth a wake."""
    if str(post.get("sender") or "") == member_name:
        return False
    targets = post.get("to") or ()
    if member_name in targets:
        return True
    # @all is a privileged broadcast: only coordinator/monitor may wake the team.
    return "@all" in targets and str(post.get("sender") or "") in ("@coordinator", "@monitor")


def _has_unverified_diff_ready(board_store: Any, swarm_id: str) -> bool:
    """True when some worker's latest ``diff_ready`` still lacks a subsequent passing verdict.

    Lazy @verifier policy: without such a slice a resumed review agent has nothing to
    do, so it must stay ``waiting`` at 0 tokens. A failing verdict counts as reviewed
    (the worker owns the next move); only an unreviewed latest diff re-arms the verifier.
    """
    try:
        # Function-local: swarm_broker imports this module at load time, so a module-level
        # import here would be circular. The shared gate logic must never drift.
        from .swarm_broker import _latest_diff_ready_seq, _worker_verdict_passed
    except Exception:  # pragma: no cover - defensive: fail open (resume the verifier)
        return True
    try:
        members = board_store.list_members(swarm_id)
        posts = board_store.read_posts(swarm_id, limit=10000)
    except (SwarmBoardError, OSError, sqlite3.Error):
        return False
    verifier_names = {
        str(m.get("name") or "") for m in members if m.get("role") == "verifier" and m.get("status") != "retired"
    }
    if not verifier_names:
        return False
    for member in members:
        if member.get("role") != "worker" or member.get("status") == "retired":
            continue
        name = str(member.get("name") or "")
        if _latest_diff_ready_seq(posts, name) > 0 and not _worker_verdict_passed(posts, verifier_names, name):
            return True
    return False


def reconcile_startup(
    board_store: Any,
    current_generation: str,
    post_notice: bool = True,
) -> dict[str, Any]:
    """Mark stale ``active`` members ``interrupted``; never spawns or wakes.

    Returns ``{"reconciled_swarms": [swarm_id, ...], "interrupted_members":
    {swarm_id: ["@name", ...]}}``. A second call on the same generation is a
    no-op (no rows change, no duplicate notice), which makes boot retries safe.
    Members whose ``owner_generation`` PID is still alive on this host are skipped
    (another long-lived process owns them); only a gateway process should call
    this at all (``register()`` gates it), so a CLI load can never interrupt a
    live gateway's work.
    """
    generation = str(current_generation or "").strip()
    reconciled: list[str] = []
    interrupted: dict[str, list[str]] = {}
    for entry in board_store.list_swarms():
        swarm_id = str(entry.get("swarm_id") or "").strip()
        if not swarm_id:
            continue
        try:
            swarm = board_store.get_swarm(swarm_id)
        except (SwarmBoardError, OSError, sqlite3.Error):
            continue
        if str(swarm.get("status") or "") not in NON_TERMINAL_SWARM_STATUSES:
            continue
        try:
            names = board_store.interrupt_stale_members(swarm_id, generation)
        except (SwarmBoardError, OSError, sqlite3.Error):
            continue
        if not names:
            continue
        interrupted[swarm_id] = names
        reconciled.append(swarm_id)
        if post_notice:
            members_text = ", ".join(f"`{name}`" for name in names)
            body = (
                f"[restart] Gateway process restarted; {len(names)} member(s) left active by a previous "
                f"process were marked interrupted: {members_text}. No member was auto-resumed (zero "
                f"boot-time token spend). Run `/swarm resume {swarm_id}` or "
                f"`flex_swarm(action=\"resume\", swarm_id=\"{swarm_id}\")` to resume unfinished work."
            )
            try:
                board_store.post(
                    swarm_id,
                    sender="@monitor",
                    kind="update",
                    body=body,
                    to=["@coordinator"],
                )
            except (SwarmBoardError, OSError, sqlite3.Error):
                pass
    return {"reconciled_swarms": reconciled, "interrupted_members": interrupted}


def plan_resume(board_store: Any, swarm_id: str) -> dict[str, Any]:
    """Deterministic, read-only resume plan for one swarm.

    Members are ordered interrupted-first, then waiting-with-unread, each group
    sorted by name. Every resumable row carries its full unread delta (cursor
    untouched) plus the seqs that are actual mentions of it.
    """
    swarm = board_store.get_swarm(swarm_id)
    resumable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    verifier_needed: Optional[bool] = None
    for member in board_store.list_members(swarm_id):
        name = str(member.get("name") or "")
        role = str(member.get("role") or "worker")
        status = str(member.get("status") or "")
        if role in RESUME_EXCLUDED_ROLES:
            continue
        if status == "retired":
            skipped.append({"name": name, "role": role, "status": status, "reason": "retired"})
            continue
        if role == "verifier" and status in ("interrupted", "waiting"):
            # Lazy verifier: resuming a reviewer before any worker has an unverified
            # diff_ready burns tokens on an empty review. Keep it waiting at 0 tokens
            # until a diff actually needs review (the broker wakes it on demand).
            if verifier_needed is None:
                verifier_needed = _has_unverified_diff_ready(board_store, swarm_id)
            if not verifier_needed:
                skipped.append(
                    {
                        "name": name,
                        "role": role,
                        "status": status,
                        "reason": "no unverified diff_ready (lazy verifier stays waiting)",
                    }
                )
                continue
        delta = _unread_delta(board_store, swarm_id, name)
        mentions = [int(post["seq"]) for post in delta if _post_mentions(post, name)]
        if status == "interrupted":
            resumable.append(
                {
                    "name": name,
                    "role": role,
                    "status": status,
                    "reason": "interrupted",
                    "subagent_id": str(member.get("subagent_id") or ""),
                    "last_read_seq": int(member.get("last_read_seq") or 0),
                    "delta_posts": delta,
                    "unread_mentions": mentions,
                }
            )
        elif status == "waiting" and role == "verifier" and verifier_needed:
            # The reviewer is idle but a worker's latest diff is still unreviewed:
            # resume it even without an unread mention (it may have read the diff
            # before exiting without posting a verdict).
            resumable.append(
                {
                    "name": name,
                    "role": role,
                    "status": status,
                    "reason": "unverified_diff_ready",
                    "subagent_id": str(member.get("subagent_id") or ""),
                    "last_read_seq": int(member.get("last_read_seq") or 0),
                    "delta_posts": delta,
                    "unread_mentions": mentions,
                }
            )
        elif status == "waiting" and mentions:
            resumable.append(
                {
                    "name": name,
                    "role": role,
                    "status": status,
                    "reason": "unread_mentions",
                    "subagent_id": str(member.get("subagent_id") or ""),
                    "last_read_seq": int(member.get("last_read_seq") or 0),
                    "delta_posts": delta,
                    "unread_mentions": mentions,
                }
            )
        elif status == "waiting":
            skipped.append(
                {
                    "name": name,
                    "role": role,
                    "status": status,
                    "reason": "waiting without unread mentions",
                }
            )
        else:
            skipped.append({"name": name, "role": role, "status": status, "reason": status or "unknown"})
    resumable.sort(key=lambda row: (0 if row["status"] == "interrupted" else 1, row["name"]))
    return {
        "swarm_id": swarm_id,
        "swarm_status": str(swarm.get("status") or ""),
        "members": resumable,
        "skipped": skipped,
    }


def _resume_prompt(
    board_store: Any,
    swarm: Mapping[str, Any],
    member: Mapping[str, Any],
    delta_posts: list[dict[str, Any]],
    reason: str,
) -> str:
    """The re-spawn/continue brief: original assignment + board context + delta."""
    swarm_id = str(swarm["swarm_id"])
    name = str(member["name"])
    role = str(member.get("role") or "worker")
    owns = ", ".join(f"`{path}`" for path in (member.get("owns") or ())) or "(none declared — coordinate before editing)"
    try:
        last_seq = int(board_store.board_status(swarm_id)["posts"]["last_seq"])
        recent = board_store.read_posts(swarm_id, since_seq=max(0, last_seq - 20), advance_cursor=False, limit=_POST_RENDER_LIMIT)
    except (SwarmBoardError, OSError, sqlite3.Error):
        recent = []
    if role == "verifier":
        duties = (
            "You are read-and-test-only: never edit files. Inspect the workers' scoped diffs in "
            "diff_ready posts, run the project's tests (pytest / npm test / git diff / git status), "
            "and post kind=\"verdict\" to the owning worker and @coordinator with refs "
            "{\"pass\": true|false, \"exit_code\": <n>, \"test_cmd\": \"...\"}. Workers are blocked from "
            "kind=\"done\" until an approving verdict covers their LATEST diff_ready."
        )
    else:
        duties = (
            "Read any file in the repo. Write only inside your owned paths; sibling ownership is "
            "enforced by a hard policy jail. When your change is ready, post kind=\"diff_ready\" "
            "mentioning @verifier with a short summary (the broker stamps your scoped git diff). "
            "Do NOT post kind=\"done\" until @verifier approves your LATEST diff_ready with a "
            "kind=\"verdict\" refs {\"pass\": true} post; a stale approval of an older diff does not count. "
            "If you need a human decision or permission, post kind=\"needs_input\" mentioning @coordinator "
            "with the exact question, then wait for the relayed answer."
        )
    return (
        f"You are {name} ({role}) on Flex Swarm `{swarm_id}`, explicitly resumed because {reason}.\n"
        f"Team goal: {swarm.get('goal') or '(none)'}\n"
        f"Your ownership (the ONLY paths you may edit): {owns}\n"
        f"Target route: `{member.get('target') or '(inherited)'}`\n"
        f"Original member brief: {str(member.get('brief') or '(none)')}\n\n"
        f"Recent board summary:\n{_render_posts(recent) or '(board is empty)'}\n\n"
        f"Unread board delta ({len(delta_posts)} post(s)):\n{_render_posts(delta_posts) or '(no unread posts)'}\n\n"
        f"{duties}\n"
        "Continue from where you stopped; do not redo finished work. Read the full board with "
        f"flex_swarm_board(action=\"read\", swarm_id=\"{swarm_id}\", reader=\"{name}\", unread_only=True). "
        "Exit after posting; the broker wakes you only when another member mentions you."
    )


def _ensure_member_policy(adapter: Any, swarm: Mapping[str, Any], member: Mapping[str, Any], policy_name: str) -> None:
    """Re-provision the member's ownership/verifier jail in this process generation."""
    ensure = getattr(adapter, "ensure_member_policy", None)
    if callable(ensure):
        ensure(swarm, member, policy_name)
        return
    provision = getattr(adapter, "provision_member_policy", None)
    if callable(provision):
        provision(swarm, member, policy_name)


def _broadcast_resumed(swarm_id: str) -> None:
    # Module lookup (not an import statement) keeps swarm_*.py free of Hermes core imports,
    # matching the standalone-harness boundary the board/broker already preserve.
    events_mod = sys.modules.get("hermes_cli.plugin_events")
    if events_mod is None:
        return
    broadcast = getattr(events_mod, "broadcast_plugin_event", None)
    if not callable(broadcast):
        return
    try:
        broadcast(PLUGIN_ID, "changed", {"event": "swarm_resumed", "swarm_id": swarm_id})
    except Exception:  # pragma: no cover - Desktop broadcast is best-effort
        pass


def _activate_member(broker: Any, swarm_id: str, member_name: str, subagent_id: str) -> dict[str, Any]:
    activate = getattr(broker, "_activate_member", None)
    if callable(activate):
        return cast(dict[str, Any], activate(swarm_id, member_name, subagent_id=subagent_id))
    member = broker.board.update_member(
        swarm_id,
        member_name,
        status="active",
        subagent_id=subagent_id,
        owner_generation=broker.generation,
    )
    with broker._lock:
        broker._spawned.setdefault(swarm_id, set()).add(member["name"])
    return member


def _forget_pending_wake(broker: Any, swarm_id: str, member_name: str) -> None:
    forget = getattr(broker, "_forget_pending", None)
    if callable(forget):
        forget(swarm_id, member_name)


def execute_resume(broker: Any, swarm_id: str, *, allow_terminal: bool = False) -> dict[str, Any]:
    """Explicitly resume a swarm after a restart (or after a pause).

    Re-provisions every resumed member's policy jail, dispatches through the
    adapter's ``resume_member`` (durable continue, then clean re-spawn), marks
    the members active under this broker's generation, restarts the watchdog and
    emits one ``swarm_resumed`` plugin event. Terminal swarms are refused unless
    ``allow_terminal=True``, which still resumes nothing.
    """
    board = broker.board
    swarm = board.get_swarm(swarm_id)
    status = str(swarm.get("status") or "")
    plan = plan_resume(board, swarm_id)

    if status in TERMINAL_SWARM_STATUSES:
        if not allow_terminal:
            raise FlexDelegationError(
                f"Swarm {swarm_id!r} is {status}; completed or stopped swarms cannot be resumed "
                "(pass allow_terminal=True for an inspection-only summary)."
            )
        return {
            "swarm_id": swarm_id,
            "status": status,
            "resumed": [],
            "skipped": plan["skipped"],
            "mode_by_member": {},
        }

    # A direct resume before startup reconciliation must still treat rows owned
    # by a dead process as interrupted, never as live work.
    try:
        board.interrupt_stale_members(swarm_id, str(getattr(broker, "generation", "") or ""))
    except (SwarmBoardError, OSError, sqlite3.Error):
        pass
    if status == "paused":
        board.set_swarm_status(swarm_id, "active")
        swarm = board.get_swarm(swarm_id)
    plan = plan_resume(board, swarm_id)

    # Lazy verifier: a verifier skipped because no diff is waiting for review must not
    # stay `interrupted` (which reads as unfinished work); park it at 0-token `waiting`
    # so the first diff_ready/@mention spawns it on demand. Never touch a live member.
    for row in plan["skipped"]:
        if (
            str(row.get("role") or "") == "verifier"
            and "no unverified diff_ready" in str(row.get("reason") or "")
            and str(row.get("status") or "") in ("interrupted", "waiting")
        ):
            try:
                board.update_member(swarm_id, str(row["name"]), status="waiting")
            except (SwarmBoardError, OSError, sqlite3.Error):
                pass

    mark_started = getattr(broker, "_mark_started", None)
    if callable(mark_started):
        mark_started(swarm_id)
    else:  # pragma: no cover - SwarmBroker always provides this
        with broker._lock:
            broker._started.add(swarm_id)
    bind_parent = getattr(broker, "_bind_parent", None)
    if callable(bind_parent):
        bind_parent(swarm_id)

    resumed: list[str] = []
    skipped: list[dict[str, Any]] = list(plan["skipped"])
    mode_by_member: dict[str, str] = {}
    for row in plan["members"]:
        member_name = str(row["name"])
        try:
            member = board.get_member(swarm_id, member_name)
        except SwarmBoardError:
            skipped.append({"name": member_name, "role": row.get("role", ""), "status": row.get("status", ""), "reason": "missing"})
            continue
        policy_name = _member_policy_name(swarm_id, member_name)
        # A member must never run without its write jail: provision first, dispatch second.
        try:
            _ensure_member_policy(broker.adapter, swarm, member, policy_name)
        except Exception as exc:
            skipped.append(
                {
                    "name": member_name,
                    "role": member.get("role", ""),
                    "status": member.get("status", ""),
                    "reason": f"policy provisioning failed: {type(exc).__name__}: {exc}",
                }
            )
            continue
        reason = (
            "the gateway restarted and its previous process left it interrupted"
            if row["status"] == "interrupted"
            else (
                "a worker's latest diff_ready still needs review"
                if row.get("reason") == "unverified_diff_ready"
                else "it has unread board mentions"
            )
        )
        prompt = _resume_prompt(board, swarm, member, row["delta_posts"], reason)
        try:
            result = broker.adapter.resume_member(swarm, member, row["delta_posts"], prompt)
        except Exception as exc:
            broker._last_error[swarm_id] = f"resume {member_name}: {type(exc).__name__}: {exc}"
            skipped.append(
                {
                    "name": member_name,
                    "role": member.get("role", ""),
                    "status": member.get("status", ""),
                    "reason": f"resume failed: {type(exc).__name__}: {exc}",
                }
            )
            continue
        result = result if isinstance(result, Mapping) else {}
        result_status = str(result.get("status") or "dispatched")
        if result_status in ("error", "unavailable", "rejected", "failed"):
            error = str(result.get("error") or result_status)
            broker._last_error[swarm_id] = f"resume {member_name}: {error}"
            skipped.append(
                {
                    "name": member_name,
                    "role": member.get("role", ""),
                    "status": member.get("status", ""),
                    "reason": f"resume {result_status}: {error}",
                }
            )
            continue
        mode = str(result.get("mode") or ("continue" if member.get("subagent_id") else "respawn"))
        subagent_id = str(result.get("subagent_id") or member.get("subagent_id") or "")
        _activate_member(broker, swarm_id, member_name, subagent_id)
        _forget_pending_wake(broker, swarm_id, member_name)
        resumed.append(member_name)
        mode_by_member[member_name] = mode

    ensure_monitor = getattr(broker, "_ensure_monitor", None)
    if callable(ensure_monitor):
        ensure_monitor()
    _broadcast_resumed(swarm_id)
    # Keep the existing Desktop refresh signal as well; swarm_resumed adds the
    # explicit "this was a resume" marker (Resume button/board refresh).
    notify_changed = getattr(broker, "_broadcast", None)
    if callable(notify_changed):
        notify_changed(swarm_id)
    return {
        "swarm_id": swarm_id,
        "status": str(board.get_swarm(swarm_id).get("status") or ""),
        "resumed": resumed,
        "skipped": skipped,
        "mode_by_member": mode_by_member,
    }
