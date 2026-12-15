"""Runtime tool-policy guard and route-ledger hooks for flex-delegation.

Bindings flow:
  1. FlexDelegationProvider.route_task() calls enqueue_pending(thread_id, goal, resolved_meta)
     right before Hermes core builds each child synchronously on the parent thread.
  2. subagent_start pops the matching pending entry (FIFO per (thread_id, goal), 60s TTL),
     binds child_session_id -> policy, and logs the start to ledger.jsonl.
  3. pre_tool_call performs an O(1) lookup by session_id; if guarded and disallowed, returns
     {"action": "block", "message": ...}.
  4. subagent_stop removes child_session_id from the active map and records completion.
"""
from __future__ import annotations

import fnmatch
import logging
import os
import re
import shlex
import sys
import threading
import time
from collections import deque
from typing import Any, Mapping, Optional

from .store import PLUGIN_ID, get_store

logger = logging.getLogger(__name__)

_PENDING_TTL_SECONDS = 60.0
_LOCK = threading.RLock()
_PENDING: deque[dict[str, Any]] = deque()
_ACTIVE_CHILDREN: dict[str, dict[str, Any]] = {}
_STARTED_META: dict[str, dict[str, Any]] = {}
# (swarm_id, member_name) -> wall-clock timestamp of most recent tool call by that member.
_MEMBER_ACTIVITY: dict[tuple[str, str], float] = {}


def record_member_activity(swarm_id: str, member_name: str, *, ts: Optional[float] = None) -> None:
    """Record live tool-call activity for a swarm member so @monitor does not falsely stall it."""
    sid = str(swarm_id or "").strip()
    mname = str(member_name or "").strip()
    if not sid or not mname:
        return
    if not mname.startswith("@"):
        mname = "@" + mname
    now = time.time() if ts is None else float(ts)
    with _LOCK:
        prev = _MEMBER_ACTIVITY.get((sid, mname), 0.0)
        if now > prev:
            _MEMBER_ACTIVITY[(sid, mname)] = now


def get_member_last_activity(swarm_id: str, member_name: str) -> float:
    """Wall-clock timestamp of the member's last recorded tool call, or 0.0 if none."""
    sid = str(swarm_id or "").strip()
    mname = str(member_name or "").strip()
    if not sid or not mname:
        return 0.0
    if not mname.startswith("@"):
        mname = "@" + mname
    with _LOCK:
        return float(_MEMBER_ACTIVITY.get((sid, mname), 0.0))


def clear_swarm_activity(swarm_id: str) -> None:
    sid = str(swarm_id or "").strip()
    if not sid:
        return
    with _LOCK:
        for key in [k for k in _MEMBER_ACTIVITY if k[0] == sid]:
            _MEMBER_ACTIVITY.pop(key, None)


def _broadcast_changed(payload: Optional[dict[str, Any]] = None) -> None:
    if "hermes_cli.plugin_events" not in sys.modules:
        return
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event

        broadcast_plugin_event(PLUGIN_ID, "changed", payload or {})
    except Exception:
        pass


def _sweep_expired_locked(now: float) -> None:
    while _PENDING and (now - _PENDING[0]["ts"]) > _PENDING_TTL_SECONDS:
        _PENDING.popleft()


def enqueue_pending(goal: str, resolved: Mapping[str, Any], *, thread_id: Optional[int] = None, subagent_id: str = "") -> None:
    now = time.monotonic()
    tid = threading.get_ident() if thread_id is None else thread_id
    item = {
        "ts": now,
        "thread_id": tid,
        "goal": (goal or "").strip(),
        # A resumed child is rebuilt with its durable original goal, which the adapter may
        # no longer hold after a gateway restart; binding by subagent id bridges that.
        "subagent_id": str(subagent_id or "").strip(),
        "policy_name": str(resolved.get("policy_name") or "full"),
        "policy": dict(resolved.get("policy") or {}),
        "target": str(resolved.get("target") or ""),
        "kind": str(resolved.get("kind") or "parent"),
        "label": str(resolved.get("label") or ""),
        "route": dict(resolved.get("route") or {}),
        "cost_tier": str(resolved.get("cost_tier") or "unknown"),
    }
    with _LOCK:
        _sweep_expired_locked(now)
        _PENDING.append(item)


def pop_pending(goal: str, *, thread_id: Optional[int] = None, subagent_id: str = "") -> Optional[dict[str, Any]]:
    now = time.monotonic()
    tid = threading.get_ident() if thread_id is None else thread_id
    cleaned = (goal or "").strip()
    wanted_sid = str(subagent_id or "").strip()
    with _LOCK:
        _sweep_expired_locked(now)
        # Resumed children keep their subagent id; match it before the goal heuristic.
        if wanted_sid:
            for idx, item in enumerate(_PENDING):
                if item.get("subagent_id") == wanted_sid:
                    del _PENDING[idx]
                    return item
        # First pass: exact (thread_id, goal) FIFO match.
        for idx, item in enumerate(_PENDING):
            if item["thread_id"] == tid and item["goal"] == cleaned:
                del _PENDING[idx]
                return item
        # Second pass: exact goal within 10s (covers helper-thread spawn wrappers).
        for idx, item in enumerate(_PENDING):
            if item["goal"] == cleaned and (now - item["ts"]) <= 10.0:
                del _PENDING[idx]
                return item
    return None


def evaluate_tool_policy(policy: Mapping[str, Any], tool_name: str) -> Optional[str]:
    """Return a block reason if `tool_name` violates `policy`, else None."""
    name = (tool_name or "").strip()
    if not name:
        return None
    mode = str(policy.get("mode") or "deny").strip().lower()
    allow_tools = set(policy.get("allow_tools") or ())
    allow_prefixes = tuple(policy.get("allow_prefixes") or ())
    deny_tools = set(policy.get("deny_tools") or ())
    deny_prefixes = tuple(policy.get("deny_prefixes") or ())

    def _matches_prefix(prefixes: tuple[str, ...]) -> bool:
        return any(name.startswith(p) for p in prefixes if p)

    if mode == "allow":
        if name in deny_tools or _matches_prefix(deny_prefixes):
            return f"Tool {name!r} is explicitly denied."
        if name in allow_tools or _matches_prefix(allow_prefixes):
            return None
        return f"Tool {name!r} is not in the allowlist."

    # Default 'deny' mode: allow_tools acts as explicit exception over deny_prefixes.
    if name in allow_tools or _matches_prefix(allow_prefixes):
        return None
    if name in deny_tools or _matches_prefix(deny_prefixes):
        return f"Tool {name!r} is disallowed."
    return None


_V4A_FILE_RE = re.compile(r"^\*\*\*\s+(?:Update|Add|Delete|Move to)\s+File:\s*(.+?)\s*$", re.MULTILINE)
_SHELL_WRITE_RE = re.compile(
    r"(?:>>?|\btee\b|\bsed\s+-i\b|\brm\b|\bmv\b|\bcp\b|\btruncate\b|\bchmod\b|\bdd\b|\binstall\b|\brsync\b|"
    r"\bgit\s+(?:apply|checkout\s+--|restore|clean)\b)",
    re.IGNORECASE,
)
_SHELL_REDIRECT_TARGET_RE = re.compile(r"(?:>>?|\btee\s+(?:-a\s+)?)\s*(\"[^\"]+\"|'[^']+'|[^\s;|&]+)")
_SHELL_GIT_C_RE = re.compile(r"\bgit\s+(?:[^\n;&|]*?\s)?-C\s+(\"[^\"]+\"|'[^']+'|\S+)")
_SHELL_FORBIDDEN_GIT_RE = re.compile(
    r"\bgit\b[^;&|\n]*?\b(?:push|worktree\s+(?:add|remove|prune)|branch\s+(?:-[dD]\b|--delete\b)|config\s+--global)\b"
)
_SHELL_GIT_MUTATE_RE = re.compile(r"\bgit\s+(?:apply|checkout\s+--|restore|clean)\b", re.IGNORECASE)
_SHELL_FD_REDIRECT_RE = re.compile(r"\d*>&\d*")
_SHELL_DEVNULL_RE = re.compile(r"\d*>>?\s*/dev/null\b")

# Inline interpreter execution can write files without naming them as shell arguments,
# so a path jail cannot reason about it. Under any write jail these invocations are
# refused; file edits must go through write_file/patch (strictly path-jailed) instead.
_INTERPRETER_NAMES = {
    "python", "python2", "python3", "pypy", "pypy2", "pypy3",
    "perl", "ruby", "node", "nodejs", "deno", "bun", "php", "lua", "luajit",
}
_INLINE_INTERPRETER_FLAGS = {"-c", "-e", "-i", "-r", "--eval"}
_SHELL_NAMES = {"bash", "sh", "zsh", "dash", "ksh"}
# Raw-text fallback for commands whose quoting defeats argv tokenization (nested
# escapes inside `sh -c '...'`). It only consumes leading flags before the inline
# flag, so `python3 -m pytest -k "test -e"` still does not match.
_INLINE_INTERPRETER_FALLBACK_RE = re.compile(
    r"(?<![\w-])(?:python[0-9.]*|pypy[0-9.]*|perl|ruby|node|nodejs|bun|php|lua|luajit)"
    r"\s+(?:-[^\s\"']*\s+)*(?:-c|-e|-i|-r|--eval)(?=[\s\"']|$)"
    r"|\bdeno\s+eval\b",
    re.IGNORECASE,
)
_INTERPRETER_HEREDOC_RE = re.compile(
    r"\b(?:python[0-9.]*|pypy[0-9.]*|perl|ruby|node|nodejs|php|lua)\b[^\n]*?<<-?\s*['\"]?[A-Za-z_]\w*",
    re.IGNORECASE,
)
_SHELL_INLINE_RE = re.compile(r"\b(?:bash|sh|zsh|dash|ksh)\b[^\n;&|]*?\s-c\b", re.IGNORECASE)
_INTERPRETER_WRITE_RE = re.compile(
    r"(?:"
    r"\bopen\s*\(|\bwrite_text\b|\bwrite_bytes\b|\.write\s*\(|"
    r"\bwriteFile(?:Sync)?\b|\bappendFile(?:Sync)?\b|\bcreateWriteStream\b|"
    r"\bunlink(?:Sync)?\b|\brm(?:dir)?Sync\b|\bmkdir(?:Sync)?\b|\bFile\.write\b|"
    r"\bfile_put_contents\b|\bio\.open\b|"
    r"\bfs\.(?:write|unlink|rm|rmdir|mkdir|rename|copyFile|appendFile|createWriteStream)\b|"
    r"\bshutil\.|\bos\.(?:replace|remove|unlink|rename|mkdir|makedirs|rmdir|removedirs|system|popen)\b|"
    r"\bpathlib\.|\bPath\s*\(|\btempfile\.|\brmtree\b|\btruncate\b)"
)


def _has_inline_interpreter(command: str, depth: int = 0) -> bool:
    """True when an argv-style interpreter invocation runs inline code (``-c``/``-e``/...).

    Token based (not a loose regex) so read-only runners like
    ``python3 -m pytest -k "test -e"`` are never mistaken for ``python3 -e``. Shell
    ``-c`` payloads are inspected recursively, so ``bash -c 'python3 -c ...'`` is caught.
    """
    if depth > 2:
        return False
    try:
        tokens = shlex.split(command or "", posix=True)
    except ValueError:
        tokens = (command or "").split()
    for idx, token in enumerate(tokens):
        name = os.path.basename(str(token)).lower()
        if name.endswith(".exe"):
            name = name[:-4]
        if name in _SHELL_NAMES:
            for pos in range(idx + 1, min(idx + 4, len(tokens))):
                flag = tokens[pos].lower()
                if flag.startswith("--"):
                    continue
                if flag.startswith("-") and "c" in flag[1:]:
                    payload_pos = pos + 1
                    if payload_pos < len(tokens) and _has_inline_interpreter(tokens[payload_pos], depth + 1):
                        return True
                if not flag.startswith("-"):
                    break
            continue
        if name in _INTERPRETER_NAMES:
            for arg in tokens[idx + 1 :]:
                low = arg.lower()
                if low == "eval" and name == "deno":
                    return True
                if not low.startswith("-"):
                    break
                flag = low.split("=", 1)[0]
                if flag in _INLINE_INTERPRETER_FLAGS:
                    return True
                if flag in ("-m", "--"):  # module / end-of-options: not inline code
                    break
                # Other flags keep scanning (e.g. python3 -I -c, perl -0777 -e).
    return False


def _interpreter_inline_write_error(command: str) -> Optional[str]:
    """Block interpreter one-liners / write-capable shell ``-c`` wrappers under a write jail.

    Read-only runners (``pytest``, ``python3 -m pytest``, ``npm test``,
    ``node tests/x.mjs``, ``git diff``, ``git status``) never match.
    """
    cmd = command or ""
    if not cmd:
        return None
    if (
        _has_inline_interpreter(cmd)
        or _INLINE_INTERPRETER_FALLBACK_RE.search(cmd)
        or _INTERPRETER_HEREDOC_RE.search(cmd)
    ):
        return (
            "Terminal command runs an inline interpreter one-liner, which cannot be confined to the policy's "
            "allow_write_paths / shell_write_jail roots (it can write any file). Use write_file or patch for "
            "edits, and a plain test command (pytest, npm test, git diff, ...) for checks."
        )
    if _SHELL_INLINE_RE.search(cmd) and _INTERPRETER_WRITE_RE.search(cmd):
        return (
            "Terminal command wraps a write-capable payload in a shell -c one-liner, which cannot be confined "
            "to the policy's allow_write_paths / shell_write_jail roots. Use write_file or patch for edits, and "
            "a plain test command (pytest, npm test, git diff, ...) for checks."
        )
    return None



def _real(path_str: str) -> str:
    return os.path.realpath(os.path.expanduser(path_str.strip()))


def _is_within_root(target_real: str, root_real: str) -> bool:
    try:
        return os.path.commonpath([target_real, root_real]) == root_real
    except ValueError:
        return False


def _match_glob(candidate: str, pattern: str) -> bool:
    cand = candidate.replace("\\", "/").lstrip("./")
    pat = pattern.replace("\\", "/").lstrip("./")
    if not pat:
        return False
    if fnmatch.fnmatch(cand, pat):
        return True
    # Support prefix/** matching both dir itself and any nested child
    if pat.endswith("/**"):
        base = pat[:-3].rstrip("/")
        if cand == base or cand.startswith(base + "/"):
            return True
    if pat.startswith("**/"):
        tail = pat[3:]
        if cand == tail or cand.endswith("/" + tail) or fnmatch.fnmatch(cand, tail) or fnmatch.fnmatch(os.path.basename(cand), tail):
            return True
    # A bare directory pattern ("src/lib") owns every nested child, so allow/deny lists
    # can name whole folders without a trailing glob.
    if not any(ch in pat for ch in "*?[") and cand.startswith(pat.rstrip("/") + "/"):
        return True
    return False



def _matches_denied_path(target_real: str, writable_roots: list[str], deny_patterns: list[str]) -> Optional[str]:
    candidates = [target_real, os.path.basename(target_real)]
    roots_for_rel = list(writable_roots) if writable_roots else [os.path.realpath(os.getcwd())]
    for root in roots_for_rel:
        if _is_within_root(target_real, root):
            rel = os.path.relpath(target_real, root)
            if rel != ".":
                candidates.append(rel)
    for pat in deny_patterns:
        pat_clean = pat.strip()
        if not pat_clean:
            continue
        if pat_clean.startswith("/") or pat_clean.startswith("~"):
            pat_real = _real(pat_clean)
            if _is_within_root(target_real, pat_real) or fnmatch.fnmatch(target_real, pat_real):
                return pat_clean
        for cand in candidates:
            if _match_glob(cand, pat_clean):
                return pat_clean
    return None


def _matches_allowed_path(target_real: str, roots: list[str], allow_patterns: list[str]) -> Optional[str]:
    """Return the first allow_write_paths rule that covers ``target_real``, else None.

    Relative rules are matched against the path's location under each configured root
    (``writable_roots`` / ``workdir_roots`` / cwd), so a single-file ownership like
    ``src/routes/users.ts`` is enforced deterministically without path guessing.
    """
    candidates = [target_real, os.path.basename(target_real)]
    roots_for_rel = list(roots) if roots else [os.path.realpath(os.getcwd())]
    for root in roots_for_rel:
        if _is_within_root(target_real, root):
            rel = os.path.relpath(target_real, root)
            if rel != ".":
                candidates.append(rel)
    for pat in allow_patterns:
        pat_clean = pat.strip()
        if not pat_clean:
            continue
        if pat_clean.startswith("/") or pat_clean.startswith("~"):
            expanded = os.path.expanduser(pat_clean)
            if any(ch in expanded for ch in "*?["):
                if fnmatch.fnmatch(target_real, expanded):
                    return pat_clean
                continue
            pat_real = _real(expanded)
            if target_real == pat_real or _is_within_root(target_real, pat_real):
                return pat_clean
            continue
        for cand in candidates:
            if _match_glob(cand, pat_clean):
                return pat_clean
    return None


_NON_PATH_VALUE_FLAGS = frozenset(
    {
        "-m", "--message", "--author", "--date", "--trailer", "--grep",
        "--subject", "--body", "--title", "--format", "--pretty",
        "-e", "--expression", "-k", "-s", "-t", "--tag",
    }
)
_SHELL_LIST_OPERATORS = frozenset({"&&", "||", ";", "|"})
_URL_OR_EMAIL_RE = re.compile(r"^(?:https?|ssh|ftp|file)://|^git@|^<[^>]+>$|^[^\s/]+@[^\s/]+\.[^\s/]+$")


def _unquoted_shell_text(command: str) -> str:
    """Mask literal single/double-quoted text so characters like ``>`` inside a
    commit message (e.g. ``Co-authored-by: Model <noreply@example.com>``) do not
    look like shell redirects. Command substitutions (``$(...)`` and backticks)
    inside double quotes remain visible because the shell still executes them.
    """
    src = command or ""
    out: list[str] = []
    i = 0
    n = len(src)
    in_single = False
    in_double = False
    subst_depth = 0
    in_backtick = False
    while i < n:
        ch = src[i]
        if in_single:
            if ch == "'":
                in_single = False
            out.append(" ")
            i += 1
            continue
        if in_double and subst_depth == 0 and not in_backtick:
            if ch == "\\" and i + 1 < n:
                out.append("  ")
                i += 2
                continue
            if ch == '"':
                in_double = False
                out.append(" ")
                i += 1
                continue
            if ch == "$" and i + 1 < n and src[i + 1] == "(":
                subst_depth += 1
                out.append("$(")
                i += 2
                continue
            if ch == "`":
                in_backtick = True
                out.append("`")
                i += 1
                continue
            out.append(" ")
            i += 1
            continue
        if in_double and in_backtick:
            if ch == "`":
                in_backtick = False
            out.append(ch)
            i += 1
            continue
        if in_double and subst_depth > 0:
            if ch == "\\" and i + 1 < n:
                out.append(src[i : i + 2])
                i += 2
                continue
            if ch == "(":
                subst_depth += 1
            elif ch == ")":
                subst_depth -= 1
            out.append(ch)
            i += 1
            continue
        # Unquoted context.
        if ch == "\\" and i + 1 < n:
            out.append(src[i : i + 2])
            i += 2
            continue
        if ch == "'":
            in_single = True
            out.append(" ")
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(" ")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_shell_segments(command: str) -> list[str]:
    """Split a shell command on unquoted list/pipe operators (&&, ||, ;, |, newline)."""
    src = command or ""
    segments: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(src)
    in_single = False
    in_double = False
    while i < n:
        ch = src[i]
        if in_single:
            if ch == "'":
                in_single = False
            buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                buf.append(src[i : i + 2])
                i += 2
                continue
            if ch == '"':
                in_double = False
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(src[i : i + 2])
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch in (";", "\n"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if ch in ("&", "|") and i + 1 < n and src[i + 1] == ch:
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        if ch == "|":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _extract_redirect_targets(command: str) -> list[str]:
    """Return destination paths of unquoted ``>``/``>>``/``tee`` redirects."""
    targets: list[str] = []
    for seg in _split_shell_segments(command):
        unquoted = _unquoted_shell_text(seg)
        unquoted = _SHELL_FD_REDIRECT_RE.sub(" ", unquoted)
        unquoted = _SHELL_DEVNULL_RE.sub(" ", unquoted)
        if not re.search(r">>?|\btee\b", unquoted):
            continue
        # Extract targets from original segment only at positions where unquoted has a redirect/tee.
        # Use shlex with punctuation_chars so `echo hi >foo.ts` and `echo hi > "foo.ts"` both parse cleanly.
        try:
            lex = shlex.shlex(seg, posix=True, punctuation_chars="><|&;")
            lex.whitespace_split = True
            toks = list(lex)
        except ValueError:
            toks = seg.split()
        i = 0
        while i < len(toks):
            tok = toks[i]
            if tok in (">", ">>") or re.fullmatch(r"\d*>>?", tok):
                if i + 1 < len(toks):
                    dest = toks[i + 1].strip().strip("\"'")
                    if dest and dest not in ("/dev/null", "&1", "&2") and not dest.startswith("&"):
                        targets.append(dest)
                    i += 2
                    continue
            if os.path.basename(tok) == "tee":
                j = i + 1
                while j < len(toks):
                    t = toks[j].strip().strip("\"'")
                    if t in _SHELL_LIST_OPERATORS or t in (">", ">>"):
                        break
                    if t and not t.startswith("-"):
                        targets.append(t)
                    j += 1
                i = j
                continue
            i += 1
        # Also catch redirects inside `$(...)` command substitutions embedded in double quotes.
        for m in _SHELL_REDIRECT_TARGET_RE.finditer(unquoted):
            dest = m.group(1).strip("\"'")
            if dest and dest not in ("/dev/null", "&1", "&2") and not dest.startswith("&") and dest not in targets:
                targets.append(dest)
    return targets


def _shell_mutates(command: str) -> bool:
    """True when a terminal command performs a file mutation (ignoring quoted text and fd/devnull redirects)."""
    cleaned = _unquoted_shell_text(command or "")
    cleaned = _SHELL_FD_REDIRECT_RE.sub(" ", cleaned)
    cleaned = _SHELL_DEVNULL_RE.sub(" ", cleaned)
    return bool(_SHELL_WRITE_RE.search(cleaned))


def _segment_path_tokens(segment: str) -> list[str]:
    """Extract plausible filesystem path tokens from one mutating shell segment."""
    try:
        lex = shlex.shlex(segment or "", posix=True, punctuation_chars="><|&;")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        tokens = (segment or "").split()
    out: list[str] = []
    cmd_name = ""
    skip_next = False
    sed_has_expr_flag = False
    sed_consumed_script = False
    for idx, tok in enumerate(tokens):
        t = tok.strip().strip("\"'")
        if not t:
            continue
        if skip_next:
            skip_next = False
            continue
        if t in _SHELL_LIST_OPERATORS or re.fullmatch(r"\d*>>?", t):
            continue
        if idx == 0:
            cmd_name = os.path.basename(t).lower()
            if cmd_name in ("echo", "printf"):
                # Redirect targets are already checked by _extract_redirect_targets; echo/printf args are data, not paths.
                return []
            continue
        if t.startswith("-"):
            flag = t.split("=", 1)[0].lower()
            if "=" not in t and flag in _NON_PATH_VALUE_FLAGS:
                skip_next = True
            if cmd_name == "sed" and flag in ("-e", "--expression", "-f", "--file"):
                sed_has_expr_flag = True
            continue
        # For `sed -i 's/foo.bar/baz/' path/to/file`, the first positional arg is the script, not a file.
        if cmd_name == "sed" and not sed_has_expr_flag and not sed_consumed_script:
            sed_consumed_script = True
            continue
        if "=" in t or t.startswith("."):
            continue
        # Multi-word/multiline prose (e.g. commit messages), URLs, emails and angle-bracket text are not paths.
        if any(ch.isspace() for ch in t) or "<" in t or ">" in t or _URL_OR_EMAIL_RE.match(t):
            continue
        if "/" not in t and "." not in t:
            continue
        out.append(t)
    return out


def _shell_path_tokens(command: str) -> list[str]:
    """Best-effort path-like argv tokens from mutating segments of a shell command."""
    segments = _split_shell_segments(command or "")
    mutating_segments = [seg for seg in segments if _shell_mutates(seg)]
    target_segments = mutating_segments if mutating_segments else segments
    out: list[str] = []
    for seg in target_segments:
        out.extend(_segment_path_tokens(seg))
    return out


def _resolve_shell_token(token: str, wd_real: str, *, allow_new_bare: bool = True) -> Optional[str]:
    """Resolve a shell token to a real path when it plausibly names a filesystem path.

    Bare tokens without a path separator (e.g. ``DeepSeek-V4.1-Flash``) only
    resolve as non-existent files when ``allow_new_bare`` is True and the token
    looks like a real filename (single word, short extension, no prose/model-id
    version dots). Existing files and tokens containing ``/`` always resolve.
    """
    if token.startswith("/") or token.startswith("~"):
        candidate = _real(token)
        if not (os.path.exists(candidate) or os.path.isdir(os.path.dirname(candidate))):
            return None
        return candidate
    candidate = _real(os.path.join(wd_real or os.getcwd(), token))
    if os.path.exists(candidate):
        return candidate
    if "/" in token:
        return candidate if os.path.isdir(os.path.dirname(candidate)) else None
    if not allow_new_bare:
        return None
    # Bare non-existent dotted token: require a real file extension (e.g. `foo.ts`, `bar.py`),
    # never version/model strings like `DeepSeek-V4.1-Flash` or `v1.2.3`.
    base, dot, ext = token.rpartition(".")
    if not dot or not base or not ext:
        return None
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,7}", ext):
        return None
    if re.search(r"\d$", base) and re.match(r"^\d", ext):
        return None
    return candidate if os.path.isdir(os.path.dirname(candidate)) else None


def _terminal_write_jail_error(
    command: str,
    *,
    wd_real: str,
    writable_roots: list[str],
    workdir_roots: list[str],
    allow_write_paths: list[str],
    deny_write_paths: list[str],
    shell_write_jail: list[str],
) -> Optional[str]:
    """Enforce ownership on mutating terminal commands (single-file owns + verifier jail)."""
    if not command:
        return None
    if writable_roots or allow_write_paths or deny_write_paths or shell_write_jail:
        # Interpreter one-liners bypass shell-argument path checks entirely: refuse them
        # whenever any write jail is active (read-only test runners stay allowed).
        inline_error = _interpreter_inline_write_error(command)
        if inline_error is not None:
            return inline_error
    if not _shell_mutates(command):
        return None
    roots = writable_roots or workdir_roots or [os.path.realpath(os.getcwd())]
    jailed_roots = shell_write_jail or []
    effective_wd = wd_real
    if not effective_wd:
        cwd_real = os.path.realpath(os.getcwd())
        if any(_is_within_root(cwd_real, r) for r in roots):
            effective_wd = cwd_real
        elif roots:
            effective_wd = roots[0]
    in_jail = False
    if jailed_roots:
        if not wd_real:
            # Hermes terminal defaults workdir to the session cwd; when the tool omits it we
            # cannot prove the command runs outside the jail, so treat it as jailed (fail closed).
            in_jail = True
        else:
            in_jail = any(_is_within_root(effective_wd, r) for r in jailed_roots)

    # A git apply/checkout/restore/clean cannot be scoped to one file reliably: refuse it
    # whenever the command runs under an ownership or verifier jail.
    if (in_jail or allow_write_paths) and _SHELL_GIT_MUTATE_RE.search(command):
        return "Terminal shell write performs a git mutation (apply/checkout/restore/clean) that cannot be scoped to owned paths."

    if allow_write_paths:
        checked_any = False
        for dest in _extract_redirect_targets(command):
            # Redirect targets (`>`, `>>`, `tee`) ALWAYS name files, even bare new names without a classic ext.
            resolved = (
                _real(dest)
                if (dest.startswith("/") or dest.startswith("~"))
                else _real(os.path.join(effective_wd or os.getcwd(), dest))
            )
            if not (os.path.exists(resolved) or os.path.isdir(os.path.dirname(resolved))):
                continue
            if not any(_is_within_root(resolved, r) for r in roots):
                continue
            checked_any = True
            if _matches_allowed_path(resolved, roots, allow_write_paths) is None:
                return (
                    f"Terminal redirect target {dest!r} is outside allow_write_paths {allow_write_paths}."
                )
        for token in _shell_path_tokens(command):
            resolved = _resolve_shell_token(token, effective_wd)
            if resolved is None or not any(_is_within_root(resolved, r) for r in roots):
                continue
            checked_any = True
            if _matches_allowed_path(resolved, roots, allow_write_paths) is None:
                return (
                    f"Terminal write target {token!r} is outside allow_write_paths {allow_write_paths}."
                )
        if in_jail and not checked_any:
            return (
                "Terminal command performs a shell write inside a shell_write_jail root without a "
                f"recognizable path inside allow_write_paths {allow_write_paths}."
            )
        return None

    if in_jail:
        return (
            f"Terminal command performs a shell write inside read-only shell_write_jail roots {jailed_roots}; "
            "use the test/git read commands allowed by this policy instead."
        )
    return None



def _extract_write_paths(tool_name: str, args: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    raw_path = args.get("path")
    if isinstance(raw_path, str) and raw_path.strip():
        paths.append(raw_path.strip())
    if tool_name == "patch":
        patch_text = args.get("patch")
        if isinstance(patch_text, str) and patch_text:
            for m in _V4A_FILE_RE.finditer(patch_text):
                p = m.group(1).strip()
                if p:
                    paths.append(p)
    return paths


def evaluate_path_policy(policy: Mapping[str, Any], tool_name: str, args: Any) -> Optional[str]:
    """Enforce optional writable_roots, allow_write_paths, deny_write_paths, workdir_roots,
    and shell_write_jail guards.

    Hard enforcement covers write_file/patch (realpath containment + allow/deny globs),
    execute_code (blocked when path-jailed), and terminal workdir/git/redirect/write tripwires.
    ``allow_write_paths`` adds file-level ownership (exact paths and globs) on both file tools
    and mutating shell commands; ``shell_write_jail`` makes listed roots read-and-test-only.
    Clean-room diff allowlist verification in cleanroom.py remains the final cryptographic
    patch boundary.
    """
    writable_roots = [_real(r) for r in (policy.get("writable_roots") or ()) if isinstance(r, str) and r.strip()]
    allow_write_paths = [str(p).strip() for p in (policy.get("allow_write_paths") or ()) if isinstance(p, str) and p.strip()]
    deny_write_paths = [str(p).strip() for p in (policy.get("deny_write_paths") or ()) if isinstance(p, str) and p.strip()]
    workdir_roots = [_real(r) for r in (policy.get("workdir_roots") or ()) if isinstance(r, str) and r.strip()]
    shell_write_jail = [_real(r) for r in (policy.get("shell_write_jail") or ()) if isinstance(r, str) and r.strip()]

    if not writable_roots and not allow_write_paths and not deny_write_paths and not workdir_roots and not shell_write_jail:
        return None

    a = args if isinstance(args, Mapping) else {}
    tname = (tool_name or "").strip()

    if tname == "execute_code":
        return "Tool 'execute_code' is blocked under path-jailed policies (cannot confine arbitrary Python file I/O)."

    if tname in ("write_file", "patch"):
        paths = _extract_write_paths(tname, a)
        if not paths and writable_roots:
            return f"Tool {tname!r} requires an explicit target path inside writable_roots."
        if not paths and allow_write_paths:
            return f"Tool {tname!r} requires an explicit target path inside allow_write_paths."
        candidate_roots = writable_roots or workdir_roots
        for raw_p in paths:
            # Resolve repo-relative targets against the jail root, not the process cwd.
            if os.path.isabs(raw_p) or raw_p.startswith("~"):
                target_real = _real(raw_p)
            elif candidate_roots:
                target_real = _real(os.path.join(candidate_roots[0], raw_p))
            else:
                target_real = _real(raw_p)
            if writable_roots and not any(_is_within_root(target_real, r) for r in writable_roots):
                return (
                    f"Write to {raw_p!r} (resolved {target_real!r}) is outside allowed writable_roots "
                    f"{writable_roots}."
                )
            if deny_write_paths:
                hit = _matches_denied_path(target_real, writable_roots, deny_write_paths)
                if hit is not None:
                    return f"Write to {raw_p!r} matches protected deny_write_paths rule {hit!r}."
            if allow_write_paths:
                if _matches_allowed_path(target_real, candidate_roots, allow_write_paths) is None:
                    return (
                        f"Write to {raw_p!r} is outside allow_write_paths {allow_write_paths} "
                        "(file-level ownership jail)."
                    )
        return None

    if tname == "terminal":
        raw_wd = str(a.get("workdir") or "").strip()
        wd_real = _real(raw_wd) if raw_wd else ""
        if workdir_roots:
            if not raw_wd:
                return f"Terminal calls require an explicit 'workdir' inside allowed workdir_roots: {workdir_roots}."
            if not any(_is_within_root(wd_real, r) for r in workdir_roots):
                return f"Terminal workdir {raw_wd!r} is outside allowed workdir_roots: {workdir_roots}."

        cmd = str(a.get("command") or "")
        if cmd and (allow_write_paths or shell_write_jail) and _SHELL_FORBIDDEN_GIT_RE.search(cmd):
            return (
                "Terminal command attempts a restricted git operation (push/worktree/branch delete/global "
                "config) under a swarm ownership jail."
            )
        if cmd and workdir_roots:
            if _SHELL_FORBIDDEN_GIT_RE.search(cmd):
                return "Terminal command attempts a restricted git operation (push/worktree/branch delete/global config) under a jailed policy."
            for m in _SHELL_GIT_C_RE.finditer(cmd):
                git_dir = m.group(1).strip("\"'")
                if not any(_is_within_root(_real(git_dir), r) for r in workdir_roots):
                    return f"Terminal 'git -C {git_dir}' targets a directory outside allowed workdir_roots."
            for m in _SHELL_REDIRECT_TARGET_RE.finditer(cmd):
                dest = m.group(1).strip("\"'")
                if not dest or dest in ("/dev/null", "&1", "&2") or dest.startswith("&"):
                    continue
                if dest.startswith("/") or dest.startswith("~") or ".." in dest:
                    resolved_dest = _real(dest if (dest.startswith("/") or dest.startswith("~")) else os.path.join(wd_real or os.getcwd(), dest))
                    if not any(_is_within_root(resolved_dest, r) for r in workdir_roots):
                        return f"Terminal redirect target {dest!r} escapes allowed workdir_roots."

        jail_error = _terminal_write_jail_error(
            cmd,
            wd_real=wd_real,
            writable_roots=writable_roots,
            workdir_roots=workdir_roots,
            allow_write_paths=allow_write_paths,
            deny_write_paths=deny_write_paths,
            shell_write_jail=shell_write_jail,
        )
        if jail_error is not None:
            return jail_error

        if cmd and deny_write_paths and _SHELL_WRITE_RE.search(cmd):
            for pat in deny_write_paths:
                token = pat.replace("/**", "").replace("**/", "").strip("*/")
                if token and len(token) >= 3 and token in cmd:
                    return f"Terminal write command references protected path token {token!r} (rule {pat!r})."
        return None

    return None


def is_enforced_policy(policy: Mapping[str, Any]) -> bool:
    mode = str(policy.get("mode") or "deny").strip().lower()
    if mode == "allow":
        return True
    return bool(
        policy.get("deny_tools")
        or policy.get("deny_prefixes")
        or policy.get("writable_roots")
        or policy.get("allow_write_paths")
        or policy.get("deny_write_paths")
        or policy.get("workdir_roots")
        or policy.get("shell_write_jail")
    )


def active_policy_for(session_id: str) -> Optional[dict[str, Any]]:
    if not session_id:
        return None
    with _LOCK:
        entry = _ACTIVE_CHILDREN.get(session_id)
        return dict(entry) if entry is not None else None


def get_active_child(session_id: str) -> Optional[dict[str, Any]]:
    """Public read of the bound child policy for one session (tool-level enforcement).

    Returns the same binding ``on_pre_tool_call`` enforces: ``policy_name``,
    ``policy``, ``tags`` (``swarm_id``/``swarm_member`` for swarm members), and
    ledger metadata, or ``None`` when the session is not a flex child.
    """
    return active_policy_for(session_id)


def clear_runtime_state() -> None:
    """Test helper: clear pending queue and active child bindings."""
    with _LOCK:
        _PENDING.clear()
        _ACTIVE_CHILDREN.clear()
        _STARTED_META.clear()


# ---- Hermes observer/lifecycle hooks --------------------------------------


def _persist_swarm_member_subagent_id(tags: Mapping[str, Any], subagent_id: str) -> None:
    """Record the child's real subagent id on its swarm member row (best-effort).

    ``delegate_task`` may answer before the id exists, and the id is the durable
    ``continue_subagent`` handle the broker needs for the next wake/resume.
    """
    swarm_id = str(tags.get("swarm_id") or "").strip()
    member_name = str(tags.get("swarm_member") or "").strip()
    wanted = str(subagent_id or "").strip()
    if not swarm_id or not member_name or not wanted:
        return
    try:
        from .swarm_board import get_board_store

        board = get_board_store()
        member = board.get_member(swarm_id, member_name)
        if str(member.get("subagent_id") or "").strip():
            return
        board.update_member(swarm_id, member_name, subagent_id=wanted)
    except Exception:
        logger.debug("flex-delegation: could not persist swarm subagent id", exc_info=True)


def _notify_swarm_member_stopped(
    info: Optional[Mapping[str, Any]],
    *,
    child_session_id: str,
    subagent_id: str,
    status: str,
) -> None:
    """Tell the swarm broker a spawned child stopped (idle transition + wake flush)."""
    tags = dict((info or {}).get("tags") or {})
    if not tags.get("swarm_id") and not tags.get("swarm_member") and not subagent_id:
        return
    broker = None
    try:
        from .swarm_broker import peek_swarm_broker

        broker = peek_swarm_broker()
    except Exception:  # pragma: no cover - broker import is best-effort
        broker = None
    if broker is None:
        return
    try:
        broker.on_subagent_stopped(
            swarm_id=str(tags.get("swarm_id") or ""),
            member_name=str(tags.get("swarm_member") or ""),
            subagent_id=str(subagent_id or (info or {}).get("subagent_id") or ""),
            child_session_id=child_session_id,
            tags=tags,
            status=status,
        )
    except Exception:  # pragma: no cover - hook must never break child teardown
        logger.debug("flex-delegation: swarm subagent_stop notification failed", exc_info=True)


def on_subagent_start(**kwargs: Any) -> None:
    child_sid = str(kwargs.get("child_session_id") or "").strip()
    parent_sid = str(kwargs.get("parent_session_id") or "").strip()
    subagent_id = str(kwargs.get("child_subagent_id") or "").strip()
    goal = str(kwargs.get("child_goal") or "")
    pending = pop_pending(goal, subagent_id=subagent_id)
    if pending is None:
        return

    policy_tags = dict((pending.get("policy") or {}).get("tags") or {})
    meta = {
        "policy_name": pending["policy_name"],
        "target": pending["target"],
        "label": pending["label"],
        "subagent_id": subagent_id,
        "cost_tier": pending["cost_tier"],
        "tags": policy_tags,
    }
    if child_sid:
        with _LOCK:
            _STARTED_META[child_sid] = meta
            # Bind every flex-routed child so opt-in nesting guards (allow_nesting=False
            # by default, free_only_nesting=True for free-orchestrator) are always enforced.
            _ACTIVE_CHILDREN[child_sid] = {
                **meta,
                "policy": pending["policy"],
            }
    if policy_tags and subagent_id:
        # C1/H2: the member row (not just the in-memory binding) needs the durable id,
        # because a stop/resume can arrive after this session binding is gone.
        _persist_swarm_member_subagent_id(policy_tags, subagent_id)

    route = pending.get("route") or {}
    try:
        ledger_row: dict[str, Any] = {
            "event": "start",
            "parent_session_id": parent_sid,
            "child_session_id": child_sid,
            "child_subagent_id": subagent_id,
            "target": pending["target"],
            "kind": pending["kind"],
            "label": pending["label"],
            "provider": route.get("provider", ""),
            "model": route.get("model", ""),
            "profile": route.get("profile", ""),
            "effort": route.get("reasoning_effort", ""),
            "policy": pending["policy_name"],
            "cost_tier": pending["cost_tier"],
            "goal_preview": goal.strip()[:140],
        }
        if policy_tags:
            ledger_row["tags"] = policy_tags
        get_store().append_ledger(ledger_row)
        _broadcast_changed({"event": "subagent_start", "child_session_id": child_sid})
    except Exception:
        logger.debug("flex-delegation: ledger write skipped on subagent_start", exc_info=True)


def _check_nested_delegation(policy_name: str, policy: Mapping[str, Any], args: Any, session_id: str) -> Optional[str]:
    """Enforce opt-in nesting and free-only cost ceiling when a depth-1 child calls delegate_task."""
    if not policy.get("allow_nesting", False):
        return (
            f"Blocked by flex-delegation policy '{policy_name}': nested delegate_task is disabled for this subagent. "
            "Use target='free-orchestrator' (policy='free-orchestrator') when nested free delegation is intended."
        )
    a = args if isinstance(args, Mapping) else {}
    action = str(a.get("action") or "spawn").strip().lower()
    if action in ("list", "status", "steer", "stop"):
        return None
    if not policy.get("free_only_nesting", True):
        return None

    raw_tasks = a.get("tasks")
    if isinstance(raw_tasks, str):
        import json

        try:
            raw_tasks = json.loads(raw_tasks)
        except Exception:
            raw_tasks = None
    tasks: list[Mapping[str, Any]] = []
    if isinstance(raw_tasks, list) and raw_tasks:
        tasks = [t for t in raw_tasks if isinstance(t, Mapping)]
    elif a.get("goal") or a.get("target"):
        tasks = [a]

    store = get_store()
    for idx, task in enumerate(tasks):
        req_policy = str(task.get("policy") or "").strip()
        if req_policy == "free-orchestrator":
            return (
                f"Blocked by flex-delegation policy '{policy_name}': task {idx} may not request nested "
                "'free-orchestrator' (grandchildren are leaf workers)."
            )
        target = task.get("target")
        try:
            resolved = store.resolve_target(str(target) if target is not None else None, session_id=session_id)
        except Exception as exc:
            return f"Blocked by flex-delegation policy '{policy_name}': task {idx} target error: {exc}"
        if resolved.get("cost_tier") != "free":
            free_opts = ", ".join(store.free_target_names(session_id=session_id)[:10]) or "local-worker"
            return (
                f"Blocked by flex-delegation policy '{policy_name}': nested subagents may only use FREE targets "
                f"(task {idx} resolved {resolved.get('label')!r} with cost_tier={resolved.get('cost_tier')!r}). "
                f"Use a free target such as: {free_opts}."
            )
    return None


def on_pre_tool_call(**kwargs: Any) -> Optional[dict[str, Any]]:
    sid = str(kwargs.get("session_id") or "").strip()
    if not sid:
        return None
    with _LOCK:
        binding = _ACTIVE_CHILDREN.get(sid)
    if binding is None:
        return None
    tags = binding.get("policy", {}).get("tags") if isinstance(binding.get("policy"), Mapping) else None
    if isinstance(tags, Mapping):
        sw_id = str(tags.get("swarm_id") or tags.get("swarm") or "").strip()
        sw_member = str(tags.get("swarm_member") or tags.get("member") or "").strip()
        if sw_id and sw_member:
            record_member_activity(sw_id, sw_member)
    tool_name = str(kwargs.get("tool_name") or "").strip()
    policy_name = binding["policy_name"]
    if tool_name == "delegate_task":
        nested_err = _check_nested_delegation(policy_name, binding["policy"], kwargs.get("args"), sid)
        if nested_err is not None:
            return {"action": "block", "message": nested_err}
    reason = evaluate_tool_policy(binding["policy"], tool_name)
    if reason is None:
        reason = evaluate_path_policy(binding["policy"], tool_name, kwargs.get("args"))
    if reason is None:
        return None
    return {
        "action": "block",
        "message": (
            f"Blocked by flex-delegation policy '{policy_name}': {reason} "
            f"Complete your task using only permitted tools and paths, or return your findings to the parent."
        ),
    }


def on_subagent_stop(**kwargs: Any) -> None:
    child_sid = str(kwargs.get("child_session_id") or "").strip()
    subagent_id = str(kwargs.get("child_subagent_id") or "").strip()
    with _LOCK:
        binding = _ACTIVE_CHILDREN.pop(child_sid, None) if child_sid else None
        meta = _STARTED_META.pop(child_sid, None) if child_sid else None
    info = binding or meta
    if info is None and not subagent_id:
        return
    try:
        stop_row: dict[str, Any] = {
            "event": "stop",
            "parent_session_id": str(kwargs.get("parent_session_id") or ""),
            "child_session_id": child_sid,
            "child_subagent_id": subagent_id or (info.get("subagent_id", "") if info else ""),
            "status": str(kwargs.get("status") or ""),
            "duration_ms": kwargs.get("duration_ms"),
            "policy": info["policy_name"] if info else "",
            "label": info["label"] if info else "",
            "target": info.get("target", "") if info else "",
            "cost_tier": info.get("cost_tier", "") if info else "",
        }
        if info and info.get("tags"):
            stop_row["tags"] = dict(info["tags"])
        get_store().append_ledger(stop_row)
        _broadcast_changed({"event": "subagent_stop", "child_session_id": child_sid})
    except Exception:
        logger.debug("flex-delegation: ledger write skipped on subagent_stop", exc_info=True)
    # C1: a stopped swarm child is idle. Free its worker slot and flush queued wakes
    # through the real hook path (independent of the ledger write succeeding).
    _notify_swarm_member_stopped(
        info,
        child_session_id=child_sid,
        subagent_id=subagent_id,
        status=str(kwargs.get("status") or ""),
    )


def on_session_cleanup(**kwargs: Any) -> None:
    for key in ("session_id", "old_session_id"):
        sid = str(kwargs.get(key) or "").strip()
        if sid:
            get_store().clear_session(sid)
            with _LOCK:
                _ACTIVE_CHILDREN.pop(sid, None)
                _STARTED_META.pop(sid, None)
