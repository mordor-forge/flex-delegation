"""Deterministic DuoDiscover Wave campaign engine, hash-chained ledger, and regression gate exporter.

Sole writer to the append-only campaign ledger. Coordinates:
  - Immutable campaign contract & baseline noise-floor seeding.
  - Isolated git worktree slots with automatic path-jailed flex-delegation policies.
  - Yardstick registration, score recording, and continuous Kendall's tau fidelity testing.
  - Clean-room evaluation, best-solution promotion (median + Student-t LCB), transfer, and combine.
  - Optional statement-locked wireproof formal-invariant gate (baseline, every true evaluation,
    Victory Audit, and the exported CI gate) with digest-bound verdicts recorded in the ledger.
  - Independent Victory Audit verification (hash-chained ledger + patch digest + from-scratch rerun)
    and standalone .wave-gate/ CI regression export.
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
import statistics
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence

from . import cleanroom, fidelity
from .store import FlexDelegationError, get_data_dir, get_store

VALID_YARDSTICK_KINDS = ("reduced_input", "profiling_harness", "filtered_tests", "cost_model", "other")
VALID_INTEGRITY_MODES = ("development", "strict")
VALID_EXECUTION_BACKENDS = ("subagents", "swarm")
# Optional wireproof formal-invariant gate modes (cleanroom is the single source of truth).
VALID_WIREPROOF_MODES = tuple(cleanroom.VALID_WIREPROOF_MODES)
_CAMPAIGN_ID_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


class WaveError(FlexDelegationError):
    """Actionable error raised by the DuoDiscover Wave engine."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _validate_id(raw: str, label: str = "campaign_id") -> str:
    val = str(raw or "").strip()
    if not val or len(val) > 64 or not val[0].isalnum() or any(c not in _CAMPAIGN_ID_CHARS for c in val):
        raise WaveError(f"Invalid {label} {val!r}: use 1-64 chars matching [a-zA-Z0-9._-], starting alphanumeric.")
    return val


def _slot_policy_name(campaign_id: str, slot_name: str) -> str:
    """Deterministic collision-free policy name <= 64 chars (immune to hyphen boundary ambiguity)."""
    suffix = _sha256_text(f"{campaign_id}\x00{slot_name}")[:6]
    prefix = f"wave-{campaign_id}-{slot_name}"[:57]
    return f"{prefix}-{suffix}"


def _is_within_dir(target: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([os.path.realpath(str(target)), os.path.realpath(str(root))]) == os.path.realpath(str(root))
    except ValueError:
        return False


def _normalize_rel_path(raw: str) -> str:
    """Normalize a repo-relative path for contract storage and protected-path globbing."""
    path = str(raw or "").strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _wireproof_protected_paths(workflow_path: str) -> list[str]:
    """Auto-protect the workflow file and its parent spec tree (LawMaps, lock, check spec)."""
    wf = _normalize_rel_path(workflow_path)
    if not wf:
        return []
    protected = [wf]
    parent = str(Path(wf).parent).replace("\\", "/")
    if parent not in ("", "."):
        protected.append(f"{parent}/**")
    return protected


def _wireproof_summary(raw: Any) -> Optional[dict[str, Any]]:
    """Compact, JSON-safe wireproof gate outcome for snapshots, best records, and the ledger."""
    if not isinstance(raw, Mapping):
        return None
    summary = dict(raw)
    verdicts = raw.get("verdicts")
    summary["verdicts_count"] = len(verdicts) if isinstance(verdicts, list) else 0
    return summary


def _wireproof_kwargs(contract: Mapping[str, Any]) -> dict[str, str]:
    """Pass-through kwargs for cleanroom.run_canonical_evaluation (legacy contracts default to off)."""
    return {
        "wireproof_workflow": str(contract.get("wireproof_workflow") or ""),
        "wireproof_mode": str(contract.get("wireproof_mode") or "off"),
        "wireproof_bin": str(contract.get("wireproof_bin") or "wireproof"),
        "wireproof_lean_bin": str(contract.get("wireproof_lean_bin") or ""),
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# Standalone stdlib regression-gate script exported into <repo>/.wave-gate/check_regression.py.
_REGRESSION_GATE_SCRIPT = r'''#!/usr/bin/env python3
"""Standalone DuoDiscover Wave regression gate (zero external dependencies).

Usage:
  python3 .wave-gate/check_regression.py --full [--repeats 3] [--json]
  python3 .wave-gate/check_regression.py --fast [--require-yardsticks] [--json]

Exit codes:
  0  Passed (tests green and no statistically significant performance regression)
  1  Failed (test failure or performance regression beyond noise-aware floor)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_T_095 = {
    1: 6.31375151, 2: 2.91998558, 3: 2.35336343, 4: 2.13184679, 5: 2.01504837,
    6: 1.94318028, 7: 1.89457861, 8: 1.85954804, 9: 1.83311293, 10: 1.81246112,
    11: 1.79588482, 12: 1.78228756, 13: 1.77093340, 14: 1.76131014, 15: 1.75305036,
    16: 1.74588368, 17: 1.73960673, 18: 1.73406361, 19: 1.72913281, 20: 1.72471824,
    21: 1.72074290, 22: 1.71714437, 23: 1.71387153, 24: 1.71088208, 25: 1.70814076,
    26: 1.70561792, 27: 1.70328845, 28: 1.70113093, 29: 1.69912703, 30: 1.69726089,
}


def t_095(df: int) -> float:
    if df < 1:
        raise ValueError("df must be >= 1")
    if df in _T_095:
        return _T_095[df]
    z = 1.6448536269514722
    return z + (z**3 + z) / (4.0 * df) + (5.0 * z**5 + 16.0 * z**3 + 3.0 * z) / (96.0 * (df**2))


def to_utility(raw: float, direction: str) -> float:
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"Non-finite score: {raw!r}")
    if direction == "higher_is_better":
        return val
    if val <= 0.0:
        raise ValueError(f"lower_is_better score must be > 0, got {val!r}")
    return 1.0 / val


def parse_score(output: str, score_regex: str = "", score_json_key: str = "") -> float:
    text = (output or "").strip()
    if score_json_key:
        for cand in [text] + [l.strip() for l in reversed(text.splitlines()) if l.strip().startswith("{")]:
            try:
                obj = json.loads(cand)
            except json.JSONDecodeError:
                continue
            cur = obj
            ok = isinstance(cur, dict)
            for part in score_json_key.split("."):
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                else:
                    ok = False
                    break
            if ok and isinstance(cur, (int, float)) and not isinstance(cur, bool):
                val = float(cur)
                if not math.isfinite(val):
                    raise RuntimeError(f"Non-finite JSON score for {score_json_key!r}")
                return val
        raise RuntimeError(f"Could not parse JSON key {score_json_key!r}")
    if score_regex:
        matches = list(re.finditer(score_regex, text, re.MULTILINE))
        if not matches:
            raise RuntimeError(f"score_regex {score_regex!r} did not match output")
        m = matches[-1]
        val = float(m.group(1) if m.lastindex else m.group(0))
        if not math.isfinite(val):
            raise RuntimeError("Non-finite regex score")
        return val
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not s:
            continue
        if s.startswith("{"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and isinstance(obj.get("score"), (int, float)) and not isinstance(obj.get("score"), bool):
                    val = float(obj["score"])
                    if math.isfinite(val):
                        return val
            except json.JSONDecodeError:
                pass
        nums = re.findall(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", s)
        if nums:
            val = float(nums[-1])
            if math.isfinite(val):
                return val
    raise RuntimeError("Could not parse numeric score from benchmark output")


def run_shell(cmd: str, cwd: Path, timeout: int) -> tuple[int, str, str, bool]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out or "", err or "", False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            proc.kill()
        out, err = proc.communicate()
        return -9, out or "", err or "", True


def run_argv(argv: list[str], cwd: Path, timeout: int) -> tuple[int, str, str, bool]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        proc = subprocess.Popen(
            argv, cwd=str(cwd), shell=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env, start_new_session=True,
        )
    except OSError as exc:
        return -1, "", str(exc), False
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out or "", err or "", False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            proc.kill()
        out, err = proc.communicate()
        return -9, out or "", err or "", True


def parse_wireproof_json(stdout: str) -> dict | None:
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


def run_wireproof_gate(repo_dir: Path, contract: dict, timeout: int) -> dict:
    """Run the optional statement-locked wireproof workflow; fail closed on every ambiguous outcome."""
    wf = str(contract.get("wireproof_workflow") or "").strip()
    mode = str(contract.get("wireproof_mode") or "off").strip().lower()
    result = {
        "enabled": False,
        "passed": True,
        "mode": mode,
        "workflow": wf,
        "rc": 0,
        "seconds": 0.0,
        "composition_digest": "",
        "lock_sha256": "",
        "certificate_sha256": "",
        "receipt_sha256": "",
        "lean_verifier": "",
        "verdicts_count": 0,
        "error": "",
    }
    if not wf or mode == "off":
        result["mode"] = "off" if not wf else mode
        return result
    result["enabled"] = True
    result["passed"] = False
    if mode not in ("lean", "mock"):
        result["error"] = f"invalid wireproof_mode {mode!r} (expected 'off', 'lean', or 'mock')."
        return result

    rel = Path(wf)
    if rel.is_absolute() or ".." in rel.parts:
        result["error"] = f"invalid wireproof_workflow {wf!r} (must be repo-relative, no '..')."
        return result
    root = Path(os.path.realpath(str(repo_dir)))
    wf_abs = Path(os.path.realpath(str(root / wf)))
    try:
        inside = os.path.commonpath([str(wf_abs), str(root)]) == str(root)
    except ValueError:
        inside = False
    if not inside:
        result["error"] = f"wireproof_workflow {wf!r} resolves outside the repository."
        return result
    if not wf_abs.is_file():
        result["error"] = f"wireproof_workflow does not exist: {wf!r}"
        return result

    wireproof_bin = str(contract.get("wireproof_bin") or "wireproof").strip() or "wireproof"
    lean_bin = str(contract.get("wireproof_lean_bin") or "").strip()
    with tempfile.TemporaryDirectory(prefix="wave-gate-wireproof-") as run_dir:
        argv = [wireproof_bin, "run", str(wf_abs), "--run-dir", run_dir, "--json"]
        if mode == "mock":
            argv.append("--mock-lean")
        elif mode == "lean" and lean_bin:
            argv.extend(["--lean", lean_bin])
        started = time.monotonic()
        rc, out, err, timed_out = run_argv(argv, repo_dir, timeout)
        result["seconds"] = round(time.monotonic() - started, 3)
        result["rc"] = rc
    if timed_out:
        result["error"] = f"wireproof run timed out after {timeout}s"
        return result
    if rc != 0:
        tail = (err or out).strip()[-400:]
        result["error"] = f"wireproof run failed (rc={rc}): {tail}" if tail else f"wireproof run failed (rc={rc})"
        return result

    payload = parse_wireproof_json(out)
    if payload is None:
        result["error"] = f"wireproof run did not emit valid JSON on stdout: {(out or '').strip()[-300:]!r}"
        return result
    result["composition_digest"] = str(payload.get("composition_digest") or "")
    cfg = payload.get("config")
    result["lean_verifier"] = str(cfg.get("lean_verifier") or "") if isinstance(cfg, dict) else ""
    artifacts = payload.get("artifacts")
    if isinstance(artifacts, dict):
        for artifact_name, field in (
            ("lock", "lock_sha256"),
            ("certificate", "certificate_sha256"),
            ("receipt", "receipt_sha256"),
        ):
            art = artifacts.get(artifact_name)
            if isinstance(art, dict):
                result[field] = str(art.get("sha256") or "")
    raw_verdicts = payload.get("verdicts")
    verdicts = raw_verdicts if isinstance(raw_verdicts, list) else []
    result["verdicts_count"] = len(verdicts)
    status_obj = payload.get("status")
    status_str = str(status_obj.get("status") or "") if isinstance(status_obj, dict) else ""
    if status_str != "completed":
        result["error"] = f"wireproof run status is {status_str or 'missing'}, expected 'completed'."
        return result
    if not verdicts:
        result["error"] = "wireproof run emitted no verdicts (fail-closed)."
        return result
    failing = [
        str(v.get("stage") or "unknown")
        for v in verdicts
        if not (isinstance(v, dict) and v.get("passed") is True)
    ]
    if failing:
        result["error"] = f"wireproof verdicts did not all pass: {', '.join(failing)}."
        return result
    result["passed"] = True
    return result


def main() -> int:
    gate_dir = Path(__file__).resolve().parent
    default_repo = gate_dir.parent
    parser = argparse.ArgumentParser(description="DuoDiscover Wave regression gate")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--full", action="store_true", help="Run canonical test_cmd + bench_cmd (default)")
    mode.add_argument("--fast", action="store_true", help="Run validated fast yardsticks as a quick PR screen")
    parser.add_argument("--repo", default=str(default_repo), help="Repository directory to evaluate")
    parser.add_argument("--repeats", type=int, default=3, help="Benchmark repetitions for --full mode")
    parser.add_argument("--timeout", type=int, default=600, help="Per-command timeout in seconds")
    parser.add_argument("--tolerance", type=float, default=None, help="Override minimum regression tolerance fraction")
    parser.add_argument("--require-yardsticks", action="store_true", help="Fail --fast if no validated yardsticks exist")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")
    args = parser.parse_args()

    contract = json.loads((gate_dir / "contract.json").read_text(encoding="utf-8"))
    repo_dir = Path(args.repo).resolve()
    direction = contract["direction"]

    if args.fast:
        yardsticks = contract.get("validated_yardsticks") or []
        if not yardsticks:
            passed = not args.require_yardsticks
            report = {"mode": "fast", "passed": passed, "skipped": passed, "reason": "No validated yardsticks exported."}
            print(json.dumps(report, indent=2) if args.as_json else ("FAIL: no validated yardsticks exported." if not passed else "SKIP: no validated yardsticks exported."))
            return 0 if passed else 1
        results = []
        all_ok = True
        for ys in yardsticks:
            cmd = str(ys.get("command") or "").strip()
            script_rel = str(ys.get("exported_script") or "").strip()
            if script_rel and (gate_dir / script_rel).is_file():
                script_abs = str((gate_dir / script_rel).resolve())
                q_script = shlex.quote(script_abs)
                cmd = f"{shlex.quote(sys.executable)} {q_script}" if script_abs.endswith(".py") else q_script
            if not cmd:
                all_ok = False
                results.append({"name": ys["name"], "tau": ys.get("tau"), "passed": False, "reason": "empty_yardstick_command"})
                continue
            t0 = time.monotonic()
            rc, out, err, timed_out = run_shell(cmd, repo_dir, args.timeout)
            elapsed = round(time.monotonic() - t0, 3)
            ok = (not timed_out) and rc == 0
            parsed_score = None
            if ok:
                try:
                    parsed_score = parse_score(out + ("\n" + err if err else ""))
                except RuntimeError:
                    parsed_score = None
            all_ok = all_ok and ok
            results.append({"name": ys["name"], "tau": ys.get("tau"), "passed": ok, "score": parsed_score, "timed_out": timed_out, "seconds": elapsed, "rc": rc})
        report = {"mode": "fast", "passed": all_ok, "yardsticks": results}
        if args.as_json:
            print(json.dumps(report, indent=2))
        else:
            for r in results:
                print(f"[{'PASS' if r['passed'] else 'FAIL'}] yardstick {r['name']} (tau={r['tau']}, score={r.get('score')}, {r.get('seconds')}s)")
        return 0 if all_ok else 1

    # Full mode: canonical test_cmd + repeated bench_cmd compared against locked best (or baseline) floor.
    test_rc, test_out, test_err, test_to = run_shell(contract["test_cmd"], repo_dir, args.timeout)
    if test_to or test_rc != 0:
        report = {
            "mode": "full",
            "passed": False,
            "reason": "test_cmd_timeout" if test_to else "test_cmd_failed",
            "rc": test_rc,
            "output_tail": (test_err or test_out).strip()[-500:],
        }
        print(json.dumps(report, indent=2) if args.as_json else f"FAIL: {report['reason']} (rc={test_rc})")
        return 1

    # Optional formal-invariant gate: statement-locked wireproof workflow pinned by the campaign contract.
    wp_gate = run_wireproof_gate(repo_dir, contract, args.timeout)
    if wp_gate.get("enabled") and not wp_gate.get("passed"):
        report = {
            "mode": "full",
            "passed": False,
            "reason": "wireproof_failed",
            "wireproof": wp_gate,
            "output_tail": str(wp_gate.get("error") or "")[-500:],
        }
        print(
            json.dumps(report, indent=2)
            if args.as_json
            else f"FAIL: wireproof formal gate failed ({wp_gate.get('error')})"
        )
        return 1

    scores = []
    for _ in range(max(1, args.repeats)):
        b_rc, b_out, b_err, b_to = run_shell(contract["bench_cmd"], repo_dir, args.timeout)
        if b_to or b_rc != 0:
            report = {
                "mode": "full",
                "passed": False,
                "reason": "bench_cmd_timeout" if b_to else "bench_cmd_failed",
                "rc": b_rc,
                "output_tail": (b_err or b_out).strip()[-500:],
            }
            print(json.dumps(report, indent=2) if args.as_json else f"FAIL: {report['reason']} (rc={b_rc})")
            return 1
        combined = b_out + ("\n" + b_err if b_err else "")
        scores.append(parse_score(combined, contract.get("score_regex", ""), contract.get("score_json_key", "")))

    ref_median = float(contract["reference_median"])
    ref_lcb = contract.get("reference_utility_lcb")
    noise_sep = float(contract.get("effective_sep", 0.01))
    threshold = max(noise_sep, float(args.tolerance) if args.tolerance is not None else float(contract.get("min_sep", 0.01)))

    cand_median = float(statistics.median(scores))
    bu = to_utility(ref_median, direction)
    cu = to_utility(cand_median, direction)
    rel_delta = (cu - bu) / (abs(bu) if abs(bu) > 1e-12 else 1.0)
    regressed_sep = rel_delta < -threshold

    utils = [to_utility(v, direction) for v in scores]
    regressed_ci = False
    if ref_lcb is not None and len(utils) >= 2:
        mean_u = sum(utils) / len(utils)
        std_u = statistics.stdev(utils)
        ucb_u = mean_u + t_095(len(utils) - 1) * (std_u / math.sqrt(len(utils)))
        regressed_ci = ucb_u < float(ref_lcb)

    passed = not (regressed_sep or regressed_ci)
    report = {
        "mode": "full",
        "passed": passed,
        "metric": contract["metric"],
        "direction": direction,
        "reference_median": ref_median,
        "candidate_median": cand_median,
        "scores": scores,
        "relative_delta": round(rel_delta, 6),
        "noise_threshold": round(threshold, 6),
        "regressed_by_sep": regressed_sep,
        "regressed_by_ci": regressed_ci,
        "wireproof": wp_gate,
        "campaign_id": contract.get("campaign_id", ""),
        "ledger_head_hash": contract.get("ledger_head_hash", ""),
    }
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        status = "PASS" if passed else "REGRESSION"
        reasons = []
        if regressed_sep:
            reasons.append("exceeded noise floor")
        if regressed_ci:
            reasons.append("failed 95% CI check (UCB < ref LCB)")
        reason_suffix = f"; {', '.join(reasons)}" if reasons else ""
        print(
            f"[{status}] {contract['metric']}: {cand_median:.4g} vs ref {ref_median:.4g} "
            f"(delta {rel_delta * 100:+.2f}%, noise floor ±{threshold * 100:.2f}%{reason_suffix})"
        )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
'''


class WaveEngine:
    """Thread- and cross-process-safe DuoDiscover Wave campaign manager persisted under plugin-data."""

    def __init__(self, *, waves_dir: Optional[Path] = None) -> None:
        self._waves_dir = Path(waves_dir) if waves_dir is not None else (get_data_dir() / "waves")
        self._lock = threading.RLock()
        self._local = threading.local()

    @property
    def waves_dir(self) -> Path:
        return self._waves_dir

    def _cdir(self, campaign_id: str) -> Path:
        cid = _validate_id(campaign_id, "campaign_id")
        return self._waves_dir / cid

    def _contract_path(self, campaign_id: str) -> Path:
        return self._cdir(campaign_id) / "contract.json"

    def _state_path(self, campaign_id: str) -> Path:
        return self._cdir(campaign_id) / "state.json"

    def _ledger_path(self, campaign_id: str) -> Path:
        return self._cdir(campaign_id) / "ledger.jsonl"

    def _snapshots_dir(self, campaign_id: str) -> Path:
        return self._cdir(campaign_id) / "snapshots"

    def _cleanroom_dir(self, campaign_id: str) -> Path:
        return self._cdir(campaign_id) / "cleanroom"

    @contextlib.contextmanager
    def _campaign_lock(self, campaign_id: str) -> Iterator[None]:
        """Re-entrant short critical-section lock (thread RLock + cross-process fcntl.flock).

        Safe for nested calls on the same thread (e.g. create_combine_slot -> spawn_slot) because
        only the outermost acquisition opens and flocks the lockfile. Never held across benchmarks.
        """
        cid = _validate_id(campaign_id, "campaign_id")
        held: dict[str, int] = getattr(self._local, "held_locks", None)  # type: ignore[assignment]
        if held is None:
            held = {}
            self._local.held_locks = held
        if held.get(cid, 0) > 0:
            held[cid] += 1
            try:
                yield
            finally:
                held[cid] -= 1
            return

        cdir = self._cdir(cid)
        cdir.mkdir(parents=True, exist_ok=True)
        lock_file = cdir / ".lock"
        with self._lock:
            fh = lock_file.open("a+", encoding="utf-8")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                held[cid] = 1
                yield
            finally:
                held.pop(cid, None)
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                finally:
                    fh.close()

    @contextlib.contextmanager
    def _cleanroom_lock(self, campaign_id: str) -> Iterator[None]:
        """Per-campaign cleanroom execution lock (independent of _campaign_lock so status/UI never block)."""
        cid = _validate_id(campaign_id, "campaign_id")
        cdir = self._cdir(cid)
        cdir.mkdir(parents=True, exist_ok=True)
        lock_file = cdir / ".cleanroom.lock"
        fh = lock_file.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()

    def _load_contract(self, campaign_id: str) -> dict[str, Any]:
        p = self._contract_path(campaign_id)
        if not p.is_file():
            raise WaveError(f"Unknown Wave campaign {campaign_id!r}.")
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WaveError(f"Corrupt contract.json for campaign {campaign_id!r}: {exc}") from exc

    def _load_state(self, campaign_id: str) -> dict[str, Any]:
        p = self._state_path(campaign_id)
        if not p.is_file():
            raise WaveError(f"Missing state for Wave campaign {campaign_id!r}.")
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WaveError(f"Corrupt state.json for campaign {campaign_id!r}: {exc}") from exc

    def _save_state(self, campaign_id: str, state: Mapping[str, Any]) -> None:
        doc = dict(state)
        doc["updated_at"] = _now_iso()
        _atomic_write_json(self._state_path(campaign_id), doc)

    def _read_ledger_lines(self, campaign_id: str) -> tuple[list[dict[str, Any]], list[str]]:
        lp = self._ledger_path(campaign_id)
        if not lp.is_file():
            return [], []
        entries: list[dict[str, Any]] = []
        parse_errors: list[str] = []
        try:
            raw_lines = lp.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            return [], [f"Could not read ledger.jsonl: {exc}"]
        for lineno, raw in enumerate(raw_lines, start=1):
            s = raw.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if not isinstance(obj, dict):
                    parse_errors.append(f"line {lineno}: expected JSON object")
                else:
                    entries.append(obj)
            except json.JSONDecodeError as exc:
                parse_errors.append(f"line {lineno}: corrupt JSON ({exc})")
        return entries, parse_errors

    def _append_ledger_locked(
        self,
        campaign_id: str,
        state: dict[str, Any],
        event: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        lp = self._ledger_path(campaign_id)
        lp.parent.mkdir(parents=True, exist_ok=True)
        entries, parse_errors = self._read_ledger_lines(campaign_id)
        if parse_errors:
            raise WaveError(f"Cannot append to corrupt ledger for {campaign_id!r}: {'; '.join(parse_errors)}")
        prev_hash = str(entries[-1].get("entry_hash") or "") if entries else "0" * 64
        if entries and not prev_hash:
            raise WaveError(f"Corrupt ledger row missing entry_hash in campaign {campaign_id!r}.")
        seq = len(entries) + 1
        body = {
            "seq": seq,
            "ts": _now_iso(),
            "event": event,
            "prev_hash": prev_hash,
            "payload": dict(payload),
        }
        entry_hash = _sha256_text(_canonical_json(body))
        record = {**body, "entry_hash": entry_hash}
        with lp.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(record) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        state["ledger_head_hash"] = entry_hash
        state["ledger_entries"] = seq
        return record

    def _verify_ledger_unlocked(self, campaign_id: str) -> dict[str, Any]:
        contract = self._load_contract(campaign_id)
        entries, parse_errors = self._read_ledger_lines(campaign_id)
        contract_digest = _sha256_text(_canonical_json(contract))
        errors: list[str] = list(parse_errors)
        prev = "0" * 64

        if not entries and not errors:
            errors.append("ledger is empty")

        for idx, rec in enumerate(entries, start=1):
            if rec.get("seq") != idx:
                errors.append(f"seq mismatch at row {idx}: got {rec.get('seq')}")
            if rec.get("prev_hash") != prev:
                errors.append(f"prev_hash mismatch at seq {idx}")
            # Hash ALL top-level keys except entry_hash so rogue injected keys are detected.
            body = {k: v for k, v in rec.items() if k != "entry_hash"}
            expected = _sha256_text(_canonical_json(body))
            if rec.get("entry_hash") != expected:
                errors.append(f"entry_hash tamper detected at seq {idx}")
            if idx == 1:
                if rec.get("event") != "campaign_init":
                    errors.append("row 1 must be campaign_init")
                else:
                    recorded_digest = (rec.get("payload") or {}).get("contract_digest")
                    if recorded_digest != contract_digest:
                        errors.append("contract.json digest does not match campaign_init ledger record")
            prev = str(rec.get("entry_hash") or "")

        # Cross-check against state.json's anchored head & length to catch ledger truncation.
        if self._state_path(campaign_id).is_file():
            try:
                state = self._load_state(campaign_id)
                anchored_head = state.get("ledger_head_hash")
                anchored_len = state.get("ledger_entries")
                if anchored_len is not None and len(entries) != int(anchored_len):
                    errors.append(f"ledger length ({len(entries)}) does not match state anchor ({anchored_len})")
                if anchored_head and prev != anchored_head:
                    errors.append("ledger head_hash does not match state anchor (possible truncation/tamper)")
            except WaveError as exc:
                errors.append(str(exc))

        return {
            "valid": len(errors) == 0 and len(entries) > 0,
            "entries": len(entries),
            "head_hash": prev if entries else "",
            "contract_digest": contract_digest,
            "errors": errors,
        }

    def verify_ledger(self, campaign_id: str) -> dict[str, Any]:
        """Verify SHA-256 hash chain, immutable contract digest, and state head anchor."""
        if not self._contract_path(campaign_id).is_file():
            raise WaveError(f"Unknown Wave campaign {campaign_id!r}.")
        with self._campaign_lock(campaign_id):
            return self._verify_ledger_unlocked(campaign_id)

    # ---- Campaign lifecycle -----------------------------------------------

    def init_campaign(
        self,
        *,
        campaign_id: str,
        repo_path: str,
        metric: str,
        test_cmd: str,
        bench_cmd: str,
        direction: str = "higher_is_better",
        allowlisted_paths: Sequence[str] = (),
        protected_paths: Sequence[str] = (),
        score_regex: str = "",
        score_json_key: str = "",
        baseline_ref: str = "HEAD",
        integrity_mode: str = "development",
        max_true_evals: int = 30,
        max_paid_calls: int = 2,
        min_states_for_fidelity: int = 6,
        tau_min: float = 0.5,
        alpha: float = 0.05,
        min_sep: float = 0.01,
        worktree_base: str = "",
        timeout_seconds: int = 600,
        execution_backend: str = "subagents",
        wireproof_workflow: str = "",
        wireproof_mode: str = "",
        wireproof_bin: str = "wireproof",
        wireproof_lean_bin: str = "",
    ) -> dict[str, Any]:
        cid = _validate_id(campaign_id, "campaign_id")
        if direction not in fidelity.VALID_DIRECTIONS:
            raise WaveError(f"direction must be one of {fidelity.VALID_DIRECTIONS}, got {direction!r}.")
        if integrity_mode not in VALID_INTEGRITY_MODES:
            raise WaveError(f"integrity_mode must be one of {VALID_INTEGRITY_MODES}, got {integrity_mode!r}.")
        if execution_backend not in VALID_EXECUTION_BACKENDS:
            raise WaveError(
                f"execution_backend must be one of {VALID_EXECUTION_BACKENDS}, got {execution_backend!r}."
            )
        wp_workflow = _normalize_rel_path(wireproof_workflow)
        raw_wp_mode = str(wireproof_mode or "").strip().lower()
        if raw_wp_mode and raw_wp_mode not in VALID_WIREPROOF_MODES:
            raise WaveError(f"wireproof_mode must be one of {VALID_WIREPROOF_MODES}, got {wireproof_mode!r}.")
        wp_mode = raw_wp_mode or "off"
        if wp_workflow and not raw_wp_mode:
            # Supplying a workflow without an explicit mode pins the strict live-Lean gate.
            wp_mode = "lean"
        if wp_mode != "off" and not wp_workflow:
            raise WaveError(
                f"wireproof_mode {wp_mode!r} requires a repo-relative wireproof_workflow "
                "(pass wireproof_workflow='<path>', e.g. '.wave-proof/workflow.toml')."
            )
        if wp_workflow:
            wf_path = Path(wp_workflow)
            if wf_path.is_absolute():
                raise WaveError(
                    f"wireproof_workflow must be a repo-relative path, got absolute path {wireproof_workflow!r}."
                )
            if ".." in wf_path.parts:
                raise WaveError(
                    f"wireproof_workflow must not contain '..' segments, got {wireproof_workflow!r}."
                )
        wp_bin = str(wireproof_bin or "").strip() or "wireproof"
        wp_lean_bin = str(wireproof_lean_bin or "").strip()
        if not str(metric or "").strip():
            raise WaveError("metric name is required.")
        if not str(test_cmd or "").strip() or not str(bench_cmd or "").strip():
            raise WaveError("Both test_cmd and bench_cmd are required.")

        allow = sorted({str(p).strip() for p in allowlisted_paths if isinstance(p, str) and p.strip()})
        if not allow:
            raise WaveError(
                "allowlisted_paths must be non-empty (fail-closed trust boundary, e.g. ['src/**'])."
            )

        tau_f = float(tau_min)
        alpha_f = float(alpha)
        sep_f = float(min_sep)
        if not (math.isfinite(tau_f) and 0.0 < tau_f <= 1.0):
            raise WaveError(f"tau_min must be in (0, 1], got {tau_min!r}.")
        if not (math.isfinite(alpha_f) and 0.0 < alpha_f <= 0.5):
            raise WaveError(f"alpha must be in (0, 0.5], got {alpha!r}.")
        if not (math.isfinite(sep_f) and 0.0 < sep_f < 1.0):
            raise WaveError(f"min_sep must be in (0, 1), got {min_sep!r}.")

        repo = Path(os.path.realpath(os.path.expanduser(str(repo_path))))
        if not repo.is_dir() or not (repo / ".git").exists():
            raise WaveError(f"repo_path must be a git repository: {repo}")
        if wp_workflow:
            wf_candidate = Path(os.path.realpath(str(repo / wp_workflow)))
            try:
                inside_repo = os.path.commonpath([str(wf_candidate), str(repo)]) == str(repo)
            except ValueError:
                inside_repo = False
            if not inside_repo:
                raise WaveError(
                    f"wireproof_workflow {wireproof_workflow!r} resolves outside the repository."
                )
        baseline_commit = cleanroom.resolve_commit(repo, baseline_ref)

        with self._campaign_lock(cid):
            if self._contract_path(cid).exists():
                raise WaveError(f"Campaign {cid!r} already exists.")

            # Note: .wave-scratch/** is intentionally writable by workers for local yardstick scripts
            # and excluded from candidate diffs by cleanroom.extract_validated_diff.
            default_prot = [".wave-gate/**", "**/ledger.jsonl"]
            merged_prot = sorted(
                {
                    *default_prot,
                    *(str(p).strip() for p in protected_paths if str(p).strip()),
                    *_wireproof_protected_paths(wp_workflow),
                }
            )

            wt_base = (
                os.path.realpath(os.path.expanduser(worktree_base))
                if str(worktree_base or "").strip()
                else str(Path.home() / "worktrees" / repo.name)
            )

            contract = {
                "version": 1,
                "campaign_id": cid,
                "created_at": _now_iso(),
                "repo_path": str(repo),
                "repo_name": repo.name,
                "baseline_ref": baseline_ref,
                "baseline_commit": baseline_commit,
                "metric": str(metric).strip(),
                "direction": direction,
                "test_cmd": str(test_cmd).strip(),
                "bench_cmd": str(bench_cmd).strip(),
                "score_regex": str(score_regex or ""),
                "score_json_key": str(score_json_key or ""),
                "allowlisted_paths": allow,
                "protected_paths": merged_prot,
                "integrity_mode": integrity_mode,
                "max_true_evals": max(1, int(max_true_evals)),
                "max_paid_calls": max(0, int(max_paid_calls)),
                "min_states_for_fidelity": max(3, int(min_states_for_fidelity)),
                "tau_min": tau_f,
                "alpha": alpha_f,
                "min_sep": sep_f,
                "worktree_base": wt_base,
                "timeout_seconds": max(10, int(timeout_seconds)),
                "execution_backend": execution_backend,
                "wireproof_workflow": wp_workflow,
                "wireproof_mode": wp_mode,
                "wireproof_bin": wp_bin,
                "wireproof_lean_bin": wp_lean_bin,
            }
            _atomic_write_json(self._contract_path(cid), contract)
            contract_digest = _sha256_text(_canonical_json(contract))

            state: dict[str, Any] = {
                "campaign_id": cid,
                "status": "initialized",
                "current_wave": 0,
                "true_evals_used": 0,
                "baseline": None,
                "noise": fidelity.NoiseEstimate(
                    measured=False,
                    sigma_sample=0.0,
                    sigma_ucb=0.0,
                    effective_sep=sep_f,
                    min_sep=sep_f,
                    dof=0,
                    repeated_snapshots=0,
                ).to_dict(),
                "best": None,
                "slots": {},
                "yardsticks": {},
                "evals_by_hash": {},  # source_hash -> list[float] passing raw true scores
                "failed_hashes": [],  # source_hashes that failed canonical test_cmd (true correctness)
                "snapshots": {},      # eval_id -> summary metadata
                "waves": [],
                "victory_audit": None,
                "ledger_head_hash": "",
                "ledger_entries": 0,
                "updated_at": _now_iso(),
            }
            self._append_ledger_locked(
                cid,
                state,
                "campaign_init",
                {"contract_digest": contract_digest, "baseline_commit": baseline_commit, "metric": contract["metric"]},
            )
            self._save_state(cid, state)
            return {"campaign_id": cid, "contract": contract, "contract_digest": contract_digest, "state": state}

    def run_baseline(self, campaign_id: str, *, repeats: int = 3) -> dict[str, Any]:
        """Measure untouched baseline commit k >= 2 times in cleanroom to seed noise floor sigma_hat."""
        k = max(2, int(repeats))
        with self._cleanroom_lock(campaign_id):
            with self._campaign_lock(campaign_id):
                contract = self._load_contract(campaign_id)
                state = self._load_state(campaign_id)
                if state.get("baseline") is not None:
                    raise WaveError(f"Baseline already measured for campaign {campaign_id!r}; start a new campaign to re-baseline.")
                if state["true_evals_used"] + k > contract["max_true_evals"]:
                    raise WaveError(
                        f"Baseline repeats ({k}) would exceed max_true_evals ({contract['max_true_evals']})."
                    )
                repo = Path(contract["repo_path"])
                cr_dir = cleanroom.ensure_cleanroom_worktree(repo, self._cleanroom_dir(campaign_id), contract["baseline_commit"])
                src_hash = cleanroom.compute_source_hash(cr_dir, contract["allowlisted_paths"])

            # Execute canonical baseline under cleanroom lock ONLY (campaign lock released so status/UI never block).
            res = cleanroom.run_canonical_evaluation(
                cr_dir,
                test_cmd=contract["test_cmd"],
                bench_cmd=contract["bench_cmd"],
                score_regex=contract["score_regex"],
                score_json_key=contract["score_json_key"],
                repeats=k,
                timeout=contract["timeout_seconds"],
                **_wireproof_kwargs(contract),
            )

            with self._campaign_lock(campaign_id):
                state = self._load_state(campaign_id)
                state["true_evals_used"] += k
                if not res["passed"]:
                    state["status"] = "baseline_failed"
                    self._append_ledger_locked(
                        campaign_id,
                        state,
                        "baseline_failed",
                        {
                            "source_hash": src_hash,
                            "error": res["error"],
                            "wireproof": _wireproof_summary(res.get("wireproof")),
                        },
                    )
                    self._save_state(campaign_id, state)
                    raise WaveError(f"Baseline evaluation failed: {res['error']}")

                scores = res["scores"]
                state["evals_by_hash"].setdefault(src_hash, []).extend(scores)
                noise = fidelity.estimate_noise_floor(
                    state["evals_by_hash"], direction=contract["direction"], min_sep=contract["min_sep"]
                )
                raw_summary = fidelity.student_t_summary(scores)
                util_summary = fidelity.utility_lcb(scores, contract["direction"])
                eval_cost = round(res["bench_seconds"] / k + res["test_seconds"], 4)

                baseline_info = {
                    "source_hash": src_hash,
                    "commit": contract["baseline_commit"],
                    "scores": scores,
                    "median": raw_summary.median,
                    "mean": raw_summary.mean,
                    "std": raw_summary.std,
                    "utility_lcb": util_summary.lcb,
                    "utility_ucb": util_summary.ucb,
                    "c_f_seconds": max(eval_cost, 1e-4),
                    "wireproof": _wireproof_summary(res.get("wireproof")),
                    "measured_at": _now_iso(),
                }
                state["baseline"] = baseline_info
                state["noise"] = noise.to_dict()
                state["status"] = "running"
                state["current_wave"] = max(1, int(state["current_wave"]))
                self._append_ledger_locked(
                    campaign_id,
                    state,
                    "baseline_measured",
                    {
                        "source_hash": src_hash,
                        "scores": scores,
                        "median": baseline_info["median"],
                        "utility_lcb": baseline_info["utility_lcb"],
                        "c_f_seconds": baseline_info["c_f_seconds"],
                        "noise": state["noise"],
                        "wireproof": baseline_info["wireproof"],
                    },
                )
                self._save_state(campaign_id, state)
                return {"campaign_id": campaign_id, "baseline": baseline_info, "noise": state["noise"]}

    def _read_verified_snapshot_patch(
        self, campaign_id: str, contract: Mapping[str, Any], state: Mapping[str, Any], eval_id: str
    ) -> str:
        snap = (state.get("snapshots") or {}).get(eval_id)
        if not snap:
            raise WaveError(f"Unknown eval_id {eval_id!r} in campaign {campaign_id!r}.")
        patch_path = self._snapshots_dir(campaign_id) / f"{eval_id}.patch"
        if not patch_path.is_file():
            raise WaveError(f"Snapshot patch file missing for {eval_id!r}: {patch_path}")
        patch_text = patch_path.read_text(encoding="utf-8")
        expected_sha = str(snap.get("patch_sha256") or "").strip()
        if not expected_sha:
            raise WaveError(f"Snapshot {eval_id!r} is missing required patch_sha256 digest (fail-closed).")
        if _sha256_text(patch_text) != expected_sha:
            raise WaveError(f"Snapshot patch tamper detected for {eval_id!r} (SHA-256 mismatch).")
        cleanroom.validate_patch_integrity(
            patch_text,
            allowlisted_paths=contract["allowlisted_paths"],
            protected_paths=contract["protected_paths"],
        )
        return patch_text

    def spawn_slot(
        self,
        campaign_id: str,
        *,
        slot_name: str,
        role: str = "worker",
        seed_from_best: bool = False,
        session_id: str = "",
    ) -> dict[str, Any]:
        """Provision an isolated worktree and register a path-jailed session policy in FlexStore."""
        sname = _validate_id(slot_name, "slot_name")
        with self._campaign_lock(campaign_id):
            contract = self._load_contract(campaign_id)
            state = self._load_state(campaign_id)
            if state["status"] == "verified":
                raise WaveError(f"Campaign {campaign_id!r} is already verified; start a new campaign for further edits.")
            if not state.get("baseline"):
                raise WaveError(f"Run baseline first for campaign {campaign_id!r} before spawning slots.")
            if sname in state["slots"]:
                raise WaveError(f"Slot {sname!r} already exists in campaign {campaign_id!r}.")

            seed_patch = ""
            seeded_eval_id = ""
            if seed_from_best:
                if not state.get("best"):
                    raise WaveError(f"seed_from_best=True requested, but campaign {campaign_id!r} has no verified best yet.")
                seeded_eval_id = state["best"]["eval_id"]
                seed_patch = self._read_verified_snapshot_patch(campaign_id, contract, state, seeded_eval_id)

            repo = Path(contract["repo_path"])
            wt_dir = Path(contract["worktree_base"]) / f"wave-{campaign_id}-{sname}"
            branch = f"wave/{campaign_id}/{sname}"
            cleanroom.create_slot_worktree(repo, wt_dir, branch, contract["baseline_commit"])
            if seed_patch:
                cleanroom.apply_patch(wt_dir, seed_patch)

            policy_name = _slot_policy_name(campaign_id, sname)
            store = get_store()
            policy_spec = {
                "description": f"DuoDiscover Wave jailed {role} policy for campaign {campaign_id} slot {sname}",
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
                "deny_tools": ["flex_delegation", "flex_wave", "delegate_task", "execute_code"],
                "writable_roots": [str(wt_dir)],
                "workdir_roots": [str(wt_dir)],
                "deny_write_paths": list(contract["protected_paths"]),
                "allow_nesting": False,
                "free_only_nesting": True,
                "tags": {
                    "campaign": campaign_id,
                    "wave": str(state["current_wave"]),
                    "slot": sname,
                    "role": role,
                },
            }
            store.define_policy(policy_name, policy_spec, scope="session", session_id=session_id)

            slot_info = {
                "slot": sname,
                "role": role,
                "wave": state["current_wave"],
                "worktree": str(wt_dir),
                "branch": branch,
                "policy": policy_name,
                "policy_session_id": session_id,
                "status": "active",
                "seeded_from": seeded_eval_id or "baseline",
                "created_at": _now_iso(),
            }
            state["slots"][sname] = slot_info
            self._append_ledger_locked(campaign_id, state, "slot_spawned", slot_info)
            self._save_state(campaign_id, state)
            return slot_info

    def _validate_yardstick_script_path(self, contract: Mapping[str, Any], state: Mapping[str, Any], raw_path: str) -> str:
        if not raw_path:
            return ""
        sp = Path(os.path.realpath(os.path.expanduser(raw_path)))
        if not sp.is_file():
            raise WaveError(f"yardstick script_path does not exist: {raw_path!r}")
        allowed_roots = [Path(contract["repo_path"])] + [
            Path(sl["worktree"]) for sl in (state.get("slots") or {}).values() if sl.get("worktree")
        ]
        if not any(_is_within_dir(sp, r) for r in allowed_roots):
            raise WaveError(
                f"yardstick script_path {raw_path!r} must reside inside the campaign repository or an active slot worktree."
            )
        return str(sp)

    def register_yardstick(
        self,
        campaign_id: str,
        *,
        name: str,
        slot: str,
        target: str,
        command: str,
        kind: str = "reduced_input",
        amdahl_weight: float = 0.0,
        c_g_seconds: float = 0.0,
        yardstick_direction: str = "",
        script_path: str = "",
    ) -> dict[str, Any]:
        yname = _validate_id(name, "yardstick name")
        if kind not in VALID_YARDSTICK_KINDS:
            raise WaveError(f"yardstick kind must be one of {VALID_YARDSTICK_KINDS}, got {kind!r}.")
        cmd_clean = str(command or "").strip()
        raw_script = str(script_path or "").strip()
        if not cmd_clean and not raw_script:
            raise WaveError("register_yardstick requires a non-empty command or script_path.")

        with self._campaign_lock(campaign_id):
            contract = self._load_contract(campaign_id)
            state = self._load_state(campaign_id)
            if slot and slot not in state["slots"]:
                raise WaveError(f"Unknown slot {slot!r} in campaign {campaign_id!r}.")
            ydir = yardstick_direction or contract["direction"]
            if ydir not in fidelity.VALID_DIRECTIONS:
                raise WaveError(f"yardstick_direction must be one of {fidelity.VALID_DIRECTIONS}.")
            validated_script = self._validate_yardstick_script_path(contract, state, raw_script)

            c_f = float((state.get("baseline") or {}).get("c_f_seconds") or 0.0)
            c_g = max(0.0, float(c_g_seconds))
            ratio = round(c_f / c_g, 2) if (c_f > 0.0 and c_g > 0.0) else None
            w_t = max(0.0, min(1.0, float(amdahl_weight)))
            amdahl_cap = round(1.0 / (1.0 - w_t), 3) if w_t < 0.999 else None

            existing = state["yardsticks"].get(yname)
            same_def = (
                existing is not None
                and existing.get("command") == cmd_clean
                and existing.get("script_path") == validated_script
                and existing.get("target") == str(target or "").strip()
                and existing.get("direction") == ydir
            )
            # Reset prior scores when rebuilding/redefining a yardstick so stale scores can't validate a new script.
            scores_by_hash = dict(existing.get("scores_by_hash") or {}) if (existing and same_def) else {}

            entry = {
                "name": yname,
                "slot": slot,
                "target": str(target or "").strip(),
                "kind": kind,
                "command": cmd_clean,
                "script_path": validated_script,
                "direction": ydir,
                "amdahl_weight": w_t,
                "amdahl_ceiling": amdahl_cap,
                "c_g_seconds": c_g,
                "speedup_ratio_r": ratio,
                "status": "untested",
                "fidelity": None,
                "scores_by_hash": scores_by_hash,
                "registered_at": _now_iso(),
            }
            state["yardsticks"][yname] = entry
            transitions = self._recompute_all_yardsticks_locked(contract, state)
            self._append_ledger_locked(
                campaign_id,
                state,
                "yardstick_registered",
                {
                    "name": yname,
                    "slot": slot,
                    "target": entry["target"],
                    "kind": kind,
                    "command": cmd_clean,
                    "script_path": validated_script,
                    "direction": ydir,
                    "amdahl_weight": w_t,
                    "c_g_seconds": c_g,
                    "speedup_ratio_r": ratio,
                },
            )
            for tr in transitions:
                self._append_ledger_locked(campaign_id, state, "fidelity_transition", tr)
            self._save_state(campaign_id, state)
            return copy.deepcopy(state["yardsticks"][yname])

    def record_yardstick_score(
        self,
        campaign_id: str,
        *,
        yardstick: str,
        score: float,
        passed: bool = True,
        slot: str = "",
        source_hash: str = "",
    ) -> dict[str, Any]:
        """Record a local yardstick score for a candidate state and recompute fidelity."""
        score_f = float(score)
        if not math.isfinite(score_f):
            raise WaveError(f"Yardstick score must be finite, got {score!r}.")
        with self._campaign_lock(campaign_id):
            contract = self._load_contract(campaign_id)
            state = self._load_state(campaign_id)
            if yardstick not in state["yardsticks"]:
                raise WaveError(f"Unknown yardstick {yardstick!r} in campaign {campaign_id!r}.")
            ys = state["yardsticks"][yardstick]

            shash = str(source_hash or "").strip()
            if not shash:
                use_slot = slot or ys.get("slot") or ""
                if not use_slot or use_slot not in state["slots"]:
                    raise WaveError("Provide either source_hash or a valid slot name to compute source_hash.")
                wt_dir = Path(state["slots"][use_slot]["worktree"])
                shash = cleanroom.compute_source_hash(wt_dir, contract["allowlisted_paths"])

            ys.setdefault("scores_by_hash", {}).setdefault(shash, []).append(
                {"score": score_f, "passed": bool(passed), "ts": _now_iso()}
            )
            transitions = self._recompute_all_yardsticks_locked(contract, state)
            self._append_ledger_locked(
                campaign_id,
                state,
                "yardstick_score_recorded",
                {"yardstick": yardstick, "source_hash": shash, "score": score_f, "passed": bool(passed)},
            )
            for tr in transitions:
                self._append_ledger_locked(campaign_id, state, "fidelity_transition", tr)
            self._save_state(campaign_id, state)
            return {
                "yardstick": yardstick,
                "source_hash": shash,
                "score": score_f,
                "passed": bool(passed),
                "status": ys["status"],
                "fidelity": ys["fidelity"],
            }

    def _recompute_all_yardsticks_locked(self, contract: Mapping[str, Any], state: dict[str, Any]) -> list[dict[str, Any]]:
        noise = fidelity.estimate_noise_floor(
            state["evals_by_hash"], direction=contract["direction"], min_sep=contract["min_sep"]
        )
        state["noise"] = noise.to_dict()
        failed_set = set(state.get("failed_hashes") or ())
        transitions: list[dict[str, Any]] = []

        for yname, ys in state["yardsticks"].items():
            prev_status = ys.get("status", "untested")
            paired: list[tuple[str, float, float]] = []
            correctness_mismatch = False
            for shash, records in (ys.get("scores_by_hash") or {}).items():
                passing_ys = [float(r["score"]) for r in records if r.get("passed", True)]
                if not passing_ys:
                    continue
                if shash in failed_set:
                    correctness_mismatch = True
                    break
                true_scores = state["evals_by_hash"].get(shash)
                if true_scores:
                    paired.append((shash, float(statistics.median(passing_ys)), float(statistics.median(true_scores))))

            res = fidelity.kendall_fidelity_test(
                paired,
                noise,
                direction=contract["direction"],
                yardstick_direction=ys.get("direction", contract["direction"]),
                min_states=int(contract["min_states_for_fidelity"]),
                tau_min=float(contract["tau_min"]),
                alpha=float(contract["alpha"]),
                correctness_mismatch=correctness_mismatch,
            )
            ys["status"] = res.status
            ys["fidelity"] = res.to_dict()
            if res.status != prev_status:
                transitions.append({"yardstick": yname, "from": prev_status, "to": res.status, "fidelity": ys["fidelity"]})
        return transitions

    def evaluate_slot(
        self,
        campaign_id: str,
        *,
        slot: str,
        yardstick: str = "",
        yardstick_score: Optional[float] = None,
        yardstick_passed: bool = True,
        repeats: int = 1,
        note: str = "",
    ) -> dict[str, Any]:
        """Run clean-room true evaluation on a slot's allowlisted diff, update ledger, fidelity, and best snapshot."""
        k = max(1, int(repeats))
        if yardstick_score is not None and not math.isfinite(float(yardstick_score)):
            raise WaveError(f"yardstick_score must be finite, got {yardstick_score!r}.")

        with self._cleanroom_lock(campaign_id):
            with self._campaign_lock(campaign_id):
                contract = self._load_contract(campaign_id)
                state = self._load_state(campaign_id)
                if state["status"] == "verified":
                    raise WaveError(f"Campaign {campaign_id!r} is already verified; start a new campaign for further edits.")
                if not state.get("baseline"):
                    raise WaveError(f"Run baseline first for campaign {campaign_id!r} before evaluating slots.")
                if slot not in state["slots"]:
                    raise WaveError(f"Unknown slot {slot!r} in campaign {campaign_id!r}.")
                if state["true_evals_used"] + k > contract["max_true_evals"]:
                    raise WaveError(
                        f"Evaluation budget exhausted ({state['true_evals_used']}/{contract['max_true_evals']} true evals used)."
                    )
                if yardstick and yardstick not in state["yardsticks"]:
                    raise WaveError(f"Unknown yardstick {yardstick!r}.")
                if yardstick and state["yardsticks"][yardstick].get("status") == "invalidated":
                    raise WaveError(
                        f"Yardstick {yardstick!r} is invalidated (rank drift or correctness mismatch). "
                        "Rebuild the yardstick or switch target before spending true evaluations under it."
                    )

                slot_info = state["slots"][slot]
                wt_dir = Path(slot_info["worktree"])
                patch_text, touched_files, gaming_warnings = cleanroom.extract_validated_diff(
                    wt_dir,
                    contract["baseline_commit"],
                    allowlisted_paths=contract["allowlisted_paths"],
                    protected_paths=contract["protected_paths"],
                )
                patch_digest = _sha256_text(patch_text)

                repo = Path(contract["repo_path"])
                cr_dir = cleanroom.ensure_cleanroom_worktree(repo, self._cleanroom_dir(campaign_id), contract["baseline_commit"])
                cleanroom.apply_patch(cr_dir, patch_text)
                src_hash = cleanroom.compute_source_hash(cr_dir, contract["allowlisted_paths"])

            # Run canonical evaluation under cleanroom lock ONLY (campaign lock released so status/UI stay responsive).
            res = cleanroom.run_canonical_evaluation(
                cr_dir,
                test_cmd=contract["test_cmd"],
                bench_cmd=contract["bench_cmd"],
                score_regex=contract["score_regex"],
                score_json_key=contract["score_json_key"],
                repeats=k,
                timeout=contract["timeout_seconds"],
                **_wireproof_kwargs(contract),
            )

            with self._campaign_lock(campaign_id):
                state = self._load_state(campaign_id)
                if yardstick and yardstick_score is not None and yardstick in state["yardsticks"]:
                    state["yardsticks"][yardstick].setdefault("scores_by_hash", {}).setdefault(src_hash, []).append(
                        {"score": float(yardstick_score), "passed": bool(yardstick_passed), "ts": _now_iso()}
                    )

                state["true_evals_used"] += k
                eval_num = len(state["snapshots"]) + 1
                while f"eval-{eval_num:04d}" in state["snapshots"]:
                    eval_num += 1
                eval_id = f"eval-{eval_num:04d}"

                snap_dir = self._snapshots_dir(campaign_id)
                snap_dir.mkdir(parents=True, exist_ok=True)
                (snap_dir / f"{eval_id}.patch").write_text(patch_text, encoding="utf-8")

                promoted = False
                promotion_reason = ""
                median_score: Optional[float] = None
                speedup_vs_base: Optional[float] = None
                rel_gain_vs_base: Optional[float] = None
                transitions: list[dict[str, Any]] = []

                if not res["passed"]:
                    # Only genuine correctness failures (test_cmd rc != 0) poison failed_hashes.
                    if res.get("test_failed") and src_hash not in state["failed_hashes"]:
                        state["failed_hashes"].append(src_hash)
                    promotion_reason = f"failed_canonical_eval: {res['error']}"
                    transitions = self._recompute_all_yardsticks_locked(contract, state)
                else:
                    state["evals_by_hash"].setdefault(src_hash, []).extend(res["scores"])
                    all_scores_for_hash = state["evals_by_hash"][src_hash]
                    raw_sum = fidelity.student_t_summary(all_scores_for_hash)
                    util_sum = fidelity.utility_lcb(all_scores_for_hash, contract["direction"])
                    median_score = raw_sum.median
                    base_med = float(state["baseline"]["median"])
                    speedup_vs_base = round(fidelity.speedup_factor(base_med, median_score, contract["direction"]), 6)
                    rel_gain_vs_base = round(fidelity.relative_gain(base_med, median_score, contract["direction"]), 6)

                    transitions = self._recompute_all_yardsticks_locked(contract, state)
                    eff_sep = float(state["noise"]["effective_sep"])

                    ref_obj = state.get("best") or state["baseline"]
                    ref_median = float(ref_obj["median"])
                    ref_lcb = float(ref_obj["utility_lcb"])
                    rel_vs_ref = fidelity.relative_gain(ref_median, median_score, contract["direction"])
                    clears_lcb = (util_sum.count < 2) or (util_sum.lcb > ref_lcb)

                    if contract["integrity_mode"] == "strict" and gaming_warnings:
                        promotion_reason = f"blocked_by_anti_gaming_warnings: {[w['kind'] for w in gaming_warnings]}"
                    elif rel_vs_ref > eff_sep and clears_lcb:
                        promoted = True
                        promotion_reason = f"cleared_noise_floor (+{rel_vs_ref * 100:.2f}% > {eff_sep * 100:.2f}%)"
                        state["best"] = {
                            "eval_id": eval_id,
                            "slot": slot,
                            "wave": state["current_wave"],
                            "source_hash": src_hash,
                            "patch_sha256": patch_digest,
                            "median": median_score,
                            "utility_lcb": util_sum.lcb,
                            "speedup_vs_baseline": speedup_vs_base,
                            "relative_gain_vs_baseline": rel_gain_vs_base,
                            "touched_files": touched_files,
                            "wireproof": _wireproof_summary(res.get("wireproof")),
                            "promoted_at": _now_iso(),
                        }
                    elif rel_vs_ref > eff_sep and not clears_lcb:
                        promotion_reason = f"lcb_below_reference ({util_sum.lcb:.4g} <= {ref_lcb:.4g})"
                    else:
                        promotion_reason = f"within_noise_or_no_gain ({rel_vs_ref * 100:+.2f}% vs floor {eff_sep * 100:.2f}%)"

                snap_meta = {
                    "eval_id": eval_id,
                    "slot": slot,
                    "wave": state["current_wave"],
                    "source_hash": src_hash,
                    "patch_sha256": patch_digest,
                    "yardstick": yardstick,
                    "yardstick_score": float(yardstick_score) if yardstick_score is not None else None,
                    "yardstick_passed": bool(yardstick_passed) if yardstick_score is not None else None,
                    "passed": res["passed"],
                    "test_failed": bool(res.get("test_failed", False)),
                    "timed_out": bool(res.get("timed_out", False)),
                    "scores": res["scores"],
                    "median": median_score,
                    "speedup_vs_baseline": speedup_vs_base,
                    "relative_gain_vs_baseline": rel_gain_vs_base,
                    "touched_files": touched_files,
                    "gaming_warnings": gaming_warnings,
                    "wireproof": _wireproof_summary(res.get("wireproof")),
                    "wireproof_seconds": float(res.get("wireproof_seconds") or 0.0),
                    "wireproof_failed": bool(res.get("wireproof_failed", False)),
                    "promoted": promoted,
                    "promotion_reason": promotion_reason,
                    "total_seconds": res["total_seconds"],
                    "error": res["error"],
                    "note": note,
                    "ts": _now_iso(),
                }
                state["snapshots"][eval_id] = snap_meta
                self._append_ledger_locked(campaign_id, state, "cleanroom_eval", snap_meta)
                for tr in transitions:
                    self._append_ledger_locked(campaign_id, state, "fidelity_transition", tr)
                self._save_state(campaign_id, state)

                return {
                    "evaluation": snap_meta,
                    "noise": state["noise"],
                    "best": state["best"],
                    "fidelity_transitions": transitions,
                    "budget": {"used": state["true_evals_used"], "max": contract["max_true_evals"]},
                }

    def transfer_best(self, campaign_id: str, *, target_slot: str) -> dict[str, Any]:
        """Cross-seed the current verified best patch onto an existing active slot worktree."""
        with self._campaign_lock(campaign_id):
            contract = self._load_contract(campaign_id)
            state = self._load_state(campaign_id)
            if not state.get("best"):
                raise WaveError(f"No verified best solution to transfer yet in campaign {campaign_id!r}.")
            if target_slot not in state["slots"]:
                raise WaveError(f"Unknown slot {target_slot!r}.")
            best_id = state["best"]["eval_id"]
            patch_text = self._read_verified_snapshot_patch(campaign_id, contract, state, best_id)

            wt_dir = Path(state["slots"][target_slot]["worktree"])
            cleanroom.git(wt_dir, "reset", "--hard", contract["baseline_commit"])
            cleanroom.git(wt_dir, "clean", "-fdx", "-e", ".wave-scratch", "-e", ".wave-yardstick*")
            cleanroom.apply_patch(wt_dir, patch_text)
            state["slots"][target_slot]["seeded_from"] = best_id
            self._append_ledger_locked(campaign_id, state, "transfer", {"target_slot": target_slot, "eval_id": best_id})
            self._save_state(campaign_id, state)
            return {"target_slot": target_slot, "seeded_from": best_id, "worktree": str(wt_dir)}

    def create_combine_slot(
        self,
        campaign_id: str,
        *,
        slot_name: str,
        eval_ids: Sequence[str],
        session_id: str = "",
    ) -> dict[str, Any]:
        """Create a combiner slot worktree and apply/stage multiple passing snapshot patches for reconciliation."""
        eids = [str(e).strip() for e in eval_ids if str(e).strip()]
        if len(eids) < 2:
            raise WaveError("combine requires at least 2 eval_ids.")
        with self._campaign_lock(campaign_id):
            contract = self._load_contract(campaign_id)
            state = self._load_state(campaign_id)
            patches: dict[str, str] = {}
            for eid in eids:
                snap = state["snapshots"].get(eid)
                if not snap:
                    raise WaveError(f"Unknown eval_id {eid!r} in campaign {campaign_id!r}.")
                if not snap.get("passed"):
                    raise WaveError(f"Cannot combine failed snapshot {eid!r}.")
                patches[eid] = self._read_verified_snapshot_patch(campaign_id, contract, state, eid)

            slot_info = self.spawn_slot(
                campaign_id, slot_name=slot_name, role="combiner", seed_from_best=False, session_id=session_id
            )
            wt_dir = Path(slot_info["worktree"])
            combine_scratch = wt_dir / ".wave-scratch" / "combine"
            combine_scratch.mkdir(parents=True, exist_ok=True)
            applied: list[str] = []
            conflicts: list[dict[str, str]] = []
            for eid in eids:
                ptext = patches[eid]
                (combine_scratch / f"{eid}.patch").write_text(ptext, encoding="utf-8")
                try:
                    cleanroom.apply_patch(wt_dir, ptext)
                    applied.append(eid)
                except cleanroom.CleanRoomError as exc:
                    conflicts.append({"eval_id": eid, "error": str(exc)})
            state = self._load_state(campaign_id)
            self._append_ledger_locked(
                campaign_id,
                state,
                "combine_prepared",
                {"slot": slot_name, "eval_ids": eids, "applied": applied, "conflicts": conflicts},
            )
            self._save_state(campaign_id, state)
            return {
                "slot": slot_info,
                "eval_ids": eids,
                "applied_cleanly": applied,
                "conflicts": conflicts,
                "patches_dir": str(combine_scratch),
            }

    def advance_wave(
        self,
        campaign_id: str,
        *,
        summary: str = "",
        retire_slots: Sequence[str] = (),
        session_id: str = "",
    ) -> dict[str, Any]:
        """Record wave summary, optionally retire stalled/finished slots, and advance wave counter."""
        with self._campaign_lock(campaign_id):
            state = self._load_state(campaign_id)
            store = get_store()
            retired: list[str] = []
            for sname in retire_slots:
                if sname not in state["slots"]:
                    raise WaveError(f"Cannot retire unknown slot {sname!r} in campaign {campaign_id!r}.")
                state["slots"][sname]["status"] = "retired"
                pol = state["slots"][sname].get("policy")
                pol_sid = state["slots"][sname].get("policy_session_id", session_id)
                if pol:
                    store.delete_policy(pol, scope="session", session_id=pol_sid)
                    if session_id != pol_sid:
                        store.delete_policy(pol, scope="session", session_id=session_id)
                retired.append(sname)
            wave_rec = {
                "wave": state["current_wave"],
                "summary": str(summary or "").strip(),
                "retired_slots": retired,
                "best_eval_id": (state.get("best") or {}).get("eval_id", ""),
                "best_speedup": (state.get("best") or {}).get("speedup_vs_baseline"),
                "ended_at": _now_iso(),
            }
            state["waves"].append(wave_rec)
            state["current_wave"] = int(state["current_wave"]) + 1
            self._append_ledger_locked(campaign_id, state, "wave_advanced", wave_rec)
            self._save_state(campaign_id, state)
            return {"campaign_id": campaign_id, "wave_record": wave_rec, "next_wave": state["current_wave"]}

    def verify_victory(
        self,
        campaign_id: str,
        *,
        repeats: int = 3,
        auditor_notes: str = "",
    ) -> dict[str, Any]:
        """Independent Victory Audit: verify ledger chain & patch digest, re-run cleanroom k>=3 times, confirm LCB & noise floor."""
        k = max(3, int(repeats))
        with self._cleanroom_lock(campaign_id):
            with self._campaign_lock(campaign_id):
                contract = self._load_contract(campaign_id)
                state = self._load_state(campaign_id)
                ledger_check = self._verify_ledger_unlocked(campaign_id)
                if not ledger_check["valid"]:
                    audit = {
                        "verdict": "rejected",
                        "reason": "ledger_integrity_failed",
                        "ledger_check": ledger_check,
                        "auditor_notes": auditor_notes,
                        "ts": _now_iso(),
                    }
                    state["status"] = "rejected"
                    state["victory_audit"] = audit
                    self._save_state(campaign_id, state)
                    return audit

                if not state.get("baseline") or not state.get("best"):
                    audit = {
                        "verdict": "rejected",
                        "reason": "no_verified_best_solution",
                        "ledger_check": ledger_check,
                        "auditor_notes": auditor_notes,
                        "ts": _now_iso(),
                    }
                    state["status"] = "rejected"
                    state["victory_audit"] = audit
                    self._append_ledger_locked(campaign_id, state, "victory_rejected", audit)
                    self._save_state(campaign_id, state)
                    return audit

                if state["true_evals_used"] + k > contract["max_true_evals"]:
                    raise WaveError(
                        f"Victory Audit ({k} repeats) would exceed max_true_evals "
                        f"({state['true_evals_used']}/{contract['max_true_evals']})."
                    )

                best = copy.deepcopy(state["best"])
                try:
                    patch_text = self._read_verified_snapshot_patch(campaign_id, contract, state, best["eval_id"])
                except WaveError as exc:
                    audit = {
                        "verdict": "rejected",
                        "reason": f"patch_integrity_failed: {exc}",
                        "ledger_check": ledger_check,
                        "auditor_notes": auditor_notes,
                        "ts": _now_iso(),
                    }
                    state["status"] = "rejected"
                    state["victory_audit"] = audit
                    self._append_ledger_locked(campaign_id, state, "victory_rejected", audit)
                    self._save_state(campaign_id, state)
                    return audit

                gaming_warnings = cleanroom.audit_diff_for_gaming(patch_text)
                repo = Path(contract["repo_path"])
                cr_dir = cleanroom.ensure_cleanroom_worktree(repo, self._cleanroom_dir(campaign_id), contract["baseline_commit"])
                cleanroom.apply_patch(cr_dir, patch_text)

            # Execute from-scratch verification under cleanroom lock ONLY (campaign lock released).
            res = cleanroom.run_canonical_evaluation(
                cr_dir,
                test_cmd=contract["test_cmd"],
                bench_cmd=contract["bench_cmd"],
                score_regex=contract["score_regex"],
                score_json_key=contract["score_json_key"],
                repeats=k,
                timeout=contract["timeout_seconds"],
                **_wireproof_kwargs(contract),
            )

            with self._campaign_lock(campaign_id):
                state = self._load_state(campaign_id)
                state["true_evals_used"] += k
                if not res["passed"]:
                    audit = {
                        "verdict": "rejected",
                        "reason": f"victory_rerun_failed: {res['error']}",
                        "ledger_check": ledger_check,
                        "gaming_warnings": gaming_warnings,
                        "wireproof": _wireproof_summary(res.get("wireproof")),
                        "auditor_notes": auditor_notes,
                        "ts": _now_iso(),
                    }
                    state["status"] = "rejected"
                    state["victory_audit"] = audit
                    self._append_ledger_locked(campaign_id, state, "victory_rejected", audit)
                    self._save_state(campaign_id, state)
                    return audit

                raw_sum = fidelity.student_t_summary(res["scores"])
                util_sum = fidelity.utility_lcb(res["scores"], contract["direction"])
                base_med = float(state["baseline"]["median"])
                base_lcb = float(state["baseline"]["utility_lcb"])
                eff_sep = float(state["noise"]["effective_sep"])
                rel_gain = fidelity.relative_gain(base_med, raw_sum.median, contract["direction"])
                speedup = fidelity.speedup_factor(base_med, raw_sum.median, contract["direction"])

                passed_gain = rel_gain > eff_sep and util_sum.lcb > base_lcb
                blocked_gaming = contract["integrity_mode"] == "strict" and bool(gaming_warnings)
                verdict = "confirmed" if (passed_gain and not blocked_gaming) else "rejected"
                if verdict == "confirmed":
                    reason = "confirmed"
                elif blocked_gaming:
                    reason = "strict_anti_gaming_warnings"
                elif rel_gain <= eff_sep:
                    reason = f"gain_within_noise ({rel_gain * 100:+.2f}% <= {eff_sep * 100:.2f}%)"
                else:
                    reason = f"lcb_not_above_baseline ({util_sum.lcb:.4g} <= {base_lcb:.4g})"

                audit = {
                    "verdict": verdict,
                    "reason": reason,
                    "best_eval_id": best["eval_id"],
                    "patch_sha256": _sha256_text(patch_text),
                    "rerun_scores": res["scores"],
                    "verified_median": raw_sum.median,
                    "verified_utility_lcb": util_sum.lcb,
                    "baseline_median": base_med,
                    "baseline_utility_lcb": base_lcb,
                    "relative_gain": round(rel_gain, 6),
                    "speedup": round(speedup, 6),
                    "effective_sep": eff_sep,
                    "gaming_warnings": gaming_warnings,
                    "wireproof": _wireproof_summary(res.get("wireproof")),
                    "wireproof_seconds": float(res.get("wireproof_seconds") or 0.0),
                    "wireproof_failed": bool(res.get("wireproof_failed", False)),
                    "ledger_check": ledger_check,
                    "auditor_notes": auditor_notes,
                    "ts": _now_iso(),
                }
                state["status"] = "verified" if verdict == "confirmed" else "rejected"
                state["victory_audit"] = audit
                if verdict == "confirmed" and state.get("best") and state["best"].get("eval_id") == best["eval_id"]:
                    state["best"]["verified_median"] = raw_sum.median
                    state["best"]["verified_utility_lcb"] = util_sum.lcb
                    state["best"]["speedup_vs_baseline"] = round(speedup, 6)
                    if audit["wireproof"] is not None:
                        state["best"]["wireproof"] = audit["wireproof"]
                self._append_ledger_locked(
                    campaign_id, state, "victory_confirmed" if verdict == "confirmed" else "victory_rejected", audit
                )
                self._save_state(campaign_id, state)
                return audit

    def export_regression_gate(
        self,
        campaign_id: str,
        *,
        output_dir: str = "",
        include_unverified: bool = False,
        restrict_to_repo: bool = True,
    ) -> dict[str, Any]:
        """Export a standalone .wave-gate/ regression-prevention bundle (contract + validated yardsticks + runner)."""
        with self._campaign_lock(campaign_id):
            contract = self._load_contract(campaign_id)
            state = self._load_state(campaign_id)
            if not state.get("baseline"):
                raise WaveError(f"Campaign {campaign_id!r} has no baseline measurement yet.")
            if state["status"] != "verified" and not include_unverified:
                raise WaveError(
                    f"Campaign {campaign_id!r} status is {state['status']!r}; run verify_victory first "
                    "(or pass include_unverified=true to export a baseline-only gate)."
                )
            ledger_check = self._verify_ledger_unlocked(campaign_id)
            if not ledger_check["valid"]:
                raise WaveError(f"Refusing to export gate: ledger integrity check failed ({ledger_check['errors']}).")

            repo_root = Path(contract["repo_path"])
            raw_out = str(output_dir or "").strip()
            if not raw_out:
                dest = repo_root / ".wave-gate"
            else:
                expanded = Path(os.path.expanduser(raw_out))
                dest = Path(os.path.realpath(expanded if expanded.is_absolute() else (repo_root / expanded)))
            if restrict_to_repo and not _is_within_dir(dest, repo_root):
                raise WaveError(f"output_dir {str(dest)!r} must reside inside repository root {str(repo_root)!r}.")

            dest.mkdir(parents=True, exist_ok=True)
            ys_dir = dest / "yardsticks"
            ys_dir.mkdir(parents=True, exist_ok=True)

            validated_ys: list[dict[str, Any]] = []
            for yname, ys in sorted(state["yardsticks"].items()):
                if ys.get("status") != "validated":
                    continue
                exported_rel = ""
                spath = ys.get("script_path") or ""
                if spath:
                    validated_sp = self._validate_yardstick_script_path(contract, state, spath)
                    src = Path(validated_sp)
                    safe_suffix = re.sub(r"[^a-zA-Z0-9.]", "", src.suffix) or ".sh"
                    if not safe_suffix.startswith("."):
                        safe_suffix = "." + safe_suffix
                    dst = ys_dir / f"{yname}{safe_suffix}"
                    shutil.copy2(src, dst)
                    dst.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)
                    exported_rel = f"yardsticks/{dst.name}"
                validated_ys.append(
                    {
                        "name": yname,
                        "target": ys.get("target", ""),
                        "kind": ys.get("kind", ""),
                        "command": ys.get("command", ""),
                        "exported_script": exported_rel,
                        "tau": (ys.get("fidelity") or {}).get("tau"),
                        "p_pos": (ys.get("fidelity") or {}).get("p_pos"),
                        "speedup_ratio_r": ys.get("speedup_ratio_r"),
                    }
                )

            audit = state.get("victory_audit") or {}
            use_verified = state["status"] == "verified" and audit.get("verdict") == "confirmed"
            ref_median = float(audit["verified_median"]) if use_verified else float(state["baseline"]["median"])
            ref_lcb = float(audit["verified_utility_lcb"]) if use_verified else float(state["baseline"]["utility_lcb"])
            ref_wireproof = (
                audit.get("wireproof") if use_verified else (state.get("baseline") or {}).get("wireproof")
            ) or None

            gate_contract = {
                "version": 1,
                "exported_at": _now_iso(),
                "campaign_id": campaign_id,
                "campaign_status": state["status"],
                "ledger_head_hash": ledger_check["head_hash"],
                "contract_digest": ledger_check["contract_digest"],
                "metric": contract["metric"],
                "direction": contract["direction"],
                "test_cmd": contract["test_cmd"],
                "bench_cmd": contract["bench_cmd"],
                "score_regex": contract["score_regex"],
                "score_json_key": contract["score_json_key"],
                "allowlisted_paths": contract["allowlisted_paths"],
                "protected_paths": contract["protected_paths"],
                "baseline_commit": contract["baseline_commit"],
                "baseline_median": state["baseline"]["median"],
                "reference_median": ref_median,
                "reference_utility_lcb": ref_lcb,
                "sigma_ucb": state["noise"]["sigma_ucb"],
                "effective_sep": state["noise"]["effective_sep"],
                "min_sep": contract["min_sep"],
                "validated_yardsticks": validated_ys,
                "wireproof_workflow": str(contract.get("wireproof_workflow") or ""),
                "wireproof_mode": str(contract.get("wireproof_mode") or "off"),
                "wireproof_bin": str(contract.get("wireproof_bin") or "wireproof"),
                "wireproof_lean_bin": str(contract.get("wireproof_lean_bin") or ""),
                "reference_wireproof": ref_wireproof,
            }
            _atomic_write_json(dest / "contract.json", gate_contract)

            runner_path = dest / "check_regression.py"
            runner_path.write_text(_REGRESSION_GATE_SCRIPT, encoding="utf-8")
            runner_path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)

            self._append_ledger_locked(
                campaign_id,
                state,
                "gate_exported",
                {"output_dir": str(dest), "validated_yardsticks": len(validated_ys), "reference_median": ref_median},
            )
            self._save_state(campaign_id, state)
            return {
                "campaign_id": campaign_id,
                "output_dir": str(dest),
                "contract_path": str(dest / "contract.json"),
                "runner_path": str(runner_path),
                "validated_yardsticks": validated_ys,
                "reference_median": ref_median,
                "effective_sep": state["noise"]["effective_sep"],
            }

    # ---- Inspection -------------------------------------------------------

    def status(self, campaign_id: str, *, ledger_limit: int = 20) -> dict[str, Any]:
        if not self._contract_path(campaign_id).is_file():
            raise WaveError(f"Unknown Wave campaign {campaign_id!r}.")
        with self._campaign_lock(campaign_id):
            contract = self._load_contract(campaign_id)
            state = self._load_state(campaign_id)
            ledger, _ = self._read_ledger_lines(campaign_id)
            ledger_check = self._verify_ledger_unlocked(campaign_id)
            best_patch_path = ""
            if state.get("best"):
                p = self._snapshots_dir(campaign_id) / f"{state['best']['eval_id']}.patch"
                if p.is_file():
                    best_patch_path = str(p)
            return {
                "campaign_id": campaign_id,
                "execution_backend": contract.get("execution_backend", "subagents"),
                "contract": contract,
                "state": state,
                "best_patch_path": best_patch_path,
                "ledger_integrity": ledger_check,
                "recent_ledger": list(reversed(ledger[-max(1, int(ledger_limit)) :])),
            }

    def list_campaigns(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self._waves_dir.is_dir():
                return []
            out: list[dict[str, Any]] = []
            for entry in sorted(self._waves_dir.iterdir()):
                if not entry.is_dir() or not (entry / "contract.json").is_file():
                    continue
                cid = entry.name
                try:
                    c = self._load_contract(cid)
                    s = self._load_state(cid)
                    ys_summary = [
                        {
                            "name": yn,
                            "kind": y.get("kind", ""),
                            "target": y.get("target", ""),
                            "status": y.get("status", "untested"),
                            "speedup_ratio_r": y.get("speedup_ratio_r"),
                            "tau": (y.get("fidelity") or {}).get("tau"),
                            "p_pos": (y.get("fidelity") or {}).get("p_pos"),
                            "resolved_states": (y.get("fidelity") or {}).get("resolved_states", 0),
                        }
                        for yn, y in sorted((s.get("yardsticks") or {}).items())
                    ]
                    out.append(
                        {
                            "campaign_id": cid,
                            "repo_name": c.get("repo_name", ""),
                            "repo_path": c.get("repo_path", ""),
                            "metric": c.get("metric", ""),
                            "execution_backend": c.get("execution_backend", "subagents"),
                            "direction": c.get("direction", "higher_is_better"),
                            "status": s.get("status", "initialized"),
                            "current_wave": s.get("current_wave", 0),
                            "true_evals_used": s.get("true_evals_used", 0),
                            "max_true_evals": c.get("max_true_evals", 0),
                            "baseline_median": (s.get("baseline") or {}).get("median"),
                            "best_median": (s.get("best") or {}).get("median"),
                            "best_speedup": (s.get("best") or {}).get("speedup_vs_baseline"),
                            "noise_sigma_ucb": (s.get("noise") or {}).get("sigma_ucb"),
                            "effective_sep": (s.get("noise") or {}).get("effective_sep"),
                            "slot_count": len(s.get("slots") or {}),
                            "active_slots": sum(
                                1 for sl in (s.get("slots") or {}).values() if sl.get("status") == "active"
                            ),
                            "yardsticks": ys_summary,
                            "updated_at": s.get("updated_at", ""),
                        }
                    )
                except Exception:
                    continue
            out.sort(key=lambda r: r.get("updated_at", ""), reverse=True)
            return out


_DEFAULT_ENGINE: Optional[WaveEngine] = None
_ENGINE_LOCK = threading.Lock()


def get_wave_engine() -> WaveEngine:
    global _DEFAULT_ENGINE
    with _ENGINE_LOCK:
        if _DEFAULT_ENGINE is None:
            _DEFAULT_ENGINE = WaveEngine()
        return _DEFAULT_ENGINE


def reset_wave_engine(engine: Optional[WaveEngine] = None) -> None:
    """Test helper to swap or clear the process-wide WaveEngine."""
    global _DEFAULT_ENGINE
    with _ENGINE_LOCK:
        _DEFAULT_ENGINE = engine
