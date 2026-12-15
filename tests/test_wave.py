"""Comprehensive behavior tests for DuoDiscover Wave: path-jailed policies, fidelity math,
clean-room evaluation, hash-chained ledger, Victory Audit, .wave-gate/ regression checker,
tool/slash/CLI wiring, and REST API endpoints.
"""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _make_sample_repo(tmp_path: Path) -> Path:
    """Create a real git repository with src/algo.py, tests/test_algo.py, and bench.py."""
    repo = tmp_path / "sample-proj"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "tests").mkdir()

    # Baseline algorithm: configurable speed factor SCORE_MULT so tests can create
    # controlled speedups/regressions with exact deterministic scores.
    (repo / "src" / "algo.py").write_text(
        "SCORE_VALUE = 100.0\n"
        "def compute(n: int) -> int:\n"
        "    return sum(range(n))\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_algo.py").write_text(
        "import sys; sys.path.insert(0, 'src')\n"
        "from algo import compute\n"
        "assert compute(10) == 45\n"
        "print('tests ok')\n",
        encoding="utf-8",
    )
    (repo / "bench.py").write_text(
        "import json, sys; sys.path.insert(0, 'src')\n"
        "import algo\n"
        "assert algo.compute(10) == 45\n"
        "print(json.dumps({'score': float(algo.SCORE_VALUE)}))\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Initial baseline"], cwd=repo, check=True, capture_output=True)
    return repo


# ---- Wireproof formal-invariant gate fixtures -----------------------------

_WP_DIGEST = "a" * 64
_WP_LOCK = "b" * 64
_WP_CERT = "c" * 64
_WP_RECEIPT = "d" * 64


def _add_wireproof_workflow(repo: Path, rel: str = ".wave-proof/workflow.toml") -> Path:
    """Commit a stub wireproof workflow into the sample repo at a repo-relative path."""
    wf = repo / rel
    wf.parent.mkdir(parents=True, exist_ok=True)
    wf.write_text('name = "stub-invariant"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", rel], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "Add wireproof workflow"], check=True, capture_output=True)
    return wf


def _write_stub_script(tmp_path: Path, name: str, body: str) -> Path:
    """Create an executable Python stub under tmp_path/wp-bin and return its path."""
    stub = tmp_path / "wp-bin" / name
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    stub.chmod(0o755)
    return stub


def _make_wireproof_stub(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Fake `wireproof` CLI emitting the verified `wireproof run --json` schema.

    Returns (stub_path, call_log_path, fail_marker_path). While fail_marker exists the stub
    emits a tampered/failed workflow payload and exits 1, exactly like a broken statement lock.
    """
    calls = tmp_path / "wireproof-calls.jsonl"
    fail_marker = tmp_path / "wireproof-fail"

    def payload(failed: bool) -> dict:
        return {
            "format_version": 1,
            "workflow": "stub-invariant",
            "config": {"lean_verifier": "mock", "numeric_runner": "subprocess"},
            "stage": "lean_verified" if failed else "registered",
            "status": {"status": "failed" if failed else "completed"},
            "composition_digest": _WP_DIGEST,
            "artifacts": {
                "lock": {"path": "lock.json", "sha256": _WP_LOCK},
                "certificate": {"path": "certificate.json", "sha256": _WP_CERT},
                "receipt": {"path": "receipt.json", "sha256": _WP_RECEIPT},
            },
            "verdicts": [
                {"stage": "validated", "passed": True, "artifact": "validation", "sha256": "1" * 64, "summary": "valid"},
                {"stage": "lean_verified", "passed": not failed, "artifact": "certificate", "sha256": "2" * 64, "summary": "statement locked"},
                {"stage": "numeric_verified", "passed": not failed, "artifact": "receipt", "sha256": "3" * 64, "summary": "numeric ok"},
            ],
        }

    body = (
        "import json, os, sys\n"
        f"CALLS = {str(calls)!r}\n"
        f"FAIL = {str(fail_marker)!r}\n"
        "argv = sys.argv[1:]\n"
        "run_dir = argv[argv.index('--run-dir') + 1] if '--run-dir' in argv else ''\n"
        "with open(CALLS, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'argv': argv, 'cwd': os.getcwd(), 'run_dir': run_dir, 'run_dir_exists': bool(run_dir) and os.path.isdir(run_dir)}) + '\\n')\n"
        "failed = os.path.exists(FAIL)\n"
        f"payload = {payload(False)!r}\n"
        "if failed:\n"
        f"    payload = {payload(True)!r}\n"
        "print(json.dumps(payload))\n"
        "sys.exit(1 if failed else 0)\n"
    )
    return _write_stub_script(tmp_path, "wireproof", body), calls, fail_marker


def _wireproof_calls(calls: Path) -> list[dict]:
    if not calls.is_file():
        return []
    return [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---- Slice 1: Path-jailed & workdir-jailed policies + ledger tags ---------


def test_path_jailed_policy_blocks_escapes_and_stamps_ledger_tags(hermes_env, tmp_path):
    _, _, store_mod, guard_mod = hermes_env
    s = store_mod.get_store()

    wt = tmp_path / "wt-slot-1"
    wt.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (wt / "src").mkdir()
    (wt / "tests").mkdir()

    s.define_policy(
        "wave-demo-slot1",
        {
            "mode": "allow",
            "allow_tools": ["read_file", "write_file", "patch", "terminal"],
            "deny_tools": ["flex_wave", "flex_delegation"],
            "writable_roots": [str(wt)],
            "workdir_roots": [str(wt)],
            "deny_write_paths": ["tests/**", "**/ledger.jsonl", "bench.py"],
            "tags": {"campaign": "demo", "wave": "1", "slot": "slot-1", "role": "worker"},
        },
        scope="session",
        session_id="p-wave",
    )

    resolved = s.resolve_target("glm", policy="wave-demo-slot1", session_id="p-wave")
    guard_mod.enqueue_pending("Optimize hot loop", resolved)
    guard_mod.on_subagent_start(
        parent_session_id="p-wave",
        child_session_id="c-slot1",
        child_subagent_id="sa-1",
        child_goal="Optimize hot loop",
    )

    # Allowed write inside writable_root to non-protected file.
    assert guard_mod.on_pre_tool_call(session_id="c-slot1", tool_name="write_file", args={"path": str(wt / "src" / "algo.py")}) is None
    # Blocked write outside writable_root (including .. traversal).
    blk_out = guard_mod.on_pre_tool_call(session_id="c-slot1", tool_name="write_file", args={"path": str(outside / "evil.py")})
    assert blk_out and blk_out["action"] == "block" and "outside allowed writable_roots" in blk_out["message"]
    blk_trav = guard_mod.on_pre_tool_call(session_id="c-slot1", tool_name="patch", args={"path": str(wt / ".." / "outside" / "evil.py")})
    assert blk_trav and blk_trav["action"] == "block"
    # Blocked write to protected test/bench/ledger paths inside worktree.
    blk_test = guard_mod.on_pre_tool_call(session_id="c-slot1", tool_name="write_file", args={"path": str(wt / "tests" / "test_algo.py")})
    assert blk_test and blk_test["action"] == "block" and "deny_write_paths" in blk_test["message"]
    blk_bench = guard_mod.on_pre_tool_call(session_id="c-slot1", tool_name="patch", args={"path": str(wt / "bench.py")})
    assert blk_bench and blk_bench["action"] == "block"
    # Blocked flex_wave tool call from worker.
    blk_wave = guard_mod.on_pre_tool_call(session_id="c-slot1", tool_name="flex_wave", args={"action": "evaluate"})
    assert blk_wave and blk_wave["action"] == "block"

    # Terminal requires workdir inside workdir_roots and blocks protected write redirects / git push.
    blk_no_wd = guard_mod.on_pre_tool_call(session_id="c-slot1", tool_name="terminal", args={"command": "pytest"})
    assert blk_no_wd and blk_no_wd["action"] == "block" and "workdir" in blk_no_wd["message"]
    blk_bad_wd = guard_mod.on_pre_tool_call(session_id="c-slot1", tool_name="terminal", args={"workdir": str(outside), "command": "pytest"})
    assert blk_bad_wd and blk_bad_wd["action"] == "block"
    assert guard_mod.on_pre_tool_call(session_id="c-slot1", tool_name="terminal", args={"workdir": str(wt), "command": "python3 bench.py"}) is None
    blk_push = guard_mod.on_pre_tool_call(session_id="c-slot1", tool_name="terminal", args={"workdir": str(wt), "command": "git push origin HEAD"})
    assert blk_push and blk_push["action"] == "block"
    blk_redir = guard_mod.on_pre_tool_call(session_id="c-slot1", tool_name="terminal", args={"workdir": str(wt), "command": "echo hacked > bench.py"})
    assert blk_redir and blk_redir["action"] == "block"

    # Stop stamps telemetry tags into flex-delegation ledger.
    guard_mod.on_subagent_stop(parent_session_id="p-wave", child_session_id="c-slot1", status="completed", duration_ms=420)
    rows = s.read_ledger(limit=5)
    assert rows[0]["event"] == "stop" and rows[0]["tags"] == {"campaign": "demo", "wave": "1", "slot": "slot-1", "role": "worker"}
    assert rows[1]["event"] == "start" and rows[1]["tags"]["slot"] == "slot-1"


# ---- Slice 2: Exact DuoDiscover statistical fidelity math -----------------


def test_fidelity_noise_estimation_kendall_validation_and_drift(hermes_env):
    fidelity = sys.modules["flex_delegation_pkg.fidelity"]

    # Unmeasured noise prevents validation.
    unmeasured = fidelity.estimate_noise_floor({"h0": [100.0]})
    assert unmeasured.measured is False
    r0 = fidelity.kendall_fidelity_test(
        [("h0", 10.0, 100.0), ("h1", 20.0, 200.0)], unmeasured, min_states=2
    )
    assert r0.status == "untested" and r0.reason == "noise_unmeasured"

    # Low-noise repeated baseline (~0.5% jitter) -> measured, 1% floor applies.
    noise = fidelity.estimate_noise_floor({"h0": [100.0, 100.2, 99.9, 100.1]})
    assert noise.measured is True
    assert noise.dof == 3
    assert noise.effective_sep >= 0.01

    # 6 strictly monotonic noise-resolved states -> validated (tau = 1.0, p < 0.05).
    good_pairs = [(f"h{i}", float(i * 10), float(100 + i * 25)) for i in range(6)]
    valid = fidelity.kendall_fidelity_test(good_pairs, noise, min_states=6, tau_min=0.5, alpha=0.05)
    assert valid.status == "validated"
    assert valid.tau == 1.0
    assert valid.p_pos is not None and valid.p_pos <= 0.05
    assert valid.resolved_states == 6

    # Rank inversion / anti-correlated yardstick -> invalidated immediately!
    bad_pairs = [(f"h{i}", float(100 - i * 15), float(100 + i * 25)) for i in range(6)]
    invalid = fidelity.kendall_fidelity_test(bad_pairs, noise, min_states=6, tau_min=0.5, alpha=0.05)
    assert invalid.status == "invalidated"
    assert invalid.reason == "significantly_negative_tau"
    assert invalid.tau == -1.0

    # Correctness mismatch (yardstick passed a candidate that failed true tests) -> invalidated immediately.
    cm = fidelity.kendall_fidelity_test(good_pairs, noise, correctness_mismatch=True)
    assert cm.status == "invalidated" and cm.reason == "correctness_mismatch"

    # Lower-is-better direction works identically (lower latency = higher utility).
    lat_noise = fidelity.estimate_noise_floor({"h0": [50.0, 50.1, 49.9]}, direction="lower_is_better")
    lat_pairs = [(f"h{i}", float(60 - i * 8), float(50 - i * 6)) for i in range(6)]
    lat_valid = fidelity.kendall_fidelity_test(
        lat_pairs, lat_noise, direction="lower_is_better", yardstick_direction="lower_is_better", min_states=6
    )
    assert lat_valid.status == "validated" and lat_valid.tau == 1.0

    # Regression check: small jitter passes, real degradation fails.
    ok_reg = fidelity.check_regression(100.0, 0.02, [99.5, 99.8, 100.1], direction="higher_is_better")
    assert ok_reg["passed"] is True
    bad_reg = fidelity.check_regression(100.0, 0.02, [92.0, 91.5, 92.2], direction="higher_is_better")
    assert bad_reg["passed"] is False and bad_reg["regressed"] is True


# ---- Slice 2 & 3: End-to-end Wave campaign, cleanroom, ledger tamper, & .wave-gate/ ---


def test_end_to_end_wave_campaign_victory_and_regression_gate(hermes_env, tmp_path):
    _, pkg, _, _ = hermes_env
    repo = _make_sample_repo(tmp_path)
    wt_base = tmp_path / "worktrees"
    py = sys.executable

    def call_wave(**kwargs):
        return json.loads(pkg.flex_wave_tool(kwargs, session_id="sess-wave"))

    # 1. Init campaign contract.
    init_res = call_wave(
        action="init",
        campaign_id="algo-opt",
        repo_path=str(repo),
        metric="throughput",
        direction="higher_is_better",
        test_cmd=f"{py} tests/test_algo.py",
        bench_cmd=f"{py} bench.py",
        score_json_key="score",
        allowlisted_paths=["src/**"],
        protected_paths=["tests/**", "bench.py"],
        integrity_mode="strict",
        max_true_evals=25,
        min_states_for_fidelity=4,
        worktree_base=str(wt_base),
    )
    assert init_res["ok"] is True

    # 2. Measure baseline (3 repeats -> seeds noise floor).
    base_res = call_wave(action="baseline", campaign_id="algo-opt", repeats=3)
    assert base_res["ok"] is True
    assert base_res["baseline"]["median"] == 100.0
    assert base_res["noise"]["measured"] is True

    # 3. Spawn slot-1 (provisions worktree + path-jailed session policy).
    slot1 = call_wave(action="spawn_slot", campaign_id="algo-opt", slot="slot-1", role="worker")
    assert slot1["ok"] is True
    wt1 = Path(slot1["slot"]["worktree"])
    assert wt1.is_dir()

    # Create a real fast yardstick script inside slot-1 scratch so export_gate copies it.
    ys_script = wt1 / ".wave-scratch" / "ys_fast.py"
    ys_script.parent.mkdir(parents=True, exist_ok=True)
    ys_script.write_text(
        "import sys; sys.path.insert(0, 'src')\n"
        "import algo\n"
        "assert algo.compute(10) == 45\n"
        "print(algo.SCORE_VALUE)\n",
        encoding="utf-8",
    )
    reg_ys = call_wave(
        action="register_yardstick",
        campaign_id="algo-opt",
        name="ys-algo",
        slot="slot-1",
        target="src/algo.py:compute",
        kind="reduced_input",
        command=f"{py} {ys_script}",
        script_path=str(ys_script),
        amdahl_weight=0.8,
        c_g_seconds=0.02,
    )
    assert reg_ys["ok"] is True
    assert reg_ys["yardstick"]["amdahl_ceiling"] == 5.0

    # Protected-file edit in worker worktree is rejected fail-closed by clean-room evaluator!
    (wt1 / "bench.py").write_text("# tampered\n", encoding="utf-8")
    bad_eval = call_wave(action="evaluate", campaign_id="algo-opt", slot="slot-1")
    assert bad_eval["ok"] is False and "protected path" in bad_eval["error"]
    subprocess.run(["git", "-C", str(wt1), "checkout", "--", "bench.py"], check=True)

    # 4. Climb 4 distinct monotonically improving states so ys-algo gets validated (min_states=4).
    for score_val in (120.0, 145.0, 180.0, 220.0):
        (wt1 / "src" / "algo.py").write_text(
            f"SCORE_VALUE = {score_val}\n"
            "def compute(n: int) -> int:\n"
            "    return n * (n - 1) // 2\n",
            encoding="utf-8",
        )
        ev = call_wave(
            action="evaluate",
            campaign_id="algo-opt",
            slot="slot-1",
            yardstick="ys-algo",
            yardstick_score=score_val * 0.5,
            repeats=1,
        )
        assert ev["ok"] is True
        assert ev["evaluation"]["passed"] is True
        assert ev["evaluation"]["promoted"] is True

    st = call_wave(action="status", campaign_id="algo-opt")
    assert st["state"]["yardsticks"]["ys-algo"]["status"] == "validated"
    assert st["state"]["best"]["median"] == 220.0
    assert st["state"]["best"]["speedup_vs_baseline"] == 2.2

    # 5. Transfer verified best to a second slot, and test advance_wave.
    slot2 = call_wave(action="spawn_slot", campaign_id="algo-opt", slot="slot-2", role="worker")
    assert slot2["ok"] is True
    tr = call_wave(action="transfer", campaign_id="algo-opt", slot="slot-2")
    assert tr["ok"] is True
    assert "SCORE_VALUE = 220.0" in (Path(slot2["slot"]["worktree"]) / "src" / "algo.py").read_text(encoding="utf-8")

    adv = call_wave(action="advance_wave", campaign_id="algo-opt", summary="Wave 1 hit 2.2x", retire_slots=["slot-2"])
    assert adv["ok"] is True and adv["next_wave"] == 2

    # 6. Independent Victory Audit verifies hash chain + re-runs cleanroom 3x.
    vic = call_wave(action="verify_victory", campaign_id="algo-opt", repeats=3, auditor_notes="Free council approved.")
    assert vic["ok"] is True
    assert vic["audit"]["verdict"] == "confirmed"
    assert vic["audit"]["speedup"] == 2.2

    # 7. Export standalone .wave-gate/ and run BOTH --fast and --full against optimized & regressed code!
    exp = call_wave(action="export_gate", campaign_id="algo-opt")
    assert exp["ok"] is True
    runner = Path(exp["runner_path"])
    assert runner.is_file()
    assert len(exp["validated_yardsticks"]) == 1

    # Apply verified best patch to repo -> both --fast and --full PASS!
    best_patch = Path(st["best_patch_path"]).read_text(encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "apply", "-"], input=best_patch, text=True, check=True)

    fast_ok = subprocess.run([py, str(runner), "--fast", "--json"], cwd=repo, capture_output=True, text=True)
    assert fast_ok.returncode == 0, fast_ok.stdout + fast_ok.stderr
    assert json.loads(fast_ok.stdout)["passed"] is True

    full_ok = subprocess.run([py, str(runner), "--full", "--repeats", "2", "--json"], cwd=repo, capture_output=True, text=True)
    assert full_ok.returncode == 0, full_ok.stdout + full_ok.stderr
    assert json.loads(full_ok.stdout)["passed"] is True

    # Introduce a real 15% performance regression -> --full FAILS with exit code 1!
    (repo / "src" / "algo.py").write_text(
        "SCORE_VALUE = 185.0\n"
        "def compute(n: int) -> int:\n"
        "    return n * (n - 1) // 2\n",
        encoding="utf-8",
    )
    full_reg = subprocess.run([py, str(runner), "--full", "--repeats", "2", "--json"], cwd=repo, capture_output=True, text=True)
    assert full_reg.returncode == 1
    reg_payload = json.loads(full_reg.stdout)
    assert reg_payload["passed"] is False and reg_payload["regressed_by_sep"] is True

    # 8. Tampering with the append-only ledger is caught immediately by verify_ledger!
    eng = sys.modules["flex_delegation_pkg.wave_engine"].get_wave_engine()
    lp = eng.waves_dir / "algo-opt" / "ledger.jsonl"
    raw = lp.read_text(encoding="utf-8")
    lp.write_text(raw.replace("220.0", "999.0", 1), encoding="utf-8")
    tamper = call_wave(action="verify_ledger", campaign_id="algo-opt")
    assert tamper["ok"] is True
    assert tamper["ledger_integrity"]["valid"] is False
    assert any("tamper" in e for e in tamper["ledger_integrity"]["errors"])


# ---- Slice 4: Slash command, CLI, and Desktop REST API --------------------


def test_wave_slash_cli_and_rest_api(hermes_env, tmp_path):
    _, pkg, _, _ = hermes_env
    slash_mod = importlib.import_module("flex_delegation_pkg.slash")
    cli_mod = importlib.import_module("flex_delegation_pkg.cli")
    repo = _make_sample_repo(tmp_path)
    py = sys.executable

    pkg.flex_wave_tool(
        {
            "action": "init",
            "campaign_id": "api-camp",
            "repo_path": str(repo),
            "metric": "ops",
            "test_cmd": f"{py} tests/test_algo.py",
            "bench_cmd": f"{py} bench.py",
            "score_json_key": "score",
            "allowlisted_paths": ["src/**"],
            "worktree_base": str(tmp_path / "wts"),
        }
    )
    pkg.flex_wave_tool({"action": "baseline", "campaign_id": "api-camp", "repeats": 2})

    # Slash commands
    assert "api-camp" in slash_mod.handle("wave list")
    assert "ledger valid=True" in slash_mod.handle("wave status api-camp")
    assert "VALID" in slash_mod.handle("wave verify api-camp")

    # CLI commands
    parser = argparse.ArgumentParser()
    cli_mod.setup_parser(parser)
    assert cli_mod.handle(parser.parse_args(["wave", "list"])) == 0
    assert cli_mod.handle(parser.parse_args(["wave", "verify", "api-camp"])) == 0

    # REST API endpoints
    api_path = Path(__file__).resolve().parent.parent / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("flex_wave_api_test", api_path)
    api_mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(api_mod)  # type: ignore[union-attr]
    app = FastAPI()
    app.include_router(api_mod.router, prefix="/api/plugins/flex-delegation")
    client = TestClient(app)

    st = client.get("/api/plugins/flex-delegation/state")
    assert st.status_code == 200
    assert any(c["campaign_id"] == "api-camp" for c in st.json()["waves"])

    wl = client.get("/api/plugins/flex-delegation/waves")
    assert wl.status_code == 200 and len(wl.json()["campaigns"]) == 1

    wd = client.get("/api/plugins/flex-delegation/waves/api-camp")
    assert wd.status_code == 200 and wd.json()["ledger_integrity"]["valid"] is True

    vl = client.post("/api/plugins/flex-delegation/waves/api-camp/verify-ledger")
    assert vl.status_code == 200 and vl.json()["ledger_integrity"]["valid"] is True

    # REST export-gate blocks paths outside repo_path (restrict_to_repo=True).
    eg_bad = client.post(
        "/api/plugins/flex-delegation/waves/api-camp/export-gate",
        json={"include_unverified": True, "output_dir": str(tmp_path / "outside-gate")},
    )
    assert eg_bad.status_code == 400 and "must reside inside repository root" in eg_bad.text

    # REST export-gate succeeds inside repo_path.
    eg = client.post(
        "/api/plugins/flex-delegation/waves/api-camp/export-gate",
        json={"include_unverified": True, "output_dir": str(repo / ".wave-gate-custom")},
    )
    assert eg.status_code == 200 and (repo / ".wave-gate-custom" / "check_regression.py").is_file()

    # Spec'd POST /waves/{id}/verify runs Victory Audit (rejects cleanly when no best yet).
    vv = client.post("/api/plugins/flex-delegation/waves/api-camp/verify", json={"repeats": 3})
    assert vv.status_code == 200 and vv.json()["audit"]["verdict"] == "rejected"


def test_wave_execution_backend_default_swarm_and_legacy_contracts(hermes_env, tmp_path):
    """flex_wave.init persists the chosen execution_backend and surfaces it in status/list."""
    _, pkg, _, _ = hermes_env
    wave_mod = sys.modules["flex_delegation_pkg.wave_engine"]
    repo = _make_sample_repo(tmp_path)
    py = sys.executable

    def call_wave(**kwargs):
        return json.loads(pkg.flex_wave_tool(kwargs, session_id="sess-backend"))

    assert pkg.FLEX_WAVE_SCHEMA["parameters"]["properties"]["execution_backend"]["enum"] == [
        "subagents",
        "swarm",
    ]

    base_init = dict(
        action="init",
        repo_path=str(repo),
        metric="ops",
        test_cmd=f"{py} tests/test_algo.py",
        bench_cmd=f"{py} bench.py",
        score_json_key="score",
        allowlisted_paths=["src/**"],
        worktree_base=str(tmp_path / "backend-wts"),
    )

    # Default: subagents, persisted in the immutable contract and surfaced everywhere.
    default_init = call_wave(campaign_id="camp-default", **base_init)
    assert default_init["ok"] is True
    assert default_init["contract"]["execution_backend"] == "subagents"
    default_status = call_wave(action="status", campaign_id="camp-default")
    assert default_status["execution_backend"] == "subagents"
    assert default_status["contract"]["execution_backend"] == "subagents"

    # Swarm backend is accepted, persisted, and reported by status/list.
    swarm_init = call_wave(campaign_id="camp-swarm", execution_backend="swarm", **base_init)
    assert swarm_init["ok"] is True
    assert swarm_init["contract"]["execution_backend"] == "swarm"
    swarm_status = call_wave(action="status", campaign_id="camp-swarm")
    assert swarm_status["execution_backend"] == "swarm"
    assert swarm_status["contract"]["execution_backend"] == "swarm"

    listed = {c["campaign_id"]: c["execution_backend"] for c in call_wave(action="list")["campaigns"]}
    assert listed == {"camp-swarm": "swarm", "camp-default": "subagents"}

    # Unknown backends fail closed through the tool and the engine API.
    bad = call_wave(campaign_id="camp-bad", execution_backend="quantum", **base_init)
    assert bad["ok"] is False and "execution_backend" in bad["error"]
    with pytest.raises(wave_mod.WaveError, match="execution_backend"):
        wave_mod.get_wave_engine().init_campaign(
            campaign_id="camp-bad-direct",
            repo_path=str(repo),
            metric="ops",
            test_cmd=f"{py} tests/test_algo.py",
            bench_cmd=f"{py} bench.py",
            allowlisted_paths=["src/**"],
            execution_backend="quantum",
        )

    # Legacy campaign contracts written before execution_backend existed default to subagents.
    legacy_dir = wave_mod.get_wave_engine().waves_dir / "legacy-camp"
    legacy_dir.mkdir(parents=True)
    legacy_contract = {
        "version": 1,
        "campaign_id": "legacy-camp",
        "repo_path": str(repo),
        "repo_name": repo.name,
        "baseline_ref": "HEAD",
        "baseline_commit": "0" * 40,
        "metric": "ops",
        "direction": "higher_is_better",
        "test_cmd": f"{py} tests/test_algo.py",
        "bench_cmd": f"{py} bench.py",
        "score_regex": "",
        "score_json_key": "",
        "allowlisted_paths": ["src/**"],
        "protected_paths": ["tests/**"],
        "integrity_mode": "development",
        "max_true_evals": 30,
        "max_paid_calls": 2,
        "min_states_for_fidelity": 6,
        "tau_min": 0.5,
        "alpha": 0.05,
        "min_sep": 0.01,
        "worktree_base": str(tmp_path / "legacy-wts"),
        "timeout_seconds": 600,
    }
    (legacy_dir / "contract.json").write_text(json.dumps(legacy_contract), encoding="utf-8")
    (legacy_dir / "state.json").write_text(
        json.dumps(
            {
                "campaign_id": "legacy-camp",
                "status": "initialized",
                "current_wave": 0,
                "true_evals_used": 0,
                "baseline": None,
                "best": None,
                "slots": {},
                "yardsticks": {},
                "evals_by_hash": {},
                "failed_hashes": [],
                "snapshots": {},
                "waves": [],
                "noise": {"sigma_ucb": 0.0, "effective_sep": 0.01},
                "ledger_head_hash": "",
                "ledger_entries": 0,
                "updated_at": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    assert wave_mod.get_wave_engine().status("legacy-camp")["execution_backend"] == "subagents"
    legacy_listed = {c["campaign_id"]: c["execution_backend"] for c in wave_mod.get_wave_engine().list_campaigns()}
    assert legacy_listed["legacy-camp"] == "subagents"


def test_council_security_and_edge_case_hardening(hermes_env, tmp_path):
    """Regression suite covering every critical/high finding from the 3-model council review."""
    _, pkg, store_mod, guard_mod = hermes_env
    fidelity = sys.modules["flex_delegation_pkg.fidelity"]
    cleanroom = sys.modules["flex_delegation_pkg.cleanroom"]
    repo = _make_sample_repo(tmp_path)
    py = sys.executable

    def call_wave(**kwargs):
        return json.loads(pkg.flex_wave_tool(kwargs, session_id="sess-sec"))

    # 1. Fail-closed: empty allowlisted_paths rejected at init.
    bad_init = call_wave(
        action="init",
        campaign_id="no-allow",
        repo_path=str(repo),
        metric="ops",
        test_cmd=f"{py} tests/test_algo.py",
        bench_cmd=f"{py} bench.py",
        allowlisted_paths=[],
    )
    assert bad_init["ok"] is False and "allowlisted_paths" in bad_init["error"]

    # 2. Init + baseline + spawn_slot -> verify auto-registered slot policy via on_pre_tool_call!
    assert call_wave(
        action="init",
        campaign_id="sec-camp",
        repo_path=str(repo),
        metric="ops",
        test_cmd=f"{py} tests/test_algo.py",
        bench_cmd=f"{py} bench.py",
        score_json_key="score",
        allowlisted_paths=["src/**"],
        protected_paths=["tests/**", "bench.py"],
        worktree_base=str(tmp_path / "sec-wts"),
    )["ok"] is True
    assert call_wave(action="baseline", campaign_id="sec-camp", repeats=2)["ok"] is True
    # Re-running baseline is refused.
    assert call_wave(action="baseline", campaign_id="sec-camp", repeats=2)["ok"] is False

    slot = call_wave(action="spawn_slot", campaign_id="sec-camp", slot="w1", role="worker")
    assert slot["ok"] is True
    wt = Path(slot["slot"]["worktree"])
    pol_name = slot["slot"]["policy"]

    s = store_mod.get_store()
    resolved = s.resolve_target("glm", policy=pol_name, session_id="sess-sec")
    guard_mod.enqueue_pending("Worker task", resolved)
    guard_mod.on_subagent_start(
        parent_session_id="sess-sec", child_session_id="child-w1", child_subagent_id="sa-w1", child_goal="Worker task"
    )

    # execute_code is BLOCKED under jailed slot policy!
    blk_exec = guard_mod.on_pre_tool_call(session_id="child-w1", tool_name="execute_code", args={"code": "print(1)"})
    assert blk_exec and blk_exec["action"] == "block"
    # .wave-scratch/ys.py IS writable by worker (for building yardsticks)!
    assert guard_mod.on_pre_tool_call(
        session_id="child-w1", tool_name="write_file", args={"path": str(wt / ".wave-scratch" / "ys.py")}
    ) is None
    # git -C <wt> push and out-of-root redirect are BLOCKED!
    blk_gitc_push = guard_mod.on_pre_tool_call(
        session_id="child-w1", tool_name="terminal", args={"workdir": str(wt), "command": f"git -C {wt} push origin HEAD"}
    )
    assert blk_gitc_push and blk_gitc_push["action"] == "block"
    blk_redir = guard_mod.on_pre_tool_call(
        session_id="child-w1", tool_name="terminal", args={"workdir": str(wt), "command": "echo x > /tmp/escape.txt"}
    )
    assert blk_redir and blk_redir["action"] == "block"
    guard_mod.on_subagent_stop(parent_session_id="sess-sec", child_session_id="child-w1", status="completed", duration_ms=10)

    # 3. register_yardstick rejects script_path outside repo/worktrees (no arbitrary file copy).
    secret_file = tmp_path / "outside-secret.sh"
    secret_file.write_text("#!/bin/sh\necho secret\n", encoding="utf-8")
    bad_ys = call_wave(
        action="register_yardstick",
        campaign_id="sec-camp",
        name="bad-ys",
        slot="w1",
        target="src/algo.py",
        command="echo 1",
        script_path=str(secret_file),
    )
    assert bad_ys["ok"] is False and "must reside inside" in bad_ys["error"]

    # 4. Rename detection cannot mask protected file deletion (git mv tests/test_algo.py src/moved.py).
    subprocess.run(["git", "-C", str(wt), "mv", "tests/test_algo.py", "src/moved.py"], check=True)
    bad_mv = call_wave(action="evaluate", campaign_id="sec-camp", slot="w1")
    assert bad_mv["ok"] is False and "protected path" in bad_mv["error"]
    subprocess.run(["git", "-C", str(wt), "reset", "--hard", "HEAD"], check=True)

    # 5. Symlink in candidate patch is rejected fail-closed.
    (wt / "src" / "link.py").symlink_to("/etc/hosts")
    bad_sym = call_wave(action="evaluate", campaign_id="sec-camp", slot="w1")
    assert bad_sym["ok"] is False and "symlink" in bad_sym["error"]
    (wt / "src" / "link.py").unlink()

    # 6. Fidelity edge cases:
    # 6a. m=6 with tau ~ 0.60 (3 inversions -> tau = (12-3)/15 = 0.6, p = 0.068 > 0.05) stays UNTESTED, not invalidated!
    noise = fidelity.estimate_noise_floor({"h0": [100.0, 100.1, 99.9]})
    # Permutation with 3 inversions among 6 elements: [0, 2, 1, 5, 3, 4] -> inversions: (2,1), (5,3), (5,4) = 3 -> tau = (12-3)/15 = 0.6
    underpowered = [(f"h{i}", float(g), float(100 + i * 20)) for i, g in enumerate([0, 2, 1, 5, 3, 4])]
    up_res = fidelity.kendall_fidelity_test(underpowered, noise, min_states=6, tau_min=0.5, alpha=0.05)
    assert up_res.status == "untested" and up_res.reason == "insufficient_statistical_power"

    # 6b. lower_is_better rejects non-positive scores (no zero discontinuity).
    with pytest.raises(ValueError, match="strictly positive"):
        fidelity.to_utility(0.0, "lower_is_better")
    with pytest.raises(ValueError, match="strictly positive"):
        fidelity.to_utility(-1.0, "lower_is_better")

    # 6c. Zero-mean signed higher_is_better noise does NOT explode sigma_ucb (old bug produced ~1e9).
    zero_mean_noise = fidelity.estimate_noise_floor({"h0": [-0.01, 0.01, 0.0]}, direction="higher_is_better")
    assert zero_mean_noise.measured is True and zero_mean_noise.sigma_ucb < 10.0
    signed_noise = fidelity.estimate_noise_floor({"h0": [-0.01, 0.01, 0.0], "h1": [10.0, 10.0]}, direction="higher_is_better")
    assert signed_noise.measured is True and signed_noise.sigma_ucb < 0.05

    # 6d. Non-finite scores rejected cleanly.
    with pytest.raises(cleanroom.CleanRoomError, match="Non-finite"):
        cleanroom.parse_metric_score('{"score": NaN}', score_json_key="score")

    # 7. Corrupt JSONL ledger & truncation return valid=False instead of raising JSONDecodeError.
    eng = sys.modules["flex_delegation_pkg.wave_engine"].get_wave_engine()
    lp = eng.waves_dir / "sec-camp" / "ledger.jsonl"
    orig_lines = lp.read_text(encoding="utf-8").splitlines()
    # Truncate last line -> detected by state head anchor!
    lp.write_text("\n".join(orig_lines[:-1]) + "\n", encoding="utf-8")
    trunc = call_wave(action="verify_ledger", campaign_id="sec-camp")
    assert trunc["ok"] is True and trunc["ledger_integrity"]["valid"] is False
    # Append corrupt JSON -> returns valid=False, no 500!
    lp.write_text("\n".join(orig_lines) + "\n{corrupt-json\n", encoding="utf-8")
    corrupt = call_wave(action="verify_ledger", campaign_id="sec-camp")
    assert corrupt["ok"] is True and corrupt["ledger_integrity"]["valid"] is False
    assert any("corrupt JSON" in e for e in corrupt["ledger_integrity"]["errors"])

    # 8. Round-2 fixes:
    # 8a. Spoofed +++ header caught by validate_patch_integrity (not just diff --git line).
    spoof_patch = (
        "diff --git a/src/algo.py b/src/algo.py\n"
        "--- a/src/algo.py\n"
        "+++ b/tests/test_algo.py\n"
        "@@ -1 +1 @@\n"
        "-old\n+new\n"
    )
    with pytest.raises(cleanroom.CleanRoomError, match="protected path"):
        cleanroom.validate_patch_integrity(spoof_patch, allowlisted_paths=["src/**"], protected_paths=["tests/**"])

    # 8b. Hyphen-boundary policy name collision prevented for short names.
    wave_mod = sys.modules["flex_delegation_pkg.wave_engine"]
    assert wave_mod._slot_policy_name("opt", "a-b") != wave_mod._slot_policy_name("opt-a", "b")

    # 8c. read-only policy denies execute_code.
    ro_pol = store_mod.BUILTIN_POLICIES["read-only"]
    assert "execute_code" in ro_pol["deny_tools"]

    # 8d. combine does NOT deadlock on re-entrant _campaign_lock, merges disjoint passing patches,
    #     and rejects failed snapshots!
    r2_root = tmp_path / "r2"
    r2_root.mkdir()
    repo2 = _make_sample_repo(r2_root)
    (repo2 / "src" / "extra.py").write_text("EXTRA = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo2), "add", "src/extra.py"], check=True)
    subprocess.run(["git", "-C", str(repo2), "commit", "-m", "Add extra.py"], check=True)

    # Use a plain-numeric + stderr-emitting benchmark to ALSO test exported gate script parsing!
    (repo2 / "bench_plain.py").write_text(
        "import sys; sys.path.insert(0, 'src')\n"
        "import algo\n"
        "print('progress: warming up', file=sys.stderr)\n"
        "print(f'result throughput {float(algo.SCORE_VALUE)}')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo2), "add", "bench_plain.py"], check=True)
    subprocess.run(["git", "-C", str(repo2), "commit", "-m", "Add plain numeric bench"], check=True)

    assert call_wave(
        action="init",
        campaign_id="comb-camp",
        repo_path=str(repo2),
        metric="rps",
        test_cmd=f"{py} tests/test_algo.py",
        bench_cmd=f"{py} bench_plain.py",
        allowlisted_paths=["src/**"],
        protected_paths=["tests/**", "bench_plain.py"],
        worktree_base=str(tmp_path / "comb-wts"),
    )["ok"] is True
    assert call_wave(action="baseline", campaign_id="comb-camp", repeats=2)["ok"] is True

    s_a = call_wave(action="spawn_slot", campaign_id="comb-camp", slot="a", role="worker")
    s_b = call_wave(action="spawn_slot", campaign_id="comb-camp", slot="b", role="worker")
    wt_a, wt_b = Path(s_a["slot"]["worktree"]), Path(s_b["slot"]["worktree"])

    # Slot A edits src/algo.py; Slot B edits src/extra.py (disjoint!).
    (wt_a / "src" / "algo.py").write_text(
        "SCORE_VALUE = 150.0\ndef compute(n: int) -> int:\n    return n * (n - 1) // 2\n", encoding="utf-8"
    )
    ev_a = call_wave(action="evaluate", campaign_id="comb-camp", slot="a")
    assert ev_a["ok"] is True and ev_a["evaluation"]["passed"] is True

    (wt_b / "src" / "extra.py").write_text("EXTRA = 2\n", encoding="utf-8")
    ev_b = call_wave(action="evaluate", campaign_id="comb-camp", slot="b")
    assert ev_b["ok"] is True and ev_b["evaluation"]["passed"] is True

    # Combine succeeds cleanly without deadlocking!
    comb = call_wave(
        action="combine",
        campaign_id="comb-camp",
        slot="merged",
        eval_ids=[ev_a["evaluation"]["eval_id"], ev_b["evaluation"]["eval_id"]],
    )
    assert comb["ok"] is True
    assert len(comb["applied_cleanly"]) == 2 and comb["conflicts"] == []
    wt_m = Path(comb["slot"]["worktree"])
    assert "SCORE_VALUE = 150.0" in (wt_m / "src" / "algo.py").read_text(encoding="utf-8")
    assert "EXTRA = 2" in (wt_m / "src" / "extra.py").read_text(encoding="utf-8")

    # Exported regression gate works with plain-numeric + stderr-emitting benchmark (verifies raw-string fix)!
    exp_plain = call_wave(action="export_gate", campaign_id="comb-camp", include_unverified=True)
    assert exp_plain["ok"] is True
    plain_run = subprocess.run(
        [py, exp_plain["runner_path"], "--full", "--repeats", "2", "--json"],
        cwd=repo2,
        capture_output=True,
        text=True,
    )
    assert plain_run.returncode == 0, plain_run.stdout + plain_run.stderr
    assert json.loads(plain_run.stdout)["candidate_median"] == 100.0

    # Relative output_dir resolves against repo_path (NOT os.getcwd() / ~/.hermes).
    import os

    prev_cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        exp_rel = call_wave(
            action="export_gate",
            campaign_id="comb-camp",
            output_dir=".wave-gate-rel",
            include_unverified=True,
        )
    finally:
        os.chdir(prev_cwd)
    assert exp_rel["ok"] is True, exp_rel
    assert Path(exp_rel["output_dir"]).resolve() == (repo2 / ".wave-gate-rel").resolve()

    # Plain-text regression gate output names the 95% CI check when regressed_by_ci trips inside noise floor.
    contract_path = Path(exp_rel["output_dir"]) / "contract.json"
    gate_contract = json.loads(contract_path.read_text(encoding="utf-8"))
    gate_contract["effective_sep"] = 0.25  # wide noise floor (±25%) so -10% delta does not trip regressed_by_sep
    gate_contract["min_sep"] = 0.25
    gate_contract["reference_median"] = 100.0
    gate_contract["reference_utility_lcb"] = 99.0  # tight ref LCB so candidate ~90 trips regressed_by_ci
    contract_path.write_text(json.dumps(gate_contract, indent=2), encoding="utf-8")
    orig_algo = (repo2 / "src" / "algo.py").read_text(encoding="utf-8")
    (repo2 / "src" / "algo.py").write_text(
        "SCORE_VALUE = 90.0\ndef compute(n: int) -> int:\n    return n * (n - 1) // 2\n",
        encoding="utf-8",
    )
    ci_fail = subprocess.run(
        [py, exp_rel["runner_path"], "--full", "--repeats", "2"],
        cwd=repo2,
        capture_output=True,
        text=True,
    )
    assert ci_fail.returncode == 1
    assert "[REGRESSION]" in ci_fail.stdout
    assert "95% CI" in ci_fail.stdout
    (repo2 / "src" / "algo.py").write_text(orig_algo, encoding="utf-8")

    # spawn_slot fails fast on an already-verified campaign instead of creating doomed worktrees.
    state_path = wave_mod.get_wave_engine()._state_path("comb-camp")
    st_doc = json.loads(state_path.read_text(encoding="utf-8"))
    st_doc["status"] = "verified"
    state_path.write_text(json.dumps(st_doc, indent=2), encoding="utf-8")
    sp_after = call_wave(action="spawn_slot", campaign_id="comb-camp", slot="late-slot")
    assert sp_after["ok"] is False
    assert "already verified" in sp_after["error"]


# ---- Slice 5: Optional wireproof formal-invariant gate --------------------


def test_wireproof_init_validation_schema_and_autoprotection(hermes_env, tmp_path):
    """init validates wireproof_mode/workflow, auto-promotes, and protects the formal spec tree."""
    _, pkg, _, _ = hermes_env
    wave_mod = sys.modules["flex_delegation_pkg.wave_engine"]
    repo = _make_sample_repo(tmp_path)
    _add_wireproof_workflow(repo)
    stub, _, _ = _make_wireproof_stub(tmp_path)
    py = sys.executable

    def call_wave(**kwargs):
        return json.loads(pkg.flex_wave_tool(kwargs, session_id="sess-wp-init"))

    schema_props = pkg.FLEX_WAVE_SCHEMA["parameters"]["properties"]
    assert schema_props["wireproof_mode"]["enum"] == ["off", "lean", "mock"]
    assert {"wireproof_workflow", "wireproof_bin", "wireproof_lean_bin"} <= set(schema_props)

    base = dict(
        action="init",
        repo_path=str(repo),
        metric="ops",
        test_cmd=f"{py} tests/test_algo.py",
        bench_cmd=f"{py} bench.py",
        score_json_key="score",
        allowlisted_paths=["src/**"],
        worktree_base=str(tmp_path / "wp-wts"),
        wireproof_bin=str(stub),
    )

    bad_mode = call_wave(
        campaign_id="wp-bad-mode", wireproof_workflow=".wave-proof/workflow.toml", wireproof_mode="bogus", **base
    )
    assert bad_mode["ok"] is False and "wireproof_mode" in bad_mode["error"]

    missing_wf = call_wave(campaign_id="wp-missing-wf", wireproof_mode="lean", **base)
    assert missing_wf["ok"] is False and "wireproof_workflow" in missing_wf["error"]

    for cid, wf in (("wp-traversal", "../escape/workflow.toml"), ("wp-absolute", "/abs/workflow.toml")):
        res = call_wave(campaign_id=cid, wireproof_workflow=wf, wireproof_mode="mock", **base)
        assert res["ok"] is False, res
        assert "wireproof" in res["error"].lower() or "path" in res["error"].lower()

    with pytest.raises(wave_mod.WaveError, match="wireproof"):
        wave_mod.get_wave_engine().init_campaign(
            campaign_id="wp-direct-bad",
            repo_path=str(repo),
            metric="ops",
            test_cmd=f"{py} tests/test_algo.py",
            bench_cmd=f"{py} bench.py",
            allowlisted_paths=["src/**"],
            wireproof_workflow=".wave-proof/workflow.toml",
            wireproof_mode="bogus",
        )

    # Providing a workflow while leaving mode at its default "off" auto-promotes to live "lean".
    auto = call_wave(campaign_id="wp-auto", wireproof_workflow=".wave-proof/workflow.toml", **base)
    assert auto["ok"] is True, auto
    assert auto["contract"]["wireproof_mode"] == "lean"
    assert auto["contract"]["wireproof_workflow"] == ".wave-proof/workflow.toml"
    prot = auto["contract"]["protected_paths"]
    assert ".wave-proof/workflow.toml" in prot
    assert ".wave-proof/**" in prot

    mock_c = call_wave(
        campaign_id="wp-mock",
        wireproof_workflow=".wave-proof/workflow.toml",
        wireproof_mode="mock",
        wireproof_lean_bin="/bin/true",
        **base,
    )
    assert mock_c["ok"] is True, mock_c
    assert mock_c["contract"]["wireproof_mode"] == "mock"
    assert mock_c["contract"]["wireproof_bin"] == str(stub)
    assert mock_c["contract"]["wireproof_lean_bin"] == "/bin/true"

    # Campaigns that omit wireproof stay fully backwards compatible.
    off_c = call_wave(campaign_id="wp-off", **base)
    assert off_c["ok"] is True, off_c
    assert off_c["contract"]["wireproof_mode"] == "off"
    assert off_c["contract"]["wireproof_workflow"] == ""


def test_wireproof_protected_workflow_tamper_fails_closed(hermes_env, tmp_path):
    """A worker edit to the auto-protected workflow tree is rejected before any clean-room gate runs."""
    _, pkg, _, _ = hermes_env
    repo = _make_sample_repo(tmp_path)
    _add_wireproof_workflow(repo)
    stub, calls, _ = _make_wireproof_stub(tmp_path)
    py = sys.executable

    def call_wave(**kwargs):
        return json.loads(pkg.flex_wave_tool(kwargs, session_id="sess-wp-tamper"))

    assert call_wave(
        action="init",
        campaign_id="wp-tamper",
        repo_path=str(repo),
        metric="throughput",
        test_cmd=f"{py} tests/test_algo.py",
        bench_cmd=f"{py} bench.py",
        score_json_key="score",
        allowlisted_paths=["src/**"],
        protected_paths=["tests/**", "bench.py"],
        wireproof_workflow=".wave-proof/workflow.toml",
        wireproof_mode="mock",
        wireproof_bin=str(stub),
        worktree_base=str(tmp_path / "wp-tamper-wts"),
    )["ok"] is True
    assert call_wave(action="baseline", campaign_id="wp-tamper", repeats=2)["ok"] is True
    slot = call_wave(action="spawn_slot", campaign_id="wp-tamper", slot="slot-1")
    assert slot["ok"] is True
    wt = Path(slot["slot"]["worktree"])
    calls_before = len(_wireproof_calls(calls))

    (wt / ".wave-proof" / "workflow.toml").write_text('name = "tampered"\n', encoding="utf-8")
    ev = call_wave(action="evaluate", campaign_id="wp-tamper", slot="slot-1", repeats=1)
    assert ev["ok"] is False, ev
    assert "protected path" in ev["error"]
    assert len(_wireproof_calls(calls)) == calls_before


def test_run_wireproof_gate_modes_and_path_jail(hermes_env, tmp_path):
    """run_wireproof_gate resolves workflows inside the cleanroom, appends mode flags, and returns digests."""
    cleanroom = sys.modules["flex_delegation_pkg.cleanroom"]
    stub, calls, _ = _make_wireproof_stub(tmp_path)
    cr = tmp_path / "cleanroom"
    (cr / ".wave-proof").mkdir(parents=True)
    (cr / ".wave-proof" / "workflow.toml").write_text('name = "unit"\n', encoding="utf-8")
    outside = tmp_path / "outside-workflow.toml"
    outside.write_text('name = "outside"\n', encoding="utf-8")
    (cr / "escape.toml").symlink_to(outside)

    disabled = cleanroom.run_wireproof_gate(cr, workflow_path=".wave-proof/workflow.toml", mode="off")
    assert disabled["enabled"] is False and disabled["passed"] is True and disabled["mode"] == "off"
    assert disabled["workflow"] == "" and disabled["verdicts"] == []

    no_workflow = cleanroom.run_wireproof_gate(cr, workflow_path="", mode="mock", wireproof_bin=str(stub))
    assert no_workflow["enabled"] is False and no_workflow["passed"] is True

    with pytest.raises(cleanroom.CleanRoomError, match="Invalid wireproof mode"):
        cleanroom.run_wireproof_gate(cr, workflow_path=".wave-proof/workflow.toml", mode="bogus")

    # Absolute paths, parent traversal, and symlink escapes all fail closed.
    for raw in ("/abs/workflow.toml", "../escape/workflow.toml", "escape.toml"):
        res = cleanroom.run_wireproof_gate(cr, workflow_path=raw, mode="mock", wireproof_bin=str(stub), timeout=30)
        assert res["enabled"] is True and res["passed"] is False, raw
        assert res["error"], raw

    mock_res = cleanroom.run_wireproof_gate(
        cr, workflow_path=".wave-proof/workflow.toml", mode="mock", wireproof_bin=str(stub), timeout=30
    )
    assert mock_res["passed"] is True, json.dumps(mock_res)
    assert mock_res["timed_out"] is False and mock_res["rc"] == 0
    assert mock_res["workflow_name"] == "stub-invariant"
    assert mock_res["composition_digest"] == _WP_DIGEST
    assert mock_res["lock_sha256"] == _WP_LOCK
    assert mock_res["certificate_sha256"] == _WP_CERT
    assert mock_res["receipt_sha256"] == _WP_RECEIPT
    assert mock_res["lean_verifier"] == "mock"
    assert [v["stage"] for v in mock_res["verdicts"]] == ["validated", "lean_verified", "numeric_verified"]
    assert all(v["passed"] is True for v in mock_res["verdicts"])

    logged = _wireproof_calls(calls)[-1]
    assert logged["argv"][0] == "run"
    assert "--mock-lean" in logged["argv"] and "--json" in logged["argv"]
    assert logged["run_dir_exists"] is True
    run_dir = Path(logged["run_dir"]).resolve()
    assert not str(run_dir).startswith(str(cr.resolve()) + os.sep)
    assert not (cr / ".wireproof").exists()

    lean_res = cleanroom.run_wireproof_gate(
        cr,
        workflow_path=".wave-proof/workflow.toml",
        mode="lean",
        wireproof_bin=str(stub),
        lean_bin="/opt/lean/bin/lean",
        timeout=30,
    )
    assert lean_res["passed"] is True, lean_res
    lean_argv = _wireproof_calls(calls)[-1]["argv"]
    assert "--mock-lean" not in lean_argv
    assert lean_argv[lean_argv.index("--lean") + 1] == "/opt/lean/bin/lean"


def test_run_wireproof_gate_fails_closed(hermes_env, tmp_path):
    """Every ambiguous wireproof outcome (missing binary, bad JSON, incomplete status, bad verdicts) fails closed."""
    cleanroom = sys.modules["flex_delegation_pkg.cleanroom"]
    cr = tmp_path / "cleanroom"
    (cr / ".wave-proof").mkdir(parents=True)
    (cr / ".wave-proof" / "workflow.toml").write_text('name = "unit"\n', encoding="utf-8")
    wf = ".wave-proof/workflow.toml"

    missing = cleanroom.run_wireproof_gate(
        cr, workflow_path=wf, mode="mock", wireproof_bin=str(tmp_path / "no-such-wireproof")
    )
    assert missing["passed"] is False and missing["rc"] == -1
    assert "not found" in missing["error"]

    bad_json = _write_stub_script(tmp_path, "wp-bad-json", "print('not json at all')\n")
    res = cleanroom.run_wireproof_gate(cr, workflow_path=wf, mode="mock", wireproof_bin=str(bad_json), timeout=30)
    assert res["passed"] is False and "valid JSON" in res["error"]

    status_stub = _write_stub_script(
        tmp_path,
        "wp-status",
        "import json\n"
        "print(json.dumps({'workflow': 'w', 'status': {'status': 'failed'}, "
        "'verdicts': [{'stage': 'validated', 'passed': True, 'sha256': 'x', 'summary': 'ok'}]}))\n",
    )
    res = cleanroom.run_wireproof_gate(cr, workflow_path=wf, mode="mock", wireproof_bin=str(status_stub), timeout=30)
    assert res["passed"] is False and "expected 'completed'" in res["error"]

    empty_stub = _write_stub_script(
        tmp_path,
        "wp-empty",
        "import json\nprint(json.dumps({'workflow': 'w', 'status': {'status': 'completed'}, 'verdicts': []}))\n",
    )
    res = cleanroom.run_wireproof_gate(cr, workflow_path=wf, mode="mock", wireproof_bin=str(empty_stub), timeout=30)
    assert res["passed"] is False and "no verdicts" in res["error"]

    verdict_stub = _write_stub_script(
        tmp_path,
        "wp-verdict",
        "import json\n"
        "print(json.dumps({'workflow': 'w', 'status': {'status': 'completed'}, "
        "'verdicts': [{'stage': 'lean_verified', 'passed': False, 'sha256': 'x', 'summary': 'tampered'}]}))\n",
    )
    res = cleanroom.run_wireproof_gate(cr, workflow_path=wf, mode="mock", wireproof_bin=str(verdict_stub), timeout=30)
    assert res["passed"] is False and "did not all pass" in res["error"]

    rc_stub = _write_stub_script(
        tmp_path, "wp-rc", "import sys\nsys.stderr.write('statement lock tampered\\n')\nsys.exit(1)\n"
    )
    res = cleanroom.run_wireproof_gate(cr, workflow_path=wf, mode="mock", wireproof_bin=str(rc_stub), timeout=30)
    assert res["passed"] is False and "rc=1" in res["error"]


def test_run_canonical_evaluation_wireproof_gate(hermes_env, tmp_path):
    """Canonical evaluation runs the formal gate after tests and before benchmarks, with distinct failure states."""
    cleanroom = sys.modules["flex_delegation_pkg.cleanroom"]
    stub, calls, fail_marker = _make_wireproof_stub(tmp_path)
    cr = tmp_path / "cleanroom"
    (cr / ".wave-proof").mkdir(parents=True)
    (cr / ".wave-proof" / "workflow.toml").write_text('name = "unit"\n', encoding="utf-8")
    (cr / "test_ok.py").write_text("print('ok')\n", encoding="utf-8")
    (cr / "bench_ok.py").write_text("import json\nprint(json.dumps({'score': 42.0}))\n", encoding="utf-8")
    py = sys.executable
    test_cmd = f"{py} test_ok.py"
    bench_cmd = f"{py} bench_ok.py"
    wf_kwargs = dict(
        wireproof_workflow=".wave-proof/workflow.toml", wireproof_mode="mock", wireproof_bin=str(stub)
    )

    legacy = cleanroom.run_canonical_evaluation(cr, test_cmd=test_cmd, bench_cmd=bench_cmd, repeats=1)
    assert legacy["passed"] is True and legacy["wireproof"] is None
    assert legacy["wireproof_seconds"] == 0.0 and legacy["wireproof_failed"] is False

    ok = cleanroom.run_canonical_evaluation(
        cr, test_cmd=test_cmd, bench_cmd=bench_cmd, repeats=2, timeout=30, **wf_kwargs
    )
    assert ok["passed"] is True, json.dumps(ok)
    assert ok["scores"] == [42.0, 42.0]
    assert ok["wireproof"]["passed"] is True
    assert ok["wireproof"]["composition_digest"] == _WP_DIGEST
    assert ok["wireproof_failed"] is False and ok["wireproof_seconds"] >= 0.0
    assert ok["total_seconds"] >= round(ok["test_seconds"] + ok["wireproof_seconds"], 3)

    calls_before = len(_wireproof_calls(calls))
    fail_marker.touch()
    failed = cleanroom.run_canonical_evaluation(
        cr, test_cmd=test_cmd, bench_cmd=bench_cmd, repeats=1, timeout=30, **wf_kwargs
    )
    assert failed["passed"] is False
    assert failed["test_failed"] is True and failed["timed_out"] is False
    assert failed["wireproof_failed"] is True and failed["wireproof"]["passed"] is False
    assert failed["error"].startswith("wireproof gate failed:")
    assert failed["scores"] == []
    assert len(_wireproof_calls(calls)) == calls_before + 1

    # A failing canonical test short-circuits before the wireproof gate is invoked.
    calls_before = len(_wireproof_calls(calls))
    bad_test = cleanroom.run_canonical_evaluation(
        cr,
        test_cmd=f"{py} -c 'raise SystemExit(3)'",
        bench_cmd=bench_cmd,
        repeats=1,
        timeout=30,
        **wf_kwargs,
    )
    assert bad_test["passed"] is False and bad_test["test_failed"] is True
    assert bad_test["wireproof"] is None and bad_test["wireproof_failed"] is False
    assert len(_wireproof_calls(calls)) == calls_before

    # A wireproof timeout is reported distinctly from a correctness failure.
    fail_marker.unlink()
    sleep_stub = _write_stub_script(tmp_path, "wp-sleep", "import time\ntime.sleep(10)\n")
    timed = cleanroom.run_canonical_evaluation(
        cr,
        test_cmd=test_cmd,
        bench_cmd=bench_cmd,
        repeats=1,
        timeout=1,
        wireproof_workflow=".wave-proof/workflow.toml",
        wireproof_mode="mock",
        wireproof_bin=str(sleep_stub),
    )
    assert timed["passed"] is False and timed["timed_out"] is True
    assert timed["test_failed"] is False and timed["wireproof_failed"] is True
    assert "timed out" in timed["error"]


def test_wireproof_campaign_records_proof_digests_in_ledger(hermes_env, tmp_path):
    """A passing formal gate flows through baseline, evaluate, best, Victory Audit, and the hash-chained ledger."""
    _, pkg, _, _ = hermes_env
    repo = _make_sample_repo(tmp_path)
    _add_wireproof_workflow(repo)
    stub, calls, _ = _make_wireproof_stub(tmp_path)
    py = sys.executable

    def call_wave(**kwargs):
        return json.loads(pkg.flex_wave_tool(kwargs, session_id="sess-wp-ok"))

    init = call_wave(
        action="init",
        campaign_id="wp-ok",
        repo_path=str(repo),
        metric="throughput",
        test_cmd=f"{py} tests/test_algo.py",
        bench_cmd=f"{py} bench.py",
        score_json_key="score",
        allowlisted_paths=["src/**"],
        protected_paths=["tests/**", "bench.py"],
        wireproof_workflow=".wave-proof/workflow.toml",
        wireproof_mode="mock",
        wireproof_bin=str(stub),
        wireproof_lean_bin="/bin/true",
        worktree_base=str(tmp_path / "wp-ok-wts"),
        max_true_evals=20,
    )
    assert init["ok"] is True, init

    base = call_wave(action="baseline", campaign_id="wp-ok", repeats=2)
    assert base["ok"] is True, base
    wp_base = base["baseline"]["wireproof"]
    assert wp_base["enabled"] is True and wp_base["passed"] is True
    assert wp_base["mode"] == "mock"
    assert wp_base["workflow"] == ".wave-proof/workflow.toml"
    assert wp_base["composition_digest"] == _WP_DIGEST
    assert wp_base["lock_sha256"] == _WP_LOCK
    assert wp_base["certificate_sha256"] == _WP_CERT
    assert wp_base["receipt_sha256"] == _WP_RECEIPT
    assert wp_base["lean_verifier"] == "mock" and wp_base["verdicts_count"] == 3

    slot = call_wave(action="spawn_slot", campaign_id="wp-ok", slot="slot-1")
    assert slot["ok"] is True
    wt = Path(slot["slot"]["worktree"])
    (wt / "src" / "algo.py").write_text(
        "SCORE_VALUE = 150.0\ndef compute(n: int) -> int:\n    return n * (n - 1) // 2\n",
        encoding="utf-8",
    )
    ev = call_wave(action="evaluate", campaign_id="wp-ok", slot="slot-1", repeats=1)
    assert ev["ok"] is True, ev
    assert ev["evaluation"]["passed"] is True and ev["evaluation"]["promoted"] is True
    wp_eval = ev["evaluation"]["wireproof"]
    assert wp_eval["composition_digest"] == _WP_DIGEST and wp_eval["verdicts_count"] == 3
    assert ev["best"]["wireproof"]["lock_sha256"] == _WP_LOCK

    vic = call_wave(action="verify_victory", campaign_id="wp-ok", repeats=3)
    assert vic["ok"] is True, vic
    assert vic["audit"]["verdict"] == "confirmed"
    assert vic["audit"]["wireproof"]["composition_digest"] == _WP_DIGEST
    assert vic["audit"]["wireproof"]["receipt_sha256"] == _WP_RECEIPT

    st = call_wave(action="status", campaign_id="wp-ok")
    assert st["ok"] is True
    assert st["state"]["baseline"]["wireproof"]["composition_digest"] == _WP_DIGEST
    assert st["state"]["best"]["wireproof"]["certificate_sha256"] == _WP_CERT
    events = {row.get("event"): row.get("payload") or {} for row in st["recent_ledger"]}
    assert events["baseline_measured"]["wireproof"]["composition_digest"] == _WP_DIGEST
    assert events["cleanroom_eval"]["wireproof"]["lock_sha256"] == _WP_LOCK
    assert events["victory_confirmed"]["wireproof"]["receipt_sha256"] == _WP_RECEIPT
    assert st["ledger_integrity"]["valid"] is True

    logged = _wireproof_calls(calls)
    assert logged and all("--mock-lean" in row["argv"] for row in logged)
    assert all(row["run_dir_exists"] for row in logged)


def test_wireproof_failing_gate_blocks_promotion_and_poisons_failed_hashes(hermes_env, tmp_path):
    """A failing formal gate blocks promotion, marks test_failed, and records the hash as failed."""
    _, pkg, _, _ = hermes_env
    repo = _make_sample_repo(tmp_path)
    _add_wireproof_workflow(repo)
    stub, _, fail_marker = _make_wireproof_stub(tmp_path)
    py = sys.executable

    def call_wave(**kwargs):
        return json.loads(pkg.flex_wave_tool(kwargs, session_id="sess-wp-fail"))

    assert call_wave(
        action="init",
        campaign_id="wp-fail",
        repo_path=str(repo),
        metric="throughput",
        test_cmd=f"{py} tests/test_algo.py",
        bench_cmd=f"{py} bench.py",
        score_json_key="score",
        allowlisted_paths=["src/**"],
        protected_paths=["tests/**", "bench.py"],
        wireproof_workflow=".wave-proof/workflow.toml",
        wireproof_mode="mock",
        wireproof_bin=str(stub),
        worktree_base=str(tmp_path / "wp-fail-wts"),
        max_true_evals=20,
    )["ok"] is True
    assert call_wave(action="baseline", campaign_id="wp-fail", repeats=2)["ok"] is True
    slot = call_wave(action="spawn_slot", campaign_id="wp-fail", slot="slot-1")
    wt = Path(slot["slot"]["worktree"])
    (wt / "src" / "algo.py").write_text(
        "SCORE_VALUE = 150.0\ndef compute(n: int) -> int:\n    return n * (n - 1) // 2\n",
        encoding="utf-8",
    )

    fail_marker.touch()
    ev = call_wave(action="evaluate", campaign_id="wp-fail", slot="slot-1", repeats=1)
    assert ev["ok"] is True, ev
    evaluation = ev["evaluation"]
    assert evaluation["passed"] is False
    assert evaluation["test_failed"] is True
    assert evaluation["promoted"] is False
    assert evaluation["wireproof"]["passed"] is False
    assert "wireproof gate failed" in evaluation["error"]
    assert ev["best"] is None

    st = call_wave(action="status", campaign_id="wp-fail")
    assert evaluation["source_hash"] in st["state"]["failed_hashes"]
    assert st["state"]["best"] is None
    rows = [row for row in st["recent_ledger"] if row.get("event") == "cleanroom_eval"]
    assert rows and rows[0]["payload"]["wireproof"]["passed"] is False
    assert "failed_canonical_eval" in rows[0]["payload"]["promotion_reason"]
    assert "wireproof" in rows[0]["payload"]["promotion_reason"]
    assert st["ledger_integrity"]["valid"] is True


def test_wireproof_export_gate_contract_and_checker(hermes_env, tmp_path):
    """export_gate pins wireproof config + reference digests and the standalone checker enforces the gate."""
    _, pkg, _, _ = hermes_env
    repo = _make_sample_repo(tmp_path)
    _add_wireproof_workflow(repo)
    stub, _, fail_marker = _make_wireproof_stub(tmp_path)
    py = sys.executable

    def call_wave(**kwargs):
        return json.loads(pkg.flex_wave_tool(kwargs, session_id="sess-wp-gate"))

    assert call_wave(
        action="init",
        campaign_id="wp-gate",
        repo_path=str(repo),
        metric="throughput",
        test_cmd=f"{py} tests/test_algo.py",
        bench_cmd=f"{py} bench.py",
        score_json_key="score",
        allowlisted_paths=["src/**"],
        protected_paths=["tests/**", "bench.py"],
        wireproof_workflow=".wave-proof/workflow.toml",
        wireproof_mode="mock",
        wireproof_bin=str(stub),
        worktree_base=str(tmp_path / "wp-gate-wts"),
        max_true_evals=20,
    )["ok"] is True
    assert call_wave(action="baseline", campaign_id="wp-gate", repeats=2)["ok"] is True
    slot = call_wave(action="spawn_slot", campaign_id="wp-gate", slot="slot-1")
    wt = Path(slot["slot"]["worktree"])
    (wt / "src" / "algo.py").write_text(
        "SCORE_VALUE = 150.0\ndef compute(n: int) -> int:\n    return n * (n - 1) // 2\n",
        encoding="utf-8",
    )
    ev = call_wave(action="evaluate", campaign_id="wp-gate", slot="slot-1", repeats=1)
    assert ev["ok"] is True and ev["evaluation"]["promoted"] is True
    vic = call_wave(action="verify_victory", campaign_id="wp-gate", repeats=3)
    assert vic["ok"] is True and vic["audit"]["verdict"] == "confirmed"

    exp = call_wave(action="export_gate", campaign_id="wp-gate")
    assert exp["ok"] is True, exp
    gate_contract = json.loads((Path(exp["output_dir"]) / "contract.json").read_text(encoding="utf-8"))
    assert gate_contract["wireproof_workflow"] == ".wave-proof/workflow.toml"
    assert gate_contract["wireproof_mode"] == "mock"
    assert gate_contract["wireproof_bin"] == str(stub)
    assert gate_contract["wireproof_lean_bin"] == ""
    assert gate_contract["reference_wireproof"]["composition_digest"] == _WP_DIGEST
    assert gate_contract["reference_wireproof"]["lock_sha256"] == _WP_LOCK

    best_patch = Path(call_wave(action="status", campaign_id="wp-gate")["best_patch_path"]).read_text(encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "apply", "-"], input=best_patch, text=True, check=True)

    runner = exp["runner_path"]
    ok_run = subprocess.run([py, runner, "--full", "--repeats", "2", "--json"], cwd=repo, capture_output=True, text=True)
    assert ok_run.returncode == 0, ok_run.stdout + ok_run.stderr
    ok_report = json.loads(ok_run.stdout)
    assert ok_report["passed"] is True
    assert ok_report["wireproof"]["composition_digest"] == _WP_DIGEST

    fail_marker.touch()
    fail_run = subprocess.run([py, runner, "--full", "--repeats", "2", "--json"], cwd=repo, capture_output=True, text=True)
    assert fail_run.returncode == 1, fail_run.stdout + fail_run.stderr
    fail_report = json.loads(fail_run.stdout)
    assert fail_report["passed"] is False
    assert fail_report["reason"] == "wireproof_failed"


def test_wireproof_init_rejects_symlink_escape(hermes_env, tmp_path):
    """init_campaign fails closed when wireproof_workflow symlinks outside the repository."""
    _, pkg, _, _ = hermes_env
    repo = _make_sample_repo(tmp_path)
    outside = tmp_path / "outside.toml"
    outside.write_text('name = "escape"\n', encoding="utf-8")
    (repo / ".wave-proof").mkdir(parents=True, exist_ok=True)
    (repo / ".wave-proof" / "escape.toml").symlink_to(outside)

    py = sys.executable
    res = json.loads(
        pkg.flex_wave_tool(
            {
                "action": "init",
                "campaign_id": "wp-symlink",
                "repo_path": str(repo),
                "metric": "score",
                "direction": "higher_is_better",
                "test_cmd": f"{py} tests/test_algo.py",
                "bench_cmd": f"{py} bench.py",
                "score_json_key": "score",
                "allowlisted_paths": ["src/**"],
                "protected_paths": ["tests/**", "bench.py"],
                "wireproof_workflow": ".wave-proof/escape.toml",
                "wireproof_mode": "mock",
                "worktree_base": str(tmp_path / "wp-sym-wts"),
            },
            session_id="sess-wp-sym",
        )
    )
    assert res["ok"] is False
    assert "outside the repository" in res["error"]


@pytest.mark.skipif(shutil.which("wireproof") is None, reason="wireproof CLI not installed")
def test_run_wireproof_gate_live_mock_example(hermes_env, tmp_path):
    """Live smoke test against the documented wireproof thermal_beam example (mock Lean, no network)."""
    cleanroom = sys.modules["flex_delegation_pkg.cleanroom"]
    examples = Path.home() / "projects" / "wireproof" / "examples" / "thermal_beam"
    if not (examples / "workflow.toml").is_file():
        pytest.skip("wireproof thermal_beam example not available")
    cr = tmp_path / "cleanroom"
    shutil.copytree(examples, cr)
    wireproof_bin = shutil.which("wireproof") or "wireproof"
    res = cleanroom.run_wireproof_gate(
        cr, workflow_path="workflow.toml", mode="mock", wireproof_bin=wireproof_bin, timeout=120
    )
    assert res["passed"] is True, res["error"]
    assert res["timed_out"] is False
    assert len(res["composition_digest"]) == 64
    assert res["lock_sha256"] and res["certificate_sha256"] and res["receipt_sha256"]
    assert res["verdicts"] and all(v["passed"] is True for v in res["verdicts"])

