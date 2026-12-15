"""flex-swarm: standalone CLI for the Flex Swarm Shared Board.

Run as a script::

    python flex-delegation/swarm_cli.py <command> ...

or as a module from the plugin directory::

    python -m swarm_cli <command> ...

Subcommands: ``post``, ``read``, ``status``, ``list`` — the same board
operations as the Hermes ``flex_swarm_board`` plugin tool and the
``flex-swarm-mcp`` stdio server, backed by the exact same ``SwarmBoardStore``.
Resolve the swarms root via ``--data-dir``, ``FLEX_SWARM_DATA_DIR``, or
``HERMES_HOME`` when running standalone.

This module has ZERO imports from Hermes core runtime internals so external
harnesses (Claude Code, Codex, Pi) can run it unchanged.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Mapping, Optional

try:
    from . import swarm_board
except ImportError:  # standalone script execution: swarm_board.py sits next to this file
    import swarm_board  # type: ignore[no-redef]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flex-swarm",
        description="Flex Swarm Shared Board CLI: post, read, status, list over the shared SQLite board.",
    )
    parser.add_argument(
        "--data-dir",
        default="",
        help="Swarms root directory (overrides FLEX_SWARM_DATA_DIR / HERMES_HOME resolution).",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    post = sub.add_parser("post", help="Append a post to a swarm board")
    post.add_argument("swarm_id", help="Swarm identifier")
    post.add_argument("--sender", required=True, help="Author @name (normalized with a leading '@').")
    post.add_argument("--kind", required=True, help=f"Post kind: one of {'|'.join(swarm_board.POST_KINDS)}.")
    post.add_argument("--body", default="", help="Message body; @name mentions are auto-extracted.")
    post.add_argument("--to", action="append", default=[], help="Explicit @name mention target (repeatable).")
    post.add_argument("--refs-json", default="", help="JSON object of structured refs (files, diff_stat, ...).")

    read = sub.add_parser("read", help="Read board posts (ascending seq)")
    read.add_argument("swarm_id", help="Swarm identifier")
    read.add_argument("--reader", default="", help="Member @name whose cursor drives unread-only reads.")
    read.add_argument("--since-seq", type=int, default=0, help="Return posts with seq > since_seq.")
    read.add_argument("--sender", default="", help="Only posts from this sender.")
    read.add_argument("--mention", default="", help="Only posts whose to list mentions this @name.")
    read.add_argument("--unread-only", action="store_true", help="Only posts past the reader's cursor.")
    read.add_argument(
        "--no-advance",
        dest="advance_cursor",
        action="store_false",
        help="Peek without advancing the reader's cursor.",
    )
    read.add_argument("--limit", type=int, default=200, help="Max posts returned (default 200).")

    status = sub.add_parser("status", help="Show swarm metadata, members, and post stats")
    status.add_argument("swarm_id", help="Swarm identifier")

    sub.add_parser("list", help="List active and historical swarms")
    return parser


def _parse_refs(raw: str) -> Mapping[str, Any]:
    if not raw:
        return {}
    try:
        refs = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise swarm_board.SwarmBoardError(f"--refs-json is not valid JSON: {exc}") from exc
    if not isinstance(refs, dict):
        raise swarm_board.SwarmBoardError("--refs-json must be a JSON object.")
    return refs


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help(sys.stderr)
        return 1

    store = swarm_board.SwarmBoardStore(base_dir=args.data_dir or None)
    try:
        if args.command == "post":
            post = store.post(
                args.swarm_id,
                sender=args.sender,
                kind=args.kind,
                body=args.body,
                to=args.to,
                refs=_parse_refs(getattr(args, "refs_json", "")),
            )
            print(json.dumps({"ok": True, "post": post}, ensure_ascii=False))
            return 0

        if args.command == "read":
            posts = store.read_posts(
                args.swarm_id,
                reader=args.reader or None,
                since_seq=args.since_seq,
                sender=args.sender or None,
                mention=args.mention or None,
                unread_only=args.unread_only,
                advance_cursor=args.advance_cursor,
                limit=args.limit,
            )
            print(json.dumps({"ok": True, "posts": posts, "count": len(posts)}, ensure_ascii=False))
            return 0

        if args.command == "status":
            print(json.dumps({"ok": True, "status": store.board_status(args.swarm_id)}, ensure_ascii=False))
            return 0

        if args.command == "list":
            print(json.dumps({"ok": True, "swarms": store.list_swarms()}, ensure_ascii=False))
            return 0

        parser.error(f"unknown command {args.command!r}")
        return 1
    except swarm_board.SwarmBoardError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
