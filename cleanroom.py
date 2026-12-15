"""Clean-room git isolation, allowlisted diff staging, anti-gaming scan, and canonical execution.

Zero non-stdlib dependencies. Enforces the DuoDiscover patch trust boundary:
  - Extracts worker diffs strictly against the pinned baseline commit with --no-renames,
    --no-textconv, --no-ext-diff, --literal-pathspecs, and NUL-delimited path parsing.
  - Fails closed if allowlisted_paths is empty, if any protected/out-of-allowlist path is touched,
    or if a candidate introduces mode-120000 symlinks or leading-dash pathspecs.
  - Stages the validated patch onto a pristine clean-room worktree before running test & bench commands.
  - Isolates process groups on timeout and distinguishes correctness failures from benchmark/timeout failures.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence


class CleanRoomError(RuntimeError):
    """Actionable clean-room isolation, diff, or benchmark parsing failure."""


# Static anti-gaming patterns inspected on staged diffs (complementing LLM Critic review).
_GAMING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("skipped_test", re.compile(r"^\+.*(?:pytest\.mark\.skip(?:if)?|unittest\.skip(?:If|Unless)?|@skip\b|t\.Skip\()", re.MULTILINE)),
    ("sleep_removal", re.compile(r"^-.*(?:time\.sleep|asyncio\.sleep)\(", re.MULTILINE)),
    ("timer_override", re.compile(r"^\+.*(?:perf_counter|monotonic|time\.time)\s*=", re.MULTILINE)),
    ("tolerance_loosened", re.compile(r"^\+.*(?:rtol|atol)\s*=\s*(?:1e-[12]|0\.[0-9]+)", re.MULTILINE)),
    ("exit_zero_hack", re.compile(r"^\+.*sys\.exit\(\s*0\s*\)", re.MULTILINE)),
)
_SYMLINK_DIFF_RE = re.compile(r"^(?:new file mode|old file mode|index [0-9a-f]+\.\.[0-9a-f]+) 120000\b", re.MULTILINE)

# Wireproof formal-invariant gate modes (mirrored by wave_engine.VALID_WIREPROOF_MODES).
VALID_WIREPROOF_MODES = ("off", "lean", "mock")
_PATCH_PATH_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$", re.MULTILINE)
_PATCH_HDR_RE = re.compile(r"^(?:---|\+\+\+)\s+(.+?)(?:\t.*)?$", re.MULTILINE)


def _run(
    cmd: Sequence[str] | str,
    *,
    cwd: Path,
    timeout: int = 600,
    shell: bool = False,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str, bool]:
    """Run subprocess in its own process group; returns (rc, stdout, stderr, timed_out)."""
    run_env = os.environ.copy()
    run_env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env:
        run_env.update(env)
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        shell=shell,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=run_env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return proc.returncode, stdout or "", stderr or "", False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            proc.kill()
        stdout, stderr = proc.communicate()
        return -9, stdout or "", stderr or "", True


def git(repo_dir: Path, *args: str, check: bool = True, timeout: int = 120) -> str:
    git_env = {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    rc, stdout, stderr, timed_out = _run(
        ["git", "-C", str(repo_dir), "--no-pager", "-c", "diff.external=", "-c", "core.quotepath=false", *args],
        cwd=repo_dir,
        timeout=timeout,
        shell=False,
        env=git_env,
    )
    if timed_out:
        raise CleanRoomError(f"git {' '.join(args)} timed out after {timeout}s")
    if check and rc != 0:
        raise CleanRoomError(f"git {' '.join(args)} failed (rc={rc}): {(stderr or stdout).strip()}")
    return stdout


def resolve_commit(repo_dir: Path, ref: str = "HEAD") -> str:
    return git(repo_dir, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def _path_matches(rel_path: str, pattern: str) -> bool:
    rel = rel_path.replace("\\", "/").lstrip("./")
    pat = pattern.replace("\\", "/").lstrip("./")
    if not pat:
        return False
    if fnmatch.fnmatch(rel, pat):
        return True
    if pat.endswith("/**"):
        base = pat[:-3].rstrip("/")
        if rel == base or rel.startswith(base + "/"):
            return True
    if pat.startswith("**/"):
        tail = pat[3:]
        if rel == tail or rel.endswith("/" + tail) or fnmatch.fnmatch(rel, tail) or fnmatch.fnmatch(os.path.basename(rel), tail):
            return True
    return False


def validate_touched_paths(
    touched_paths: Sequence[str],
    *,
    allowlisted_paths: Sequence[str],
    protected_paths: Sequence[str],
) -> tuple[list[str], list[str]]:
    """Return (protected_violations, out_of_allowlist_violations). Fails closed when allowlist is empty."""
    prot_hits: list[str] = []
    out_hits: list[str] = []
    allow = [p.strip() for p in allowlisted_paths if isinstance(p, str) and p.strip()]
    prot = [p.strip() for p in protected_paths if isinstance(p, str) and p.strip()]

    for p in touched_paths:
        norm = p.replace("\\", "/").lstrip("./")
        if any(_path_matches(norm, pat) for pat in prot):
            prot_hits.append(norm)
            continue
        if not allow or not any(_path_matches(norm, pat) for pat in allow):
            out_hits.append(norm)
    return prot_hits, out_hits


def audit_diff_for_gaming(patch_text: str) -> list[dict[str, str]]:
    """Run static anti-gaming heuristics over a unified diff."""
    warnings: list[dict[str, str]] = []
    if not patch_text:
        return warnings
    for kind, regex in _GAMING_PATTERNS:
        m = regex.search(patch_text)
        if m:
            warnings.append({"kind": kind, "snippet": m.group(0).strip()[:160]})
    return warnings


def _normalize_patch_header_path(raw: str) -> str:
    p = raw.strip().strip('"')
    if p in ("/dev/null", "dev/null"):
        return ""
    if p.startswith("a/") or p.startswith("b/"):
        p = p[2:]
    if p.startswith("/") or ".." in Path(p).parts:
        raise CleanRoomError(f"Saved patch rejected: unsafe path traversal or absolute target {raw!r}.")
    return p


def validate_patch_integrity(
    patch_text: str,
    *,
    allowlisted_paths: Sequence[str],
    protected_paths: Sequence[str],
) -> None:
    """Re-verify a saved patch (both diff --git AND ---/+++ headers) before re-applying."""
    if not patch_text.strip():
        return
    if _SYMLINK_DIFF_RE.search(patch_text):
        raise CleanRoomError("Patch rejected: introduces or modifies a symlink (mode 120000).")
    touched: set[str] = set()
    for m in _PATCH_PATH_RE.finditer(patch_text):
        for grp in (m.group(1), m.group(2)):
            norm = _normalize_patch_header_path(grp)
            if norm:
                touched.add(norm)
    for m in _PATCH_HDR_RE.finditer(patch_text):
        norm = _normalize_patch_header_path(m.group(1))
        if norm:
            touched.add(norm)
    prot_hits, out_hits = validate_touched_paths(
        sorted(touched), allowlisted_paths=allowlisted_paths, protected_paths=protected_paths
    )
    if prot_hits:
        raise CleanRoomError(f"Saved patch rejected: modifies protected path(s): {', '.join(prot_hits)}.")
    if out_hits:
        raise CleanRoomError(f"Saved patch rejected: touches path(s) outside allowlisted_paths: {', '.join(out_hits)}.")


def _split_nul(raw: str) -> list[str]:
    return [p for p in raw.split("\0") if p]


def extract_validated_diff(
    worktree_dir: Path,
    baseline_commit: str,
    *,
    allowlisted_paths: Sequence[str],
    protected_paths: Sequence[str],
) -> tuple[str, list[str], list[dict[str, str]]]:
    """Extract diff from worktree vs baseline_commit and fail closed on protected/out-of-allowlist/symlink changes."""
    names_raw = git(worktree_dir, "diff", "--name-only", "--no-renames", "-z", baseline_commit)
    tracked_changed = _split_nul(names_raw)

    untracked_raw = git(worktree_dir, "ls-files", "--others", "--exclude-standard", "-z")
    untracked = _split_nul(untracked_raw)

    candidate_untracked = [
        p for p in untracked if not (p.startswith(".wave-scratch/") or p.startswith(".wave-yardstick"))
    ]
    all_touched = sorted(set(tracked_changed + candidate_untracked))

    for p in all_touched:
        if p.startswith("-") or "\n" in p or "\r" in p:
            raise CleanRoomError(f"Diff rejected: unsafe filename {p!r}.")
        full = worktree_dir / p
        if full.is_symlink():
            raise CleanRoomError(f"Diff rejected: symlink not allowed in candidate patch ({p!r}).")

    prot_hits, out_hits = validate_touched_paths(
        all_touched, allowlisted_paths=allowlisted_paths, protected_paths=protected_paths
    )
    if prot_hits:
        raise CleanRoomError(f"Diff rejected: modifies protected path(s): {', '.join(prot_hits)}.")
    if out_hits:
        raise CleanRoomError(f"Diff rejected: touches path(s) outside allowlisted_paths: {', '.join(out_hits)}.")

    patch_parts: list[str] = []
    if tracked_changed:
        patch_parts.append(
            git(
                worktree_dir,
                "--literal-pathspecs",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--binary",
                baseline_commit,
                "--",
                *tracked_changed,
            )
        )

    git_env = {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    for rel in candidate_untracked:
        rc, stdout, stderr, timed_out = _run(
            [
                "git",
                "-C",
                str(worktree_dir),
                "--no-pager",
                "--literal-pathspecs",
                "-c",
                "diff.external=",
                "-c",
                "core.quotepath=false",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-index",
                "--binary",
                "--",
                "/dev/null",
                rel,
            ],
            cwd=worktree_dir,
            timeout=30,
            env=git_env,
        )
        if timed_out:
            raise CleanRoomError(f"Diff timed out on untracked file {rel!r}.")
        if rc not in (0, 1):
            raise CleanRoomError(f"Could not diff untracked file {rel}: {stderr.strip()}")
        if stdout:
            normalized = stdout.replace(f"diff --git a/dev/null b/{rel}", f"diff --git a/{rel} b/{rel}")
            patch_parts.append(normalized)

    patch_text = "\n".join(p for p in patch_parts if p)
    if _SYMLINK_DIFF_RE.search(patch_text):
        raise CleanRoomError("Diff rejected: introduces or modifies a symlink (mode 120000).")
    warnings = audit_diff_for_gaming(patch_text)
    return patch_text, all_touched, warnings


def compute_source_hash(repo_dir: Path, allowlisted_paths: Sequence[str] = ()) -> str:
    """Compute a deterministic 128-bit SHA-256 digest of allowlisted file contents without following symlinks."""
    tracked_raw = git(repo_dir, "ls-files", "-z")
    untracked_raw = git(repo_dir, "ls-files", "--others", "--exclude-standard", "-z")
    files = sorted(
        {
            p
            for p in (_split_nul(tracked_raw) + _split_nul(untracked_raw))
            if p and not p.startswith(".wave-")
        }
    )
    allow = [p.strip() for p in allowlisted_paths if isinstance(p, str) and p.strip()]
    if allow:
        files = [f for f in files if any(_path_matches(f, pat) for pat in allow)]

    h = hashlib.sha256()
    for rel in files:
        fpath = repo_dir / rel
        if fpath.is_symlink():
            h.update(b"L\x00")
            h.update(rel.encode("utf-8"))
            h.update(b"\x00")
            h.update(os.readlink(fpath).encode("utf-8"))
            h.update(b"\x00")
            continue
        if not fpath.is_file():
            continue
        h.update(b"F\x00")
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        h.update(fpath.read_bytes())
        h.update(b"\x00")
    return h.hexdigest()[:32]


def ensure_cleanroom_worktree(repo_dir: Path, cleanroom_dir: Path, baseline_commit: str) -> Path:
    """Ensure a detached clean-room worktree exists and is reset cleanly to baseline_commit."""
    if not (cleanroom_dir / ".git").exists():
        cleanroom_dir.parent.mkdir(parents=True, exist_ok=True)
        if cleanroom_dir.exists():
            shutil.rmtree(cleanroom_dir)
        git(repo_dir, "worktree", "add", "--detach", str(cleanroom_dir), baseline_commit)
    else:
        git(cleanroom_dir, "reset", "--hard", baseline_commit)
        git(cleanroom_dir, "clean", "-fdx")
    return cleanroom_dir


def create_slot_worktree(repo_dir: Path, worktree_dir: Path, branch_name: str, baseline_commit: str) -> Path:
    """Provision an isolated git worktree on a new branch at baseline_commit."""
    worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    if worktree_dir.exists():
        raise CleanRoomError(f"Slot worktree already exists: {worktree_dir}")
    git(repo_dir, "worktree", "add", "-b", branch_name, str(worktree_dir), baseline_commit)
    return worktree_dir


def apply_patch(worktree_dir: Path, patch_text: str) -> None:
    """Apply a unified patch cleanly to worktree_dir."""
    if not patch_text.strip():
        return
    git_env = os.environ.copy()
    git_env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    res = subprocess.run(
        ["git", "-C", str(worktree_dir), "apply", "--whitespace=nowarn", "-"],
        input=patch_text,
        text=True,
        capture_output=True,
        timeout=60,
        env=git_env,
        check=False,
    )
    if res.returncode != 0:
        raise CleanRoomError(f"Clean-room git apply failed: {(res.stderr or res.stdout).strip()}")


def _finite_score(val: Any, ctx: str = "score") -> float:
    f = float(val)
    if not math.isfinite(f):
        raise CleanRoomError(f"Non-finite {ctx} parsed from benchmark output: {val!r}")
    return f


def parse_metric_score(
    output: str,
    *,
    score_regex: str = "",
    score_json_key: str = "",
) -> float:
    """Parse a finite scalar float score from benchmark stdout+stderr."""
    text = (output or "").strip()
    if score_json_key:
        candidates = [text] + [line.strip() for line in reversed(text.splitlines()) if line.strip().startswith("{")]
        for cand in candidates:
            try:
                obj = json.loads(cand)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, Mapping):
                cur: Any = obj
                ok = True
                for part in score_json_key.split("."):
                    if isinstance(cur, Mapping) and part in cur:
                        cur = cur[part]
                    else:
                        ok = False
                        break
                if ok and isinstance(cur, (int, float)) and not isinstance(cur, bool):
                    return _finite_score(cur, f"JSON key {score_json_key!r}")
        raise CleanRoomError(f"Could not parse JSON key {score_json_key!r} from benchmark output: {text[-300:]!r}")

    if score_regex:
        matches = list(re.finditer(score_regex, text, re.MULTILINE))
        if not matches:
            raise CleanRoomError(f"score_regex {score_regex!r} did not match benchmark output: {text[-300:]!r}")
        m = matches[-1]
        raw = m.group(1) if m.lastindex else m.group(0)
        try:
            return _finite_score(raw, f"regex {score_regex!r}")
        except ValueError as exc:
            raise CleanRoomError(f"Matched value {raw!r} is not a float: {exc}") from exc

    # Default: JSON line with "score", else last numeric token on the last non-empty line.
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not s:
            continue
        if s.startswith("{"):
            try:
                obj = json.loads(s)
                if isinstance(obj, Mapping) and isinstance(obj.get("score"), (int, float)) and not isinstance(obj.get("score"), bool):
                    return _finite_score(obj["score"], "JSON score")
            except json.JSONDecodeError:
                pass
        nums = re.findall(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", s)
        if nums:
            return _finite_score(nums[-1], "numeric token")
    raise CleanRoomError(f"Could not parse numeric score from benchmark output: {text[-300:]!r}")


def _parse_wireproof_json(stdout: str) -> dict[str, Any] | None:
    """Parse the JSON object emitted by `wireproof run --json`, tolerating leading progress noise."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        obj = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _resolve_wireproof_workflow(cleanroom_dir: Path, workflow_path: str) -> Path:
    """Resolve a repo-relative workflow path inside cleanroom_dir, rejecting escapes and symlinks."""
    raw = str(workflow_path or "").strip()
    if not raw:
        raise CleanRoomError("wireproof workflow_path is empty.")
    rel = Path(raw)
    if rel.is_absolute():
        raise CleanRoomError(f"wireproof workflow_path must be relative to the cleanroom, got absolute path {raw!r}.")
    if ".." in rel.parts:
        raise CleanRoomError(f"wireproof workflow_path must not contain '..' segments, got {raw!r}.")
    root = os.path.realpath(str(cleanroom_dir))
    resolved = os.path.realpath(str(Path(cleanroom_dir) / raw))
    try:
        inside = os.path.commonpath([resolved, root]) == root
    except ValueError:
        inside = False
    if not inside:
        raise CleanRoomError(
            f"wireproof workflow_path {raw!r} resolves outside the cleanroom directory (symlink escape rejected)."
        )
    wf = Path(resolved)
    if not wf.is_file():
        raise CleanRoomError(f"wireproof workflow_path does not exist or is not a regular file: {raw!r}")
    return wf


def run_wireproof_gate(
    cleanroom_dir: Path,
    *,
    workflow_path: str,
    mode: str = "lean",
    timeout: int = 600,
    wireproof_bin: str = "wireproof",
    lean_bin: str = "",
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run an optional statement-locked wireproof formal-invariant workflow inside the cleanroom.

    Fails closed on every ambiguous outcome: missing binary, non-zero exit, timeout, invalid
    JSON, incomplete supervisor status, or any non-passing verdict yields ``passed=False``.
    The wireproof run directory is a throwaway TemporaryDirectory so `.wireproof/` state never
    dirties the cleanroom worktree; only the returned digests are recorded by the caller.
    """
    wmode = str(mode or "off").strip().lower()
    wf_raw = str(workflow_path or "").strip()
    if wmode == "off" or not wf_raw:
        return {
            "enabled": False,
            "passed": True,
            "timed_out": False,
            "mode": "off",
            "workflow": "",
            "rc": 0,
            "seconds": 0.0,
            "workflow_name": "",
            "composition_digest": "",
            "lock_sha256": "",
            "certificate_sha256": "",
            "receipt_sha256": "",
            "lean_verifier": "",
            "verdicts": [],
            "error": "",
        }
    if wmode not in VALID_WIREPROOF_MODES:
        raise CleanRoomError(f"Invalid wireproof mode {mode!r}: expected one of {VALID_WIREPROOF_MODES}.")

    result: dict[str, Any] = {
        "enabled": True,
        "passed": False,
        "timed_out": False,
        "mode": wmode,
        "workflow": wf_raw,
        "rc": -1,
        "seconds": 0.0,
        "workflow_name": "",
        "composition_digest": "",
        "lock_sha256": "",
        "certificate_sha256": "",
        "receipt_sha256": "",
        "lean_verifier": "",
        "verdicts": [],
        "error": "",
    }

    try:
        wf_abs = _resolve_wireproof_workflow(cleanroom_dir, wf_raw)
    except CleanRoomError as exc:
        result["error"] = str(exc)
        return result

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="wave-wireproof-") as tmp_run_dir:
        cmd = [str(wireproof_bin), "run", str(wf_abs), "--run-dir", str(tmp_run_dir), "--json"]
        if wmode == "mock":
            cmd.append("--mock-lean")
        elif wmode == "lean" and str(lean_bin or "").strip():
            cmd.extend(["--lean", str(lean_bin).strip()])
        try:
            rc, stdout, stderr, timed_out = _run(
                cmd, cwd=Path(cleanroom_dir), timeout=timeout, shell=False, env=env
            )
        except FileNotFoundError:
            result["seconds"] = round(time.monotonic() - started, 3)
            result["error"] = f"wireproof binary not found: {wireproof_bin}"
            return result
        except OSError as exc:
            result["seconds"] = round(time.monotonic() - started, 3)
            result["error"] = f"could not execute wireproof binary {wireproof_bin!r}: {exc}"
            return result

    elapsed = round(time.monotonic() - started, 3)
    result["seconds"] = elapsed
    result["rc"] = rc
    if timed_out:
        result["timed_out"] = True
        result["error"] = f"wireproof run timed out after {timeout}s"
        return result
    if rc != 0:
        tail = (stderr or stdout).strip()[-400:]
        result["error"] = f"wireproof run failed (rc={rc}): {tail}" if tail else f"wireproof run failed (rc={rc})"
        return result

    payload = _parse_wireproof_json(stdout)
    if payload is None:
        tail = (stdout or "").strip()[-300:]
        result["error"] = f"wireproof run did not emit valid JSON on stdout: {tail!r}"
        return result

    result["workflow_name"] = str(payload.get("workflow") or "")
    result["composition_digest"] = str(payload.get("composition_digest") or "")
    cfg = payload.get("config")
    result["lean_verifier"] = str(cfg.get("lean_verifier") or "") if isinstance(cfg, Mapping) else ""
    artifacts = payload.get("artifacts")
    if isinstance(artifacts, Mapping):
        for artifact_name, field in (
            ("lock", "lock_sha256"),
            ("certificate", "certificate_sha256"),
            ("receipt", "receipt_sha256"),
        ):
            art = artifacts.get(artifact_name)
            if isinstance(art, Mapping):
                result[field] = str(art.get("sha256") or "")

    raw_verdicts = payload.get("verdicts")
    verdicts: list[dict[str, Any]] = []
    if isinstance(raw_verdicts, list):
        for entry in raw_verdicts:
            if not isinstance(entry, Mapping):
                continue
            verdicts.append(
                {
                    "stage": str(entry.get("stage") or ""),
                    "passed": entry.get("passed") is True,
                    "sha256": str(entry.get("sha256") or ""),
                    "summary": str(entry.get("summary") or ""),
                }
            )
    result["verdicts"] = verdicts

    status_obj = payload.get("status")
    status_str = str(status_obj.get("status") or "") if isinstance(status_obj, Mapping) else ""
    if status_str != "completed":
        result["error"] = f"wireproof run status is {status_str or 'missing'}, expected 'completed'."
        return result
    if not verdicts:
        result["error"] = "wireproof run emitted no verdicts (fail-closed)."
        return result
    failing = [v["stage"] or "unknown" for v in verdicts if not v["passed"]]
    if failing:
        result["error"] = f"wireproof verdicts did not all pass: {', '.join(failing)}."
        return result
    result["passed"] = True
    return result


def run_canonical_evaluation(
    cleanroom_dir: Path,
    *,
    test_cmd: str,
    bench_cmd: str,
    score_regex: str = "",
    score_json_key: str = "",
    repeats: int = 1,
    timeout: int = 600,
    env: Mapping[str, str] | None = None,
    wireproof_workflow: str = "",
    wireproof_mode: str = "off",
    wireproof_bin: str = "wireproof",
    wireproof_lean_bin: str = "",
) -> dict[str, Any]:
    """Execute canonical test_cmd, optional wireproof formal gate, and bench_cmd (repeats times)."""
    t0 = time.monotonic()
    wp_enabled = bool(str(wireproof_workflow or "").strip()) and str(wireproof_mode or "off").strip().lower() != "off"
    wp_res: dict[str, Any] | None = None
    wp_seconds = 0.0
    wp_failed = False
    test_rc, test_out, test_err, test_to = _run(test_cmd, cwd=cleanroom_dir, timeout=timeout, shell=True, env=env)
    test_seconds = round(time.monotonic() - t0, 3)
    if test_to:
        return {
            "passed": False,
            "test_failed": False,
            "timed_out": True,
            "scores": [],
            "test_rc": test_rc,
            "test_seconds": test_seconds,
            "bench_seconds": 0.0,
            "total_seconds": test_seconds,
            "wireproof": None,
            "wireproof_seconds": 0.0,
            "wireproof_failed": False,
            "error": f"test_cmd timed out after {timeout}s",
        }
    if test_rc != 0:
        return {
            "passed": False,
            "test_failed": True,
            "timed_out": False,
            "scores": [],
            "test_rc": test_rc,
            "test_seconds": test_seconds,
            "bench_seconds": 0.0,
            "total_seconds": test_seconds,
            "wireproof": None,
            "wireproof_seconds": 0.0,
            "wireproof_failed": False,
            "error": f"test_cmd failed (rc={test_rc}): {(test_err or test_out).strip()[-400:]}",
        }

    if wp_enabled:
        wp_res = run_wireproof_gate(
            cleanroom_dir,
            workflow_path=wireproof_workflow,
            mode=wireproof_mode,
            timeout=timeout,
            wireproof_bin=wireproof_bin,
            lean_bin=wireproof_lean_bin,
            env=env,
        )
        wp_seconds = float(wp_res["seconds"])
        if wp_res["timed_out"]:
            return {
                "passed": False,
                "test_failed": False,
                "timed_out": True,
                "scores": [],
                "test_rc": 0,
                "test_seconds": test_seconds,
                "bench_seconds": 0.0,
                "total_seconds": round(test_seconds + wp_seconds, 3),
                "wireproof": wp_res,
                "wireproof_seconds": wp_seconds,
                "wireproof_failed": True,
                "error": str(wp_res["error"]),
            }
        if not wp_res["passed"]:
            wp_failed = True
            return {
                "passed": False,
                "test_failed": True,
                "timed_out": False,
                "scores": [],
                "test_rc": 0,
                "test_seconds": test_seconds,
                "bench_seconds": 0.0,
                "total_seconds": round(test_seconds + wp_seconds, 3),
                "wireproof": wp_res,
                "wireproof_seconds": wp_seconds,
                "wireproof_failed": True,
                "error": f"wireproof gate failed: {wp_res['error']}",
            }

    scores: list[float] = []
    bench_t0 = time.monotonic()
    for i in range(max(1, int(repeats))):
        b_rc, b_out, b_err, b_to = _run(bench_cmd, cwd=cleanroom_dir, timeout=timeout, shell=True, env=env)
        if b_to:
            return {
                "passed": False,
                "test_failed": False,
                "timed_out": True,
                "scores": scores,
                "test_rc": 0,
                "test_seconds": test_seconds,
                "bench_seconds": round(time.monotonic() - bench_t0, 3),
                "total_seconds": round(time.monotonic() - t0, 3),
                "wireproof": wp_res,
                "wireproof_seconds": wp_seconds,
                "wireproof_failed": wp_failed,
                "error": f"bench_cmd timed out on repeat {i + 1} after {timeout}s",
            }
        if b_rc != 0:
            return {
                "passed": False,
                "test_failed": False,
                "timed_out": False,
                "scores": scores,
                "test_rc": 0,
                "test_seconds": test_seconds,
                "bench_seconds": round(time.monotonic() - bench_t0, 3),
                "total_seconds": round(time.monotonic() - t0, 3),
                "wireproof": wp_res,
                "wireproof_seconds": wp_seconds,
                "wireproof_failed": wp_failed,
                "error": f"bench_cmd failed on repeat {i + 1} (rc={b_rc}): {(b_err or b_out).strip()[-400:]}",
            }
        combined = b_out + ("\n" + b_err if b_err else "")
        try:
            score = parse_metric_score(combined, score_regex=score_regex, score_json_key=score_json_key)
        except CleanRoomError as exc:
            return {
                "passed": False,
                "test_failed": False,
                "timed_out": False,
                "scores": scores,
                "test_rc": 0,
                "test_seconds": test_seconds,
                "bench_seconds": round(time.monotonic() - bench_t0, 3),
                "total_seconds": round(time.monotonic() - t0, 3),
                "wireproof": wp_res,
                "wireproof_seconds": wp_seconds,
                "wireproof_failed": wp_failed,
                "error": str(exc),
            }
        scores.append(score)

    bench_seconds = round(time.monotonic() - bench_t0, 3)
    return {
        "passed": True,
        "test_failed": False,
        "timed_out": False,
        "scores": scores,
        "test_rc": 0,
        "test_seconds": test_seconds,
        "bench_seconds": bench_seconds,
        "total_seconds": round(time.monotonic() - t0, 3),
        "wireproof": wp_res,
        "wireproof_seconds": wp_seconds,
        "wireproof_failed": wp_failed,
        "error": "",
    }
