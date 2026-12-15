"""Statistical fidelity testing, noise-floor estimation, Student-t LCB, and regression gating.

Implements DuoDiscover (arXiv:2610.17184) Section 2.4, Section 3, and Appendix A.1 in pure stdlib:
  - Pooled log-residual relative noise estimation with 95% chi-square UCB and 1% separation floor.
  - Noise-filtered Kendall's tau rank correlation with one-sided permutation test.
  - Student-t lower/upper confidence bounds for candidate selection and regression gates.
"""
from __future__ import annotations

import itertools
import math
import random
import statistics
from dataclasses import asdict, dataclass
from typing import Any, Mapping, Sequence

# Exact chi-square 5% lower quantiles chi^2_{0.05, df} for df = 1..30 (for 95% UCB on sigma).
_CHI2_005: dict[int, float] = {
    1: 0.00393214,
    2: 0.10258659,
    3: 0.35184632,
    4: 0.71072302,
    5: 1.14547623,
    6: 1.63538289,
    7: 2.16734991,
    8: 2.73263679,
    9: 3.32511284,
    10: 3.94029914,
    11: 4.57481308,
    12: 5.22602949,
    13: 5.89186434,
    14: 6.57063138,
    15: 7.26094393,
    16: 7.96164557,
    17: 8.67176020,
    18: 9.39045508,
    19: 10.11701306,
    20: 10.85081139,
    21: 11.59130521,
    22: 12.33801461,
    23: 13.09051419,
    24: 13.84842503,
    25: 14.61140764,
    26: 15.37915658,
    27: 16.15139582,
    28: 16.92787757,
    29: 17.70836618,
    30: 18.49266098,
}

# Exact Student-t 95% one-sided critical values t_{0.95, df} for df = 1..30.
_T_095: dict[int, float] = {
    1: 6.31375151,
    2: 2.91998558,
    3: 2.35336343,
    4: 2.13184679,
    5: 2.01504837,
    6: 1.94318028,
    7: 1.89457861,
    8: 1.85954804,
    9: 1.83311293,
    10: 1.81246112,
    11: 1.79588482,
    12: 1.78228756,
    13: 1.77093340,
    14: 1.76131014,
    15: 1.75305036,
    16: 1.74588368,
    17: 1.73960673,
    18: 1.73406361,
    19: 1.72913281,
    20: 1.72471824,
    21: 1.72074290,
    22: 1.71714437,
    23: 1.71387153,
    24: 1.71088208,
    25: 1.70814076,
    26: 1.70561792,
    27: 1.70328845,
    28: 1.70113093,
    29: 1.69912703,
    30: 1.69726089,
}

_Z_095 = 1.6448536269514722
VALID_DIRECTIONS = ("higher_is_better", "lower_is_better")


def _finite_float(val: Any, label: str = "score") -> float:
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{label} must be finite, got {val!r}")
    return f


def chi2_005(df: int) -> float:
    if df < 1:
        raise ValueError("df must be >= 1")
    if df in _CHI2_005:
        return _CHI2_005[df]
    # Wilson-Hilferty approximation for df > 30.
    term = 1.0 - (2.0 / (9.0 * df)) - _Z_095 * math.sqrt(2.0 / (9.0 * df))
    return max(1e-9, df * (term**3))


def t_095(df: int) -> float:
    if df < 1:
        raise ValueError("df must be >= 1")
    if df in _T_095:
        return _T_095[df]
    z = _Z_095
    return z + (z**3 + z) / (4.0 * df) + (5.0 * z**5 + 16.0 * z**3 + 3.0 * z) / (96.0 * (df**2))


def to_utility(raw_score: float, direction: str = "higher_is_better") -> float:
    """Convert raw metric to a strictly monotonic higher-is-better utility value.

    For `lower_is_better` (latency, CPU time, memory, cost), scores must be strictly positive
    so utility 1/x is positive, monotonic, and log(1/x) = -log(x) preserves exact log-noise scale.
    """
    val = _finite_float(raw_score, "raw_score")
    if direction not in VALID_DIRECTIONS:
        raise ValueError(f"direction must be one of {VALID_DIRECTIONS}, got {direction!r}")
    if direction == "higher_is_better":
        return val
    if val <= 0.0:
        raise ValueError(
            f"lower_is_better metrics must be strictly positive (got {val!r}); "
            "for signed metrics, negate the score and use direction='higher_is_better'."
        )
    return 1.0 / val


def relative_gain(baseline_raw: float, candidate_raw: float, direction: str = "higher_is_better") -> float:
    """Relative improvement fraction (>0 is better; e.g. +0.25 means 25% improvement)."""
    bu = to_utility(baseline_raw, direction)
    cu = to_utility(candidate_raw, direction)
    denom = abs(bu) if abs(bu) > 1e-12 else 1.0
    return (cu - bu) / denom


def speedup_factor(baseline_raw: float, candidate_raw: float, direction: str = "higher_is_better") -> float:
    """Multiplicative speedup (>1.0 is faster/better)."""
    bu = to_utility(baseline_raw, direction)
    cu = to_utility(candidate_raw, direction)
    if bu > 0.0 and cu > 0.0:
        return cu / bu
    return 1.0 + relative_gain(baseline_raw, candidate_raw, direction)


@dataclass(frozen=True)
class NoiseEstimate:
    measured: bool
    sigma_sample: float
    sigma_ucb: float
    effective_sep: float
    min_sep: float
    dof: int
    repeated_snapshots: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def estimate_noise_floor(
    evals_by_hash: Mapping[str, Sequence[float]],
    *,
    direction: str = "higher_is_better",
    min_sep: float = 0.01,
) -> NoiseEstimate:
    """Estimate relative evaluation noise sigma_hat from repeated evaluations of identical snapshots.

    Follows DuoDiscover Appendix A.1:
      - Pool log(u) residuals across all snapshots evaluated >= 2 times (when all utilities > 0).
      - Otherwise pool consistently scaled residuals normalized by dataset max(|u|) (never mixing scales).
      - sigma_ucb is the 95% upper confidence bound on the pooled standard deviation.
      - Pair separation threshold is max(2 * sigma_ucb, min_sep) with default min_sep = 1%.
    """
    min_sep_f = _finite_float(min_sep, "min_sep")
    if min_sep_f <= 0.0 or min_sep_f >= 1.0:
        raise ValueError(f"min_sep must be in (0, 1), got {min_sep!r}")

    groups: list[list[float]] = []
    for scores in evals_by_hash.values():
        vals = [to_utility(float(s), direction) for s in scores if s is not None]
        if len(vals) >= 2:
            groups.append(vals)

    if not groups:
        return NoiseEstimate(
            measured=False,
            sigma_sample=0.0,
            sigma_ucb=0.0,
            effective_sep=min_sep_f,
            min_sep=min_sep_f,
            dof=0,
            repeated_snapshots=0,
        )

    all_positive = all(v > 0.0 for g in groups for v in g)
    global_scale = max((abs(v) for g in groups for v in g), default=1.0)
    if global_scale < 1e-6:
        global_scale = 1.0

    ss = 0.0
    dof = 0
    for vals in groups:
        if all_positive:
            logs = [math.log(v) for v in vals]
            mu = sum(logs) / len(logs)
            ss += sum((x - mu) ** 2 for x in logs)
        else:
            mu = sum(vals) / len(vals)
            ss += sum(((x - mu) / global_scale) ** 2 for x in vals)
        dof += len(vals) - 1

    s2 = ss / dof
    sigma_sample = math.sqrt(max(0.0, s2))
    sigma_ucb = math.sqrt(max(0.0, (dof * s2) / chi2_005(dof)))
    effective_sep = max(2.0 * sigma_ucb, min_sep_f)
    return NoiseEstimate(
        measured=True,
        sigma_sample=sigma_sample,
        sigma_ucb=sigma_ucb,
        effective_sep=effective_sep,
        min_sep=min_sep_f,
        dof=dof,
        repeated_snapshots=len(groups),
    )


@dataclass(frozen=True)
class ConfidenceSummary:
    count: int
    median: float
    mean: float
    std: float
    lcb: float
    ucb: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def student_t_summary(values: Sequence[float]) -> ConfidenceSummary:
    """Compute median, mean, sample std, and one-sided 95% Student-t LCB/UCB."""
    vals = [_finite_float(v, "value") for v in values]
    if not vals:
        raise ValueError("student_t_summary requires at least one value")
    n = len(vals)
    med = float(statistics.median(vals))
    mean = sum(vals) / n
    if n == 1:
        return ConfidenceSummary(count=1, median=med, mean=mean, std=0.0, lcb=mean, ucb=mean)
    std = float(statistics.stdev(vals))
    margin = t_095(n - 1) * (std / math.sqrt(n))
    return ConfidenceSummary(count=n, median=med, mean=mean, std=std, lcb=mean - margin, ucb=mean + margin)


def utility_lcb(raw_values: Sequence[float], direction: str = "higher_is_better") -> ConfidenceSummary:
    """Student-t summary in higher-is-better utility space."""
    return student_t_summary([to_utility(v, direction) for v in raw_values])


@dataclass(frozen=True)
class FidelityResult:
    status: str  # "untested" | "validated" | "invalidated"
    tau: float | None
    p_pos: float | None
    p_neg: float | None
    resolved_pairs: int
    non_tied_pairs: int
    resolved_states: int
    total_paired_states: int
    reason: str
    evidence_needed: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _restricted_tau(
    resolved_pairs: Sequence[tuple[int, int, int]],
    g_vals: Sequence[float],
) -> tuple[float | None, int, int]:
    """Compute Kendall's tau over pre-computed resolved pairs (i, j, sign(f_i - f_j))."""
    nc = 0
    nd = 0
    for i, j, f_sign in resolved_pairs:
        diff_g = g_vals[i] - g_vals[j]
        if abs(diff_g) <= 1e-12:
            continue
        g_sign = 1 if diff_g > 0 else -1
        if g_sign == f_sign:
            nc += 1
        else:
            nd += 1
    total = nc + nd
    if total == 0:
        return None, 0, 0
    return (nc - nd) / total, nc, nd


def kendall_fidelity_test(
    paired_states: Sequence[tuple[str, float, float]],
    noise: NoiseEstimate,
    *,
    direction: str = "higher_is_better",
    yardstick_direction: str = "higher_is_better",
    min_states: int = 6,
    tau_min: float = 0.5,
    alpha: float = 0.05,
    correctness_mismatch: bool = False,
    max_permutations: int = 2000,
    seed: int = 42,
) -> FidelityResult:
    """Run DuoDiscover's noise-filtered Kendall's tau fidelity test (Appendix A.1)."""
    n = len(paired_states)
    if correctness_mismatch:
        return FidelityResult(
            status="invalidated",
            tau=None,
            p_pos=None,
            p_neg=None,
            resolved_pairs=0,
            non_tied_pairs=0,
            resolved_states=0,
            total_paired_states=n,
            reason="correctness_mismatch",
            evidence_needed="Rebuild yardstick so it enforces the same correctness invariants as the true test suite.",
        )

    if not noise.measured:
        return FidelityResult(
            status="untested",
            tau=None,
            p_pos=None,
            p_neg=None,
            resolved_pairs=0,
            non_tied_pairs=0,
            resolved_states=0,
            total_paired_states=n,
            reason="noise_unmeasured",
            evidence_needed="Evaluate at least one snapshot (e.g. baseline) >= 2 times to measure evaluation noise.",
        )

    f_vals = [to_utility(t, direction) for _, _, t in paired_states]
    g_vals = [to_utility(y, yardstick_direction) for _, y, _ in paired_states]
    max_abs_f = max((abs(v) for v in f_vals), default=0.0)
    scale_floor = max(1e-6 * max_abs_f, 1e-9)

    resolved: list[tuple[int, int, int]] = []
    resolved_state_ids: set[int] = set()
    sep = noise.effective_sep
    for i in range(n):
        for j in range(i + 1, n):
            f_bar = 0.5 * (abs(f_vals[i]) + abs(f_vals[j]))
            diff = f_vals[i] - f_vals[j]
            if abs(diff) > sep * max(f_bar, scale_floor):
                f_sign = 1 if diff > 0 else -1
                resolved.append((i, j, f_sign))
                resolved_state_ids.add(i)
                resolved_state_ids.add(j)

    m = len(resolved_state_ids)
    tau_obs, nc, nd = _restricted_tau(resolved, g_vals)
    non_tied = nc + nd
    min_pairs = max(3, min_states - 1)

    if tau_obs is None or non_tied < 1:
        return FidelityResult(
            status="untested",
            tau=None,
            p_pos=None,
            p_neg=None,
            resolved_pairs=len(resolved),
            non_tied_pairs=0,
            resolved_states=m,
            total_paired_states=n,
            reason="insufficient_resolved_pairs",
            evidence_needed=f"Need at least {min_states} noise-resolved distinct states (currently {m}) with non-tied yardstick scores.",
        )

    # One-sided permutation test in both directions (exact for n <= 7, seeded Monte Carlo otherwise).
    ge_count = 0
    le_count = 0
    valid_perms = 0
    if n <= 7:
        for perm in itertools.permutations(g_vals):
            t_p, _, _ = _restricted_tau(resolved, perm)
            if t_p is None:
                continue
            valid_perms += 1
            if t_p >= tau_obs - 1e-12:
                ge_count += 1
            if t_p <= tau_obs + 1e-12:
                le_count += 1
    else:
        rng = random.Random(seed)
        buf = list(g_vals)
        valid_perms = 1
        ge_count = 1
        le_count = 1
        for _ in range(max_permutations):
            rng.shuffle(buf)
            t_p, _, _ = _restricted_tau(resolved, buf)
            if t_p is None:
                continue
            valid_perms += 1
            if t_p >= tau_obs - 1e-12:
                ge_count += 1
            if t_p <= tau_obs + 1e-12:
                le_count += 1

    p_pos = ge_count / valid_perms if valid_perms else 1.0
    p_neg = le_count / valid_perms if valid_perms else 1.0

    # Immediate invalidation on significantly negative correlation (Appendix A.1).
    if tau_obs < 0.0 and p_neg <= alpha and non_tied >= 3:
        return FidelityResult(
            status="invalidated",
            tau=round(tau_obs, 4),
            p_pos=round(p_pos, 4),
            p_neg=round(p_neg, 4),
            resolved_pairs=len(resolved),
            non_tied_pairs=non_tied,
            resolved_states=m,
            total_paired_states=n,
            reason="significantly_negative_tau",
            evidence_needed="Yardstick is anti-correlated with true score; switch to a different kind of yardstick immediately.",
        )

    if m < min_states or non_tied < min_pairs:
        return FidelityResult(
            status="untested",
            tau=round(tau_obs, 4),
            p_pos=round(p_pos, 4),
            p_neg=round(p_neg, 4),
            resolved_pairs=len(resolved),
            non_tied_pairs=non_tied,
            resolved_states=m,
            total_paired_states=n,
            reason="insufficient_resolved_states",
            evidence_needed=(
                f"Need {max(0, min_states - m)} more distinct noise-resolved state(s) and >= {min_pairs} non-tied pairs "
                f"(have m={m}/{min_states}, pairs={non_tied}/{min_pairs}, tau={tau_obs:.2f}, p={p_pos:.3f})."
            ),
        )

    if tau_obs >= tau_min and p_pos <= alpha:
        return FidelityResult(
            status="validated",
            tau=round(tau_obs, 4),
            p_pos=round(p_pos, 4),
            p_neg=round(p_neg, 4),
            resolved_pairs=len(resolved),
            non_tied_pairs=non_tied,
            resolved_states=m,
            total_paired_states=n,
            reason="validated",
            evidence_needed="",
        )

    # Underpowered positive correlation (e.g. m=6 with tau=0.5 has exact p=0.068 > 0.05):
    # keep untested so the worker can gather more evidence rather than killing a good yardstick.
    if tau_obs >= tau_min and p_pos > alpha:
        return FidelityResult(
            status="untested",
            tau=round(tau_obs, 4),
            p_pos=round(p_pos, 4),
            p_neg=round(p_neg, 4),
            resolved_pairs=len(resolved),
            non_tied_pairs=non_tied,
            resolved_states=m,
            total_paired_states=n,
            reason="insufficient_statistical_power",
            evidence_needed=(
                f"tau={tau_obs:.2f} clears {tau_min} but permutation p={p_pos:.3f} > {alpha} at m={m}; "
                "collect more distinct noise-resolved states to validate."
            ),
        )

    return FidelityResult(
        status="invalidated",
        tau=round(tau_obs, 4),
        p_pos=round(p_pos, 4),
        p_neg=round(p_neg, 4),
        resolved_pairs=len(resolved),
        non_tied_pairs=non_tied,
        resolved_states=m,
        total_paired_states=n,
        reason="rank_drift",
        evidence_needed=(
            f"Yardstick failed fidelity threshold with {m} resolved states "
            f"(tau={tau_obs:.2f} < {tau_min}). Rebuild yardstick or switch target."
        ),
    )


def check_regression(
    baseline_raw_median: float,
    noise_sep: float,
    candidate_raw_values: Sequence[float],
    *,
    direction: str = "higher_is_better",
    baseline_utility_lcb: float | None = None,
    min_regression_threshold: float = 0.01,
) -> dict[str, Any]:
    """Check whether candidate measurements regress beyond the noise-aware floor."""
    if not candidate_raw_values:
        raise ValueError("candidate_raw_values must be non-empty")
    cand_raw_summary = student_t_summary(candidate_raw_values)
    cand_util = utility_lcb(candidate_raw_values, direction)
    rel_delta = relative_gain(baseline_raw_median, cand_raw_summary.median, direction)
    threshold = max(float(noise_sep), float(min_regression_threshold))

    regressed_by_sep = rel_delta < -threshold
    regressed_by_ci = (
        baseline_utility_lcb is not None
        and cand_util.count >= 2
        and cand_util.ucb < float(baseline_utility_lcb)
    )
    regressed = regressed_by_sep or regressed_by_ci
    return {
        "passed": not regressed,
        "regressed": regressed,
        "regressed_by_sep": regressed_by_sep,
        "regressed_by_ci": regressed_by_ci,
        "direction": direction,
        "baseline_median": baseline_raw_median,
        "candidate_median": cand_raw_summary.median,
        "candidate_mean": cand_raw_summary.mean,
        "candidate_std": cand_raw_summary.std,
        "relative_delta": round(rel_delta, 6),
        "speedup": round(speedup_factor(baseline_raw_median, cand_raw_summary.median, direction), 6),
        "noise_threshold": round(threshold, 6),
    }
