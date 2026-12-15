"""`/flex` slash command: inspect and modify hybrid delegation routes/defaults in-flight."""
from __future__ import annotations

import shlex
from typing import Any, Callable

from . import policy_guard
from .store import BACKEND_NAME, FlexDelegationError, current_session_id, get_store
from .swarm_broker import get_swarm_broker

USAGE = (
    "Usage:\n"
    "  /flex [status]                                   Show active backend, default target, routes, profiles, aliases\n"
    "  /flex use <target> [--persist]                   Set default target (session-only unless --persist)\n"
    "  /flex add <name> <provider>/<model> [--effort E] [--policy P] [--cost free|paid] [--persist]\n"
    "  /flex add-profile <name> <profile> [--policy P] [--persist]\n"
    "  /flex rm <name> [--persist]                      Remove a route\n"
    "  /flex policies                                   List tool policies\n"
    "  /flex reset                                      Clear session overrides\n"
    "  /flex enable [--now]                             Switch delegation.backend to 'flex'\n"
    "  /flex import                                     Import routes/default from advanced-delegation config\n"
    "  /flex seed [--overwrite]                         Install benchmark-backed role presets into routes.json\n"
    "  /flex wave [list|status <id>|verify <id>]        Inspect or verify DuoDiscover Wave campaigns\n"
    "  /flex swarm <subcommand>                         Control Flex Swarms (list|status|board|steer|post|pause|resume|stop|integrate|gc)"
)

SWARM_USAGE = (
    "Usage (zero-LLM control via /flex swarm; launch a new team in chat with `/swarm <task>`):\n"
    "  /flex swarm list                                 List active and historical swarms\n"
    "  /flex swarm status <id>                          Swarm metadata, members, posts, broker guardrails\n"
    "  /flex swarm board <id> [--limit N]               Read the public Shared Board feed\n"
    "  /flex swarm steer <id> @member <message>         Private off-board course correction (never posted)\n"
    "  /flex swarm post <id> @target <message>          Post a public update as @user\n"
    "  /flex swarm pause <id> | resume <id> | stop <id> Pause, resume, or stop a swarm\n"
    "  /flex swarm integrate <id> [--base-ref REF]      Merge worker branches into local swarm/<id> (no push)\n"
    "  /flex swarm gc [--apply] [--force] [--root PATH] Preview/remove finished swarm & wave worktrees"
)


def _format_swarm_list(swarms: list[dict[str, Any]]) -> str:
    if not swarms:
        return "No Flex Swarms yet. Launch one with `/swarm <task>` (or `/skill flex-delegation:swarm <task>`)."
    lines = ["Flex Swarms:"]
    for s in swarms:
        lines.append(
            f"  - `{s['swarm_id']}` ({s['status']}, {s.get('workspace_mode', 'shared')}, "
            f"members {s.get('member_count', 0)}, posts {s.get('post_count', 0)}): {s.get('goal') or s.get('name') or ''}"
        )
    return "\n".join(lines)


def _format_swarm_status(status: dict[str, Any]) -> str:
    swarm = status["swarm"]
    broker = status.get("broker") or {}
    lines = [
        f"Swarm `{swarm['swarm_id']}` — {swarm['status']} | workspace {swarm['workspace_mode']} | repo `{swarm['repo_path']}`",
        f"Goal: {swarm.get('goal') or '(none)'}",
        f"Posts: {status['posts']['count']} (last seq {status['posts']['last_seq']}) | "
        f"active workers: {broker.get('active_workers', 0)}/{broker.get('config', {}).get('max_active_workers', '?')} | "
        f"coordinator wakes: {broker.get('coordinator_wakes', 0)}",
    ]
    if broker.get("pending_wakes"):
        lines.append("Pending wakes: " + ", ".join(f"{k}={v}" for k, v in sorted(broker["pending_wakes"].items())))
    if broker.get("last_error"):
        lines.append(f"Last error: {broker['last_error']}")
    integration = (swarm.get("config") or {}).get("integration") or {}
    if integration.get("branch"):
        lines.append(
            f"Integration: `{integration['branch']}` @ {str(integration.get('commit') or '')[:10]} | "
            f"cleaned {len(integration.get('cleaned_worktrees') or [])} worktree(s)"
        )
    lines.append("Members:")
    for m in status["members"]:
        owns = ", ".join(m.get("owns") or ()) or "—"
        bits = [f"{m.get('role')}/{m.get('status')}", f"target `{m.get('target') or '(parent)'}`", f"owns {owns}"]
        if m.get("worktree_path"):
            bits.append(f"worktree `{m['worktree_path']}` on `{m.get('branch') or '?'}`")
        if m.get("fix_rounds"):
            bits.append(f"fix_rounds {m['fix_rounds']}")
        lines.append(f"  - `{m['name']}` ({', '.join(bits)})")
    return "\n".join(lines)


def _format_swarm_board(posts: list[dict[str, Any]], swarm_id: str) -> str:
    if not posts:
        return f"Swarm `{swarm_id}` board is empty."
    lines = [f"Swarm `{swarm_id}` board ({len(posts)} post(s)):"]
    for p in posts:
        body = " ".join(str(p.get("body") or "").split())
        if len(body) > 300:
            body = body[:300].rstrip() + "…"
        refs = p.get("refs") or {}
        suffix = ""
        if refs.get("diff_stat"):
            suffix += f"\n      diff: {str(refs['diff_stat']).splitlines()[0]}"
        if refs.get("test_cmd"):
            suffix += f" | test: {refs['test_cmd']}"
        lines.append(
            f"  #{p['seq']} {p['sender']} → {', '.join(p.get('to') or ()) or '—'} "
            f"[{p['kind']}]: {body}{suffix}"
        )
    return "\n".join(lines)


def _format_bytes(count: Any) -> str:
    try:
        value = float(count or 0)
    except (TypeError, ValueError):
        value = 0.0
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024.0 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TiB"


def _format_swarm_gc(result: dict[str, Any]) -> str:
    dry_run = bool(result.get("dry_run", True))
    lines = [
        f"Worktree gc ({'dry run — nothing deleted' if dry_run else 'apply'}; "
        f"root `{result.get('worktrees_root', '')}`):"
    ]
    if dry_run:
        lines.append(
            f"Reclaimable: {_format_bytes(result.get('reclaimable_bytes'))} across "
            f"{len(result.get('candidates') or [])} worktree(s); skipped {len(result.get('skipped') or [])}."
        )
        for entry in result.get("candidates") or []:
            lines.append(
                f"  - [remove] `{entry.get('path')}` ({_format_bytes(entry.get('size_bytes'))}, branch `{entry.get('branch') or '?'}`)"
            )
    else:
        lines.append(
            f"Removed {len(result.get('removed') or [])} worktree(s), reclaimed "
            f"{_format_bytes(result.get('reclaimed_bytes'))}; skipped {len(result.get('skipped') or [])}."
        )
        for entry in result.get("removed") or []:
            lines.append(
                f"  - [removed] `{entry.get('path')}` ({_format_bytes(entry.get('size_bytes'))}, branch `{entry.get('branch') or '?'}`)"
            )
    for entry in result.get("skipped") or []:
        lines.append(
            f"  - [skip:{entry.get('reason')}] `{entry.get('path')}` ({_format_bytes(entry.get('size_bytes'))})"
        )
    return "\n".join(lines)


def _format_swarm_integration(result: dict[str, Any], swarm_id: str) -> str:
    if result.get("conflict"):
        files = ", ".join(str(f) for f in (result.get("conflicting_files") or ())) or "(unknown files)"
        merged = len(result.get("merged") or [])
        return (
            f"Integration conflict on swarm `{swarm_id}` while merging "
            f"`{result.get('conflicting_branch')}` ({result.get('conflicting_member')}).\n"
            f"Conflicting files: {files}\n"
            f"Merge aborted cleanly; {merged} earlier merge(s) stay on local "
            f"`{result.get('integration_branch')}`. Repo, worker branches, and worktrees are intact; "
            "nothing was pushed. Resolve the overlap and re-run `/swarm integrate`."
        )
    if not result.get("ok"):
        return (
            f"Integration failed on swarm `{swarm_id}` at `{result.get('conflicting_branch')}`: "
            f"{result.get('error')}. The repo and worker branches are intact; nothing was pushed."
        )
    merged = ", ".join(
        f"`{m.get('branch')}` (@{str(m.get('member') or '').lstrip('@')} @ {str(m.get('commit') or '')[:10]})"
        for m in (result.get("merged") or [])
    ) or "(nothing to merge)"
    cleaned = result.get("cleaned_worktrees") or []
    return (
        f"Integrated {len(result.get('merged') or [])} branch(es) into local "
        f"`{result.get('integration_branch')}` at {str(result.get('integration_commit') or '')[:10]}.\n"
        f"Merged: {merged}\n"
        f"Cleaned {len(cleaned)} merged worktree(s). Nothing was pushed and `main` was not modified; "
        "push or open a PR explicitly when ready."
    )


def _format_swarm_resume(summary: dict[str, Any]) -> str:
    swarm_id = str(summary.get("swarm_id") or "")
    status = str(summary.get("status") or "")
    resumed = list(summary.get("resumed") or [])
    modes = dict(summary.get("mode_by_member") or {})
    skipped = list(summary.get("skipped") or [])
    lines = [f"Swarm `{swarm_id}` resumed ({status})."]
    if resumed:
        detail = ", ".join(
            f"`{name}`" + (f" ({modes[name]})" if name in modes else "")
            for name in resumed
        )
        lines.append(f"Resumed: {detail}.")
    else:
        lines.append("Resumed: none.")
    if skipped:
        detail = ", ".join(
            f"`{row.get('name')}` ({row.get('reason')})"
            for row in skipped
            if isinstance(row, dict)
        )
        if detail:
            lines.append(f"Skipped: {detail}.")
    return "\n".join(lines)


def handle_swarm(raw_args: str = "", *, session_key: str = "", api: Any = None) -> str:
    text = (raw_args or "").strip()
    if not text or text.lower() in ("help", "-h", "--help"):
        return SWARM_USAGE
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        return f"swarm: could not parse arguments ({exc}).\n{SWARM_USAGE}"

    sub = tokens[0].lower()
    rest = tokens[1:]
    broker = get_swarm_broker()

    try:
        if sub in ("list", "ls"):
            return _format_swarm_list(broker.list_swarms())

        if sub == "status":
            if not rest:
                raise FlexDelegationError("Usage: /swarm status <swarm_id>")
            return _format_swarm_status(broker.get_status(rest[0]))

        if sub == "board":
            if not rest:
                raise FlexDelegationError("Usage: /swarm board <swarm_id> [--limit N]")
            swarm_id = rest[0]
            limit = 50
            i = 1
            while i < len(rest):
                if rest[i] == "--limit":
                    if i + 1 >= len(rest):
                        raise FlexDelegationError("Missing value after --limit.")
                    try:
                        limit = max(1, min(1000, int(rest[i + 1])))
                    except ValueError as exc:
                        raise FlexDelegationError("--limit must be an integer.") from exc
                    i += 2
                else:
                    raise FlexDelegationError(f"Unknown option {rest[i]!r}. Usage: /swarm board <id> [--limit N]")
            posts = broker.board.read_posts(swarm_id, since_seq=0, advance_cursor=False, limit=limit)
            return _format_swarm_board(posts, swarm_id)

        if sub == "steer":
            if len(rest) < 3:
                raise FlexDelegationError("Usage: /swarm steer <swarm_id> @member <message>")
            swarm_id, member, message = rest[0], rest[1], " ".join(rest[2:])
            result = broker.steer_member(swarm_id, member, message)
            if result.get("delivered"):
                return f"Private steer delivered to `{member}` in swarm `{swarm_id}` (mode={result.get('mode')}); nothing was posted to the board."
            return f"Could not deliver steer to `{member}` (mode={result.get('mode')}): {result.get('error') or 'unavailable'}"

        if sub == "post":
            if len(rest) < 3:
                raise FlexDelegationError("Usage: /swarm post <swarm_id> @target <message>")
            swarm_id, target, message = rest[0], rest[1], " ".join(rest[2:])
            post = broker.post(swarm_id, sender="@user", kind="update", body=message, to=[target])
            return f"Posted #{post['seq']} to swarm `{swarm_id}` as @user → {target}."

        if sub == "pause":
            if not rest:
                raise FlexDelegationError("Usage: /swarm pause <swarm_id>")
            meta = broker.pause_swarm(rest[0])
            return f"Swarm `{rest[0]}` paused ({meta['status']}). Active members keep running; wakes are held."

        if sub == "resume":
            if not rest:
                raise FlexDelegationError("Usage: /swarm resume <swarm_id>")
            return _format_swarm_resume(broker.resume_swarm(rest[0]))

        if sub == "stop":
            if not rest:
                raise FlexDelegationError("Usage: /swarm stop <swarm_id>")
            meta = broker.stop_swarm(rest[0], reason="stopped via /swarm")
            return f"Swarm `{rest[0]}` stopped ({meta['status']}); active members retired."

        if sub == "integrate":
            if not rest:
                raise FlexDelegationError("Usage: /swarm integrate <swarm_id> [--base-ref REF]")
            swarm_id = rest[0]
            base_ref = "HEAD"
            i = 1
            while i < len(rest):
                if rest[i] == "--base-ref":
                    if i + 1 >= len(rest):
                        raise FlexDelegationError("Missing value after --base-ref.")
                    base_ref = rest[i + 1]
                    i += 2
                else:
                    raise FlexDelegationError(
                        f"Unknown option {rest[i]!r}. Usage: /swarm integrate <swarm_id> [--base-ref REF]"
                    )
            return _format_swarm_integration(broker.integrate_swarm(swarm_id, base_ref=base_ref), swarm_id)

        if sub == "gc":
            apply_now = False
            force_now = False
            root = None
            i = 0
            while i < len(rest):
                token = rest[i]
                if token == "--apply":
                    apply_now = True
                    i += 1
                elif token == "--force":
                    force_now = True
                    i += 1
                elif token == "--root":
                    if i + 1 >= len(rest):
                        raise FlexDelegationError("Missing value after --root.")
                    root = rest[i + 1]
                    i += 2
                else:
                    raise FlexDelegationError(
                        f"Unknown option {token!r}. Usage: /swarm gc [--apply] [--force] [--root PATH]"
                    )
            return _format_swarm_gc(
                broker.gc_worktrees(apply=apply_now, force=force_now, worktrees_root=root)
            )

        # Unknown subcommand: `/flex swarm` is zero-LLM control only; launching a task uses the skill.
        return (
            f"Unknown `/flex swarm` subcommand {tokens[0]!r}. "
            "To launch a swarm with the LLM coordinator, run `/swarm <task>` "
            "(or `/skill flex-delegation:swarm <task>`).\n\n"
            f"{SWARM_USAGE}"
        )
    except (FlexDelegationError, ValueError, PermissionError) as exc:
        return f"swarm: {exc}"


def make_handler(ctx) -> Callable[..., str]:
    def flex_command(raw_args: str = "", session_key: str = "", **_: Any) -> str:
        sid = (session_key or "").strip() or current_session_id()
        return handle(raw_args, session_key=sid, api=getattr(ctx, "delegation_backends", None))

    return flex_command


def _format_status(snap: dict[str, Any]) -> str:
    lines = [
        f"Flex Delegation — backend: `{snap['backend']}` | default: `{snap['default_target'] or '(parent)'}`"
        + (f" (session overrides: {snap['session_override_count']})" if snap["session_override_count"] else ""),
        f"Direct `<provider>/<model>` catalog targets: {'enabled' if snap['allow_direct_catalog'] else 'disabled'}",
    ]
    routes = snap.get("routes") or {}
    if routes:
        lines.append("\nRoutes:")
        for name, r in sorted(routes.items()):
            spec = f"profile:{r['profile']}" if r.get("kind") == "profile" else f"{r.get('provider')}/{r.get('model')}"
            bits = [spec]
            if r.get("reasoning_effort"):
                bits.append(f"effort={r['reasoning_effort']}")
            if r.get("default_policy") and r["default_policy"] != "full":
                bits.append(f"policy={r['default_policy']}")
            if r.get("cost_tier") and r["cost_tier"] != "unknown":
                bits.append(r["cost_tier"])
            bits.append(r.get("scope", "persistent"))
            lines.append(f"  - `{name}` ({', '.join(bits)})" + (f" — {r['description']}" if r.get("description") else ""))
    profiles = snap.get("profiles") or {}
    if profiles:
        lines.append("\nProfiles: " + ", ".join(f"`{p}`" for p in sorted(profiles)))
    aliases = snap.get("model_aliases") or {}
    if aliases:
        lines.append("Aliases: " + ", ".join(f"`{a}` ({aliases[a]['model']})" for a in sorted(aliases)))
    if snap["backend"] != BACKEND_NAME:
        lines.append(f"\nNote: active backend is `{snap['backend']}`. Run `/flex enable --now` (or `/flex enable` for next session).")
    return "\n".join(lines)


def _extract_flags(tokens: list[str]) -> tuple[list[str], dict[str, Any]]:
    pos: list[str] = []
    flags: dict[str, Any] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--persist", "--now", "--overwrite"):
            flags[tok[2:]] = True
            i += 1
        elif tok in ("--effort", "--policy", "--cost", "--desc", "--description"):
            if i + 1 >= len(tokens):
                raise FlexDelegationError(f"Missing value after {tok}.")
            key = "description" if tok == "--desc" else tok[2:]
            flags[key] = tokens[i + 1]
            i += 2
        elif tok.startswith("--"):
            raise FlexDelegationError(f"Unknown option {tok!r}.")
        else:
            pos.append(tok)
            i += 1
    return pos, flags


def handle(raw_args: str = "", *, session_key: str = "", api: Any = None) -> str:
    store = get_store()
    text = (raw_args or "").strip()
    if not text or text.lower() in ("status", "list", "ls"):
        return _format_status(store.snapshot(session_id=session_key))
    if text.lower() in ("help", "-h", "--help"):
        return USAGE

    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        return f"flex: could not parse arguments ({exc}).\n{USAGE}"

    cmd = tokens[0].lower()
    rest = tokens[1:]

    if cmd == "swarm":
        remainder = text[len(tokens[0]):].strip()
        return handle_swarm(remainder, session_key=session_key)

    try:
        pos, flags = _extract_flags(rest)
        scope = "persistent" if flags.get("persist") else "session"

        if cmd == "use":
            if not pos:
                raise FlexDelegationError("Usage: /flex use <target> [--persist]")
            chosen = store.set_default_target(pos[0], scope=scope, session_id=session_key)
            policy_guard._broadcast_changed({"event": "default_changed"})
            return f"Default delegation target set to `{chosen}` ({scope}; applies immediately, zero cache break)."

        if cmd == "add":
            if len(pos) < 2 or "/" not in pos[1]:
                raise FlexDelegationError("Usage: /flex add <name> <provider>/<model> [--effort E] [--policy P] [--cost free|paid] [--persist]")
            name = pos[0]
            prov_part, model_part = pos[1].split("/", 1)
            provider = prov_part if prov_part.startswith("custom:") else f"custom:{prov_part}"
            # Keep builtin provider names if not in custom config providers.
            cat_providers = store.catalog().get("providers") or {}
            if prov_part in cat_providers:
                provider = cat_providers[prov_part]["canonical_provider"]
            elif prov_part.startswith("custom:") and prov_part[7:] in cat_providers:
                provider = cat_providers[prov_part[7:]]["canonical_provider"]
            else:
                provider = prov_part
            entry = store.define_route(
                name,
                {
                    "kind": "model",
                    "provider": provider,
                    "model": model_part,
                    "reasoning_effort": flags.get("effort", ""),
                    "default_policy": flags.get("policy", "full"),
                    "cost_tier": flags.get("cost", ""),
                    "description": flags.get("description", ""),
                },
                scope=scope,
                session_id=session_key,
            )
            policy_guard._broadcast_changed({"event": "route_defined", "name": name})
            return f"Defined route `{name}` -> `{entry['provider']}/{entry['model']}` ({scope}, policy={entry['default_policy']})."

        if cmd == "add-profile":
            if len(pos) < 2:
                raise FlexDelegationError("Usage: /flex add-profile <name> <profile> [--policy P] [--persist]")
            name, profile = pos[0], pos[1]
            entry = store.define_route(
                name,
                {
                    "kind": "profile",
                    "profile": profile,
                    "default_policy": flags.get("policy", "full"),
                    "description": flags.get("description", ""),
                },
                scope=scope,
                session_id=session_key,
            )
            policy_guard._broadcast_changed({"event": "route_defined", "name": name})
            return f"Defined profile route `{name}` -> `profile:{entry['profile']}` ({scope})."

        if cmd in ("rm", "del", "delete", "remove"):
            if not pos:
                raise FlexDelegationError("Usage: /flex rm <name> [--persist]")
            removed = store.delete_route(pos[0], scope="persistent" if flags.get("persist") else "auto", session_id=session_key)
            if not removed:
                return f"No route named `{pos[0]}` found."
            policy_guard._broadcast_changed({"event": "route_deleted", "name": pos[0]})
            return f"Removed route `{pos[0]}`."

        if cmd == "policies":
            policies = store.all_policies(session_id=session_key)
            lines = ["Tool policies:"]
            for pname, p in sorted(policies.items()):
                lines.append(f"  - `{pname}` ({p['mode']}, {p.get('scope', 'builtin')}): {p.get('description') or ''}")
            return "\n".join(lines)

        if cmd == "reset":
            cleared = store.clear_session(session_key)
            policy_guard._broadcast_changed({"event": "session_reset"})
            return "Cleared session overrides." if cleared else "No session overrides were set."

        if cmd == "import":
            res = store.import_from_advanced()
            policy_guard._broadcast_changed({"event": "imported"})
            return (
                f"Imported {len(res['imported_routes'])} route(s)"
                + (f": {', '.join(res['imported_routes'])}" if res["imported_routes"] else "")
                + (f". Default target: `{res['default_target']}`." if res["default_target"] else ".")
            )

        if cmd in ("seed", "seed-presets"):
            res = store.seed_presets(overwrite=bool(flags.get("overwrite")))
            policy_guard._broadcast_changed({"event": "presets_seeded"})
            return (
                f"Seeded presets — added: {len(res['added'])}, updated: {len(res['updated'])}, "
                f"skipped: {len(res['skipped'])}."
            )

        if cmd == "wave":
            from .wave_engine import get_wave_engine

            eng = get_wave_engine()
            sub = pos[0].lower() if pos else "list"
            if sub in ("list", "ls"):
                camps = eng.list_campaigns()
                if not camps:
                    return "No DuoDiscover Wave campaigns yet. Load `flex-delegation:wave` to start one."
                lines = ["DuoDiscover Wave campaigns:"]
                for c in camps:
                    sp = f"{c['best_speedup']:.2f}×" if c.get("best_speedup") else "—"
                    lines.append(
                        f"  - `{c['campaign_id']}` ({c['status']}, wave {c['current_wave']}, "
                        f"evals {c['true_evals_used']}/{c['max_true_evals']}, best={sp}, metric=`{c['metric']}`)"
                    )
                return "\n".join(lines)
            if sub == "status":
                if len(pos) < 2:
                    raise FlexDelegationError("Usage: /flex wave status <campaign_id>")
                st = eng.status(pos[1])
                s = st["state"]
                c = st["contract"]
                best = s.get("best") or {}
                lines = [
                    f"Wave `{pos[1]}` — {s['status']} | wave {s['current_wave']} | evals {s['true_evals_used']}/{c['max_true_evals']} | ledger valid={st['ledger_integrity']['valid']}",
                    f"Metric: `{c['metric']}` ({c['direction']}) | noise floor: ±{(s['noise'].get('effective_sep') or 0.01) * 100:.2f}%",
                    f"Baseline: {(s.get('baseline') or {}).get('median', '—')} | Best: {best.get('median', '—')} ({best.get('speedup_vs_baseline', '—')}×)",
                ]
                if s.get("yardsticks"):
                    lines.append("Yardsticks:")
                    for yn, y in sorted(s["yardsticks"].items()):
                        fid = y.get("fidelity") or {}
                        lines.append(
                            f"  - `{yn}` [{y['status']}] kind={y['kind']} r={y.get('speedup_ratio_r') or '—'}× tau={fid.get('tau')} p={fid.get('p_pos')}"
                        )
                return "\n".join(lines)
            if sub == "verify":
                if len(pos) < 2:
                    raise FlexDelegationError("Usage: /flex wave verify <campaign_id>")
                chk = eng.verify_ledger(pos[1])
                return (
                    f"Wave `{pos[1]}` ledger integrity: {'VALID' if chk['valid'] else 'INVALID'} "
                    f"({chk['entries']} entries, head={chk['head_hash'][:12]}…)"
                    + (f" — errors: {'; '.join(chk['errors'])}" if chk["errors"] else "")
                )
            raise FlexDelegationError("Usage: /flex wave [list|status <campaign_id>|verify <campaign_id>]")

        if cmd == "enable":
            apply_now = bool(flags.get("now"))
            if api is None:
                return "Could not access ctx.delegation_backends; run `hermes config set delegation.backend flex`."
            api.set_global_backend(BACKEND_NAME, session_key=session_key, apply_now=apply_now)
            policy_guard._broadcast_changed({"event": "backend_enabled"})
            return (
                "Switched `delegation.backend` to `flex` and scheduled tool rebuild for this chat (next turn)."
                if apply_now
                else "Saved `delegation.backend: flex` for new sessions (`/new`). Pass `--now` to apply to this chat."
            )

        return f"flex: unknown subcommand {cmd!r}.\n{USAGE}"
    except (FlexDelegationError, ValueError, PermissionError) as exc:
        return f"flex: {exc}"
