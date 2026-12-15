"""Typed decision client: configurable primary Decisions API with OpenAI-compatible fallback.

The primary Decisions API endpoint answers a DAG of typed questions
(``noul`` / ``choice`` / ``score``) about an arbitrary state blob.  When it
rate-limits (HTTP 429), becomes unavailable (HTTP 503), or is unconfigured,
this module spills over to an OpenAI-compatible chat completions endpoint
(defaulting to DeepSeek ``deepseek-flash``) using a JSON-only chat prompt
(``reasoning_effort="none"``, ``temperature=0``):

* Primary is used while its endpoint URL and credentials (static Bearer key or
  OAuth2 client-credentials) are configured and no cooldown is active.
* HTTP 429 / 503 (or missing primary URL/credentials) starts a monotonic
  cooldown and spills the same questions to the OpenAI-compatible fallback.
* Once the clock reaches ``cooldown_until`` the client returns to primary.

Design constraints:

* Standard library only (``urllib.request`` / ``urllib.parse`` / ``ssl`` /
  ``json`` / ``os`` / ``time`` / ``threading``).  No Hermes core imports.
* TLS verification is never disabled.  ``SSL_CERT_FILE`` / ``SSL_CERT_DIR`` are
  honoured through :func:`ssl.create_default_context` and an explicit
  ``load_verify_locations`` when ``SSL_CERT_FILE`` is set.
* API keys and OAuth2 client secrets are read from the environment on each
  request and never logged, returned, or embedded in error messages (transport
  errors are redacted).
* ``now_fn`` and ``transport_fn`` are injectable so tests are deterministic and
  never touch the network.
"""
from __future__ import annotations

import json
import math
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any, Callable, Optional

from .store import FlexDelegationError

__all__ = [
    "DecisionClient",
    "DecisionError",
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_DECISION_CLIENT_SECRET_ENV",
    "DEFAULT_DECISION_KEY_ENV",
    "DEFAULT_DECISION_MODEL",
    "DEFAULT_DECISION_URL",
    "DEFAULT_FALLBACK_KEY_ENV",
    "DEFAULT_FALLBACK_MODEL",
    "DEFAULT_FALLBACK_URL",
    "DEFAULT_MAX_ENTROPY",
    "DEFAULT_MIN_CONFIDENCE",
    "DEFAULT_SYSTEMONE_MODEL",
    "DEFAULT_SYSTEMONE_URL",
    "NOUL_AMBIGUOUS_HIGH",
    "NOUL_AMBIGUOUS_LOW",
    "SWARM_MODEL_PRESETS",
    "VALID_QUESTION_TYPES",
    "CONFIG_ENV_NAMES",
    "env_source",
    "classify_ticket",
    "evaluate_confidence_gate",
    "get_decision_client",
    "recommend_swarm_models",
    "reset_decision_client",
    "validate_question_dag",
]

DEFAULT_DECISION_URL = ""
DEFAULT_DECISION_MODEL = "gemini-decision-2"
DEFAULT_DECISION_KEY_ENV = "FLEX_DECIDE_API_KEY"
DEFAULT_DECISION_TOKEN_URL = ""
DEFAULT_DECISION_CLIENT_ID = ""
DEFAULT_DECISION_CLIENT_SECRET_ENV = "FLEX_DECIDE_CLIENT_SECRET"

DEFAULT_FALLBACK_URL = "https://api.deepseek.com/chat/completions"
DEFAULT_FALLBACK_MODEL = "deepseek-flash"
DEFAULT_FALLBACK_KEY_ENV = "DEEPSEEK_API_KEY"

# Backwards-compatible aliases
DEFAULT_SYSTEMONE_URL = DEFAULT_DECISION_URL
DEFAULT_SYSTEMONE_MODEL = DEFAULT_DECISION_MODEL

DEFAULT_COOLDOWN_SECONDS = 30.0
DEFAULT_MIN_CONFIDENCE = 0.75
DEFAULT_MAX_ENTROPY = 0.35

VALID_QUESTION_TYPES = ("noul", "choice", "score")
NOUL_AMBIGUOUS_LOW = 0.35
NOUL_AMBIGUOUS_HIGH = 0.65

# A confidently unique choice requires a threshold strictly above chance.
if not 0.5 < DEFAULT_MIN_CONFIDENCE <= 1.0:  # pragma: no cover - import-time invariant
    raise RuntimeError("DEFAULT_MIN_CONFIDENCE must be in (0.5, 1.0] to guarantee a unique confident choice.")

# ---------------------------------------------------------------------------
# environment resolution (Hermes profile secret scope aware)
# ---------------------------------------------------------------------------

# Non-secret configuration variables. Their values identify a backend; they are safe to report and
# to key the per-configuration client cache on. Secret *values* are never part of this list.
CONFIG_ENV_NAMES = (
    "FLEX_DECIDE_URL",
    "FLEX_DECIDE_MODEL",
    "FLEX_DECIDE_TOKEN_URL",
    "FLEX_DECIDE_CLIENT_ID",
    "FLEX_DECIDE_CLIENT_SECRET_ENV",
    "FLEX_DECIDE_FALLBACK_URL",
    "FLEX_DECIDE_FALLBACK_MODEL",
    "FLEX_DECIDE_FALLBACK_KEY_ENV",
)

_UNSET = object()
_SECRET_SCOPE_MODULE: Any = _UNSET


def _secret_scope_module() -> Any:
    """Return Hermes' ``agent.secret_scope`` module when running inside Hermes, else ``None``.

    A multiplexed Hermes gateway (``gateway.multiplex_profiles: true``) serves several profiles from
    one process: ``os.environ`` holds only the *launch* profile's ``.env`` and every other profile's
    ``.env`` is installed per turn as a secret scope. Reading ``os.environ`` directly therefore misses
    a routed profile's ``FLEX_DECIDE_*`` settings (or, worse, sees another profile's).
    """
    global _SECRET_SCOPE_MODULE
    if _SECRET_SCOPE_MODULE is _UNSET:
        try:
            import importlib

            module = importlib.import_module("agent.secret_scope")
            if not callable(getattr(module, "get_secret", None)):
                module = None
        except Exception:  # noqa: BLE001 - standalone use (tests, CLI) has no Hermes runtime
            module = None
        _SECRET_SCOPE_MODULE = module
    return _SECRET_SCOPE_MODULE


def _read_env(name: str, default: str = "") -> str:
    """Resolve env var *name* through the active Hermes profile scope, falling back to ``os.environ``.

    Inside Hermes this delegates to ``agent.secret_scope.get_secret`` (profile ``.env`` overlay, with
    ``os.environ`` fallback only when that is not another profile's value). When a multiplexed
    gateway has no scope installed, it fails closed to *default* rather than reading a foreign
    profile's process environment.
    """
    module = _secret_scope_module()
    if module is not None:
        try:
            value = module.get_secret(name, None)
        except Exception:  # noqa: BLE001 - UnscopedSecretError: never fall back to os.environ
            return default
        return default if value is None else str(value)
    value = os.environ.get(name)
    return default if value is None else value


def env_source() -> dict[str, Any]:
    """Describe where ``FLEX_DECIDE_*`` settings resolve from (no values, only provenance)."""
    module = _secret_scope_module()
    if module is None:
        return {"config_source": "os.environ", "profile_scope_active": False, "multiplex_active": False}
    scope_active = False
    multiplex = False
    try:
        scope_active = module.current_secret_scope() is not None
    except Exception:  # noqa: BLE001
        scope_active = False
    try:
        multiplex = bool(module.is_multiplex_active())
    except Exception:  # noqa: BLE001
        multiplex = False
    return {
        "config_source": "hermes_profile_scope" if scope_active else "os.environ",
        "profile_scope_active": scope_active,
        "multiplex_active": multiplex,
    }


def _config_fingerprint() -> tuple[str, ...]:
    return tuple(_read_env(name, "").strip() for name in CONFIG_ENV_NAMES)


_SPILL_STATUSES = frozenset({429, 503})
_MAX_ERROR_BODY = 300
_USER_AGENT = "flex-delegation-decision-client/1.0"

#: Proven free/paid flex-delegation preset targets available for swarm roles.
SWARM_MODEL_PRESETS: dict[str, dict[str, str]] = {
    "fast-worker": {
        "provider": "deepseek",
        "model": "deepseek-flash",
        "cost_tier": "paid",
        "description": "Fast, low-cost general worker for triage, research, and routine tasks.",
    },
    "hydrogen-worker": {
        "provider": "google-ai-ultra",
        "model": "gemini-4-hydrogen",
        "cost_tier": "paid",
        "description": "Balanced multimodal worker for general reasoning, analysis, and tool use.",
    },
    "astra-worker": {
        "provider": "openai-codex",
        "model": "gpt-6.3-astra",
        "cost_tier": "paid",
        "description": "Strong general coding and execution worker.",
    },
    "astra-reviewer": {
        "provider": "openai-codex",
        "model": "gpt-6.3-astra",
        "cost_tier": "paid",
        "description": "Independent second-opinion code, architecture, and UI reviewer.",
    },
    "code-worker": {
        "provider": "deepseek",
        "model": "deepseek-flash",
        "cost_tier": "paid",
        "description": "Fast, cost-effective coder/tester scoped to file, terminal, and code execution.",
    },
    "deep-architect": {
        "provider": "anthropic",
        "model": "claude-opus-5-5",
        "cost_tier": "paid",
        "description": "Frontier architect and hard-coding escalation for complex design and debugging.",
    },
    "sonnet-worker": {
        "provider": "anthropic",
        "model": "claude-sonnet-5-5",
        "cost_tier": "paid",
        "description": "High-capability coding, writing, and analysis worker.",
    },
    "neon-deep": {
        "provider": "google-ai-ultra",
        "model": "gemini-4-neon",
        "cost_tier": "paid",
        "description": "Long-context synthesis, multi-log audit, and deep security/code reviewer.",
    },
    "local-worker": {
        "provider": "ollama",
        "model": "qwen3.5:32b",
        "cost_tier": "free",
        "description": "Free local Ollama worker for privacy-sensitive or offline tasks.",
    },
}


class DecisionError(FlexDelegationError):
    """Actionable failure from DAG validation, the confidence gate, or a decision call."""


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _coerce_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _level_label(value: Any) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _choice_options(criteria: Any, key: str) -> list[str]:
    if isinstance(criteria, Mapping):
        raw = list(criteria.keys())
    elif isinstance(criteria, (list, tuple)):
        raw = list(criteria)
    else:
        raw = []
    options: list[str] = []
    for option in raw:
        if not isinstance(option, str) or not option.strip():
            raise DecisionError(f"Question {key!r}: choice criteria options must be non-empty strings.")
        if option not in options:
            options.append(option)
    return options


def _score_levels(criteria: Any) -> list[str]:
    if isinstance(criteria, Mapping):
        raw = list(criteria.keys())
    elif isinstance(criteria, (list, tuple)):
        raw = list(criteria)
    else:
        raw = [0, 1]
    labels = [_level_label(item) for item in raw]
    deduped: list[str] = []
    for label in labels:
        if label not in deduped:
            deduped.append(label)
    return deduped or ["0", "1"]


def _normalize_distribution(probabilities: Mapping[str, float]) -> Optional[dict[str, float]]:
    """Normalize non-negative weights so the result sums to exactly 1.0."""
    total = sum(v for v in probabilities.values() if v > 0)
    if total <= 0:
        return None
    out = {key: max(0.0, float(value)) / total for key, value in probabilities.items()}
    top = max(out, key=lambda key: out[key])
    rest = sum(value for key, value in out.items() if key != top)
    out[top] = max(0.0, 1.0 - rest)
    return out


def _shannon_entropy(probabilities: Mapping[str, float]) -> float:
    values = [float(p) for p in probabilities.values() if float(p) > 0]
    if len(values) <= 1:
        return 0.0
    total = sum(values)
    if total <= 0:
        return 1.0
    entropy = -sum((p / total) * math.log2(p / total) for p in values)
    return entropy / math.log2(len(values))


def _answer_entropy(answer: Mapping[str, Any]) -> float:
    qtype = answer.get("type")
    if qtype == "noul":
        raw_probability = _coerce_float(answer.get("noul"), 0.5)
        probability = _clamp(0.5 if raw_probability is None else raw_probability)
        if probability <= 0.0 or probability >= 1.0:
            return 0.0
        return round(-(probability * math.log2(probability) + (1.0 - probability) * math.log2(1.0 - probability)), 6)
    probabilities = answer.get("probabilities")
    if isinstance(probabilities, Mapping) and probabilities:
        return round(_shannon_entropy({str(k): float(v) for k, v in probabilities.items()}), 6)
    return 0.0


def _deep_copy_json(value: Any, label: str) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise DecisionError(f"{label} is not JSON-serializable: {exc}") from exc


def _state_text(state: Any) -> str:
    if isinstance(state, str):
        return state
    try:
        return json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True)
    except (TypeError, ValueError):
        return str(state)


def _validate_thresholds(min_confidence: Any, max_entropy: Any) -> None:
    min_conf = _coerce_float(min_confidence)
    max_ent = _coerce_float(max_entropy)
    if min_conf is None or not 0.0 <= min_conf <= 1.0:
        raise DecisionError(f"min_confidence must be a number in [0.0, 1.0] (got {min_confidence!r}).")
    if max_ent is None or max_ent < 0.0:
        raise DecisionError(f"max_entropy must be a non-negative number (got {max_entropy!r}).")


# ---------------------------------------------------------------------------
# DAG validation
# ---------------------------------------------------------------------------


def validate_question_dag(questions: dict[str, dict[str, Any]]) -> list[str]:
    """Validate typed questions and return a deterministic topological order.

    Every question needs a ``type`` in ``("noul", "choice", "score")`` and
    non-empty ``instructions``.  ``choice`` questions need a non-empty mapping
    or list of at least two options in ``criteria``.  Optional ``depends_on``
    (a key or list of keys) must reference known questions and the graph must
    be acyclic (Kahn's algorithm).
    """
    if not isinstance(questions, Mapping) or not questions:
        raise DecisionError("questions must be a non-empty mapping of question key -> question spec.")

    keys: list[str] = []
    for key in questions:
        if not isinstance(key, str) or not key.strip():
            raise DecisionError("Question keys must be non-empty strings.")
        keys.append(key)

    for key in keys:
        spec = questions[key]
        if not isinstance(spec, Mapping):
            raise DecisionError(f"Question {key!r} must be a mapping.")
        qtype = spec.get("type")
        if qtype not in VALID_QUESTION_TYPES:
            raise DecisionError(
                f"Question {key!r} has invalid type {qtype!r}; use one of {', '.join(VALID_QUESTION_TYPES)}."
            )
        instructions = spec.get("instructions")
        if not isinstance(instructions, str) or not instructions.strip():
            raise DecisionError(f"Question {key!r} needs non-empty instructions.")
        if qtype == "choice":
            options = _choice_options(spec.get("criteria"), key)
            if len(options) < 2:
                raise DecisionError(f"Question {key!r}: choice criteria must contain at least two options.")

    dependencies: dict[str, list[str]] = {}
    for key in keys:
        raw = questions[key].get("depends_on")
        if raw is None:
            dependencies[key] = []
        elif isinstance(raw, str):
            if not raw.strip():
                raise DecisionError(f"Question {key!r}: depends_on must not be an empty string.")
            dependencies[key] = [raw.strip()]
        elif isinstance(raw, (list, tuple)):
            cleaned: list[str] = []
            for dep in raw:
                if not isinstance(dep, str) or not dep.strip():
                    raise DecisionError(f"Question {key!r}: depends_on entries must be non-empty strings.")
                if dep.strip() not in cleaned:
                    cleaned.append(dep.strip())
            dependencies[key] = cleaned
        else:
            raise DecisionError(f"Question {key!r}: depends_on must be a string or list of strings.")

        unknown = [dep for dep in dependencies[key] if dep not in questions]
        if unknown:
            raise DecisionError(f"Question {key!r} depends on unknown question(s): {', '.join(repr(d) for d in unknown)}.")
        if key in dependencies[key]:
            raise DecisionError(f"Question {key!r} cannot depend on itself.")

    indegree = {key: len(dependencies[key]) for key in keys}
    children: dict[str, list[str]] = {key: [] for key in keys}
    for key in keys:
        for dep in dependencies[key]:
            children[dep].append(key)

    ready = [key for key in keys if indegree[key] == 0]
    order: list[str] = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)

    if len(order) != len(keys):
        cyclic = [key for key in keys if indegree[key] > 0]
        raise DecisionError(f"Question dependency cycle detected among: {', '.join(repr(k) for k in cyclic)}.")
    return order


# ---------------------------------------------------------------------------
# confidence gate
# ---------------------------------------------------------------------------


def evaluate_confidence_gate(
    answers: dict[str, Any],
    diagnostics: dict[str, Any] | None = None,
    *,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    max_entropy: float = DEFAULT_MAX_ENTROPY,
) -> dict[str, Any]:
    """Decide whether answers need escalation to a stronger model.

    Escalates when a ``choice`` answer reports confidence below
    ``min_confidence``, a ``noul`` probability lands in the ambiguous band
    (``0.35 < p < 0.65``), or ``diagnostics.samples.policy.first_read_entropy``
    for a question exceeds ``max_entropy``.  ``min_observed_confidence`` is the
    smallest confidence observed (``max(p, 1-p)`` for ``noul``; score answers
    contribute their confidence when present).
    """
    if not isinstance(answers, Mapping):
        raise DecisionError("answers must be a mapping of question key -> answer.")
    _validate_thresholds(min_confidence, max_entropy)
    min_conf = float(min_confidence)
    max_ent = float(max_entropy)

    entropy_map: Mapping[str, Any] = {}
    if isinstance(diagnostics, Mapping):
        samples = diagnostics.get("samples")
        if isinstance(samples, Mapping):
            policy = samples.get("policy")
            if isinstance(policy, Mapping):
                raw_entropy = policy.get("first_read_entropy")
                if isinstance(raw_entropy, Mapping):
                    entropy_map = raw_entropy

    reasons: list[str] = []
    observed: list[float] = []
    for key, answer in answers.items():
        label = repr(key)
        if not isinstance(answer, Mapping):
            reasons.append(f"answer {label} is not an object")
            observed.append(0.0)
            continue
        qtype = answer.get("type")
        if qtype == "choice":
            confidence = _clamp(_coerce_float(answer.get("confidence"), 0.0) or 0.0)
            observed.append(confidence)
            if confidence < min_conf:
                reasons.append(f"choice {label} confidence {confidence:.3f} < {min_conf:.3f}")
        elif qtype == "noul":
            raw_probability = _coerce_float(answer.get("noul"), 0.5)
            probability = _clamp(0.5 if raw_probability is None else raw_probability)
            observed.append(max(probability, 1.0 - probability))
            if NOUL_AMBIGUOUS_LOW < probability < NOUL_AMBIGUOUS_HIGH:
                reasons.append(
                    f"noul {label} probability {probability:.3f} is ambiguous "
                    f"({NOUL_AMBIGUOUS_LOW:.2f} < p < {NOUL_AMBIGUOUS_HIGH:.2f})"
                )
        elif qtype == "score":
            confidence = _coerce_float(answer.get("confidence"), None)
            if confidence is not None:
                observed.append(_clamp(confidence))
        else:
            reasons.append(f"answer {label} has invalid type {qtype!r}")
            observed.append(0.0)

        entropy = _coerce_float(entropy_map.get(key), None)
        if entropy is not None and entropy > max_ent:
            reasons.append(f"entropy for {label} is {entropy:.3f} > {max_ent:.3f}")

    return {
        "needs_escalation": bool(reasons),
        "reasons": reasons,
        "min_observed_confidence": round(min(observed), 6) if observed else 1.0,
    }


# ---------------------------------------------------------------------------
# normalization of provider answers
# ---------------------------------------------------------------------------


def _normalize_noul(raw: Mapping[str, Any]) -> dict[str, Any]:
    raw_probability = _coerce_float(raw.get("noul"), 0.5)
    return {"type": "noul", "noul": _clamp(0.5 if raw_probability is None else raw_probability)}


def _normalize_choice(raw: Mapping[str, Any], options: list[str], key: str) -> dict[str, Any]:
    if len(options) < 2:
        raise DecisionError(f"Question {key!r}: choice criteria must contain at least two options.")

    raw_probabilities = raw.get("probabilities")
    weights: dict[str, float] = {}
    if isinstance(raw_probabilities, Mapping):
        for option in options:
            value = _coerce_float(raw_probabilities.get(option), 0.0) or 0.0
            weights[option] = value if value > 0 else 0.0

    choice = raw.get("choice")
    if not isinstance(choice, str) or choice not in options:
        if any(weight > 0 for weight in weights.values()):
            choice = max(options, key=lambda option: weights.get(option, 0.0))
        else:
            # Invalid and uninformed: keep the schema valid but force escalation.
            choice = options[0]
            normalized = _normalize_distribution({option: 1.0 for option in options}) or {
                option: 1.0 / len(options) for option in options
            }
            return {"type": "choice", "choice": choice, "confidence": 0.0, "probabilities": normalized}

    probabilities = _normalize_distribution(weights)
    confidence = _coerce_float(raw.get("confidence"), None)
    if probabilities is None:
        if confidence is None:
            # No probabilities and no confidence: report maximum uncertainty.
            probabilities = {option: 1.0 / len(options) for option in options}
        else:
            confidence = _clamp(confidence)
            remainder = (1.0 - confidence) / (len(options) - 1)
            probabilities = {option: (confidence if option == choice else remainder) for option in options}
            probabilities = _normalize_distribution(probabilities) or probabilities
        if confidence is None:
            confidence = probabilities.get(choice, 0.0)
    else:
        # Never claim more confidence than the model's own mass on the chosen option.
        mass = probabilities.get(choice, 0.0)
        confidence = mass if confidence is None else min(_clamp(confidence), mass)
    return {
        "type": "choice",
        "choice": choice,
        "confidence": _clamp(confidence),
        "probabilities": probabilities,
    }


def _normalize_score(raw: Mapping[str, Any], criteria: Any) -> dict[str, Any]:
    levels = _score_levels(criteria)
    numeric = {}
    for level in levels:
        value = _coerce_float(level, None)
        if value is not None:
            numeric[level] = value

    score = _coerce_float(raw.get("score"), None)
    if score is None:
        chosen = max(numeric, key=lambda level: numeric[level]) if numeric else levels[-1]
        score = numeric.get(chosen, float(len(levels) - 1))
    else:
        chosen = next((level for level, value in numeric.items() if abs(value - score) < 1e-9), None)
        if chosen is None and numeric:
            chosen = min(numeric, key=lambda level: abs(numeric[level] - score))
        if chosen is None:
            index = max(0, min(len(levels) - 1, int(round(score))))
            chosen = levels[index]

    raw_probabilities = raw.get("probabilities")
    weights: dict[str, float] = {}
    if isinstance(raw_probabilities, Mapping):
        for level in levels:
            value = _coerce_float(raw_probabilities.get(level), 0.0) or 0.0
            weights[level] = value if value > 0 else 0.0

    confidence = _coerce_float(raw.get("confidence"), None)
    probabilities = _normalize_distribution(weights)
    if probabilities is None:
        if confidence is None:
            probabilities = {level: 1.0 / len(levels) for level in levels}
        else:
            confidence = _clamp(confidence)
            remainder = (1.0 - confidence) / max(1, len(levels) - 1)
            probabilities = {level: (confidence if level == chosen else remainder) for level in levels}
            probabilities = _normalize_distribution(probabilities) or probabilities
        if confidence is None:
            confidence = probabilities.get(chosen, 0.0)
    elif confidence is not None:
        confidence = min(_clamp(confidence), probabilities.get(chosen, 0.0))
    else:
        confidence = probabilities.get(chosen, 0.0)
    return {
        "type": "score",
        "score": float(score),
        "confidence": _clamp(confidence),
        "probabilities": probabilities,
    }


def _normalize_answers(questions: Mapping[str, Any], raw_answers: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    answers: dict[str, dict[str, Any]] = {}
    for key, spec in questions.items():
        qtype = spec.get("type") if isinstance(spec, Mapping) else None
        raw = raw_answers.get(key)
        if not isinstance(raw, Mapping):
            raw = {}
        if qtype == "noul":
            answers[key] = _normalize_noul(raw)
        elif qtype == "choice":
            answers[key] = _normalize_choice(raw, _choice_options(spec.get("criteria"), key), key)
        elif qtype == "score":
            answers[key] = _normalize_score(raw, spec.get("criteria") if isinstance(spec, Mapping) else None)
        else:  # pragma: no cover - guarded by validate_question_dag
            raise DecisionError(f"Question {key!r} has invalid type {qtype!r}.")
    return answers


def _build_diagnostics(
    answers: Mapping[str, Mapping[str, Any]],
    *,
    backend: str,
    provider: Any = None,
    usage: Any = None,
) -> dict[str, Any]:
    diagnostics: dict[str, Any] = {}
    if isinstance(provider, Mapping):
        try:
            diagnostics = json.loads(json.dumps(provider, ensure_ascii=False))
        except (TypeError, ValueError):
            diagnostics = {}
    if not isinstance(diagnostics, dict):
        diagnostics = {}

    samples = diagnostics.get("samples")
    if not isinstance(samples, dict):
        samples = {}
        diagnostics["samples"] = samples
    policy = samples.get("policy")
    if not isinstance(policy, dict):
        policy = {}
        samples["policy"] = policy
    entropy = policy.get("first_read_entropy")
    if not isinstance(entropy, dict):
        entropy = {}
    for key, answer in answers.items():
        if answer.get("type") == "noul":
            # noul uncertainty is handled by the explicit ambiguity band, not entropy.
            continue
        if key not in entropy:
            entropy[key] = _answer_entropy(answer)
    policy["first_read_entropy"] = entropy

    diagnostics.setdefault("backend", backend)
    if isinstance(usage, Mapping):
        diagnostics.setdefault("usage", dict(usage))
    return diagnostics


# ---------------------------------------------------------------------------
# transport
# ---------------------------------------------------------------------------


def _build_ssl_context() -> ssl.SSLContext:
    """Build a verifying TLS context, honouring ``SSL_CERT_FILE`` when set."""
    cert_file = os.environ.get("SSL_CERT_FILE", "").strip()
    try:
        context = ssl.create_default_context()
        if cert_file:
            context.load_verify_locations(cafile=cert_file)
    except (OSError, ssl.SSLError) as exc:
        raise DecisionError(f"Unable to build a TLS trust store from SSL_CERT_FILE={cert_file!r}: {exc}") from exc
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def _decode_body(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = str(raw)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"_raw": text[:2000]}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject all 3xx redirects on credential-bearing requests."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise DecisionError(f"Refusing HTTP {code} redirect on credential-bearing request.")


def _urlopen_no_redirect(
    request: urllib.request.Request,
    *,
    context: ssl.SSLContext,
    timeout: float,
) -> Any:
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        _NoRedirectHandler(),
    )
    return opener.open(request, timeout=timeout)


def _default_transport(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> tuple[int, Any]:
    """POST JSON over HTTPS using a verifying TLS context.

    HTTP error statuses are returned normally (with their decoded body) so the
    caller can implement the 429/503 spill policy; transport/network failures
    raise and are wrapped by :meth:`DecisionClient._invoke`.
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    context = _build_ssl_context()
    try:
        with _urlopen_no_redirect(request, context=context, timeout=timeout) as response:
            body = _decode_body(response.read())
            status = int(getattr(response, "status", None) or response.getcode())
            return status, body
    except urllib.error.HTTPError as exc:
        try:
            body = _decode_body(exc.read())
        except Exception:  # noqa: BLE001 - an unreadable error body must not mask the status
            body = {}
        return int(exc.code), body
    except urllib.error.URLError:
        raise


def _strip_json_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = "\n".join(line for line in stripped.splitlines() if not line.strip().startswith("```")).strip()
    return stripped


# ---------------------------------------------------------------------------
# DecisionClient
# ---------------------------------------------------------------------------


class DecisionClient:
    """Thread-safe primary Decisions API + OpenAI-compatible fallback client with cooldown spill-over."""

    def __init__(
        self,
        *,
        primary_url: Optional[str] = None,
        primary_model: Optional[str] = None,
        primary_key_env: str = DEFAULT_DECISION_KEY_ENV,
        token_url: Optional[str] = None,
        client_id: Optional[str] = None,
        client_secret_env: Optional[str] = None,
        fallback_url: Optional[str] = None,
        fallback_model: Optional[str] = None,
        fallback_key_env: Optional[str] = None,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        timeout_seconds: float = 30.0,
        now_fn: Callable[[], float] = time.monotonic,
        transport_fn: Optional[Callable[[str, dict[str, Any], dict[str, str], float], tuple[int, Any]]] = None,
        # Backwards-compatible aliases
        systemone_url: Optional[str] = None,
        systemone_model: Optional[str] = None,
        systemone_key_env: Optional[str] = None,
    ) -> None:
        resolved_primary_url = (
            systemone_url
            if systemone_url is not None
            else (primary_url if primary_url is not None else _read_env("FLEX_DECIDE_URL", DEFAULT_DECISION_URL))
        )
        resolved_primary_model = (
            systemone_model
            if systemone_model is not None
            else (primary_model if primary_model is not None else _read_env("FLEX_DECIDE_MODEL", DEFAULT_DECISION_MODEL))
        )
        resolved_primary_key_env = systemone_key_env if systemone_key_env is not None else primary_key_env
        resolved_token_url = token_url if token_url is not None else _read_env("FLEX_DECIDE_TOKEN_URL", DEFAULT_DECISION_TOKEN_URL)
        resolved_client_id = client_id if client_id is not None else _read_env("FLEX_DECIDE_CLIENT_ID", DEFAULT_DECISION_CLIENT_ID)
        resolved_client_secret_env = (
            client_secret_env
            if client_secret_env is not None
            else _read_env("FLEX_DECIDE_CLIENT_SECRET_ENV", DEFAULT_DECISION_CLIENT_SECRET_ENV)
        )
        resolved_fallback_url = (
            fallback_url if fallback_url is not None else _read_env("FLEX_DECIDE_FALLBACK_URL", DEFAULT_FALLBACK_URL)
        )
        resolved_fallback_model = (
            fallback_model if fallback_model is not None else _read_env("FLEX_DECIDE_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL)
        )
        resolved_fallback_key_env = (
            fallback_key_env
            if fallback_key_env is not None
            else _read_env("FLEX_DECIDE_FALLBACK_KEY_ENV", DEFAULT_FALLBACK_KEY_ENV)
        )

        if not isinstance(resolved_primary_url, str):
            raise DecisionError("primary_url must be a string.")
        if resolved_primary_url.strip() and not resolved_primary_url.strip().lower().startswith("https://"):
            raise DecisionError(
                f"primary_url must use HTTPS; refusing to send credentials over {resolved_primary_url!r}."
            )
        if not isinstance(resolved_token_url, str):
            raise DecisionError("token_url must be a string.")
        if resolved_token_url.strip() and not resolved_token_url.strip().lower().startswith("https://"):
            raise DecisionError(
                f"token_url must use HTTPS; refusing to send credentials over {resolved_token_url!r}."
            )
        if not isinstance(resolved_client_id, str):
            raise DecisionError("client_id must be a string.")
        if not isinstance(resolved_fallback_url, str) or not resolved_fallback_url.strip():
            raise DecisionError("fallback_url must be a non-empty HTTPS URL.")
        if not resolved_fallback_url.strip().lower().startswith("https://"):
            raise DecisionError(
                f"fallback_url must use HTTPS; refusing to send credentials over {resolved_fallback_url!r}."
            )

        for label, env_name in (
            ("primary_key_env", resolved_primary_key_env),
            ("client_secret_env", resolved_client_secret_env),
            ("fallback_key_env", resolved_fallback_key_env),
        ):
            if not isinstance(env_name, str) or not env_name.strip():
                raise DecisionError(f"{label} must be a non-empty environment variable name.")
        if not isinstance(resolved_primary_model, str) or not resolved_primary_model.strip():
            raise DecisionError("primary_model must be a non-empty string.")
        if not isinstance(resolved_fallback_model, str) or not resolved_fallback_model.strip():
            raise DecisionError("fallback_model must be a non-empty string.")

        cooldown = _coerce_float(cooldown_seconds)
        if cooldown is None or cooldown < 0.0:
            raise DecisionError(f"cooldown_seconds must be non-negative (got {cooldown_seconds!r}).")
        timeout = _coerce_float(timeout_seconds)
        if timeout is None or timeout <= 0.0:
            raise DecisionError(f"timeout_seconds must be positive (got {timeout_seconds!r}).")
        if not callable(now_fn):
            raise DecisionError("now_fn must be callable.")
        if transport_fn is not None and not callable(transport_fn):
            raise DecisionError("transport_fn must be callable when provided.")

        self._primary_url = resolved_primary_url.strip()
        self._primary_model = resolved_primary_model.strip()
        self._primary_key_env = resolved_primary_key_env.strip()
        self._token_url = resolved_token_url.strip()
        self._client_id = resolved_client_id.strip()
        self._client_secret_env = resolved_client_secret_env.strip()
        self._fallback_url = resolved_fallback_url.strip()
        self._fallback_model = resolved_fallback_model.strip()
        self._fallback_key_env = resolved_fallback_key_env.strip()
        # Backwards-compatible internal attribute aliases
        self._systemone_url = self._primary_url
        self._systemone_model = self._primary_model
        self._systemone_key_env = self._primary_key_env

        self._cooldown_seconds = float(cooldown)
        self._timeout_seconds = float(timeout)
        self._now = now_fn
        self._transport = transport_fn if transport_fn is not None else _default_transport

        self._lock = threading.Lock()
        self._cooldown_until = 0.0
        self._token_lock = threading.Lock()
        self._cached_token = ""
        self._token_expires_at = 0.0
        self._token_skew = 30.0

        if self._token_url and not self._primary_url:
            raise DecisionError("FLEX_DECIDE_TOKEN_URL is set without FLEX_DECIDE_URL; primary config is incomplete.")
        if self._token_url and not self._client_id:
            raise DecisionError(
                "FLEX_DECIDE_TOKEN_URL is set without FLEX_DECIDE_CLIENT_ID; OAuth2 config is incomplete."
            )
        if self._client_id and not self._token_url:
            raise DecisionError(
                "FLEX_DECIDE_CLIENT_ID is set without FLEX_DECIDE_TOKEN_URL; OAuth2 config is incomplete."
            )

    # -- public API ---------------------------------------------------------

    @property
    def cooldown_until(self) -> float:
        """Monotonic deadline of the active primary cooldown (0.0 when never armed)."""
        with self._lock:
            return self._cooldown_until

    def decide(
        self,
        state: Any,
        questions: dict[str, dict[str, Any]],
        *,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        max_entropy: float = DEFAULT_MAX_ENTROPY,
        allow_fallback: bool = True,
    ) -> dict[str, Any]:
        """Answer a validated question DAG, spilling to OpenAI-compatible fallback on 429/503."""
        validate_question_dag(questions)
        _validate_thresholds(min_confidence, max_entropy)
        started = time.perf_counter()

        fallback_key = self._env_key(self._fallback_key_env)
        with self._lock:
            cooling_down = self._now() < self._cooldown_until

        primary_token = ""
        if self._primary_url and not cooling_down:
            primary_token = self._get_primary_bearer_token()

        if self._primary_url and primary_token and not cooling_down:
            uses_input_field = self._primary_url.rstrip("/").lower().endswith("/decisions")
            state_value = _deep_copy_json(state, "state") if not isinstance(state, str) else state
            if uses_input_field and not isinstance(state_value, str):
                state_value = json.dumps(state_value, sort_keys=True)
            payload = {
                "model": self._primary_model,
                ("input" if uses_input_field else "state"): state_value,
                "questions": _deep_copy_json(questions, "questions"),
            }
            status, body = self._invoke(self._primary_url, payload, primary_token, "Decisions API")
            if status in _SPILL_STATUSES:
                self._begin_cooldown()
                if not allow_fallback:
                    raise DecisionError(
                        f"Decisions API returned HTTP {status} and allow_fallback=False (cooldown armed)."
                    )
                if not fallback_key:
                    raise DecisionError(
                        f"Decisions API returned HTTP {status} but {self._fallback_key_env} is not set; "
                        "cannot spill to fallback."
                    )
                model, answers, diagnostics = self._fallback_decide(state, questions, fallback_key)
                return self._result(
                    backend="openai-compatible-fallback",
                    model=model,
                    answers=answers,
                    diagnostics=diagnostics,
                    min_confidence=min_confidence,
                    max_entropy=max_entropy,
                    started=started,
                )
            if 200 <= status < 300:
                model, answers, diagnostics = self._parse_primary(body, questions)
                return self._result(
                    backend="decisions-api",
                    model=model,
                    answers=answers,
                    diagnostics=diagnostics,
                    min_confidence=min_confidence,
                    max_entropy=max_entropy,
                    started=started,
                )
            raise DecisionError(f"Decisions API returned HTTP {status}: {self._body_excerpt(body, primary_token)}")

        # Fallback-only path: cooldown active and/or primary URL/credentials missing.
        if not allow_fallback:
            if not self._primary_url:
                raise DecisionError("FLEX_DECIDE_URL is not set and allow_fallback=False; cannot decide.")
            if not primary_token:
                raise DecisionError(
                    f"{self._primary_key_env} (or OAuth2 client credentials) is not set and "
                    "allow_fallback=False; cannot decide."
                )
            remaining = max(0.0, self.cooldown_until - self._now())
            raise DecisionError(
                f"Decisions API is cooling down for another {remaining:.1f}s and allow_fallback=False."
            )
        if not fallback_key:
            if not self._primary_url or not primary_token:
                raise DecisionError(
                    f"Neither primary Decisions API nor {self._fallback_key_env} is configured; cannot decide."
                )
            raise DecisionError(
                f"{self._fallback_key_env} is not set; cannot spill to fallback."
            )
        if not cooling_down and (not self._primary_url or not primary_token):
            self._begin_cooldown()

        model, answers, diagnostics = self._fallback_decide(state, questions, fallback_key)
        return self._result(
            backend="openai-compatible-fallback",
            model=model,
            answers=answers,
            diagnostics=diagnostics,
            min_confidence=min_confidence,
            max_entropy=max_entropy,
            started=started,
        )

    # -- recipes ------------------------------------------------------------

    def classify_ticket(
        self,
        text: str,
        *,
        past_context: str = "",
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    ) -> dict[str, Any]:
        """Classify a support or engineering ticket into a general 12-category taxonomy."""
        if not isinstance(text, str) or not text.strip():
            raise DecisionError("classify_ticket requires non-empty ticket text.")
        if not isinstance(past_context, str):
            raise DecisionError("past_context must be a string.")

        state = f"TICKET:\n{text.strip()}"
        if past_context.strip():
            state += f"\n\nPAST CONTEXT:\n{past_context.strip()}"

        questions: dict[str, dict[str, Any]] = {
            "category": {
                "type": "choice",
                "instructions": "Classify this ticket into the single best mutually-exclusive category.",
                "criteria": {
                    "routine_close": "Routine completed item or informational update with no anomalies; ready to close.",
                    "bug_report": "Reproducible software defect, crash, or incorrect behavior in an application or service.",
                    "feature_request": "Request for a new capability, enhancement, or workflow improvement.",
                    "incident_outage": "Active service degradation, outage, or urgent production incident.",
                    "performance_regression": "Latency spike, timeout, memory leak, or throughput regression.",
                    "security_vulnerability": "CVE, security advisory, credential exposure, or access-control flaw.",
                    "infra_provisioning": "VM, container, storage, DNS, or network infrastructure provisioning/issue.",
                    "ci_cd_failure": "Build, test suite, pipeline, or automated deployment failure.",
                    "documentation": "Missing, outdated, or inaccurate documentation or runbook.",
                    "access_request": "Permissions, onboarding, API key, or role assignment request.",
                    "dependency_update": "Library, base image, or third-party dependency upgrade or compatibility issue.",
                    "out_of_scope": "Request belonging to another team outside this project's scope.",
                },
            },
            "specialist": {
                "type": "choice",
                "instructions": "Pick the single best primary specialist swarm role to investigate this ticket.",
                "criteria": {
                    "@triage-runner": "Routine auto-close, duplicate check, or simple routing.",
                    "@backend-analyst": "Application bugs, API errors, performance regressions, or feature scoping.",
                    "@infra-analyst": "Infrastructure, storage, networking, CI/CD, or deployment failures.",
                    "@security-analyst": "Security vulnerabilities, CVEs, or access-control investigations.",
                    "@release-analyst": "Dependency updates, release coordination, or out-of-scope escalation.",
                },
                "depends_on": ["category"],
            },
            "needs_rca": {
                "type": "noul",
                "instructions": (
                    "Does this ticket require a dedicated root-cause analysis (RCA) follow-up — e.g. "
                    "recurring outage, performance regression, or systemic tooling bug — rather than a "
                    "one-off action or routine close?"
                ),
            },
        }

        result = self.decide(state, questions, min_confidence=min_confidence)
        answers = result["answers"]
        category = answers["category"]
        specialist = answers["specialist"]
        needs_rca = answers["needs_rca"]
        result["classification"] = {
            "category": category["choice"],
            "category_confidence": category["confidence"],
            "category_probabilities": category["probabilities"],
            "specialist": specialist["choice"],
            "specialist_confidence": specialist["confidence"],
            "specialist_probabilities": specialist["probabilities"],
            "needs_rca_probability": needs_rca["noul"],
            "needs_rca": needs_rca["noul"] >= 0.5,
        }
        return result

    def recommend_swarm_models(
        self,
        goal: str,
        roles: list[dict[str, Any]],
        catalog: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Recommend one flex-delegation preset target per swarm role in one call."""
        if not isinstance(goal, str) or not goal.strip():
            raise DecisionError("recommend_swarm_models requires a non-empty goal.")
        if not isinstance(roles, (list, tuple)) or not roles:
            raise DecisionError("recommend_swarm_models requires a non-empty list of role dicts.")

        available = self._available_presets(catalog)
        if not available:
            raise DecisionError("No known swarm model presets exist in the provided catalog.")

        names: list[str] = []
        role_specs: list[tuple[str, str]] = []
        for index, role in enumerate(roles):
            if not isinstance(role, Mapping):
                raise DecisionError(f"roles[{index}] must be a mapping.")
            name = role.get("name")
            if not isinstance(name, str) or not name.strip():
                raise DecisionError(f"roles[{index}] needs a non-empty 'name'.")
            name = name.strip()
            if name in names:
                raise DecisionError(f"Duplicate role name {name!r}; role names must be unique.")
            names.append(name)
            brief = role.get("brief") or role.get("description") or ""
            needs = role.get("needs") or ""
            if not isinstance(brief, str) or not isinstance(needs, str):
                raise DecisionError(f"Role {name!r}: brief/needs must be strings.")
            if not brief.strip() and not needs.strip():
                raise DecisionError(f"Role {name!r} needs a non-empty 'brief' or 'needs'.")
            parts: list[str] = []
            if brief.strip():
                parts.append(f"Brief: {brief.strip()}")
            if needs.strip():
                parts.append(f"Needs: {needs.strip()}")
            role_specs.append((name, " ".join(parts)))

        # A single available target leaves nothing to choose; assign it without a model call.
        if len(available) == 1:
            target = next(iter(available))
            recommendations = {
                name: {
                    "target": target,
                    "confidence": 1.0,
                    "probabilities": {target: 1.0},
                    "needs_escalation": False,
                }
                for name, _ in role_specs
            }
            return {
                "ok": True,
                "backend": "none",
                "model": "",
                "answers": {},
                "gate": {"needs_escalation": False, "reasons": [], "min_observed_confidence": 1.0},
                "diagnostics": {},
                "cooldown_active": False,
                "latency_ms": 0.0,
                "recommendations": recommendations,
            }

        criteria = {
            preset_name: f"[{SWARM_MODEL_PRESETS[preset_name]['cost_tier']}] "
            f"{SWARM_MODEL_PRESETS[preset_name]['description']}"
            for preset_name in available
        }
        questions: dict[str, dict[str, Any]] = {}
        key_to_role: dict[str, str] = {}
        for index, (name, role_text) in enumerate(role_specs):
            key = f"role_{index}"
            key_to_role[key] = name
            questions[key] = {
                "type": "choice",
                "instructions": (
                    f"Select the single best flex-delegation target for the swarm role {name!r}. "
                    f"{role_text} Prefer free targets unless the role explicitly requires paid frontier capability."
                ),
                "criteria": criteria,
            }

        state = f"SWARM GOAL:\n{goal.strip()}\n\nROLES:\n" + json.dumps(
            [{"name": name, "text": text} for name, text in role_specs], ensure_ascii=False, indent=2
        )
        result = self.decide(state, questions)
        recommendations: dict[str, dict[str, Any]] = {}
        for key, role_name in key_to_role.items():
            answer = result["answers"][key]
            confidence = float(answer.get("confidence") or 0.0)
            entropy = _answer_entropy(answer)
            recommendations[role_name] = {
                "target": answer["choice"],
                "confidence": confidence,
                "probabilities": answer.get("probabilities") or {},
                "needs_escalation": confidence < DEFAULT_MIN_CONFIDENCE or entropy > DEFAULT_MAX_ENTROPY,
            }
        result["recommendations"] = recommendations
        return result

    def auth_mode(self) -> str:
        """``oauth2_client_credentials``, ``bearer_api_key`` or ``none`` (no primary endpoint)."""
        if self._token_url and self._client_id:
            return "oauth2_client_credentials"
        if self._primary_url:
            return "bearer_api_key"
        return "none"

    def status(self) -> dict[str, Any]:
        """Backend configuration and cooldown state. Reports only *whether* secrets are set."""
        now = float(self._now())
        remaining = max(0.0, float(self.cooldown_until) - now)
        mode = self.auth_mode()
        api_key_configured = bool(self._env_key(self._primary_key_env))
        client_secret_configured = bool(self._env_key(self._client_secret_env))
        primary_credential = client_secret_configured if mode == "oauth2_client_credentials" else api_key_configured
        result: dict[str, Any] = {
            "auth_mode": mode,
            "primary_url": self._primary_url,
            "primary_model": self._primary_model,
            "primary_configured": bool(self._primary_url) and primary_credential,
            "primary_key_env": self._primary_key_env,
            "api_key_configured": api_key_configured,
            "token_url": self._token_url,
            "client_id": self._client_id,
            "client_secret_env": self._client_secret_env,
            "client_secret_configured": client_secret_configured,
            # Backwards-compatible fields (systemone_key_configured = credential for the active auth mode).
            "systemone_url": self._systemone_url,
            "systemone_model": self._systemone_model,
            "systemone_key_configured": primary_credential,
            "fallback_url": self._fallback_url,
            "fallback_model": self._fallback_model,
            "fallback_key_env": self._fallback_key_env,
            "fallback_key_configured": bool(self._env_key(self._fallback_key_env)),
            "cooldown_active": remaining > 0.0,
            "cooldown_remaining_seconds": round(remaining, 3),
        }
        result.update(env_source())
        return result

    # -- internals ----------------------------------------------------------

    @staticmethod
    def _env_key(env_name: str) -> str:
        return _read_env(env_name, "").strip()

    def _redact(self, text: str, *extra_secrets: str) -> str:
        secrets: list[str] = []
        for env_name in (self._primary_key_env, self._client_secret_env, self._fallback_key_env):
            value = _read_env(env_name, "").strip()
            if value:
                secrets.append(value)
        if self._cached_token:
            secrets.append(self._cached_token)
        for secret in extra_secrets:
            if secret:
                secrets.append(secret)
        for secret in sorted(set(secrets), key=len, reverse=True):
            text = text.replace(secret, "***")
        return text

    def _get_primary_bearer_token(self) -> str:
        """Return a Bearer token for the primary Decisions API (OAuth2 client-credentials or static key)."""
        if self._token_url and self._client_id:
            secret = self._env_key(self._client_secret_env)
            if not secret:
                raise DecisionError(
                    f"{self._client_secret_env} is not set; OAuth2 primary config is incomplete."
                )
            with self._token_lock:
                now = self._now()
                if self._cached_token and now < self._token_expires_at - self._token_skew:
                    return self._cached_token
                form = urllib.parse.urlencode(
                    {
                        "grant_type": "client_credentials",
                        "client_id": self._client_id,
                        "client_secret": secret,
                    }
                ).encode("utf-8")
                req = urllib.request.Request(
                    self._token_url,
                    data=form,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Accept": "application/json",
                        "User-Agent": _USER_AGENT,
                    },
                    method="POST",
                )
                context = _build_ssl_context()
                try:
                    with _urlopen_no_redirect(req, context=context, timeout=self._timeout_seconds) as resp:
                        raw_body = _decode_body(resp.read())
                except DecisionError:
                    raise
                except urllib.error.HTTPError as exc:
                    try:
                        err_body = _decode_body(exc.read())
                    except Exception:  # noqa: BLE001
                        err_body = {}
                    raise DecisionError(
                        f"OAuth2 token request failed with HTTP {int(exc.code)}: "
                        f"{self._body_excerpt(err_body, secret)}"
                    ) from None
                except Exception as exc:  # noqa: BLE001
                    raise DecisionError(
                        self._redact(f"OAuth2 token request failed: {type(exc).__name__}: {exc}", secret)
                    ) from None
                if not isinstance(raw_body, Mapping):
                    raise DecisionError("OAuth2 token endpoint returned a non-object JSON body.")
                raw_token = raw_body.get("access_token")
                if not isinstance(raw_token, str) or not raw_token.strip():
                    raise DecisionError("OAuth2 token response is missing 'access_token'.")
                token = raw_token.strip()
                raw_expires = raw_body.get("expires_in")
                if raw_expires is None:
                    ttl = 300.0
                else:
                    ttl = _coerce_float(raw_expires, None)
                    if ttl is None or ttl <= 0.0:
                        raise DecisionError("OAuth2 token response has invalid non-positive 'expires_in'.")
                self._cached_token = token
                self._token_expires_at = self._now() + ttl
                self._token_skew = min(30.0, max(1.0, ttl * 0.2))
                return self._cached_token
        api_key = self._env_key(self._primary_key_env)
        if not api_key:
            raise DecisionError(
                f"FLEX_DECIDE_URL is set without {self._primary_key_env} or OAuth2 client credentials; "
                "primary config is incomplete."
            )
        return api_key

    def _body_excerpt(self, body: Any, *extra_secrets: str) -> str:
        reason = ""
        if isinstance(body, Mapping):
            err = body.get("error")
            if isinstance(err, Mapping):
                reason = str(err.get("message") or err.get("code") or err.get("type") or "")
            elif isinstance(err, str):
                reason = err
            elif isinstance(body.get("message"), str):
                reason = body["message"]
            elif isinstance(body.get("detail"), str):
                reason = body["detail"]
            elif isinstance(body.get("error_description"), str):
                reason = body["error_description"]
        if not reason:
            reason = "upstream error"
        redacted = self._redact(reason, *extra_secrets)
        return redacted[:_MAX_ERROR_BODY]

    def _begin_cooldown(self) -> None:
        now = self._now()
        with self._lock:
            until = now + self._cooldown_seconds
            if until > self._cooldown_until:
                self._cooldown_until = until

    def _invoke(
        self,
        url: str,
        payload: dict[str, Any],
        key: str,
        label: str,
    ) -> tuple[int, Any]:
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        }
        try:
            raw = self._transport(url, payload, headers, self._timeout_seconds)
        except DecisionError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport failures become actionable DecisionError
            message = self._redact(f"{label} request failed: {type(exc).__name__}: {exc}", key)
            raise DecisionError(message) from None
        if not isinstance(raw, (tuple, list)) or len(raw) != 2:
            raise DecisionError(f"{label} transport returned an invalid response; expected (status, body).")
        status, body = raw
        if isinstance(status, bool):
            raise DecisionError(f"{label} transport returned an invalid HTTP status {status!r}.")
        try:
            status_code = int(status)
        except (TypeError, ValueError) as exc:
            raise DecisionError(f"{label} transport returned a non-numeric HTTP status {status!r}.") from exc
        return status_code, body

    def _parse_primary(
        self,
        body: Any,
        questions: Mapping[str, Any],
    ) -> tuple[str, dict[str, dict[str, Any]], dict[str, Any]]:
        if not isinstance(body, Mapping):
            raise DecisionError("Decisions API returned a non-object JSON body.")
        raw_answers = body.get("answers")
        if not isinstance(raw_answers, Mapping):
            if all(key in body for key in questions):
                raw_answers = {key: body.get(key) for key in questions}
            elif "_raw" in body:
                raise DecisionError("Decisions API returned a non-JSON response body.")
            else:
                raise DecisionError("Decisions API response is missing the 'answers' object.")
        answers = _normalize_answers(questions, raw_answers)
        diagnostics = _build_diagnostics(
            answers,
            backend="decisions-api",
            provider=body.get("diagnostics"),
            usage=body.get("usage"),
        )
        model = str(body.get("model") or self._primary_model)
        return model, answers, diagnostics

    def _fallback_decide(
        self,
        state: Any,
        questions: Mapping[str, Any],
        key: str,
    ) -> tuple[str, dict[str, dict[str, Any]], dict[str, Any]]:
        payload: dict[str, Any] = {
            "model": self._fallback_model,
            "messages": [
                {
                    "role": "system",
                    "content": "You are a precise factual judge. Output valid JSON only, no markdown fences.",
                },
                {"role": "user", "content": self._fallback_prompt(state, questions)},
            ],
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "frequency_penalty": 0,
            "presence_penalty": 0,
            "max_tokens": 2048,
        }
        host = (urllib.parse.urlparse(self._fallback_url).hostname or "").lower()
        if host == "api.deepseek.com" or "deepseek" in host:
            payload["thinking"] = {"type": "disabled"}
        status, body = self._invoke(self._fallback_url, payload, key, "Fallback")
        if not 200 <= status < 300:
            raise DecisionError(f"Fallback returned HTTP {status}: {self._body_excerpt(body, key)}")
        if not isinstance(body, Mapping):
            raise DecisionError("Fallback returned a non-object JSON body.")

        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise DecisionError("Fallback response is missing choices[0].")
        message = choices[0].get("message") if isinstance(choices[0], Mapping) else None
        if not isinstance(message, Mapping):
            raise DecisionError("Fallback response is missing choices[0].message.")
        content = message.get("content")
        if isinstance(content, Mapping):
            parsed = dict(content)
        elif isinstance(content, str):
            cleaned = _strip_json_fences(content)
            if not cleaned:
                raise DecisionError("Fallback returned empty content.")
            try:
                parsed = json.loads(cleaned)
            except json.JSONDecodeError as exc:
                raise DecisionError(f"Fallback returned invalid JSON: {exc.msg}") from exc
        else:
            raise DecisionError("Fallback message content must be a JSON object or string.")
        if not isinstance(parsed, Mapping):
            raise DecisionError("Fallback returned a non-object JSON answer payload.")
        if isinstance(parsed.get("answers"), Mapping) and not any(key in parsed for key in questions):
            parsed = parsed["answers"]

        answers = _normalize_answers(questions, parsed)
        usage = body.get("usage") if isinstance(body.get("usage"), Mapping) else None
        mapped_usage = None
        if usage is not None:
            mapped_usage = {
                "input_tokens": int(usage.get("prompt_tokens") or 0),
                "output_tokens": int(usage.get("completion_tokens") or 0),
            }
        diagnostics = _build_diagnostics(
            answers,
            backend="openai-compatible-fallback",
            usage=mapped_usage,
        )
        model = str(body.get("model") or self._fallback_model)
        return model, answers, diagnostics

    @staticmethod
    def _fallback_prompt(state: Any, questions: Mapping[str, Any]) -> str:
        spec_lines: list[str] = []
        for key, question in questions.items():
            criteria = json.dumps(question.get("criteria"), ensure_ascii=False, sort_keys=True)
            depends_on = question.get("depends_on")
            dependency = ""
            if depends_on:
                dependency = f", depends_on={json.dumps(depends_on)}"
            spec_lines.append(
                f"- key={key!r}, type={question.get('type')!r}, "
                f"instructions={question.get('instructions')!r}, criteria={criteria}{dependency}"
            )
        return (
            "Answer each question strictly based on the STATE text below. "
            "Return ONLY a JSON object mapping each question key to its answer:\n"
            '- For type="noul": {"type":"noul","noul":<float 0.0 to 1.0 where >=0.5 means true>}\n'
            '- For type="choice": {"type":"choice","choice":"<exact option name from criteria>",'
            '"confidence":<float 0.0-1.0>,"probabilities":{<option>:<probability>}}\n'
            '- For type="score": {"type":"score","score":<float level from criteria>,'
            '"confidence":<float 0.0-1.0>,"probabilities":{<level>:<probability>}}\n'
            "For every choice/score question the probabilities MUST sum to 1.0. "
            "Respect depends_on ordering and keep dependent answers consistent.\n\n"
            f"STATE:\n{_state_text(state)}\n\n"
            "QUESTIONS:\n" + "\n".join(spec_lines)
        )

    def _result(
        self,
        *,
        backend: str,
        model: str,
        answers: dict[str, dict[str, Any]],
        diagnostics: dict[str, Any],
        min_confidence: float,
        max_entropy: float,
        started: float,
    ) -> dict[str, Any]:
        gate = evaluate_confidence_gate(
            answers,
            diagnostics,
            min_confidence=min_confidence,
            max_entropy=max_entropy,
        )
        with self._lock:
            cooldown_active = self._now() < self._cooldown_until
        return {
            "ok": True,
            "backend": backend,
            "model": model,
            "answers": answers,
            "gate": gate,
            "diagnostics": diagnostics,
            "cooldown_active": cooldown_active,
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }

    @staticmethod
    def _available_presets(catalog: dict[str, Any] | None) -> list[str]:
        if catalog is None:
            return list(SWARM_MODEL_PRESETS)
        if not isinstance(catalog, Mapping):
            raise DecisionError("catalog must be a mapping when provided.")

        names: set[str] = set()
        models: set[str] = set()
        saw_catalog_info = False

        for key in ("routes", "presets", "targets", "available_targets"):
            value = catalog.get(key)
            if isinstance(value, Mapping):
                saw_catalog_info = True
                names.update(str(name) for name in value)
            elif isinstance(value, (list, tuple)):
                saw_catalog_info = True
                for item in value:
                    if isinstance(item, str):
                        names.add(item)
                    elif isinstance(item, Mapping) and isinstance(item.get("name"), str):
                        names.add(item["name"])

        providers = catalog.get("providers")
        if isinstance(providers, Mapping):
            saw_catalog_info = True
            for provider in providers.values():
                if not isinstance(provider, Mapping):
                    continue
                raw_models = provider.get("models")
                if isinstance(raw_models, Mapping):
                    models.update(str(model) for model in raw_models)
                elif isinstance(raw_models, (list, tuple)):
                    models.update(str(model) for model in raw_models)

        aliases = catalog.get("model_aliases")
        if isinstance(aliases, Mapping):
            saw_catalog_info = True
            for alias in aliases.values():
                if isinstance(alias, Mapping) and alias.get("model"):
                    models.add(str(alias["model"]))

        direct_models = catalog.get("models")
        if isinstance(direct_models, (list, tuple, Mapping)):
            saw_catalog_info = True
            iterable = direct_models.keys() if isinstance(direct_models, Mapping) else direct_models
            models.update(str(model) for model in iterable)

        if not saw_catalog_info:
            return list(SWARM_MODEL_PRESETS)

        available: list[str] = []
        for preset_name, preset in SWARM_MODEL_PRESETS.items():
            if preset_name in names or preset["model"] in models:
                available.append(preset_name)
        return available


# ---------------------------------------------------------------------------
# module-level singleton
# ---------------------------------------------------------------------------

_DEFAULT_CLIENT: Optional[DecisionClient] = None  # explicit override installed by reset_decision_client()
_CLIENTS: dict[tuple[str, ...], DecisionClient] = {}
_CLIENTS_MAX = 16
_CLIENT_LOCK = threading.Lock()


def get_decision_client() -> DecisionClient:
    """Return the :class:`DecisionClient` for the active configuration, creating it on first use.

    Clients are cached per non-secret ``FLEX_DECIDE_*`` configuration as resolved through the active
    Hermes profile scope, so a multiplexed gateway serving several profiles gives each profile the
    client its own ``.env`` describes (and keeps that client's cooldown/token cache across turns).
    An override installed with :func:`reset_decision_client` always wins.
    """
    with _CLIENT_LOCK:
        if _DEFAULT_CLIENT is not None:
            return _DEFAULT_CLIENT
        key = _config_fingerprint()
        client = _CLIENTS.get(key)
        if client is None:
            client = DecisionClient()
            _CLIENTS[key] = client
            while len(_CLIENTS) > _CLIENTS_MAX:
                _CLIENTS.pop(next(iter(_CLIENTS)))
        return client


def reset_decision_client(client: Optional[DecisionClient] = None) -> None:
    """Test helper: install *client* as an override, or clear the override and the per-config cache."""
    global _DEFAULT_CLIENT
    with _CLIENT_LOCK:
        _DEFAULT_CLIENT = client
        _CLIENTS.clear()


# Convenience module-level recipes bound to the singleton.
def classify_ticket(text: str, *, past_context: str = "", min_confidence: float = DEFAULT_MIN_CONFIDENCE) -> dict[str, Any]:
    return get_decision_client().classify_ticket(text, past_context=past_context, min_confidence=min_confidence)


def recommend_swarm_models(
    goal: str,
    roles: list[dict[str, Any]],
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return get_decision_client().recommend_swarm_models(goal, roles, catalog)
