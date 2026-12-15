"""REST backend for the Flex Delegation Desktop pane, mounted at /api/plugins/flex-delegation/.

Hermes loads this file by path (no package context), so the shared store module
is loaded explicitly and shares the process-wide FlexStore instance with __init__.py.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query

_ROOT = Path(__file__).resolve().parent.parent
_STORE_MOD = "hermes_flex_delegation_store"
_WAVE_MOD = "hermes_flex_delegation_wave"
_SWARM_BOARD_MOD = "hermes_flex_delegation_swarm_board"
_SWARM_BROKER_MOD = "hermes_flex_delegation_swarm_broker"


def _load_store_module():
    mod = sys.modules.get(_STORE_MOD)
    if mod is None:
        spec = importlib.util.spec_from_file_location(_STORE_MOD, _ROOT / "store.py")
        mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        sys.modules[_STORE_MOD] = mod
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _load_wave_module():
    mod = sys.modules.get(_WAVE_MOD)
    if mod is None:
        # Ensure package imports work when dashboard/plugin_api.py is loaded standalone by path.
        pkg_name = "hermes_flex_delegation_pkg"
        if pkg_name not in sys.modules:
            pkg_spec = importlib.util.spec_from_file_location(
                pkg_name,
                _ROOT / "__init__.py",
                submodule_search_locations=[str(_ROOT)],
            )
            pkg = importlib.util.module_from_spec(pkg_spec)  # type: ignore[arg-type]
            sys.modules[pkg_name] = pkg
            pkg_spec.loader.exec_module(pkg)  # type: ignore[union-attr]
        mod = sys.modules.get(_WAVE_MOD)
    return mod


def _load_swarm_modules():
    """Resolve the swarm board + broker modules sharing the process-wide package singletons.

    ``__init__.py`` registers its imported submodules under the
    ``hermes_flex_delegation_*`` aliases that the plugin loader uses, so booting
    the package through ``_load_wave_module()`` is enough to make the REST layer
    talk to the same ``SwarmBoardStore``/``SwarmBroker`` as the tools and hooks.
    """
    if _SWARM_BOARD_MOD not in sys.modules or _SWARM_BROKER_MOD not in sys.modules:
        _load_wave_module()
    return sys.modules.get(_SWARM_BOARD_MOD), sys.modules.get(_SWARM_BROKER_MOD)


_m = _load_store_module()
FlexDelegationError = _m.FlexDelegationError
router = APIRouter()


def _s():
    return _m.get_store()


def _w():
    wm = _load_wave_module()
    if wm is None:
        raise HTTPException(status_code=503, detail="Wave engine unavailable")
    return wm.get_wave_engine()


def _b():
    _, bm = _load_swarm_modules()
    if bm is None:
        raise HTTPException(status_code=503, detail="Swarm broker unavailable")
    return bm.get_swarm_broker()


def _swarm_guard(fn, *a, **kw):
    """Run a swarm-store/broker call, mapping domain errors onto REST semantics."""
    try:
        return fn(*a, **kw)
    except HTTPException:
        raise
    except ValueError as exc:  # FlexDelegationError/SwarmBoardError/WorktreeError
        message = str(exc)
        status = 404 if message.startswith(("Unknown swarm", "Unknown member", "No swarm")) else 400
        raise HTTPException(status_code=status, detail=message) from None
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Filesystem error: {exc}") from None
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _changed(payload: Optional[dict[str, Any]] = None) -> None:
    if "hermes_cli.plugin_events" not in sys.modules:
        return
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event

        broadcast_plugin_event("flex-delegation", "changed", payload or {})
    except Exception:
        pass


def _guard(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except (FlexDelegationError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Filesystem error: {exc}") from None


@router.get("/state")
def get_state(session_id: str = Query("")) -> dict[str, Any]:
    s = _s()
    waves: list[dict[str, Any]] = []
    try:
        waves = _w().list_campaigns()
    except Exception:
        waves = []
    swarms: list[dict[str, Any]] = []
    try:
        swarms = _b().list_swarms()
    except Exception:
        swarms = []
    return {
        **s.snapshot(session_id=session_id),
        "ledger": s.read_ledger(limit=40),
        "waves": waves,
        "swarms": swarms,
    }


@router.get("/ledger")
def get_ledger(limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    return {"entries": _s().read_ledger(limit=limit)}


@router.put("/default")
def put_default(body: dict = Body(...)) -> dict[str, Any]:
    b = dict(body or {})
    scope = str(b.get("scope") or "persistent")
    sid = str(b.get("session_id") or "")
    target = _guard(_s().set_default_target, str(b.get("target") or ""), scope=scope, session_id=sid)
    _changed({"event": "default_changed"})
    return {"ok": True, "default_target": target, "scope": scope}


@router.put("/settings")
def put_settings(body: dict = Body(...)) -> dict[str, Any]:
    b = dict(body or {})
    out: dict[str, Any] = {"ok": True}
    if "allow_direct_catalog" in b:
        out["allow_direct_catalog"] = _s().set_allow_direct_catalog(bool(b["allow_direct_catalog"]))
    _changed({"event": "settings_changed"})
    return out


@router.put("/routes/{name}")
def put_route(name: str, body: dict = Body(...)) -> dict[str, Any]:
    b = dict(body or {})
    scope = str(b.pop("scope", "persistent") or "persistent")
    sid = str(b.pop("session_id", "") or "")
    prov = str(b.get("provider") or "").strip()
    cat_providers = _s().catalog().get("providers") or {}
    if prov in cat_providers:
        b["provider"] = cat_providers[prov]["canonical_provider"]
    entry = _guard(_s().define_route, name, b, scope=scope, session_id=sid)
    _changed({"event": "route_defined", "name": name})
    return {"ok": True, "name": name, "scope": scope, "route": entry}


@router.delete("/routes/{name}")
def delete_route(name: str, scope: str = Query("auto"), session_id: str = Query("")) -> dict[str, Any]:
    removed = _guard(_s().delete_route, name, scope=scope, session_id=session_id)
    if not removed:
        raise HTTPException(status_code=404, detail=f"No route named {name!r}.")
    _changed({"event": "route_deleted", "name": name})
    return {"ok": True, "name": name}


@router.put("/policies/{name}")
def put_policy(name: str, body: dict = Body(...)) -> dict[str, Any]:
    b = dict(body or {})
    scope = str(b.pop("scope", "persistent") or "persistent")
    sid = str(b.pop("session_id", "") or "")
    entry = _guard(_s().define_policy, name, b, scope=scope, session_id=sid)
    _changed({"event": "policy_defined", "name": name})
    return {"ok": True, "name": name, "scope": scope, "policy": entry}


@router.delete("/policies/{name}")
def delete_policy(name: str, scope: str = Query("auto"), session_id: str = Query("")) -> dict[str, Any]:
    removed = _guard(_s().delete_policy, name, scope=scope, session_id=session_id)
    if not removed:
        raise HTTPException(status_code=404, detail=f"No custom policy named {name!r}.")
    _changed({"event": "policy_deleted", "name": name})
    return {"ok": True, "name": name}


@router.post("/import-advanced")
def import_advanced() -> dict[str, Any]:
    res = _s().import_from_advanced()
    _changed({"event": "imported"})
    return {"ok": True, **res}


@router.post("/seed-presets")
def seed_presets(body: dict = Body(default={})) -> dict[str, Any]:
    overwrite = bool((body or {}).get("overwrite", False))
    res = _s().seed_presets(overwrite=overwrite)
    _changed({"event": "presets_seeded"})
    return {"ok": True, **res}


@router.post("/reset-session")
def reset_session(body: dict = Body(default={})) -> dict[str, Any]:
    sid = str((body or {}).get("session_id") or "")
    cleared = _s().clear_session(sid)
    _changed({"event": "session_reset"})
    return {"ok": True, "cleared": cleared}


# ---- DuoDiscover Wave endpoints -------------------------------------------


@router.get("/waves")
def get_waves() -> dict[str, Any]:
    return {"campaigns": _w().list_campaigns()}


@router.get("/waves/{campaign_id}")
def get_wave_status(campaign_id: str, ledger_limit: int = Query(30, ge=1, le=200)) -> dict[str, Any]:
    return _guard(_w().status, campaign_id, ledger_limit=ledger_limit)


@router.post("/waves/{campaign_id}/verify")
def post_verify_wave_victory(campaign_id: str, body: dict = Body(default={})) -> dict[str, Any]:
    b = dict(body or {})
    res = _guard(
        _w().verify_victory,
        campaign_id,
        repeats=int(b.get("repeats") or 3),
        auditor_notes=str(b.get("auditor_notes") or ""),
    )
    _changed({"event": "wave_victory", "campaign_id": campaign_id})
    return {"ok": True, "audit": res}


@router.post("/waves/{campaign_id}/verify-ledger")
def post_verify_wave_ledger(campaign_id: str) -> dict[str, Any]:
    res = _guard(_w().verify_ledger, campaign_id)
    return {"ok": True, "ledger_integrity": res}


@router.post("/waves/{campaign_id}/export-gate")
def post_export_wave_gate(campaign_id: str, body: dict = Body(default={})) -> dict[str, Any]:
    b = dict(body or {})
    res = _guard(
        _w().export_regression_gate,
        campaign_id,
        output_dir=str(b.get("output_dir") or ""),
        include_unverified=bool(b.get("include_unverified", False)),
        restrict_to_repo=True,
    )
    _changed({"event": "wave_gate_exported", "campaign_id": campaign_id})
    return {"ok": True, **res}


# ---- Flex Swarm endpoints --------------------------------------------------


def _as_mentions(value: Any) -> list[str]:
    """Accept a JSON array or a comma/space separated string of @mentions."""
    if value is None:
        return []
    if isinstance(value, str):
        parts = value.replace(",", " ").split()
        return [part.strip() for part in parts if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(part).strip() for part in value if str(part).strip()]
    raise HTTPException(status_code=400, detail="'to' must be a list or a comma-separated string.")


@router.get("/swarms")
def get_swarms() -> dict[str, Any]:
    return {"swarms": _swarm_guard(_b().list_swarms)}


def _short_model_label(resolved: dict[str, Any], preferred: str) -> str:
    """Pick the most recognizable label for a resolved member target.

    Prefers the member's own target alias/route/profile name (e.g.
    ``deepseek-v4.1-flash-worker`` or ``glm``); direct provider/model targets
    and catalog-only fallbacks use the short model id (last path segment) so
    the graph card stays readable. The parent route is ``parent``.
    """
    kind = str(resolved.get("kind") or "")
    if kind == "parent":
        return "parent"
    alias = preferred.strip()
    if alias.startswith("alias:"):
        return alias[len("alias:"):].strip() or "parent"
    if alias.startswith("profile:"):
        return alias[len("profile:"):].strip() or "parent"
    if alias.startswith("route:"):
        alias = alias[len("route:"):].strip()
    if alias and "/" not in alias:
        return alias
    route = resolved.get("route") or {}
    model = str(route.get("model") or "").strip()
    if model:
        return model.rsplit("/", 1)[-1].strip() or alias or "parent"
    label = str(resolved.get("label") or "").strip()
    return label or alias or "parent"


def _member_default_target(swarm: dict[str, Any], role: str) -> str:
    raw_config = swarm.get("config")
    config: dict[str, Any] = raw_config if isinstance(raw_config, dict) else {}
    if role == "verifier":
        return str(config.get("default_verifier_target") or "free-reviewer").strip()
    return str(config.get("default_worker_target") or "deepseek-v4.1-flash-worker").strip()


def _preset_resolution(name: str) -> Optional[dict[str, Any]]:
    """Synthesize a resolved route for a recommended preset that is not seeded yet.

    Fresh isolated stores (tests, brand-new plugin data dirs) may not have the
    preset routes imported; the preset table in ``store.py`` still names the
    provider/model the member is meant to run on.
    """
    presets = getattr(_m, "RECOMMENDED_PRESETS", {}) or {}
    preset = presets.get(name)
    if not isinstance(preset, dict):
        return None
    model = str(preset.get("model") or "").strip()
    if not model:
        return None
    route: dict[str, Any] = {"model": model, "label": name}
    provider = str(preset.get("provider") or "").strip()
    if provider:
        route["provider"] = provider
    return {
        "route": route,
        "kind": "model",
        "target": name,
        "label": name,
        "cost_tier": str(preset.get("cost_tier") or "unknown"),
        "resolved_from": "preset",
    }


def _member_target_candidates(swarm: dict[str, Any], member: dict[str, Any]) -> list[str]:
    """Target candidates for a member, mirroring the broker's spawn/wake fallback chain."""
    role = str(member.get("role") or "worker").strip().lower()
    default = _member_default_target(swarm, role)
    requested = str(member.get("target") or "").strip()
    candidates = [requested, default]
    if role == "verifier":
        candidates.append("free-reviewer")
    else:
        candidates += ["deepseek-v4.1-flash-worker", "glm-5.3-worker", "free-coder"]
    presets = getattr(_m, "RECOMMENDED_PRESETS", {}) or {}
    # If a recommended preset was never seeded as a route, try its catalog model directly.
    for preset_name in list(candidates):
        preset = presets.get(preset_name)
        if not preset:
            continue
        provider = str(preset.get("provider") or "").removeprefix("custom:")
        model = str(preset.get("model") or "")
        if provider and model:
            candidates.append(f"{provider}/{model}")
    seen: set[str] = set()
    ordered: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
    return ordered


def _resolve_member_target(swarm: dict[str, Any], member: dict[str, Any]) -> dict[str, Any]:
    """Resolve a member's stored target through FlexStore, best-effort (``{}`` on failure)."""
    role = str(member.get("role") or "worker").strip().lower()
    if not str(member.get("target") or "").strip() and role in ("coordinator", "monitor"):
        return {}  # coordinator/monitor run on the parent model unless explicitly targeted
    session_id = str(swarm.get("parent_session_id") or "")
    for candidate in _member_target_candidates(swarm, member):
        try:
            return _s().resolve_target(candidate, session_id=session_id)
        except FlexDelegationError:
            continue
    # Route not seeded and the catalog does not list the preset model: still report
    # the provider/model the preset names instead of degrading to "parent".
    preferred = str(member.get("target") or "").strip() or _member_default_target(swarm, role)
    preset = _preset_resolution(preferred)
    if preset is not None:
        return preset
    return {"route": {}, "kind": "parent", "target": "", "label": "parent", "resolved_from": "fallback"}


def _enrich_member_models(status: dict[str, Any]) -> None:
    """Attach resolved model metadata to every member row (best-effort).

    The board only persists the raw target string, so resolve it exactly like
    the broker does at spawn/wake time (including default targets, preset
    fallbacks and the parent route). A resolution failure must never break the
    status endpoint: the raw target (or ``parent``) remains as the label.
    """
    swarm = status.get("swarm") or {}
    for member in status.get("members") or []:
        target = str(member.get("target") or "").strip()
        role = str(member.get("role") or "worker").strip().lower()
        try:
            resolved = _resolve_member_target(swarm, member)
        except Exception:  # pragma: no cover - enrichment is advisory only
            resolved = {}
        route = resolved.get("route") or {}
        member["resolved_model"] = str(route.get("model") or "").strip()
        member["resolved_provider"] = str(route.get("provider") or "").strip()
        if resolved:
            preferred = target or _member_default_target(swarm, role)
            member["model_label"] = _short_model_label(resolved, preferred)
        else:
            member["model_label"] = target or ("parent" if role in ("coordinator", "monitor") else "")


@router.get("/swarms/{swarm_id}")
def get_swarm_status(swarm_id: str) -> dict[str, Any]:
    broker = _b()
    status = dict(_swarm_guard(broker.get_status, swarm_id))
    status["graph"] = _swarm_guard(broker.board.mention_graph, swarm_id)
    _enrich_member_models(status)
    posts = status.get("posts") or {}
    status["post_count"] = int(posts.get("count") or 0)
    config = (status.get("swarm") or {}).get("config") or {}
    integration = config.get("integration") if isinstance(config, dict) else None
    if integration:
        status["integration"] = integration
    return status


@router.get("/swarms/{swarm_id}/board")
def get_swarm_board(
    swarm_id: str,
    since_seq: int = Query(0, ge=0),
    sender: str = Query(""),
    mention: str = Query(""),
    limit: int = Query(200, ge=1, le=1000),
    reader: str = Query(""),
) -> dict[str, Any]:
    broker = _b()
    posts = _swarm_guard(
        broker.board.read_posts,
        swarm_id,
        reader=reader or None,
        since_seq=since_seq,
        sender=sender or None,
        mention=mention or None,
        # The Desktop feed is a read-only view: it must never consume a member's
        # unread cursor and steal a worker's wake delta.
        advance_cursor=False,
        limit=limit,
    )
    status = _swarm_guard(broker.board.board_status, swarm_id)
    return {"posts": posts, "last_seq": int((status.get("posts") or {}).get("last_seq") or 0)}


@router.post("/swarms/{swarm_id}/post")
def post_swarm_message(swarm_id: str, body: dict = Body(...)) -> dict[str, Any]:
    b = dict(body or {})
    text = str(b.get("body") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Post body must be non-empty.")
    kind = str(b.get("kind") or "update").strip().lower()
    sender = str(b.get("sender") or "@user").strip() or "@user"
    post = _swarm_guard(
        _b().post,
        swarm_id,
        sender=sender,
        kind=kind,
        body=text,
        to=_as_mentions(b.get("to")),
    )
    _changed({"event": "swarm_posted", "swarm_id": swarm_id, "seq": post.get("seq")})
    return {"ok": True, "post": post}


@router.post("/swarms/{swarm_id}/members/{member_name}/steer")
def post_swarm_steer(swarm_id: str, member_name: str, body: dict = Body(...)) -> dict[str, Any]:
    b = dict(body or {})
    message = str(b.get("message") or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="Steer message must be non-empty.")
    result = _swarm_guard(_b().steer_member, swarm_id, member_name, message)
    # Private off-board steer: the broker delivers straight to the child, never
    # through SwarmBroker.post, so no board row is created here.
    _changed({"event": "swarm_steered", "swarm_id": swarm_id, "member": member_name})
    return {"ok": True, **(result or {})}


@router.post("/swarms/{swarm_id}/pause")
def post_swarm_pause(swarm_id: str) -> dict[str, Any]:
    meta = _swarm_guard(_b().pause_swarm, swarm_id)
    _changed({"event": "swarm_paused", "swarm_id": swarm_id})
    return {"ok": True, "swarm": meta}


@router.post("/swarms/{swarm_id}/resume")
def post_swarm_resume(swarm_id: str) -> dict[str, Any]:
    result = _swarm_guard(_b().resume_swarm, swarm_id)
    _changed({"event": "swarm_resumed", "swarm_id": swarm_id})
    return {"ok": True, **(result or {})}


@router.post("/swarms/{swarm_id}/stop")
def post_swarm_stop(swarm_id: str, body: dict = Body(default={})) -> dict[str, Any]:
    b = dict(body or {})
    reason = str(b.get("reason") or "stopped from Desktop").strip() or "stopped from Desktop"
    meta = _swarm_guard(_b().stop_swarm, swarm_id, reason=reason)
    _changed({"event": "swarm_stopped", "swarm_id": swarm_id})
    return {"ok": True, "swarm": meta}


@router.post("/swarms/{swarm_id}/integrate")
def post_swarm_integrate(swarm_id: str, body: dict = Body(default={})) -> dict[str, Any]:
    b = dict(body or {})
    members = b.get("members")
    if members is not None and not isinstance(members, list):
        raise HTTPException(status_code=400, detail="'members' must be a list when provided.")
    result = _swarm_guard(
        _b().integrate_swarm,
        swarm_id,
        members=members,
        base_ref=str(b.get("base_ref") or "HEAD"),
    )
    _changed({"event": "swarm_integrated", "swarm_id": swarm_id, "ok": bool(result.get("ok"))})
    return {"ok": bool(result.get("ok")), **(result or {})}


@router.post("/swarms/gc")
def post_swarm_gc(body: dict = Body(default={})) -> dict[str, Any]:
    b = dict(body or {})
    result = _swarm_guard(
        _b().gc_worktrees,
        apply=bool(b.get("apply", False)),
        force=bool(b.get("force", False)),
    )
    _changed({"event": "swarm_gc", "apply": bool(b.get("apply", False))})
    return {"ok": True, **(result or {})}
