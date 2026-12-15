"""`hermes flex` CLI subcommands for inspecting and managing flex-delegation."""
from __future__ import annotations

import json
import sys
from typing import Any

from .store import BACKEND_NAME, FlexDelegationError, get_store


def setup_parser(parser) -> None:
    sub = parser.add_subparsers(dest="flex_command", metavar="<command>")

    st = sub.add_parser("status", help="Print active backend, default target, routes, profiles, aliases, and policies")
    st.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")

    ls = sub.add_parser("list", help="List configured routes and policies")
    ls.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")

    add = sub.add_parser("add", help="Add or update a persistent model route")
    add.add_argument("name", help="Route name")
    add.add_argument("spec", help="Target '<provider>/<model>'")
    add.add_argument("--effort", default="", help="Reasoning effort (none|minimal|low|medium|high|xhigh|max)")
    add.add_argument("--policy", default="full", help="Default tool policy")
    add.add_argument("--cost", default="", help="Cost tier (free|paid|unknown)")
    add.add_argument("--description", default="", help="Short route description")

    rm = sub.add_parser("rm", help="Delete a persistent route")
    rm.add_argument("name", help="Route name")

    use = sub.add_parser("default", help="Set persistent default target")
    use.add_argument("target", help="Target name (or empty string to inherit parent)")

    sub.add_parser("enable", help="Set delegation.backend = flex in active profile config.yaml")
    sub.add_parser("import-advanced", help="Import routes/default from existing advanced-delegation config")
    seed = sub.add_parser("seed-presets", help="Install benchmark-backed role presets into persistent routes.json")
    seed.add_argument("--overwrite", action="store_true", help="Overwrite existing routes with preset defaults")

    wv = sub.add_parser("wave", help="Inspect or verify DuoDiscover Wave optimization campaigns")
    wv.add_argument("wave_action", nargs="?", default="list", choices=["list", "status", "verify", "export-gate"])
    wv.add_argument("campaign_id", nargs="?", default="", help="Wave campaign id")
    wv.add_argument("--output-dir", default="", help="Destination dir for export-gate")
    wv.add_argument("--include-unverified", action="store_true", help="Allow exporting gate before verify_victory")
    wv.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")

    parser.set_defaults(func=handle)


def handle(args: Any) -> int:
    store = get_store()
    cmd = getattr(args, "flex_command", None) or "status"
    try:
        if cmd in ("status", "list"):
            snap = store.snapshot()
            if getattr(args, "as_json", False):
                print(json.dumps(snap, indent=2, sort_keys=True))
                return 0
            from .slash import _format_status

            print(_format_status(snap))
            return 0

        if cmd == "add":
            if "/" not in args.spec:
                raise FlexDelegationError("spec must be '<provider>/<model>'.")
            prov, model = args.spec.split("/", 1)
            cat_providers = store.catalog().get("providers") or {}
            provider = cat_providers[prov]["canonical_provider"] if prov in cat_providers else prov
            entry = store.define_route(
                args.name,
                {
                    "kind": "model",
                    "provider": provider,
                    "model": model,
                    "reasoning_effort": args.effort,
                    "default_policy": args.policy,
                    "cost_tier": args.cost,
                    "description": args.description,
                },
                scope="persistent",
            )
            print(f"Saved route {args.name!r} -> {entry['provider']}/{entry['model']} (policy={entry['default_policy']}).")
            return 0

        if cmd == "rm":
            if store.delete_route(args.name, scope="persistent"):
                print(f"Removed route {args.name!r}.")
                return 0
            print(f"No persistent route named {args.name!r}.", file=sys.stderr)
            return 1

        if cmd == "default":
            chosen = store.set_default_target(args.target, scope="persistent")
            print(f"Persistent default target set to {chosen or '(parent)'!r}.")
            return 0

        if cmd == "import-advanced":
            res = store.import_from_advanced()
            print(json.dumps(res, indent=2))
            return 0

        if cmd == "seed-presets":
            res = store.seed_presets(overwrite=bool(getattr(args, "overwrite", False)))
            print(json.dumps(res, indent=2))
            return 0

        if cmd == "wave":
            from .wave_engine import get_wave_engine

            eng = get_wave_engine()
            wact = getattr(args, "wave_action", "list")
            cid = getattr(args, "campaign_id", "")
            if wact == "list":
                camps = eng.list_campaigns()
                print(json.dumps(camps, indent=2))
                return 0
            if not cid:
                raise FlexDelegationError(f"campaign_id is required for 'wave {wact}'.")
            if wact == "status":
                print(json.dumps(eng.status(cid), indent=2))
                return 0
            if wact == "verify":
                chk = eng.verify_ledger(cid)
                print(json.dumps(chk, indent=2))
                return 0 if chk["valid"] else 1
            if wact == "export-gate":
                out = eng.export_regression_gate(
                    cid,
                    output_dir=getattr(args, "output_dir", ""),
                    include_unverified=bool(getattr(args, "include_unverified", False)),
                )
                print(json.dumps(out, indent=2))
                return 0

        if cmd == "enable":
            from agent.delegation_backends import set_global_backend

            set_global_backend(BACKEND_NAME)
            print("Saved `delegation.backend: flex`. New sessions will use flex-delegation.")
            return 0

        print(f"Unknown command: {cmd}", file=sys.stderr)
        return 1
    except (FlexDelegationError, ValueError, PermissionError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
