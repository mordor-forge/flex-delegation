"""The `flex` DelegationProvider: hybrid profile + live model-route + alias + direct catalog routing."""
from __future__ import annotations

from typing import Any, Mapping

from agent.delegation_provider import DelegationProvider, DelegationRouteError

from . import policy_guard
from .store import BACKEND_NAME, VALID_EFFORTS, FlexDelegationError, current_session_id, get_store


class FlexDelegationProvider(DelegationProvider):
    """`delegation.backend: flex` — hybrid routing with zero-cache-break live configurability."""

    @property
    def name(self) -> str:
        return BACKEND_NAME

    @property
    def display_name(self) -> str:
        return "Flex hybrid routing"

    @property
    def summary(self) -> str:
        return "Mix Hermes profiles, live model routes, aliases, direct catalog models, and tool policies without cache breaks."

    def task_parameters(self, config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        # Deliberately omit dynamic enums on `target` and `policy` so routes/policies can be
        # added or changed mid-session without rebuilding the tool schema or breaking prompt cache.
        return {
            "target": {
                "type": "string",
                "description": (
                    "Where to run this subagent. Accepts: a named route ('<name>' or 'route:<name>'), "
                    "a Hermes profile ('<profile>' or 'profile:<profile>'), a config.yaml model alias "
                    "('<alias>' or 'alias:<alias>'), or a validated direct catalog model ('<provider>/<model>', "
                    "e.g. 'openai-codex/gpt-6.3-astra' or 'deepseek/deepseek-flash'). Omit to use the active default target. "
                    "Call flex_delegation(action='list') to inspect live routes, profiles, aliases, and models."
                ),
            },
            "effort": {
                "type": "string",
                "enum": list(VALID_EFFORTS),
                "description": (
                    "Optional reasoning_effort override for non-profile targets (routes, aliases, direct models). "
                    "Omit for profile targets (profiles own their configured reasoning effort)."
                ),
            },
            "policy": {
                "type": "string",
                "description": (
                    "Optional tool guardrail policy for this subagent: 'full' (default), 'read-only', "
                    "'read-only-with-shell', 'no-mcp', 'code-only', or a custom named policy from flex_delegation. "
                    "Enforced at tool-call time; use a profile target when true MCP/tool schema isolation is required."
                ),
            },
        }

    def description(self, config: Mapping[str, Any]) -> str:
        return (
            "Flex hybrid delegation is active: each task may set `target` (profile, live route, alias, or "
            "`provider/model` from config.yaml), `effort` (for non-profile targets), and `policy` "
            "(`full`, `read-only`, `read-only-with-shell`, `no-mcp`, `code-only`, or custom). "
            "Mix profiles and model routes freely in the same batch; use `flex_delegation` to inspect or define "
            "routes and policies on the fly without breaking prompt cache."
        )

    def route_task(self, task: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        store = get_store()
        sid = current_session_id()
        try:
            resolved = store.resolve_target(
                task.get("target"),
                delegation_config=config,
                session_id=sid,
                effort=task.get("effort"),
                policy=task.get("policy"),
            )
        except FlexDelegationError as exc:
            raise DelegationRouteError(str(exc)) from exc

        policy_guard.enqueue_pending(str(task.get("goal") or ""), resolved)
        return dict(resolved["route"])
