"""Persistent store, session overrides, config catalog reader, and target resolver for flex-delegation.

Zero non-stdlib runtime dependencies beyond PyYAML (which Hermes ships; gracefully degrades if absent).
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

PLUGIN_ID = "flex-delegation"
BACKEND_NAME = "flex"
VALID_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
VALID_TIERS = ("normal", "fast", "ultrafast")
VALID_COST_TIERS = ("free", "paid", "unknown")
_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")


class FlexDelegationError(ValueError):
    """Actionable error surfaced to the model, slash command, CLI, or REST API."""


BUILTIN_POLICIES: dict[str, dict[str, Any]] = {
    "full": {
        "description": "Inherit everything Hermes core grants this subagent (flat — nested delegate_task disabled).",
        "mode": "deny",
        "allow_tools": [],
        "allow_prefixes": [],
        "deny_tools": [],
        "deny_prefixes": [],
        "allow_nesting": False,
        "free_only_nesting": True,
        "builtin": True,
    },
    "free-orchestrator": {
        "description": "Opt-in depth-1 coordinator allowed to spawn nested depth-2 subagents strictly on FREE targets ($0).",
        "mode": "deny",
        "allow_tools": [],
        "allow_prefixes": [],
        "deny_tools": ["flex_delegation", "flex_wave"],
        "deny_prefixes": [],
        "allow_nesting": True,
        "free_only_nesting": True,
        "builtin": True,
    },
    "read-only": {
        "description": "Inspection only: blocks file edits, terminal execution, browser/desktop mutations, and write-verb MCP tools.",
        "mode": "deny",
        "allow_tools": [],
        "allow_prefixes": [],
        "deny_tools": [
            "write_file",
            "patch",
            "terminal",
            "execute_code",
            "browser_exec",
            "computer_use",
            "kanban_create",
            "kanban_complete",
            "kanban_block",
            "kanban_unblock",
            "kanban_request_review",
            "kanban_request_changes",
            "kanban_comment",
            "kanban_link",
            "kanban_attach",
            "kanban_attach_url",
            "todo_add",
            "todo_update",
            "todo_review_save",
            "flex_delegation",
            "flex_wave",
        ],
        "deny_prefixes": [
            "mcp__github__create_",
            "mcp__github__update_",
            "mcp__github__merge_",
            "mcp__github__push_",
            "mcp__github__delete_",
            "mcp__github__add_",
            "mcp__github__fork_",
            "mcp__github__issue_write",
            "mcp__github__sub_issue_write",
            "mcp__github__pull_request_review_write",
            "mcp__gitlab__create_",
            "mcp__gitlab__update_",
            "mcp__gitlab__merge_",
            "mcp__gitlab__delete_",
            "mcp__gitlab__push_",
            "mcp__slack__post_",
            "mcp__slack__send_",
            "mcp__slack__add_",
            "mcp__slack__join_",
            "mcp__datadog__create_",
            "mcp__datadog__update_",
            "mcp__datadog__delete_",
            "mcp__datadog__edit_",
            "mcp__datadog__upsert_",
            "mcp__miro__board_create",
            "mcp__miro__canvas_create",
            "mcp__miro__canvas_update",
            "mcp__miro__comment_create",
            "mcp__miro__comment_reply",
            "mcp__miro__comment_resolve",
            "mcp__k8s__pods_delete",
            "mcp__k8s__pods_exec",
            "mcp__k8s__pods_run",
            "mcp__k8s__resources_create_or_update",
            "mcp__k8s__resources_delete",
            "mcp__k8s__resources_scale",
            "mcp__k8s__helm_install",
            "mcp__k8s__helm_uninstall",
            "mcp__deploy_mcp__create_",
            "mcp__deploy_mcp__update_",
            "mcp__deploy_mcp__add_",
            "mcp__deploy_mcp__approve_",
            "mcp__mcp_atlassian__jira_create",
            "mcp__mcp_atlassian__jira_update",
            "mcp__mcp_atlassian__jira_delete",
            "mcp__mcp_atlassian__jira_add_",
            "mcp__mcp_atlassian__jira_transition",
            "mcp__mcp_atlassian__confluence_create",
            "mcp__mcp_atlassian__confluence_update",
            "mcp__mcp_atlassian__confluence_delete",
        ],
        "builtin": True,
    },
    "read-only-with-shell": {
        "description": "Blocks file edit tools and write-verb MCP calls, while keeping terminal available for read-only CLI inspection and test runs.",
        "mode": "deny",
        "allow_tools": [],
        "allow_prefixes": [],
        "deny_tools": [
            "write_file",
            "patch",
            "execute_code",
            "browser_exec",
            "computer_use",
            "kanban_create",
            "kanban_complete",
            "kanban_block",
            "kanban_unblock",
            "kanban_request_review",
            "kanban_request_changes",
            "kanban_comment",
            "kanban_link",
            "kanban_attach",
            "kanban_attach_url",
            "todo_add",
            "todo_update",
            "todo_review_save",
            "flex_delegation",
            "flex_wave",
        ],
        "deny_prefixes": [
            "mcp__github__create_",
            "mcp__github__update_",
            "mcp__github__merge_",
            "mcp__github__push_",
            "mcp__github__delete_",
            "mcp__github__add_",
            "mcp__github__fork_",
            "mcp__github__issue_write",
            "mcp__github__sub_issue_write",
            "mcp__github__pull_request_review_write",
            "mcp__gitlab__create_",
            "mcp__gitlab__update_",
            "mcp__gitlab__merge_",
            "mcp__gitlab__delete_",
            "mcp__gitlab__push_",
            "mcp__slack__post_",
            "mcp__slack__send_",
            "mcp__slack__add_",
            "mcp__slack__join_",
            "mcp__datadog__create_",
            "mcp__datadog__update_",
            "mcp__datadog__delete_",
            "mcp__datadog__edit_",
            "mcp__datadog__upsert_",
            "mcp__miro__board_create",
            "mcp__miro__canvas_create",
            "mcp__miro__canvas_update",
            "mcp__miro__comment_create",
            "mcp__miro__comment_reply",
            "mcp__miro__comment_resolve",
            "mcp__k8s__pods_delete",
            "mcp__k8s__pods_exec",
            "mcp__k8s__pods_run",
            "mcp__k8s__resources_create_or_update",
            "mcp__k8s__resources_delete",
            "mcp__k8s__resources_scale",
            "mcp__k8s__helm_install",
            "mcp__k8s__helm_uninstall",
            "mcp__deploy_mcp__create_",
            "mcp__deploy_mcp__update_",
            "mcp__deploy_mcp__add_",
            "mcp__deploy_mcp__approve_",
            "mcp__mcp_atlassian__jira_create",
            "mcp__mcp_atlassian__jira_update",
            "mcp__mcp_atlassian__jira_delete",
            "mcp__mcp_atlassian__jira_add_",
            "mcp__mcp_atlassian__jira_transition",
            "mcp__mcp_atlassian__confluence_create",
            "mcp__mcp_atlassian__confluence_update",
            "mcp__mcp_atlassian__confluence_delete",
        ],
        "builtin": True,
    },
    "no-mcp": {
        "description": "Blocks all MCP server tools while keeping local file, terminal, and web tools.",
        "mode": "deny",
        "allow_tools": [],
        "allow_prefixes": [],
        "deny_tools": ["flex_delegation", "flex_wave"],
        "deny_prefixes": ["mcp__"],
        "builtin": True,
    },
    "code-only": {
        "description": "Local coding tools only (file, search, terminal, execute_code, skills); blocks web, browser, and MCP.",
        "mode": "allow",
        "allow_tools": [
            "read_file",
            "write_file",
            "patch",
            "search_files",
            "terminal",
            "execute_code",
            "skill_view",
            "skills_list",
        ],
        "allow_prefixes": [],
        "deny_tools": ["flex_delegation", "flex_wave"],
        "deny_prefixes": [],
        "builtin": True,
    },
    "wave-worker": {
        "description": "DuoDiscover Wave worker: local file/search/terminal tools only; blocks execute_code, wave ledger/orchestrator tools, web, browser, and MCP.",
        "mode": "allow",
        "allow_tools": [
            "read_file",
            "write_file",
            "patch",
            "search_files",
            "terminal",
            "skill_view",
            "skills_list",
        ],
        "allow_prefixes": [],
        "deny_tools": ["flex_delegation", "flex_wave", "delegate_task", "execute_code"],
        "deny_prefixes": [],
        "allow_nesting": False,
        "free_only_nesting": True,
        "builtin": True,
    },
}


def get_hermes_home_dir() -> Path:
    """Resolve the active Hermes home directory safely across profiles and tests."""
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        return Path.home() / ".hermes"


def get_data_dir() -> Path:
    override = os.environ.get("HERMES_FLEX_DELEGATION_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return get_hermes_home_dir() / "plugin-data" / PLUGIN_ID


def current_session_id() -> str:
    """Best-effort active session id from gateway session context ('' outside a session)."""
    if "gateway.session_context" not in sys.modules:
        return ""
    try:
        from gateway.session_context import get_session_env

        return (
            str(get_session_env("HERMES_SESSION_ID", "") or "").strip()
            or str(get_session_env("HERMES_SESSION_KEY", "") or "").strip()
        )
    except Exception:
        return ""


def _validate_name(name: Any, kind: str = "name") -> str:
    if not isinstance(name, str) or not name.strip():
        raise FlexDelegationError(f"{kind} must be a non-empty string.")
    cleaned = name.strip()
    if not _NAME_RE.match(cleaned):
        raise FlexDelegationError(
            f"Invalid {kind} {cleaned!r}: use 1-64 characters matching [a-zA-Z0-9._-], starting with a letter or digit."
        )
    return cleaned


def infer_cost_tier(provider: str = "", model: str = "", explicit: str = "") -> str:
    if explicit in VALID_COST_TIERS:
        return explicit
    p = (provider or "").strip().lower()
    if p.startswith("custom:"):
        p = p[len("custom:"):].strip()
    if p in {
        "ollama",
        "llamacpp",
        "llama.cpp",
        "vllm",
        "lmstudio",
        "local",
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        return "free"
    if p.startswith(("http://", "https://")) or ":" in p:
        from urllib.parse import urlparse

        parsed = urlparse(p if "://" in p else f"http://{p}")
        host = (parsed.hostname or "").lower()
        if host in {"localhost", "127.0.0.1", "::1"}:
            return "free"
    if p in {
        "anthropic",
        "openai",
        "openai-codex",
        "openai-proxy",
        "google",
        "google-ai-ultra",
        "gemini",
        "deepseek",
        "openrouter",
        "xai",
        "mistral",
        "bedrock",
        "vertex",
        "groq",
        "fireworks",
        "together",
    }:
        return "paid"
    return "unknown"


def _normalize_route_entry(name: str, data: Mapping[str, Any]) -> dict[str, Any]:
    name = _validate_name(name, "route name")
    if not isinstance(data, Mapping):
        raise FlexDelegationError(f"Route {name!r} must be an object.")
    kind = str(data.get("kind") or ("profile" if data.get("profile") and not data.get("model") else "model")).strip().lower()
    if kind not in ("model", "profile"):
        raise FlexDelegationError(f"Route {name!r}: kind must be 'model' or 'profile' (got {kind!r}).")

    description = " ".join(str(data.get("description") or "").split())
    default_policy = str(data.get("default_policy") or "full").strip() or "full"
    cost_tier = str(data.get("cost_tier") or "").strip().lower()

    if kind == "profile":
        profile = str(data.get("profile") or name).strip()
        if not profile:
            raise FlexDelegationError(f"Profile route {name!r} needs a profile name.")
        return {
            "kind": "profile",
            "profile": profile,
            "description": description,
            "cost_tier": cost_tier if cost_tier in VALID_COST_TIERS else "unknown",
            "default_policy": default_policy,
        }

    model = str(data.get("model") or "").strip()
    provider = str(data.get("provider") or "").strip()
    base_url = str(data.get("base_url") or "").strip()
    if not model:
        raise FlexDelegationError(f"Model route {name!r} needs a non-empty 'model'.")
    if not provider and not base_url:
        raise FlexDelegationError(f"Model route {name!r} needs 'provider' or 'base_url'.")

    effort = str(data.get("reasoning_effort") or data.get("effort") or "").strip().lower()
    if effort and effort not in VALID_EFFORTS:
        raise FlexDelegationError(
            f"Route {name!r}: invalid reasoning_effort {effort!r}; use one of {', '.join(VALID_EFFORTS)}."
        )
    service_tier = str(data.get("service_tier") or data.get("tier") or "").strip().lower()
    if service_tier and service_tier not in VALID_TIERS:
        raise FlexDelegationError(
            f"Route {name!r}: invalid service_tier {service_tier!r}; use one of {', '.join(VALID_TIERS)}."
        )

    entry: dict[str, Any] = {
        "kind": "model",
        "provider": provider,
        "model": model,
        "description": description,
        "cost_tier": infer_cost_tier(provider, model, cost_tier),
        "default_policy": default_policy,
    }
    if base_url:
        entry["base_url"] = base_url
    if effort:
        entry["reasoning_effort"] = effort
    if service_tier:
        entry["service_tier"] = service_tier
    if isinstance(data.get("fallback_providers"), list):
        entry["fallback_providers"] = list(data["fallback_providers"])
    return entry


def _normalize_policy_entry(name: str, data: Mapping[str, Any]) -> dict[str, Any]:
    name = _validate_name(name, "policy name")
    if not isinstance(data, Mapping):
        raise FlexDelegationError(f"Policy {name!r} must be an object.")
    mode = str(data.get("mode") or "deny").strip().lower()
    if mode not in ("deny", "allow"):
        raise FlexDelegationError(f"Policy {name!r}: mode must be 'deny' or 'allow' (got {mode!r}).")

    def _str_list(key: str) -> list[str]:
        val = data.get(key) or []
        if not isinstance(val, (list, tuple)):
            raise FlexDelegationError(f"Policy {name!r}: {key} must be a list of strings.")
        return sorted({str(x).strip() for x in val if isinstance(x, str) and x.strip()})

    def _path_list(key: str) -> list[str]:
        val = data.get(key) or []
        if not isinstance(val, (list, tuple)):
            raise FlexDelegationError(f"Policy {name!r}: {key} must be a list of path strings.")
        out: list[str] = []
        for x in val:
            if isinstance(x, str) and x.strip():
                out.append(os.path.realpath(os.path.expanduser(x.strip())))
        return sorted(set(out))

    raw_tags = data.get("tags") or {}
    if not isinstance(raw_tags, Mapping):
        raise FlexDelegationError(f"Policy {name!r}: tags must be an object of string key/values.")
    tags = {str(k).strip(): str(v).strip() for k, v in raw_tags.items() if str(k).strip() and str(v).strip()}

    entry: dict[str, Any] = {
        "description": " ".join(str(data.get("description") or "").split()),
        "mode": mode,
        "allow_tools": _str_list("allow_tools"),
        "allow_prefixes": _str_list("allow_prefixes"),
        "deny_tools": _str_list("deny_tools"),
        "deny_prefixes": _str_list("deny_prefixes"),
        "writable_roots": _path_list("writable_roots"),
        "allow_write_paths": _str_list("allow_write_paths"),
        "deny_write_paths": _str_list("deny_write_paths"),
        "workdir_roots": _path_list("workdir_roots"),
        "shell_write_jail": _path_list("shell_write_jail"),
        "allow_nesting": bool(data.get("allow_nesting", False)),
        "free_only_nesting": bool(data.get("free_only_nesting", True)),
        "builtin": False,
    }
    if tags:
        entry["tags"] = tags
    return entry


RECOMMENDED_PRESETS: dict[str, dict[str, Any]] = {
    "fast-worker": {
        "kind": "model",
        "provider": "deepseek",
        "model": "deepseek-flash",
        "reasoning_effort": "low",
        "cost_tier": "paid",
        "default_policy": "full",
        "description": "Fast all-round worker and coding generalist via DeepSeek API.",
    },
    "hydrogen-worker": {
        "kind": "model",
        "provider": "google-ai-ultra",
        "model": "gemini-4-hydrogen",
        "reasoning_effort": "low",
        "cost_tier": "paid",
        "default_policy": "full",
        "description": "Fast low-reasoning worker for lookups, bulk reads, summaries, and simple edits.",
    },
    "astra-worker": {
        "kind": "model",
        "provider": "openai-codex",
        "model": "gpt-6.3-astra",
        "reasoning_effort": "low",
        "cost_tier": "paid",
        "default_policy": "full",
        "description": "Fast coding and verification worker on GPT-6.3 Astra (low reasoning).",
    },
    "astra-reviewer": {
        "kind": "model",
        "provider": "openai-codex",
        "model": "gpt-6.3-astra",
        "reasoning_effort": "high",
        "cost_tier": "paid",
        "default_policy": "read-only",
        "description": "Independent read-only diff, architecture, and security reviewer.",
    },
    "code-worker": {
        "kind": "model",
        "provider": "deepseek",
        "model": "deepseek-flash",
        "reasoning_effort": "medium",
        "cost_tier": "paid",
        "default_policy": "code-only",
        "description": "Scoped coder/tester limited to file, terminal, and code execution (no web/MCP).",
    },
    "deep-architect": {
        "kind": "model",
        "provider": "anthropic",
        "model": "claude-opus-5-5",
        "reasoning_effort": "high",
        "cost_tier": "paid",
        "default_policy": "full",
        "description": "Deep architecture, debugging, and high-stakes design analysis.",
    },
    "sonnet-worker": {
        "kind": "model",
        "provider": "anthropic",
        "model": "claude-sonnet-5-5",
        "reasoning_effort": "medium",
        "cost_tier": "paid",
        "default_policy": "full",
        "description": "Balanced coding, refactoring, and synthesis worker.",
    },
    "neon-deep": {
        "kind": "model",
        "provider": "google-ai-ultra",
        "model": "gemini-4-neon",
        "reasoning_effort": "high",
        "cost_tier": "paid",
        "default_policy": "full",
        "description": "Deep long-context research, synthesis, and planning.",
    },
    "local-worker": {
        "kind": "model",
        "provider": "ollama",
        "model": "qwen3.5:32b",
        "cost_tier": "free",
        "default_policy": "full",
        "description": "Local self-hosted Ollama worker with zero API spend.",
    },
}


def _read_yaml_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    # Hermes ships ruamel.yaml (not PyYAML) in its runtime venv; support both cleanly.
    try:
        from ruamel.yaml import YAML

        raw = YAML(typ="safe").load(text)
        return raw if isinstance(raw, dict) else {}
    except ImportError:
        pass
    except Exception:
        return {}
    try:
        import yaml

        raw = yaml.safe_load(text)
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


class _ConfigCatalogCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key: tuple[str, int] | None = None
        self._data: dict[str, Any] = {}

    def load(self, config_path: Optional[Path] = None) -> dict[str, Any]:
        path = config_path or (get_hermes_home_dir() / "config.yaml")
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            return {"providers": {}, "model_aliases": {}, "profiles": {}, "delegation": {}}
        key = (str(path), mtime)
        with self._lock:
            if self._key == key:
                return self._data
        raw = _read_yaml_file(path)
        catalog = _extract_catalog(raw, path.parent)
        with self._lock:
            self._key = key
            self._data = catalog
        return catalog


_CATALOG_CACHE = _ConfigCatalogCache()


def _as_mapping(val: Any) -> Mapping[str, Any]:
    return val if isinstance(val, Mapping) else {}


def _profiles_root(hermes_home: Path) -> Path:
    """Return the shared profiles directory whether HERMES_HOME is default (<root>) or a named profile (<root>/profiles/<name>)."""
    if hermes_home.parent.name == "profiles":
        return hermes_home.parent
    return hermes_home / "profiles"


def _discover_profiles(hermes_home: Path, raw_cfg: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    profiles: dict[str, dict[str, str]] = {}
    # Discover real profiles from the shared profiles directory (no private core imports).
    profiles_dir = _profiles_root(hermes_home)
    if hermes_home.parent.name == "profiles" and (profiles_dir.parent / "config.yaml").is_file():
        profiles.setdefault("default", {"description": ""})
    if profiles_dir.is_dir():
        for child in sorted(profiles_dir.iterdir()):
            if child.is_dir() and not child.name.startswith(".") and (child / "config.yaml").is_file():
                profiles.setdefault(child.name, {"description": ""})

    # Attach descriptions from profile_routes or flex config ONLY for profiles that exist on disk.
    delegation = _as_mapping(raw_cfg.get("delegation"))
    backends = _as_mapping(delegation.get("backends"))
    for bname in ("profile_routes", BACKEND_NAME):
        block = _as_mapping(backends.get(bname))
        raw_plist = block.get("profiles")
        plist = raw_plist if isinstance(raw_plist, list) else []
        for entry in plist:
            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str) and entry["name"].strip():
                pname = entry["name"].strip()
                if pname in profiles:
                    profiles[pname]["description"] = " ".join(str(entry.get("description") or "").split())
    return profiles


def _extract_catalog(raw_cfg: Mapping[str, Any], hermes_home: Path) -> dict[str, Any]:
    providers: dict[str, dict[str, Any]] = {}
    raw_providers = _as_mapping(raw_cfg.get("providers"))
    for pname, pdata in raw_providers.items():
        if not isinstance(pname, str) or not isinstance(pdata, Mapping):
            continue
        raw_models = pdata.get("models")
        models: list[str] = []
        if isinstance(raw_models, Mapping):
            models = [str(m) for m in raw_models.keys() if isinstance(m, str) and m.strip()]
        elif isinstance(raw_models, list):
            models = [str(m) for m in raw_models if isinstance(m, str) and m.strip()]
        canonical = pname if pname.startswith("custom:") else f"custom:{pname}"
        providers[pname] = {
            "name": pname,
            "canonical_provider": canonical,
            "display_name": str(pdata.get("name") or pname),
            "models": models,
            "discover_models": bool(pdata.get("discover_models", False)),
            "cost_tier": infer_cost_tier(canonical, models[0] if models else ""),
        }

    aliases: dict[str, dict[str, str]] = {}
    raw_aliases = _as_mapping(raw_cfg.get("model_aliases"))
    for aname, adata in raw_aliases.items():
        if not isinstance(aname, str) or not isinstance(adata, Mapping):
            continue
        model = str(adata.get("model") or "").strip()
        provider = str(adata.get("provider") or "").strip()
        if model:
            aliases[aname] = {
                "model": model,
                "provider": provider,
                "cost_tier": infer_cost_tier(provider, model),
            }

    raw_delegation = raw_cfg.get("delegation")
    return {
        "providers": providers,
        "model_aliases": aliases,
        "profiles": _discover_profiles(hermes_home, raw_cfg),
        "delegation": copy.deepcopy(dict(raw_delegation)) if isinstance(raw_delegation, Mapping) else {},
    }


def _profile_exists(name: str, catalog_profiles: Mapping[str, Any]) -> bool:
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return False
    proot = _profiles_root(get_hermes_home_dir())
    if name == "default":
        return (proot.parent / "config.yaml").is_file()
    pdir = proot / name
    if pdir.is_dir() and (pdir / "config.yaml").is_file():
        return True
    return name in catalog_profiles and pdir.is_dir()


def infer_profile_cost_tier(name: str, hermes_home: Optional[Path] = None) -> str:
    """Infer 'free' | 'paid' | 'unknown' for a Hermes profile by inspecting its config.yaml model block."""
    proot = _profiles_root(hermes_home or get_hermes_home_dir())
    cfg_path = (proot.parent / "config.yaml") if name == "default" else (proot / name / "config.yaml")
    raw = _read_yaml_file(cfg_path)
    model_cfg = _as_mapping(raw.get("model"))
    prov = str(model_cfg.get("provider") or "")
    model = str(model_cfg.get("default") or "")
    return infer_cost_tier(prov, model)


class FlexStore:
    """Thread-safe persistent + session-scoped store for flex-delegation."""

    def __init__(self, data_dir: Optional[Path] = None, config_path: Optional[Path] = None) -> None:
        self._data_dir = data_dir
        self._config_path = config_path
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}

    @property
    def data_dir(self) -> Path:
        return self._data_dir or get_data_dir()

    @property
    def routes_path(self) -> Path:
        return self.data_dir / "routes.json"

    @property
    def ledger_path(self) -> Path:
        return self.data_dir / "ledger.jsonl"

    def _default_doc(self) -> dict[str, Any]:
        return {
            "version": 1,
            "default_target": "",
            "allow_direct_catalog": True,
            "routes": {},
            "policies": {},
        }

    def load_persistent(self) -> dict[str, Any]:
        with self._lock:
            if not self.routes_path.is_file():
                return self._default_doc()
            try:
                raw = json.loads(self.routes_path.read_text(encoding="utf-8"))
            except Exception:
                return self._default_doc()
            if not isinstance(raw, dict):
                return self._default_doc()
            doc = self._default_doc()
            doc["default_target"] = str(raw.get("default_target") or "").strip()
            doc["allow_direct_catalog"] = bool(raw.get("allow_direct_catalog", True))
            if isinstance(raw.get("routes"), dict):
                doc["routes"] = dict(raw["routes"])
            if isinstance(raw.get("policies"), dict):
                doc["policies"] = dict(raw["policies"])
            return doc

    def save_persistent(self, doc: Mapping[str, Any]) -> None:
        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.routes_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(dict(doc), indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(tmp, self.routes_path)

    def _session_bucket(self, session_id: str, *, create: bool = False) -> dict[str, Any]:
        sid = (session_id or "").strip() or "_default"
        if sid not in self._sessions:
            if not create:
                return {"default_target": "", "routes": {}, "policies": {}}
            self._sessions[sid] = {"default_target": "", "routes": {}, "policies": {}}
        return self._sessions[sid]

    def clear_session(self, session_id: str) -> bool:
        sid = (session_id or "").strip() or "_default"
        with self._lock:
            return self._sessions.pop(sid, None) is not None

    # ---- mutations --------------------------------------------------------

    def define_route(self, name: str, data: Mapping[str, Any], *, scope: str = "session", session_id: str = "") -> dict[str, Any]:
        entry = _normalize_route_entry(name, data)
        if scope not in ("session", "persistent"):
            raise FlexDelegationError("scope must be 'session' or 'persistent'.")
        with self._lock:
            if scope == "session":
                bucket = self._session_bucket(session_id, create=True)
                bucket["routes"][name] = entry
            else:
                doc = self.load_persistent()
                doc["routes"][name] = entry
                self.save_persistent(doc)
        return copy.deepcopy(entry)

    def delete_route(self, name: str, *, scope: str = "auto", session_id: str = "") -> bool:
        name = _validate_name(name, "route name")
        with self._lock:
            removed = False
            if scope in ("auto", "session"):
                bucket = self._session_bucket(session_id, create=False)
                if name in bucket["routes"]:
                    del bucket["routes"][name]
                    removed = True
            if scope in ("auto", "persistent"):
                doc = self.load_persistent()
                if name in doc["routes"]:
                    del doc["routes"][name]
                    self.save_persistent(doc)
                    removed = True
            return removed

    def define_policy(self, name: str, data: Mapping[str, Any], *, scope: str = "session", session_id: str = "") -> dict[str, Any]:
        entry = _normalize_policy_entry(name, data)
        if scope not in ("session", "persistent"):
            raise FlexDelegationError("scope must be 'session' or 'persistent'.")
        with self._lock:
            if scope == "session":
                bucket = self._session_bucket(session_id, create=True)
                bucket["policies"][name] = entry
            else:
                doc = self.load_persistent()
                doc["policies"][name] = entry
                self.save_persistent(doc)
        return copy.deepcopy(entry)

    def delete_policy(self, name: str, *, scope: str = "auto", session_id: str = "") -> bool:
        name = _validate_name(name, "policy name")
        if name in BUILTIN_POLICIES and scope == "persistent":
            # Allow removing a persistent override of a builtin, otherwise error if not overridden.
            pass
        with self._lock:
            removed = False
            if scope in ("auto", "session"):
                bucket = self._session_bucket(session_id, create=False)
                if name in bucket["policies"]:
                    del bucket["policies"][name]
                    removed = True
            if scope in ("auto", "persistent"):
                doc = self.load_persistent()
                if name in doc["policies"]:
                    del doc["policies"][name]
                    self.save_persistent(doc)
                    removed = True
            return removed

    def set_default_target(self, target: str, *, scope: str = "session", session_id: str = "") -> str:
        cleaned = str(target or "").strip()
        if scope not in ("session", "persistent"):
            raise FlexDelegationError("scope must be 'session' or 'persistent'.")
        if cleaned:
            # Validate that the target actually resolves before accepting it.
            self.resolve_target(cleaned, session_id=session_id)
        with self._lock:
            if scope == "session":
                bucket = self._session_bucket(session_id, create=True)
                bucket["default_target"] = cleaned
            else:
                doc = self.load_persistent()
                doc["default_target"] = cleaned
                self.save_persistent(doc)
        return cleaned

    def set_allow_direct_catalog(self, enabled: bool) -> bool:
        with self._lock:
            doc = self.load_persistent()
            doc["allow_direct_catalog"] = bool(enabled)
            self.save_persistent(doc)
            return doc["allow_direct_catalog"]

    # ---- catalog & inspection ---------------------------------------------

    def catalog(self) -> dict[str, Any]:
        return _CATALOG_CACHE.load(self._config_path)

    def all_policies(self, *, session_id: str = "") -> dict[str, dict[str, Any]]:
        doc = self.load_persistent()
        with self._lock:
            bucket = self._session_bucket(session_id, create=False)
            session_policies = copy.deepcopy(bucket["policies"])
        merged: dict[str, dict[str, Any]] = {k: {**copy.deepcopy(v), "scope": "builtin"} for k, v in BUILTIN_POLICIES.items()}
        for k, v in doc.get("policies", {}).items():
            merged[k] = {**copy.deepcopy(v), "scope": "persistent"}
        for k, v in session_policies.items():
            merged[k] = {**copy.deepcopy(v), "scope": "session"}
        return merged

    def all_routes(self, *, delegation_config: Optional[Mapping[str, Any]] = None, session_id: str = "") -> dict[str, dict[str, Any]]:
        doc = self.load_persistent()
        with self._lock:
            bucket = self._session_bucket(session_id, create=False)
            session_routes = copy.deepcopy(bucket["routes"])
        merged: dict[str, dict[str, Any]] = {}
        # Config seed under delegation.backends.flex.routes (lowest priority).
        seed_routes = self._config_seed_routes(delegation_config)
        for k, v in seed_routes.items():
            merged[k] = {**copy.deepcopy(v), "scope": "config"}
        for k, v in doc.get("routes", {}).items():
            merged[k] = {**copy.deepcopy(v), "scope": "persistent"}
        for k, v in session_routes.items():
            merged[k] = {**copy.deepcopy(v), "scope": "session"}
        return merged

    def _config_seed_routes(self, delegation_config: Optional[Mapping[str, Any]] = None) -> dict[str, dict[str, Any]]:
        cfg = _as_mapping(delegation_config) if delegation_config is not None else _as_mapping(self.catalog().get("delegation"))
        backends = _as_mapping(cfg.get("backends"))
        own = _as_mapping(backends.get(BACKEND_NAME))
        raw = own.get("routes")
        out: dict[str, dict[str, Any]] = {}
        if isinstance(raw, Mapping):
            for k, v in raw.items():
                try:
                    out[str(k)] = _normalize_route_entry(str(k), v)
                except FlexDelegationError:
                    continue
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, Mapping) and isinstance(item.get("name"), str):
                    try:
                        out[item["name"].strip()] = _normalize_route_entry(item["name"].strip(), item)
                    except FlexDelegationError:
                        continue
        return out

    def effective_default(self, *, delegation_config: Optional[Mapping[str, Any]] = None, session_id: str = "") -> str:
        with self._lock:
            bucket = self._session_bucket(session_id, create=False)
            if bucket["default_target"]:
                return bucket["default_target"]
        doc = self.load_persistent()
        if doc["default_target"]:
            return doc["default_target"]
        cfg = _as_mapping(delegation_config) if delegation_config is not None else _as_mapping(self.catalog().get("delegation"))
        backends = _as_mapping(cfg.get("backends"))
        own = _as_mapping(backends.get(BACKEND_NAME))
        return str(own.get("default") or "").strip()

    def active_delegation_backend(self, delegation_config: Optional[Mapping[str, Any]] = None) -> str:
        """The configured ``delegation.backend`` name (``"default"`` when unset).

        Used by the swarm harness adapter to know whether Hermes core will call
        :meth:`FlexDelegationProvider.route_task` for a spawn (``"flex"``), which is
        the single producer of the pending policy binding in that mode.
        """
        if delegation_config is not None:
            return str(_as_mapping(delegation_config).get("backend") or "default").strip() or "default"
        cfg = _as_mapping(self.catalog().get("delegation"))
        return str(cfg.get("backend") or "default").strip() or "default"

    def snapshot(self, *, delegation_config: Optional[Mapping[str, Any]] = None, session_id: str = "") -> dict[str, Any]:
        doc = self.load_persistent()
        cat = self.catalog()
        with self._lock:
            bucket = copy.deepcopy(self._session_bucket(session_id, create=False))
        return {
            "backend": str((delegation_config or cat.get("delegation") or {}).get("backend") or "default"),
            "default_target": self.effective_default(delegation_config=delegation_config, session_id=session_id),
            "persistent_default": doc["default_target"],
            "session_default": bucket["default_target"],
            "allow_direct_catalog": doc["allow_direct_catalog"],
            "routes": self.all_routes(delegation_config=delegation_config, session_id=session_id),
            "profiles": cat.get("profiles", {}),
            "model_aliases": cat.get("model_aliases", {}),
            "providers": cat.get("providers", {}),
            "policies": self.all_policies(session_id=session_id),
            "session_override_count": len(bucket["routes"]) + len(bucket["policies"]) + (1 if bucket["default_target"] else 0),
        }

    # ---- target & policy resolution ---------------------------------------

    def resolve_policy(self, name: Optional[str], *, session_id: str = "") -> tuple[str, dict[str, Any]]:
        pname = (name or "full").strip() or "full"
        policies = self.all_policies(session_id=session_id)
        if pname not in policies:
            valid = ", ".join(sorted(policies))
            raise FlexDelegationError(f"Unknown policy {pname!r}. Valid policies: {valid}.")
        return pname, copy.deepcopy(policies[pname])

    def _resolve_direct_catalog(self, spec: str, cat: Mapping[str, Any]) -> dict[str, Any]:
        providers = cat.get("providers") or {}
        prov_part, model_part = spec.split("/", 1)
        prov_key = prov_part.strip()
        model_id = model_part.strip()
        if not prov_key or not model_id:
            raise FlexDelegationError(f"Invalid direct model target {spec!r}; use '<provider>/<model>'.")
        # Accept either 'openai-codex' or 'custom:openai-codex'.
        lookup_key = prov_key[7:] if prov_key.startswith("custom:") else prov_key
        pinfo = providers.get(lookup_key)
        if not pinfo:
            known = ", ".join(sorted(providers)) or "(none configured in config.yaml)"
            raise FlexDelegationError(
                f"Unknown provider {prov_key!r} in target {spec!r}. Configured providers: {known}."
            )
        models = pinfo.get("models") or []
        if models and model_id not in models and not pinfo.get("discover_models"):
            preview = ", ".join(models[:12]) + (" ..." if len(models) > 12 else "")
            raise FlexDelegationError(
                f"Model {model_id!r} is not listed under provider {lookup_key!r}. Available: {preview}."
            )
        canonical = pinfo["canonical_provider"]
        return {
            "kind": "model",
            "route": {"provider": canonical, "model": model_id, "label": f"{lookup_key}/{model_id}"},
            "cost_tier": infer_cost_tier(canonical, model_id),
            "default_policy": "full",
            "resolved_from": "catalog",
        }

    def resolve_target(
        self,
        raw_target: Optional[str],
        *,
        delegation_config: Optional[Mapping[str, Any]] = None,
        session_id: str = "",
        effort: Optional[str] = None,
        policy: Optional[str] = None,
    ) -> dict[str, Any]:
        """Resolve (target, effort, policy) into a core route dict plus metadata.

        Returns:
            {
              "route": {...},          # dict ready for DelegationProvider.route_task()
              "kind": "profile"|"model"|"parent",
              "target": str,
              "label": str,
              "policy_name": str,
              "policy": dict,
              "cost_tier": str,
              "resolved_from": str,
            }
        """
        cat = self.catalog()
        doc = self.load_persistent()
        routes = self.all_routes(delegation_config=delegation_config, session_id=session_id)
        aliases = cat.get("model_aliases") or {}
        profiles = cat.get("profiles") or {}

        chosen = (raw_target or "").strip()
        if not chosen:
            chosen = self.effective_default(delegation_config=delegation_config, session_id=session_id)

        eff = (effort or "").strip().lower()
        if eff and eff not in VALID_EFFORTS:
            raise FlexDelegationError(f"Unknown effort {effort!r}. Use one of: {', '.join(VALID_EFFORTS)}.")

        if not chosen:
            policy_name, policy_obj = self.resolve_policy(policy, session_id=session_id)
            out_route: dict[str, Any] = {}
            if eff:
                out_route["reasoning_effort"] = eff
            return {
                "route": out_route,
                "kind": "parent",
                "target": "",
                "label": "parent",
                "policy_name": policy_name,
                "policy": policy_obj,
                "cost_tier": "unknown",
                "resolved_from": "parent",
            }

        resolved: Optional[dict[str, Any]] = None

        if chosen.startswith("route:"):
            rname = chosen[6:].strip()
            if rname not in routes:
                raise FlexDelegationError(self._unknown_target_msg(chosen, routes, profiles, aliases, doc["allow_direct_catalog"]))
            resolved = self._route_entry_to_resolved(rname, routes[rname])
        elif chosen.startswith("profile:"):
            pname = chosen[8:].strip()
            if not _profile_exists(pname, profiles):
                raise FlexDelegationError(self._unknown_target_msg(chosen, routes, profiles, aliases, doc["allow_direct_catalog"]))
            resolved = {
                "kind": "profile",
                "route": {"profile": pname, "label": f"profile:{pname}"},
                "cost_tier": infer_profile_cost_tier(pname),
                "default_policy": "full",
                "resolved_from": "profile",
            }
        elif chosen.startswith("alias:"):
            aname = chosen[6:].strip()
            if aname not in aliases:
                raise FlexDelegationError(self._unknown_target_msg(chosen, routes, profiles, aliases, doc["allow_direct_catalog"]))
            resolved = self._alias_to_resolved(aname, aliases[aname])
        elif "/" in chosen:
            if not doc.get("allow_direct_catalog", True):
                raise FlexDelegationError(
                    f"Direct provider/model target {chosen!r} is disabled (allow_direct_catalog=false). "
                    f"Define a named route via flex_delegation or /flex add first."
                )
            resolved = self._resolve_direct_catalog(chosen, cat)
        else:
            # Bare name resolution order: route -> profile -> model_alias.
            if chosen in routes:
                resolved = self._route_entry_to_resolved(chosen, routes[chosen])
            elif _profile_exists(chosen, profiles):
                resolved = {
                    "kind": "profile",
                    "route": {"profile": chosen, "label": f"profile:{chosen}"},
                    "cost_tier": infer_profile_cost_tier(chosen),
                    "default_policy": "full",
                    "resolved_from": "profile",
                }
            elif chosen in aliases:
                resolved = self._alias_to_resolved(chosen, aliases[chosen])
            else:
                raise FlexDelegationError(self._unknown_target_msg(chosen, routes, profiles, aliases, doc["allow_direct_catalog"]))

        assert resolved is not None
        out_route = dict(resolved["route"])
        if eff:
            if resolved["kind"] == "profile":
                raise FlexDelegationError(
                    f"Target {chosen!r} is a profile route: profiles own their own reasoning_effort in config.yaml. "
                    f"Omit `effort` for profile targets, or use a model route / alias / provider/model target."
                )
            out_route["reasoning_effort"] = eff

        effective_policy_name = (policy or "").strip() or resolved.get("default_policy") or "full"
        policy_name, policy_obj = self.resolve_policy(effective_policy_name, session_id=session_id)

        return {
            "route": out_route,
            "kind": resolved["kind"],
            "target": chosen,
            "label": out_route.get("label") or chosen,
            "policy_name": policy_name,
            "policy": policy_obj,
            "cost_tier": resolved.get("cost_tier", "unknown"),
            "resolved_from": resolved.get("resolved_from", "route"),
        }

    def _route_entry_to_resolved(self, name: str, entry: Mapping[str, Any]) -> dict[str, Any]:
        if entry.get("kind") == "profile":
            pname = str(entry.get("profile") or name)
            return {
                "kind": "profile",
                "route": {"profile": pname, "label": name},
                "cost_tier": entry.get("cost_tier", "unknown"),
                "default_policy": entry.get("default_policy", "full"),
                "resolved_from": f"route:{entry.get('scope', 'persistent')}",
            }
        route: dict[str, Any] = {"model": entry["model"], "label": name}
        for key in ("provider", "base_url", "reasoning_effort", "service_tier", "fallback_providers"):
            if entry.get(key) not in (None, ""):
                route[key] = entry[key]
        return {
            "kind": "model",
            "route": route,
            "cost_tier": entry.get("cost_tier", infer_cost_tier(str(entry.get("provider") or ""), str(entry.get("model") or ""))),
            "default_policy": entry.get("default_policy", "full"),
            "resolved_from": f"route:{entry.get('scope', 'persistent')}",
        }

    def _alias_to_resolved(self, name: str, alias: Mapping[str, Any]) -> dict[str, Any]:
        route: dict[str, Any] = {"model": alias["model"], "label": f"alias:{name}"}
        if alias.get("provider"):
            route["provider"] = alias["provider"]
        return {
            "kind": "model",
            "route": route,
            "cost_tier": alias.get("cost_tier", infer_cost_tier(str(alias.get("provider") or ""), str(alias.get("model") or ""))),
            "default_policy": "full",
            "resolved_from": "alias",
        }

    @staticmethod
    def _unknown_target_msg(
        chosen: str,
        routes: Mapping[str, Any],
        profiles: Mapping[str, Any],
        aliases: Mapping[str, Any],
        allow_direct: bool,
    ) -> str:
        parts = [f"Unknown delegation target {chosen!r}."]
        if routes:
            parts.append(f"Routes: {', '.join(sorted(routes))}.")
        if profiles:
            parts.append(f"Profiles: {', '.join(sorted(profiles))}.")
        if aliases:
            parts.append(f"Aliases: {', '.join(sorted(aliases))}.")
        if allow_direct:
            parts.append("Direct catalog targets ('<provider>/<model>') are also enabled.")
        parts.append("Call flex_delegation(action='list') to inspect all targets.")
        return " ".join(parts)

    # ---- import from official advanced-delegation -------------------------

    def import_from_advanced(self, delegation_config: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        cfg = _as_mapping(delegation_config) if delegation_config is not None else _as_mapping(self.catalog().get("delegation"))
        backends = _as_mapping(cfg.get("backends"))
        imported_routes: list[str] = []
        default_target = ""

        mm = _as_mapping(backends.get("model_map"))
        raw_opts = mm.get("options")
        for opt in raw_opts if isinstance(raw_opts, list) else []:
            if not isinstance(opt, Mapping) or not opt.get("name"):
                continue
            rname = str(opt["name"]).strip()
            try:
                self.define_route(
                    rname,
                    {
                        "kind": "model",
                        "provider": opt.get("provider", ""),
                        "base_url": opt.get("base_url", ""),
                        "model": opt.get("model", ""),
                        "reasoning_effort": opt.get("reasoning_effort", ""),
                        "service_tier": opt.get("service_tier", ""),
                        "description": opt.get("description", ""),
                    },
                    scope="persistent",
                )
                imported_routes.append(rname)
            except FlexDelegationError:
                continue
        mm_default = mm.get("default")
        if isinstance(mm_default, str) and mm_default.strip():
            default_target = f"route:{mm_default.strip()}"

        pr = _as_mapping(backends.get("profile_routes"))
        pr_default = pr.get("default")
        if isinstance(pr_default, str) and pr_default.strip():
            default_target = f"profile:{pr_default.strip()}"

        if default_target:
            with self._lock:
                doc = self.load_persistent()
                if not doc["default_target"]:
                    doc["default_target"] = default_target
                    self.save_persistent(doc)

        return {"imported_routes": imported_routes, "default_target": self.load_persistent()["default_target"]}

    def seed_presets(self, *, overwrite: bool = False) -> dict[str, Any]:
        """Install benchmark-backed role presets into persistent routes.json."""
        added: list[str] = []
        updated: list[str] = []
        skipped: list[str] = []
        with self._lock:
            doc = self.load_persistent()
            routes = doc["routes"]
            for name, spec in RECOMMENDED_PRESETS.items():
                norm = _normalize_route_entry(name, spec)
                if name not in routes:
                    routes[name] = norm
                    added.append(name)
                elif overwrite:
                    routes[name] = norm
                    updated.append(name)
                else:
                    skipped.append(name)
            self.save_persistent(doc)
        return {"added": added, "updated": updated, "skipped": skipped}

    def free_target_names(self, *, session_id: str = "") -> list[str]:
        """List currently available free targets (routes, free profiles, free aliases)."""
        names: list[str] = []
        for rname, r in sorted(self.all_routes(session_id=session_id).items()):
            tier = r.get("cost_tier")
            if r.get("kind") == "profile" and tier not in ("free", "paid"):
                tier = infer_profile_cost_tier(str(r.get("profile") or rname))
            if tier == "free":
                names.append(rname)
        cat = self.catalog()
        for pname in sorted(cat.get("profiles") or {}):
            if infer_profile_cost_tier(pname) == "free":
                names.append(f"profile:{pname}")
        for aname, ainfo in sorted((cat.get("model_aliases") or {}).items()):
            if ainfo.get("cost_tier") == "free":
                names.append(f"alias:{aname}")
        return names

    # ---- telemetry ledger (read by Desktop UI & context-lens) -------------

    def append_ledger(self, record: Mapping[str, Any]) -> None:
        entry = {"ts": datetime.now(timezone.utc).isoformat(), **dict(record)}
        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with self.ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def read_ledger(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        try:
            lines = self.ledger_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in reversed(lines[-max(1, limit * 2) :]):
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    out.append(parsed)
            except json.JSONDecodeError:
                continue
            if len(out) >= limit:
                break
        return out


_DEFAULT_STORE: Optional[FlexStore] = None
_STORE_LOCK = threading.Lock()


def get_store() -> FlexStore:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = FlexStore()
        return _DEFAULT_STORE


def reset_default_store(store: Optional[FlexStore] = None) -> None:
    """Test helper to swap or clear the process-wide default FlexStore."""
    global _DEFAULT_STORE
    with _STORE_LOCK:
        _DEFAULT_STORE = store
