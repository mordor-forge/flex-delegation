"""flex-swarm-mcp: standalone MCP stdio server for the Flex Swarm Shared Board.

Run as a script::

    python flex-delegation/swarm_mcp.py

or embedded inside the flex-delegation package. It speaks JSON-RPC 2.0 over
stdio and supports BOTH input framings:

  - newline-delimited JSON (one message per line; used by modern MCP stdio
    clients), and
  - LSP-style ``Content-Length`` headers.

Responses mirror the framing the client used (default: newline-delimited).
Protocol surface: ``initialize``, ``notifications/initialized``, ``ping``,
``tools/list``, ``tools/call`` with exactly three tools — ``board_post``,
``board_read``, ``board_status`` — the same three board operations as the
Hermes ``flex_swarm_board`` plugin tool, backed by the exact same
``SwarmBoardStore`` (resolve the swarms root via ``FLEX_SWARM_DATA_DIR`` /
``HERMES_HOME`` when running standalone).

This module has ZERO imports from Hermes core runtime internals so external
harnesses (Claude Code, Codex, Pi, OpenCode) can run it unchanged.
"""
from __future__ import annotations

import json
import sys
from typing import Any, BinaryIO, Mapping, Optional

try:
    from . import swarm_board
except ImportError:  # standalone script execution: swarm_board.py sits next to this file
    import swarm_board  # type: ignore[no-redef]

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "flex-swarm-mcp"
SERVER_VERSION = "1.0.0"

_HEADER_PREFIX = b"content-length:"
_WHITESPACE = (b" ", b"\t", b"\r", b"\n")


class MCPError(Exception):
    """JSON-RPC protocol error (unknown tool/method, bad params)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _toolspecs() -> list[dict[str, Any]]:
    return [
        {
            "name": "board_post",
            "description": "Append a post to a swarm's shared board; @name mentions in the body merge into the explicit to list.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "swarm_id": {"type": "string", "description": "Swarm identifier ([a-zA-Z0-9._-])."},
                    "sender": {"type": "string", "description": "Author @name (normalized with a leading '@')."},
                    "kind": {"type": "string", "enum": list(swarm_board.POST_KINDS), "description": "Post kind."},
                    "body": {"type": "string", "description": "Message body; @name mentions are auto-extracted."},
                    "to": {"type": "array", "items": {"type": "string"}, "description": "Explicit @name mention targets."},
                    "refs": {"type": "object", "description": "Structured refs (files, diff_stat, test_cmd, exit_code, ...)."},
                },
                "required": ["swarm_id", "sender", "kind"],
            },
        },
        {
            "name": "board_read",
            "description": "Read board posts (ascending seq) with optional filters; advances the reader's unread cursor by default.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "swarm_id": {"type": "string", "description": "Swarm identifier."},
                    "reader": {"type": "string", "description": "Member @name whose last_read_seq cursor drives unread_only/advance_cursor."},
                    "since_seq": {"type": "integer", "minimum": 0, "description": "Return posts with seq > since_seq (default 0)."},
                    "sender": {"type": "string", "description": "Only posts from this sender."},
                    "mention": {"type": "string", "description": "Only posts whose to list mentions this @name."},
                    "unread_only": {"type": "boolean", "description": "Only posts past the reader's cursor (default false)."},
                    "advance_cursor": {"type": "boolean", "description": "Advance the reader's cursor to the last returned seq (default true)."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "Max posts returned (default 200)."},
                },
                "required": ["swarm_id"],
            },
        },
        {
            "name": "board_status",
            "description": "Fetch swarm metadata, member registry, and post statistics.",
            "inputSchema": {
                "type": "object",
                "properties": {"swarm_id": {"type": "string", "description": "Swarm identifier."}},
                "required": ["swarm_id"],
            },
        },
    ]


def _result(msg_id: Any, result: Mapping[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": dict(result)}


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _text_result(msg_id: Any, payload: Mapping[str, Any], *, is_error: bool) -> dict[str, Any]:
    return _result(
        msg_id,
        {
            "content": [{"type": "text", "text": json.dumps(dict(payload), ensure_ascii=False)}],
            "isError": is_error,
        },
    )


def _call_tool(name: str, arguments: Mapping[str, Any], store: "swarm_board.SwarmBoardStore") -> dict[str, Any]:
    args = dict(arguments or {})
    if name == "board_post":
        post = store.post(
            str(args.get("swarm_id") or ""),
            sender=str(args.get("sender") or ""),
            kind=str(args.get("kind") or ""),
            body=str(args.get("body") or ""),
            to=args.get("to") or (),
            refs=args.get("refs") if isinstance(args.get("refs"), dict) else None,
        )
        return {"ok": True, "post": post}
    if name == "board_read":
        posts = store.read_posts(
            str(args.get("swarm_id") or ""),
            reader=str(args.get("reader") or "").strip() or None,
            since_seq=int(args.get("since_seq") or 0),
            sender=str(args.get("sender") or "").strip() or None,
            mention=str(args.get("mention") or "").strip() or None,
            unread_only=bool(args.get("unread_only", False)),
            advance_cursor=bool(args.get("advance_cursor", True)),
            limit=int(args.get("limit") or 200),
        )
        return {"ok": True, "posts": posts, "count": len(posts)}
    if name == "board_status":
        return {"ok": True, "status": store.board_status(str(args.get("swarm_id") or ""))}
    raise MCPError(-32602, f"Unknown tool {name!r}. Use board_post, board_read, or board_status.")


def handle_message(msg: Any, store: "swarm_board.SwarmBoardStore") -> Optional[dict[str, Any]]:
    """Dispatch one JSON-RPC message; return the response dict, or None for notifications."""
    if not isinstance(msg, dict):
        return None
    method = str(msg.get("method") or "")
    msg_id = msg.get("id")
    is_request = "id" in msg

    if method == "initialize":
        if not is_request:
            return None
        raw_params = msg.get("params")
        params: Mapping[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        return _result(
            msg_id,
            {
                "protocolVersion": str(params.get("protocolVersion") or PROTOCOL_VERSION),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )

    if method.startswith("notifications/"):
        return None  # notifications never get responses

    if not is_request:
        return None  # silently ignore malformed notifications

    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": _toolspecs()})
    if method == "tools/call":
        raw_call_params = msg.get("params")
        call_params: Mapping[str, Any] = raw_call_params if isinstance(raw_call_params, dict) else {}
        name = str(call_params.get("name") or "")
        raw_arguments = call_params.get("arguments")
        arguments: Mapping[str, Any] = raw_arguments if isinstance(raw_arguments, dict) else {}
        try:
            payload = _call_tool(name, arguments, store)
        except MCPError as exc:
            return _error(msg_id, exc.code, exc.message)
        except swarm_board.SwarmBoardError as exc:
            return _text_result(msg_id, {"ok": False, "error": str(exc)}, is_error=True)
        except Exception as exc:  # defensive: tool failures must not kill the server
            return _text_result(msg_id, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, is_error=True)
        return _text_result(msg_id, payload, is_error=False)

    return _error(msg_id, -32601, f"Unknown method {method!r}.")


class _FrameReader:
    """Reads JSON-RPC messages from a binary stream.

    Supports Content-Length (LSP-style) framing and newline-delimited JSON;
    ``framing`` records what the client used so replies can mirror it.
    """

    _NEED_MORE = object()
    _DONE = object()

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._buf = bytearray()
        self.framing: Optional[str] = None  # "content-length" | "newline"

    def messages(self):
        eof = False
        while True:
            msg = self._parse_one(eof=eof)
            if msg is self._NEED_MORE:
                chunk = self._stream.read(4096)
                if not chunk:
                    eof = True
                else:
                    self._buf.extend(chunk)
                continue
            if msg is self._DONE:
                return
            if msg is None:
                continue
            yield msg

    def _parse_one(self, *, eof: bool) -> Any:
        buf = self._buf
        i = 0
        while i < len(buf) and buf[i : i + 1] in _WHITESPACE:
            i += 1
        if i:
            del buf[:i]
        if not buf:
            return self._DONE if eof else self._NEED_MORE
        if bytes(buf[: len(_HEADER_PREFIX)]).lower().startswith(_HEADER_PREFIX):
            return self._parse_content_length(eof)
        nl = buf.find(b"\n")
        if nl == -1 and not eof:
            return self._NEED_MORE
        line = bytes(buf[:nl]) if nl != -1 else bytes(buf)
        del buf[: (nl + 1) if nl != -1 else len(buf)]
        line = line.rstrip(b"\r").strip()
        if not line:
            return None
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return None  # skip unparseable line
        if isinstance(msg, dict):
            self.framing = "newline"
            return msg
        return None

    def _parse_content_length(self, eof: bool) -> Any:
        buf = self._buf
        head_end, sep = -1, 0
        for terminator, sep_len in ((b"\r\n\r\n", 4), (b"\n\n", 2)):
            idx = buf.find(terminator)
            if idx != -1 and (head_end == -1 or idx < head_end):
                head_end, sep = idx, sep_len
        if head_end == -1:
            return None if eof else self._NEED_MORE  # truncated header block at EOF: drop
        length = None
        for line in bytes(buf[:head_end]).splitlines():
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                try:
                    length = int(value.strip())
                except ValueError:
                    length = None
        if length is None:
            del buf[: head_end + sep]
            return None  # malformed header block; skip it
        body_start = head_end + sep
        if len(buf) < body_start + length:
            return None if eof else self._NEED_MORE
        body = bytes(buf[body_start : body_start + length])
        del buf[: body_start + length]
        try:
            msg = json.loads(body)
        except json.JSONDecodeError:
            return None
        if isinstance(msg, dict):
            self.framing = "content-length"
            return msg
        return None


def _write_message(stdout: BinaryIO, msg: Mapping[str, Any], framing: Optional[str]) -> None:
    data = json.dumps(dict(msg), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "content-length":
        stdout.write(b"Content-Length: %d\r\n\r\n%s" % (len(data), data))
    else:
        stdout.write(data + b"\n")
    stdout.flush()


def serve(
    stdin: Optional[BinaryIO] = None,
    stdout: Optional[BinaryIO] = None,
    store: Optional["swarm_board.SwarmBoardStore"] = None,
) -> int:
    """Run the stdio JSON-RPC loop until stdin EOF. Returns an exit code."""
    in_stream: BinaryIO = stdin if stdin is not None else sys.stdin.buffer
    out_stream: BinaryIO = stdout if stdout is not None else sys.stdout.buffer
    board_store: "swarm_board.SwarmBoardStore" = store if store is not None else swarm_board.get_board_store()
    reader = _FrameReader(in_stream)
    for msg in reader.messages():
        try:
            response = handle_message(msg, board_store)
        except Exception as exc:  # never crash the server loop on one bad message
            msg_id = msg.get("id") if isinstance(msg, dict) else None
            response = _error(msg_id, -32603, f"{type(exc).__name__}: {exc}")
        if response is not None:
            _write_message(out_stream, response, reader.framing)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
