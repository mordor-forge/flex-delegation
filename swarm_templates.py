"""Swarm Template (Blueprint) engine for Flex Swarm.

A *swarm template* is a declarative YAML/JSON blueprint for a recurring team:
its coordinator procedure, the roles it needs, each role's default target
route, the skills and infrastructure that role watches, and the brief/done
criteria the broker stamps onto the Shared Board.

Templates are intentionally data-only: loading a template never spawns a
member. :func:`instantiate_template` creates the swarm and registers the
selected roles through :class:`~.swarm_broker.SwarmBroker`; the coordinator
still calls ``flex_swarm(action="start")`` when it is ready to spend tokens.

Resolution order (later wins by template ``id``):

1. bundled templates next to this module (``templates/*.yaml|yml|json``)
2. ``$HERMES_HOME/flex-delegation/templates`` (per-profile user overrides)
3. explicit ``extra_dirs`` passed by the caller (tests, fleet packs)

PyYAML is imported lazily and safely: Hermes ships ``ruamel.yaml``, so that
loader is preferred when present and PyYAML is the fallback. Nothing here
imports Hermes core modules.
"""
from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from .store import FlexDelegationError, get_hermes_home_dir

logger = logging.getLogger(__name__)

BUNDLED_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

_TEMPLATE_SUFFIXES = (".yaml", ".yml", ".json")
_TEMPLATE_ID_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_POLICY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_ROLE_KINDS = ("worker", "verifier")
_WORKSPACE_MODES = ("shared", "worktree")
_RESERVED_HANDLES = ("@coordinator", "@monitor", "@user", "@all")


class TemplateError(FlexDelegationError):
    """Invalid template definition, unreadable template file, or unknown role/id."""


# --------------------------------------------------------------------------- paths


def user_templates_dir() -> Path:
    """Per-profile template overlay directory (honors the ``HERMES_HOME`` env override)."""
    return get_hermes_home_dir() / "flex-delegation" / "templates"


# --------------------------------------------------------------------------- loading


def _load_yaml_text(text: str, path: Path) -> Any:
    """Parse YAML with ruamel (Hermes runtime) or PyYAML, raising TemplateError."""
    try:
        from ruamel.yaml import YAML  # type: ignore[import-not-found]

        try:
            return YAML(typ="safe").load(text)
        except Exception as exc:  # noqa: BLE001 - normalize loader errors
            raise TemplateError(f"Invalid YAML swarm template {path}: {exc}") from exc
    except ImportError:
        pass
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - PyYAML ships in the plugin test env
        raise TemplateError(
            f"Cannot read YAML swarm template {path}: PyYAML (or ruamel.yaml) is required."
        ) from exc
    try:
        return yaml.safe_load(text)
    except Exception as exc:  # noqa: BLE001 - normalize loader errors
        raise TemplateError(f"Invalid YAML swarm template {path}: {exc}") from exc


def _load_template_file(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TemplateError(f"Cannot read swarm template {path}: {exc}") from exc
    if path.suffix.lower() == ".json":
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TemplateError(f"Invalid JSON swarm template {path}: {exc}") from exc
    else:
        raw = _load_yaml_text(text, path)
    if not isinstance(raw, Mapping):
        raise TemplateError(f"Swarm template {path} must contain a mapping/object at the top level.")
    return dict(raw)


def _template_files(directory: Path) -> Iterable[Path]:
    if not directory.is_dir():
        return ()
    return tuple(
        path
        for path in sorted(directory.iterdir(), key=lambda p: p.name)
        if path.is_file() and path.suffix.lower() in _TEMPLATE_SUFFIXES
    )


# --------------------------------------------------------------------------- validation


def _where(source: str) -> str:
    return f"{source}: " if source else ""


def _required_str(raw: Mapping[str, Any], key: str, *, source: str, what: str = "") -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        label = what or key
        raise TemplateError(f"{_where(source)}{label} must be a non-empty string.")
    return value.strip()


def _optional_str(raw: Mapping[str, Any], key: str, *, source: str) -> str:
    value = raw.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TemplateError(f"{_where(source)}{key} must be a string.")
    return value.strip()


def _string_list(raw: Mapping[str, Any], key: str, *, source: str) -> list[str]:
    value = raw.get(key)
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise TemplateError(f"{_where(source)}{key} must be a list of strings.")
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise TemplateError(f"{_where(source)}{key} must contain only strings (got {type(item).__name__}).")
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def _normalize_handle(raw: Any, *, source: str, field: str = "role name") -> str:
    value = str(raw or "").strip()
    if not value:
        raise TemplateError(f"{_where(source)}{field} must be a non-empty string.")
    if not value.startswith("@"):
        value = "@" + value
    body = value[1:]
    if not _HANDLE_RE.match(body):
        raise TemplateError(
            f"{_where(source)}Invalid {field} {value!r}: use '@' plus 1-64 characters matching "
            "[A-Za-z0-9._-], starting with a letter or digit."
        )
    if value.lower() in _RESERVED_HANDLES:
        raise TemplateError(
            f"{_where(source)}Role name {value!r} is reserved: @coordinator and @monitor are "
            "created by the broker, @user is the human, and @all is the broadcast mention."
        )
    return value


def _validate_role(raw: Any, *, index: int, source: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise TemplateError(f"{_where(source)}roles[{index}] must be an object.")
    name = _normalize_handle(raw.get("name"), source=source, field=f"roles[{index}].name")

    kind = str(raw.get("role") or "").strip().lower()
    if kind not in _ROLE_KINDS:
        raise TemplateError(
            f"{_where(source)}roles[{index}] ({name}): role must be 'worker' or 'verifier' (got {kind!r})."
        )

    default_target = _required_str(
        raw, "default_target", source=source, what=f"roles[{index}] ({name}).default_target"
    )

    optional_raw = raw.get("optional", False)
    if not isinstance(optional_raw, bool):
        raise TemplateError(f"{_where(source)}roles[{index}] ({name}).optional must be a boolean.")

    description = _optional_str(raw, "description", source=source)
    brief = _optional_str(raw, "brief", source=source)
    done_when = _optional_str(raw, "done_when", source=source)
    owns = _string_list(raw, "owns", source=source)
    skills = _string_list(raw, "skills", source=source)
    infra_watch = _string_list(raw, "infra_watch", source=source)

    policy: Optional[str] = None
    raw_policy = raw.get("policy")
    if raw_policy is not None:
        if not isinstance(raw_policy, str) or not raw_policy.strip():
            raise TemplateError(
                f"{_where(source)}roles[{index}] ({name}).policy must be a non-empty policy name or null."
            )
        policy = raw_policy.strip()
        if not _POLICY_RE.match(policy):
            raise TemplateError(
                f"{_where(source)}roles[{index}] ({name}).policy {policy!r} is not a valid policy name."
            )

    return {
        "name": name,
        "role": kind,
        "default_target": default_target,
        "optional": optional_raw,
        "description": description,
        "owns": owns,
        "skills": skills,
        "infra_watch": infra_watch,
        "brief": brief,
        "done_when": done_when,
        "policy": policy,
    }


def validate_template(raw: dict[str, Any], *, source: str = "") -> dict[str, Any]:
    """Validate and normalize one template definition.

    Raises :class:`TemplateError` with an actionable message on any problem.
    Unknown top-level/role keys are ignored for forward compatibility; the
    returned dict contains only the canonical fields the engine understands.
    """
    if not isinstance(raw, Mapping):
        raise TemplateError(f"{_where(source)}swarm template must be a mapping/object.")

    template_id = _required_str(raw, "id", source=source, what="template id")
    if not _TEMPLATE_ID_RE.match(template_id):
        raise TemplateError(
            f"{_where(source)}Invalid template id {template_id!r}: use only [a-zA-Z0-9._-]."
        )

    name = _required_str(raw, "name", source=source, what="template name")
    description = _optional_str(raw, "description", source=source)
    coordinator_workflow = _required_str(
        raw, "coordinator_workflow", source=source, what="coordinator_workflow"
    )

    workspace_mode = str(raw.get("workspace_mode") or "shared").strip().lower()
    if workspace_mode not in _WORKSPACE_MODES:
        raise TemplateError(
            f"{_where(source)}workspace_mode must be one of {', '.join(_WORKSPACE_MODES)} "
            f"(got {workspace_mode!r})."
        )

    raw_config = raw.get("default_config")
    if raw_config is None:
        raw_config = {}
    if not isinstance(raw_config, Mapping):
        raise TemplateError(f"{_where(source)}default_config must be an object.")
    if any(not isinstance(key, str) for key in raw_config):
        raise TemplateError(f"{_where(source)}default_config keys must be strings.")
    default_config = copy.deepcopy(dict(raw_config))

    raw_roles = raw.get("roles")
    if not isinstance(raw_roles, list) or not raw_roles:
        raise TemplateError(f"{_where(source)}roles must be a non-empty list.")

    roles: list[dict[str, Any]] = []
    seen_handles: set[str] = set()
    for index, role_raw in enumerate(raw_roles):
        role = _validate_role(role_raw, index=index, source=source)
        if role["name"] in seen_handles:
            raise TemplateError(f"{_where(source)}Duplicate role handle {role['name']!r}.")
        seen_handles.add(role["name"])
        roles.append(role)

    if not any(role["role"] == "worker" and not role["optional"] for role in roles):
        raise TemplateError(
            f"{_where(source)}template {template_id!r} must define at least one non-optional worker role."
        )

    return {
        "id": template_id,
        "name": name,
        "description": description,
        "workspace_mode": workspace_mode,
        "default_config": default_config,
        "coordinator_workflow": coordinator_workflow,
        "roles": roles,
        "source": str(source or ""),
    }


# --------------------------------------------------------------------------- catalog


def _load_templates_from_dir(directory: Path, *, origin: str, out: dict[str, dict[str, Any]]) -> None:
    for path in _template_files(directory):
        try:
            template = validate_template(_load_template_file(path), source=str(path))
        except TemplateError as exc:
            # One broken user file must not make every other template unlistable; the
            # error is logged and the previous definition for that id stays available.
            logger.warning("flex-swarm-templates: skipping %s: %s", path, exc)
            continue
        template["origin"] = origin
        out[template["id"]] = template


def _collect_templates(extra_dirs: Optional[Sequence[Path]] = None) -> dict[str, dict[str, Any]]:
    templates: dict[str, dict[str, Any]] = {}
    _load_templates_from_dir(BUNDLED_TEMPLATES_DIR, origin="bundled", out=templates)
    _load_templates_from_dir(user_templates_dir(), origin="user", out=templates)
    for directory in extra_dirs or ():
        _load_templates_from_dir(Path(directory), origin="user", out=templates)
    return templates


def list_templates(*, extra_dirs: Optional[Sequence[Path]] = None) -> list[dict[str, Any]]:
    """Return every valid template, later directories overriding earlier ones by ``id``."""
    templates = _collect_templates(extra_dirs)
    return [copy.deepcopy(templates[template_id]) for template_id in sorted(templates)]


def get_template(template_id: str, *, extra_dirs: Optional[Sequence[Path]] = None) -> dict[str, Any]:
    """Return one fully validated template or raise :class:`TemplateError`."""
    templates = _collect_templates(extra_dirs)
    wanted = str(template_id or "").strip()
    template = templates.get(wanted)
    if template is None:
        known = ", ".join(sorted(templates)) or "(none)"
        raise TemplateError(f"Unknown swarm template: {wanted!r}. Known templates: {known}.")
    return copy.deepcopy(template)


# --------------------------------------------------------------------------- instantiation


def _role_brief(
    template: Mapping[str, Any],
    role: Mapping[str, Any],
    *,
    target: str,
    workspace_mode: str,
    extra_context: str,
) -> str:
    """Compose the member brief: role mission + skills + watched infra + extra context."""
    lines: list[str] = [
        f"You are {role['name']}, {role['role']} on swarm template "
        f"`{template['id']}` ({template['name']})."
    ]
    if template.get("description"):
        lines.append(f"Template mission: {template['description']}")
    if role.get("description"):
        lines.append(f"Role: {role['description']}")
    if role.get("brief"):
        lines.append(role["brief"].rstrip())
    if role.get("skills"):
        lines.append("Load these skills first: " + ", ".join(f"`{skill}`" for skill in role["skills"]) + ".")
    if role.get("infra_watch"):
        lines.append("Infra/systems to watch: " + "; ".join(role["infra_watch"]) + ".")
    if role.get("policy"):
        lines.append(f"Policy hint: `{role['policy']}`.")
    lines.append(f"Target route: `{target}`. Workspace mode: {workspace_mode}.")
    if extra_context.strip():
        lines.append("Additional context from the coordinator:")
        lines.append(extra_context.strip())
    return "\n".join(lines)


def _resolve_requested_handles(
    raw_values: Optional[Sequence[str]],
    *,
    by_handle: Mapping[str, Mapping[str, Any]],
    template_id: str,
    field: str,
) -> list[str]:
    if isinstance(raw_values, str):
        # Model tool calls occasionally send a comma-separated string instead of a list.
        raw_values = [part for part in raw_values.split(",") if part.strip()]
    resolved: list[str] = []
    for raw in raw_values or ():
        handle = _normalize_handle(raw, source=f"swarm template {template_id!r}", field=field)
        if handle not in by_handle:
            valid = ", ".join(sorted(by_handle))
            raise TemplateError(
                f"Unknown role {handle!r} in {field} for swarm template {template_id!r}. "
                f"Valid roles: {valid}."
            )
        if handle not in resolved:
            resolved.append(handle)
    return resolved


def instantiate_template(
    broker: Any,
    template_id: str,
    *,
    swarm_id: str,
    goal: str = "",
    repo_path: str = "",
    target_overrides: Optional[Mapping[str, str]] = None,
    owns_overrides: Optional[Mapping[str, Sequence[str]]] = None,
    include_roles: Optional[Sequence[str]] = None,
    exclude_roles: Optional[Sequence[str]] = None,
    extra_context: str = "",
    workspace_mode: Optional[str] = None,
    config_overrides: Optional[Mapping[str, Any]] = None,
    parent_session_id: Optional[str] = None,
    extra_dirs: Optional[Sequence[Path]] = None,
) -> dict[str, Any]:
    """Create a swarm and register every selected template role on it.

    Optional roles stay out of the default team (0 tokens) unless named in
    ``include_roles``. ``exclude_roles`` drops required roles too, but never
    every worker. Target overrides accept handles with or without ``@``.
    """
    template = get_template(template_id, extra_dirs=extra_dirs)
    roles = list(template["roles"])
    by_handle = {role["name"]: role for role in roles}

    selected: set[str] = {role["name"] for role in roles if not role["optional"]}
    selected.update(
        _resolve_requested_handles(
            include_roles,
            by_handle=by_handle,
            template_id=template["id"],
            field="include_roles",
        )
    )
    for handle in _resolve_requested_handles(
        exclude_roles,
        by_handle=by_handle,
        template_id=template["id"],
        field="exclude_roles",
    ):
        selected.discard(handle)
    if not any(by_handle[handle]["role"] == "worker" for handle in selected):
        raise TemplateError(
            f"Swarm template {template['id']!r}: excluding every worker role leaves nothing to do."
        )

    resolved_overrides: dict[str, str] = {}
    if target_overrides is not None:
        if not isinstance(target_overrides, Mapping):
            raise TemplateError("target_overrides must be an object mapping role handles to targets.")
        for raw_key, raw_target in target_overrides.items():
            handle = _normalize_handle(
                raw_key,
                source=f"swarm template {template['id']!r}",
                field="target_overrides key",
            )
            if handle not in by_handle:
                valid = ", ".join(sorted(by_handle))
                raise TemplateError(
                    f"Unknown role {handle!r} in target_overrides for swarm template "
                    f"{template['id']!r}. Valid roles: {valid}."
                )
            if not isinstance(raw_target, str) or not raw_target.strip():
                raise TemplateError(
                    f"target_overrides for {handle!r} must be a non-empty target string."
                )
            resolved_overrides[handle] = raw_target.strip()

    resolved_owns_overrides: dict[str, list[str]] = {}
    if owns_overrides is not None:
        if not isinstance(owns_overrides, Mapping):
            raise TemplateError(
                "owns_overrides must be an object mapping role handles to lists of path globs."
            )
        for raw_key, raw_owns in owns_overrides.items():
            handle = _normalize_handle(
                raw_key,
                source=f"swarm template {template['id']!r}",
                field="owns_overrides key",
            )
            if handle not in by_handle:
                valid = ", ".join(sorted(by_handle))
                raise TemplateError(
                    f"Unknown role {handle!r} in owns_overrides for swarm template "
                    f"{template['id']!r}. Valid roles: {valid}."
                )
            resolved_owns_overrides[handle] = _string_list(
                {f"owns_overrides[{handle!r}]": raw_owns},
                f"owns_overrides[{handle!r}]",
                source=f"swarm template {template['id']!r}",
            )

    chosen_workspace_mode = template["workspace_mode"]
    if workspace_mode is not None:
        chosen_workspace_mode = str(workspace_mode or "").strip().lower()
        if chosen_workspace_mode not in _WORKSPACE_MODES:
            raise TemplateError(
                f"workspace_mode must be one of {', '.join(_WORKSPACE_MODES)} "
                f"(got {workspace_mode!r})."
            )

    merged_config = copy.deepcopy(dict(template.get("default_config") or {}))
    if config_overrides is not None:
        if not isinstance(config_overrides, Mapping):
            raise TemplateError("config_overrides must be an object.")
        merged_config.update(copy.deepcopy(dict(config_overrides)))

    swarm = broker.create_swarm(
        swarm_id,
        name=template["name"],
        goal=goal,
        repo_path=repo_path,
        workspace_mode=chosen_workspace_mode,
        parent_session_id=str(parent_session_id or ""),
        config=merged_config,
    )

    active_handles = [role["name"] for role in roles if role["name"] in selected]
    members: list[dict[str, Any]] = []
    target_map: dict[str, str] = {}
    owns_map: dict[str, list[str]] = {}
    for handle in active_handles:
        role = by_handle[handle]
        target = resolved_overrides.get(handle, role["default_target"])
        owns = list(resolved_owns_overrides.get(handle, role["owns"]))
        brief = _role_brief(
            template,
            role,
            target=target,
            workspace_mode=chosen_workspace_mode,
            extra_context=str(extra_context or ""),
        )
        member = broker.add_member(
            swarm_id,
            handle,
            role=role["role"],
            owns=owns,
            target=target,
            brief=brief,
            done_when=role["done_when"],
        )
        members.append(member)
        target_map[handle] = target
        owns_map[handle] = owns

    skipped_optional_roles = [
        role["name"] for role in roles if role["optional"] and role["name"] not in selected
    ]

    return {
        "template_id": template["id"],
        "swarm": swarm,
        "members": members,
        "skipped_optional_roles": skipped_optional_roles,
        "coordinator_workflow": template["coordinator_workflow"],
        "target_map": target_map,
        "owns_map": owns_map,
    }
