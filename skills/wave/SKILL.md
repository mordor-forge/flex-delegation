---
name: wave
description: "Run DuoDiscover Wave optimization campaigns and regression gates."
version: 0.4.0
author: Giorgio De Trane
---

# DuoDiscover Wave (`flex-delegation:wave`)

Measurable, traceable, and enforceable codebase optimization and regression-prevention workflow built on [DuoDiscover (`arXiv:2610.17184`)](https://arxiv.org/abs/2610.17184), backed by `flex_wave`'s deterministic clean-room evaluator, Kendall's $\tau$ fidelity test, SHA-256 hash-chained ledger, and path-jailed `flex-delegation` worker policies.

## Core Invariants (Never Bypass)

1. **Never edit target code as the Orchestrator.** Only jailed workers edit code inside their own git worktree (`~/worktrees/<repo>/wave-<cid>-<slot>`).
2. **Never hand-edit or fabricate ledger scores.** `flex_wave` is the sole writer to the append-only hash-chained ledger. Workers are blocked from `flex_wave` at runtime by `policy_guard.py`.
3. **Never trust an untested yardstick permanently.** Every true evaluation automatically re-runs the noise-filtered Kendall's $\tau$ fidelity test (Appendix A.1: $\hat{\sigma}$ from pooled log-residuals at 95% UCB with 1% separation floor; validated at $m \ge 6$, $\tau \ge 0.5$, $p \le 0.05$). When a yardstick flips to `invalidated`, `flex_wave(action="evaluate")` refuses to spend true evals under it — instruct the worker to rebuild its yardstick or pivot target while keeping branch lessons.
4. **Cost-aware fleet economics.** Run parallel workers on fast routes (`code-worker` / `fast-worker`), anti-gaming Critics on `astra-reviewer`, and Victory Auditor on the 3-model `flex-delegation:council` (escalate to `deep-architect` / `neon-deep` only when stakes justify it or the user asks).

---

## Wave 0 — Sentinel: Contract & Baseline

1. Clarify the **optimization contract** with the user (use one compact `clarify` call if any field is ambiguous):
   - Target repository (`repo_path`, `baseline_ref`)
   - Objective `metric`, `direction` (`higher_is_better` or `lower_is_better`), and metric parser (`score_regex` or `score_json_key`)
   - Canonical `test_cmd` (must exit 0) and `bench_cmd`
   - `allowlisted_paths` (mutable source globs) and `protected_paths` (tests, benchmarks, fixtures, harnesses)
   - `integrity_mode` (`development` or `strict`) and `max_true_evals` budget (default `30`)
   - Optional formal-invariant gate: `wireproof_workflow` (repo-relative path to a `wireproof` `workflow.toml`, e.g. `.wave-proof/workflow.toml`; the workflow and its parent tree are auto-protected) and `wireproof_mode` (`"lean"` for live Lean 4, `"mock"` for the offline mock verifier) when the optimization must preserve mathematical, dimensional, algebraic, or queueing invariants. Omit both for campaigns without formal claims.
2. Assess the **optimization task shape** and confirm the `execution_backend` with the user in a multi-choice `clarify` call — put the recommended option **first**:
   - **`subagents` (Recommended when hypotheses are independent):** isolated parallel hill-climbing slots evaluated centrally by `flex_wave`; best when the work decomposes into disjoint algorithmic or micro-optimizations whose gains can be scored independently in separate worktrees.
   - **`swarm`:** shared-board team with `@verifier` and cross-worker handoffs via `flex_swarm`; best when the optimization spans multiple interacting packages/files or benefits from peer coordination and diff verification before expensive clean-room evaluation.
   - If the shape is genuinely ambiguous, recommend `subagents` (the lower-overhead default). Never silently pick `swarm` for an independent micro-optimization fleet.
3. Lock the immutable contract — including the chosen `execution_backend` — and measure the untouched baseline ($k \ge 3$ repeats) to seed the relative noise floor $\hat{\sigma}$ and canonical cost $c_f$:
   ```
   flex_wave(action="init", campaign_id="...", repo_path="/abs/repo", metric="...", direction="...",
             test_cmd="...", bench_cmd="...", allowlisted_paths=[...], protected_paths=[...],
             execution_backend="<subagents|swarm>",
             wireproof_workflow=".wave-proof/workflow.toml", wireproof_mode="lean")  # optional formal gate
   flex_wave(action="baseline", campaign_id="...", repeats=3)
   ```

---

## Wave 1 — Parallel Co-Discovery & Fast Inner Loop

> **`execution_backend="swarm"` campaigns:** keep the same contract, worktrees, yardsticks, and clean-room evaluation, but launch collaborators through `flex_swarm` (non-overlapping `owns`, public `✓ Owns / × Must not touch / ○ Done when` briefs, one `@verifier` per 2–4 workers) instead of a blind `delegate_task` batch. Workers hill-climb in their swarm worktrees, post `diff_ready`, and let `@verifier` gate diffs; you still register every yardstick and call `flex_wave(action="evaluate")` for each promotion candidate. Load `flex-delegation:swarm` for the full coordinator discipline.

1. Provision $N$ (typically 2–4) isolated worktree slots:
   ```
   flex_wave(action="spawn_slot", campaign_id="...", slot="slot-1", role="worker")
   ```
   Each `spawn_slot` automatically creates a path-jailed session policy `wave-<cid>-<slot>` (`writable_roots=[worktree]`, `workdir_roots=[worktree]`, `deny_write_paths=protected_paths`, `deny_tools=["flex_wave", "flex_delegation", "delegate_task"]`) and tags ledger entries with `campaign/wave/slot/role`.
2. Launch the workers for the chosen backend:
   - **`subagents`:** one parallel `delegate_task` batch (`target="code-worker"` or `"fast-worker"`, `policy="wave-<cid>-<slot>"`).
   - **`swarm`:** register the same slices as `flex_swarm(action="add_member")` entries (`owns` = each slot's target paths), include one `@verifier`, and `start` (see the callout above).
   - Assign distinct exploration lenses or let them discover bottlenecks bottom-up without overlapping edits.
   - Instruct every worker explicitly in `context`:
     - Always pass `workdir="<worktree>"` to `terminal` and absolute paths inside `<worktree>` to `write_file`/`patch`.
     - Profile execution, estimate Amdahl cost share $w_T \in [0, 1]$, and pick a focused target region $T$ with real headroom.
     - Build a fast local **yardstick** $g_T$ under `.wave-scratch/` (reduced inputs, profiling harness, filtered timed test subsuite, or static cost model — 10×–50× faster than $c_f$) that verifies local correctness AND outputs a scalar score.
     - When the campaign has a formal invariant, prefer a `kind="cost_model"` yardstick backed by a `wireproof` `LawMap` and use `wireproof rank-connections` to surface dimensionally valid rewrites instead of guessing.
     - Hill-climb $g_T$ inside the fast inner loop (keep edits that clear local noise, revert regressions) and return: target $T$, estimated $w_T$, yardstick command/script path + kind + measured $c_g$, and local yardstick score for its best candidate.
3. Register each discovered yardstick with `flex_wave(action="register_yardstick", ...)` (which computes speedup ratio $r = c_f / c_g$ and Amdahl ceiling $1/(1-w_T)$).

---

## Clean-Room Evaluation & Anti-Gaming Gate

Whenever a worker reaches a milestone on its yardstick:
1. Run deterministic clean-room evaluation:
   ```
   flex_wave(action="evaluate", campaign_id="...", slot="slot-1",
             yardstick="ys-1", yardstick_score=..., repeats=1)
   ```
   `flex_wave` extracts only the allowlisted diff (failing closed on protected edits), runs static anti-gaming heuristics, applies to a pristine cleanroom worktree, runs `test_cmd` + `bench_cmd`, appends to the hash-chained ledger, updates $\hat{\sigma}$, re-runs Kendall's $\tau$ fidelity test, and promotes a new verified best iff gain clears $2\hat{\sigma}$.
   When `wireproof_workflow` is configured, the same evaluation also runs the formal gate between `test_cmd` and `bench_cmd`: statement-locked Lean 4 proofs (`--lean`, or `--mock-lean` in `mock` mode) plus the sandboxed numeric check. A missing binary, timeout, non-`completed` workflow, or any failing verdict fails the candidate closed (`test_failed=True`, hash recorded in `failed_hashes`, no promotion), and the composition/lock/certificate/receipt SHA-256 digests are written to the snapshot, best record, and ledger.
2. For any promoted candidate or flagged `gaming_warnings`, run a quick read-only **Critic** (`target="astra-reviewer"`, `policy="read-only"`) inspecting the snapshot patch for benchmark gaming (input-keyed lookup tables, timer manipulation, loosened tolerances, dead-code elimination tricks, skipped checks) and adversarial yardstick blindspots.
3. Act on fidelity transitions immediately:
   - **`validated`** ($\tau \ge 0.5, p \le 0.05, m \ge 6$): trust the yardstick and let the worker climb deeper.
   - **`invalidated`** (rank drift, negative $\tau$, or correctness mismatch): brief the worker via `delegate_task(action="steer")` or next wave to rebuild its yardstick (or switch target) without discarding branch lessons.

---

## Wave $k$ — Transfer, Combine, & Plateau Diagnosis

Between waves (`flex_wave(action="advance_wave", ...)`):
- **Transfer (cross-seed):** Call `flex_wave(action="transfer", campaign_id="...", slot="slot-2")` (or `spawn_slot(..., seed_from_best=True)`) so workers climb from the latest verified best rather than stale baseline.
- **Combine:** When 2+ distinct confirmed snapshots improve disjoint targets, call `flex_wave(action="combine", campaign_id="...", slot="combine-1", eval_ids=["eval-0002", "eval-0005"])` and dispatch a Combiner worker (`target="code-worker"`, `policy="wave-<cid>-combine-1"`) to reconcile the patches and verify on cleanroom.
- **Analyst on plateaus:** If a full wave produces zero confirmed gains, summon a read-only **Analyst** (`target="fast-worker"`, `policy="read-only"`, or `neon-deep` if user approves escalation) over `flex_wave(action="status")` + recent ledger to diagnose fleet blindspots and return concrete steering directives.
- **Retire** stalled or redundant slots via `advance_wave(..., retire_slots=[...])` so session policies stay tidy.

---

## Final Gate — Victory Auditor & Regression Lock

Before delivering optimized code to the user:
1. Run an independent **Victory Audit** (default: 3-model `flex-delegation:council` with `policy="read-only"`, or `astra-reviewer` if requested) inspecting:
   - `flex_wave(action="status")` and `best_patch_path`
   - Contract compliance, anti-gaming rules, maintainability, and test integrity
2. Trigger deterministic from-scratch confirmation ($k \ge 3$ clean-room repeats + full SHA-256 ledger chain check):
   ```
   flex_wave(action="verify_victory", campaign_id="...", repeats=3, auditor_notes="...")
   ```
   If `verdict == "rejected"`, resume the fleet to fix the findings; never report an unverified gain. When `wireproof_workflow` is configured, `verify_victory` re-runs the formal gate from scratch and records its proof digests in the audit.
3. Export the **traceable regression gate** into the repository (with user authorization before committing):
   ```
   flex_wave(action="export_gate", campaign_id="...")
   ```
   This writes `.wave-gate/`:
   - `contract.json` — locked metric, commands, $\hat{\sigma}$ noise floor, Student-$t$ LCB, ledger head hash, validated yardsticks, and (when configured) `wireproof_workflow` / `wireproof_mode` / `reference_wireproof` digests.
   - `yardsticks/` — copied validated fast proxy scripts.
   - `check_regression.py` — standalone zero-dependency CI/pre-PR checker:
     - `python3 .wave-gate/check_regression.py --fast` (fast PR screen via validated yardsticks)
     - `python3 .wave-gate/check_regression.py --full --repeats 3` (noise-aware canonical regression gate; re-runs the configured wireproof formal gate after `test_cmd` and exits 1 with reason `wireproof_failed` on a formal or numeric failure)
