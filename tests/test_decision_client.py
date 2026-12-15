"""Unit tests for flex-delegation's primary + OpenAI-compatible fallback decision client.

Zero network access: every request goes through an injected transport stub and
all cooldown timing uses a fake monotonic clock.
"""
from __future__ import annotations

import importlib
import io
import json
import os
import ssl
import sys
import threading
import types
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_PKG = "flex_decision_client_testpkg"


def _load_isolated_package() -> None:
    """Load store.py + decision_client.py under a private synthetic package.

    This keeps the test independent of Hermes core (``__init__.py`` imports
    ``agent.delegation_provider``) and avoids clobbering ``flex_delegation_pkg``
    for the rest of the suite.
    """
    if _PKG in sys.modules:
        return
    package = types.ModuleType(_PKG)
    package.__path__ = [str(PLUGIN_ROOT)]  # type: ignore[attr-defined]
    sys.modules[_PKG] = package
    importlib.import_module(f"{_PKG}.store")
    importlib.import_module(f"{_PKG}.decision_client")


_load_isolated_package()
dc = sys.modules[f"{_PKG}.decision_client"]
store_mod = sys.modules[f"{_PKG}.store"]

EXPECTED_PRESETS = [
    "fast-worker",
    "hydrogen-worker",
    "astra-worker",
    "astra-reviewer",
    "code-worker",
    "deep-architect",
    "sonnet-worker",
    "neon-deep",
    "local-worker",
]

QUESTIONS: dict[str, dict[str, Any]] = {
    "category": {
        "type": "choice",
        "instructions": "Pick a category.",
        "criteria": ["alpha", "beta", "gamma"],
    },
    "needs_rca": {
        "type": "noul",
        "instructions": "Is a root-cause Jira needed?",
    },
}


# ---------------------------------------------------------------------------
# fixtures & helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("FLEX_DECIDE_"):
            monkeypatch.delenv(name, raising=False)
    for name in ("DEEPSEEK_API_KEY", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def keys(monkeypatch):
    monkeypatch.setenv("FLEX_DECIDE_API_KEY", "corp-secret-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-secret-key")
    return {"corp": "corp-secret-key", "fallback": "deepseek-secret-key"}


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


@dataclass
class Call:
    url: str
    payload: dict[str, Any]
    headers: dict[str, str]
    timeout: float


class StubTransport:
    def __init__(self, responses: list[Any] | None = None) -> None:
        self.responses: list[Any] = list(responses or [])
        self.calls: list[Call] = []
        self._lock = threading.Lock()

    def __call__(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, Any]:
        with self._lock:
            self.calls.append(Call(url, payload, headers, timeout))
            if not self.responses:
                raise AssertionError(f"unexpected transport call to {url}")
            response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        if callable(response):
            return response(url, payload, headers, timeout)
        return response


def make_client(transport: StubTransport, *, clock: FakeClock | None = None, **kwargs: Any) -> Any:
    kwargs.setdefault("primary_url", "https://decide.example.com/v1")
    return dc.DecisionClient(transport_fn=transport, now_fn=clock if clock is not None else FakeClock(), **kwargs)


def confident_choice(option: str, other: str, confidence: float = 0.96) -> dict[str, Any]:
    return {
        "type": "choice",
        "choice": option,
        "confidence": confidence,
        "probabilities": {option: confidence, other: 1.0 - confidence},
    }


def systemone_body(category: dict[str, Any] | None = None, needs_rca: float = 0.9, **extra: Any) -> dict[str, Any]:
    body = {
        "model": dc.DEFAULT_SYSTEMONE_MODEL,
        "answers": {
            "category": category if category is not None else confident_choice("beta", "alpha"),
            "needs_rca": {"type": "noul", "noul": needs_rca},
        },
    }
    body.update(extra)
    return body


def classification_answers(
    category: str = "dropped_batch",
    specialist: str = "@et-pub-analyst",
    needs_rca: float = 0.88,
    *,
    category_confidence: float = 0.96,
    specialist_confidence: float = 0.95,
) -> dict[str, Any]:
    other_category = "not_ours" if category != "not_ours" else "routine_auto_close"
    other_specialist = "@triage-runner" if specialist != "@triage-runner" else "@et-pub-analyst"
    return {
        "category": confident_choice(category, other_category, category_confidence),
        "specialist": confident_choice(specialist, other_specialist, specialist_confidence),
        "needs_rca": {"type": "noul", "noul": needs_rca},
    }


def fallback_body(answers: dict[str, Any] | None = None, *, content: Any = None, usage: Any = None) -> dict[str, Any]:
    if answers is None:
        answers = {
            "category": confident_choice("beta", "alpha"),
            "needs_rca": {"type": "noul", "noul": 0.9},
        }
    if content is None:
        content = json.dumps(answers)
    return {
        "model": dc.DEFAULT_FALLBACK_MODEL,
        "choices": [{"message": {"content": content}}],
        "usage": usage if usage is not None else {"prompt_tokens": 12, "completion_tokens": 7},
    }


# ---------------------------------------------------------------------------
# constants, exceptions, singleton
# ---------------------------------------------------------------------------


def test_public_constants():
    assert dc.DEFAULT_SYSTEMONE_URL == ""
    assert dc.DEFAULT_SYSTEMONE_MODEL == "gemini-decision-2"
    assert dc.DEFAULT_DECISION_MODEL == "gemini-decision-2"
    assert dc.DEFAULT_FALLBACK_URL == "https://api.deepseek.com/chat/completions"
    assert dc.DEFAULT_FALLBACK_MODEL == "deepseek-flash"
    assert dc.DEFAULT_COOLDOWN_SECONDS == 30.0
    assert dc.DEFAULT_MIN_CONFIDENCE == 0.75
    assert dc.DEFAULT_MAX_ENTROPY == 0.35
    assert dc.DEFAULT_MIN_CONFIDENCE > 0.5, "a unique confident choice needs > chance"


def test_decision_error_is_flex_delegation_error():
    assert issubclass(dc.DecisionError, store_mod.FlexDelegationError)


def test_swarm_model_presets_are_the_proven_targets():
    assert list(dc.SWARM_MODEL_PRESETS) == EXPECTED_PRESETS
    tiers = {name: preset["cost_tier"] for name, preset in dc.SWARM_MODEL_PRESETS.items()}
    assert tiers["local-worker"] == "free"
    assert tiers["local-worker"] == "free"
    assert tiers["sonnet-worker"] == "paid"
    assert tiers["neon-deep"] == "paid"
    assert tiers["deep-architect"] == "paid"


def test_module_level_singleton_and_reset():
    dc.reset_decision_client()
    try:
        first = dc.get_decision_client()
        assert isinstance(first, dc.DecisionClient)
        assert dc.get_decision_client() is first

        custom = dc.DecisionClient(transport_fn=StubTransport())
        dc.reset_decision_client(custom)
        assert dc.get_decision_client() is custom

        dc.reset_decision_client()
        assert dc.get_decision_client() is not custom
    finally:
        dc.reset_decision_client()


def test_module_level_recipe_uses_singleton(keys):
    transport = StubTransport([(200, {"answers": classification_answers()})])
    client = make_client(transport)
    dc.reset_decision_client(client)
    try:
        result = dc.classify_ticket("TICKET-1: batch push dropped advisories")
        assert result["backend"] == "decisions-api"
        assert result["classification"]["category"] == "routine_close"
        assert len(transport.calls) == 1
    finally:
        dc.reset_decision_client()


# ---------------------------------------------------------------------------
# constructor validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"systemone_url": "http://decide.example.com/v1"},
        {"fallback_url": "ftp://api.deepseek.com/chat/completions"},
    ],
)
def test_constructor_rejects_non_https_or_empty_urls(kwargs):
    with pytest.raises(dc.DecisionError, match="HTTPS"):
        dc.DecisionClient(transport_fn=StubTransport(), **kwargs)


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({"cooldown_seconds": -1}, "cooldown_seconds"),
        ({"timeout_seconds": 0}, "timeout_seconds"),
        ({"timeout_seconds": -5}, "timeout_seconds"),
        ({"primary_key_env": ""}, "primary_key_env"),
        ({"fallback_key_env": "  "}, "fallback_key_env"),
        ({"primary_model": ""}, "primary_model"),
        ({"fallback_model": " "}, "fallback_model"),
        ({"now_fn": None}, "now_fn"),
        ({"transport_fn": 42}, "transport_fn"),
    ],
)
def test_constructor_rejects_invalid_arguments(kwargs, match):
    kwargs.setdefault("transport_fn", StubTransport())
    with pytest.raises(dc.DecisionError, match=match):
        dc.DecisionClient(**kwargs)


# ---------------------------------------------------------------------------
# DAG validation
# ---------------------------------------------------------------------------


def test_validate_question_dag_topological_order():
    questions = {
        "final": {"type": "noul", "instructions": "final?", "depends_on": ["left", "right"]},
        "right": {"type": "score", "instructions": "right?", "depends_on": "root"},
        "left": {"type": "choice", "instructions": "left?", "criteria": ["x", "y"], "depends_on": ["root"]},
        "root": {"type": "noul", "instructions": "root?"},
    }
    assert dc.validate_question_dag(questions) == ["root", "right", "left", "final"]


def test_validate_question_dag_linear_insertion_order_is_respected():
    questions = {
        "a": {"type": "noul", "instructions": "a?"},
        "b": {"type": "noul", "instructions": "b?", "depends_on": "a"},
        "c": {"type": "noul", "instructions": "c?", "depends_on": ["a", "b"]},
    }
    assert dc.validate_question_dag(questions) == ["a", "b", "c"]


def test_validate_question_dag_accepts_all_types_and_dict_criteria():
    questions = {
        "category": {"type": "choice", "instructions": "pick", "criteria": {"a": "A", "b": "B"}},
        "severity": {"type": "score", "instructions": "rate", "criteria": ["1", "2", "3"]},
        "needs_rca": {"type": "noul", "instructions": "rca?"},
    }
    assert dc.validate_question_dag(questions) == ["category", "severity", "needs_rca"]


@pytest.mark.parametrize(
    "questions,match",
    [
        ({}, "non-empty"),
        ({"q": "not-a-dict"}, "must be a mapping"),
        ({"q": {"type": "bogus", "instructions": "x"}}, "invalid type"),
        ({"q": {"type": "noul"}}, "instructions"),
        ({"q": {"type": "noul", "instructions": "   "}}, "instructions"),
    ],
)
def test_validate_question_dag_rejects_malformed_questions(questions, match):
    with pytest.raises(dc.DecisionError, match=match):
        dc.validate_question_dag(questions)


@pytest.mark.parametrize(
    "criteria",
    [None, {}, [], ["only"], {"only": "description"}],
)
def test_validate_question_dag_rejects_choices_with_fewer_than_two_options(criteria):
    questions = {"q": {"type": "choice", "instructions": "pick", "criteria": criteria}}
    with pytest.raises(dc.DecisionError, match="at least two"):
        dc.validate_question_dag(questions)


def test_validate_question_dag_rejects_non_string_options():
    questions = {"q": {"type": "choice", "instructions": "pick", "criteria": ["a", 2]}}
    with pytest.raises(dc.DecisionError, match="non-empty strings"):
        dc.validate_question_dag(questions)


def test_validate_question_dag_detects_cycles():
    questions = {
        "a": {"type": "noul", "instructions": "a?", "depends_on": "b"},
        "b": {"type": "noul", "instructions": "b?", "depends_on": "a"},
    }
    with pytest.raises(dc.DecisionError, match="cycle"):
        dc.validate_question_dag(questions)


def test_validate_question_dag_detects_self_dependency():
    questions = {"a": {"type": "noul", "instructions": "a?", "depends_on": "a"}}
    with pytest.raises(dc.DecisionError, match="itself"):
        dc.validate_question_dag(questions)


def test_validate_question_dag_rejects_unknown_dependency():
    questions = {"a": {"type": "noul", "instructions": "a?", "depends_on": "missing"}}
    with pytest.raises(dc.DecisionError, match="unknown question"):
        dc.validate_question_dag(questions)


@pytest.mark.parametrize("depends_on", [5, [""], [1], "", ["ok", 2]])
def test_validate_question_dag_rejects_bad_depends_on(depends_on):
    questions = {
        "a": {"type": "noul", "instructions": "a?"},
        "b": {"type": "noul", "instructions": "b?", "depends_on": depends_on},
    }
    with pytest.raises(dc.DecisionError, match="depends_on"):
        dc.validate_question_dag(questions)


# ---------------------------------------------------------------------------
# confidence gate
# ---------------------------------------------------------------------------


def test_gate_passes_confident_answers():
    answers = {
        "category": confident_choice("beta", "alpha", 0.95),
        "needs_rca": {"type": "noul", "noul": 0.95},
    }
    gate = dc.evaluate_confidence_gate(answers)
    assert gate["needs_escalation"] is False
    assert gate["reasons"] == []
    assert gate["min_observed_confidence"] == pytest.approx(0.95)


def test_gate_escalates_low_choice_confidence():
    answers = {"category": {"type": "choice", "choice": "beta", "confidence": 0.6}}
    gate = dc.evaluate_confidence_gate(answers)
    assert gate["needs_escalation"] is True
    assert any("confidence" in reason for reason in gate["reasons"])
    assert gate["min_observed_confidence"] == pytest.approx(0.6)


@pytest.mark.parametrize("probability", [0.4, 0.5, 0.55, 0.6])
def test_gate_escalates_ambiguous_noul(probability):
    gate = dc.evaluate_confidence_gate({"needs_rca": {"type": "noul", "noul": probability}})
    assert gate["needs_escalation"] is True
    assert any("ambiguous" in reason for reason in gate["reasons"])


@pytest.mark.parametrize("probability", [0.0, 0.2, 0.35, 0.65, 0.8, 1.0])
def test_gate_noul_band_boundaries_are_exclusive(probability):
    gate = dc.evaluate_confidence_gate({"needs_rca": {"type": "noul", "noul": probability}})
    assert gate["needs_escalation"] is False


def test_gate_escalates_high_entropy():
    diagnostics = {"samples": {"policy": {"first_read_entropy": {"category": 0.9}}}}
    answers = {"category": confident_choice("beta", "alpha", 0.99)}
    gate = dc.evaluate_confidence_gate(answers, diagnostics)
    assert gate["needs_escalation"] is True
    assert any("entropy" in reason for reason in gate["reasons"])


def test_gate_entropy_at_threshold_passes():
    diagnostics = {"samples": {"policy": {"first_read_entropy": {"category": dc.DEFAULT_MAX_ENTROPY}}}}
    answers = {"category": confident_choice("beta", "alpha", 0.99)}
    assert dc.evaluate_confidence_gate(answers, diagnostics)["needs_escalation"] is False


def test_gate_min_observed_confidence_uses_noul_certainty():
    answers = {
        "category": confident_choice("beta", "alpha", 0.9),
        "needs_rca": {"type": "noul", "noul": 0.2},
    }
    gate = dc.evaluate_confidence_gate(answers)
    assert gate["needs_escalation"] is False
    assert gate["min_observed_confidence"] == pytest.approx(0.8)


def test_gate_handles_empty_answers_and_missing_diagnostics():
    gate = dc.evaluate_confidence_gate({}, None)
    assert gate == {"needs_escalation": False, "reasons": [], "min_observed_confidence": 1.0}


def test_gate_flags_non_object_answer():
    gate = dc.evaluate_confidence_gate({"broken": "nope"})
    assert gate["needs_escalation"] is True
    assert gate["min_observed_confidence"] == 0.0
    assert any("not an object" in reason for reason in gate["reasons"])


def test_gate_flags_missing_or_unknown_answer_type():
    gate = dc.evaluate_confidence_gate({"mystery": {"confidence": 0.99}})
    assert gate["needs_escalation"] is True
    assert gate["min_observed_confidence"] == 0.0
    assert any("invalid type" in reason for reason in gate["reasons"])


def test_gate_score_confidence_only_affects_min_observed():
    # The gate's escalation triggers are choice confidence, noul ambiguity, and entropy.
    gate = dc.evaluate_confidence_gate({"severity": {"type": "score", "score": 2, "confidence": 0.5}})
    assert gate["needs_escalation"] is False
    assert gate["min_observed_confidence"] == pytest.approx(0.5)


@pytest.mark.parametrize(
    "answers,diagnostics,kwargs,match",
    [
        ([], None, {}, "answers must be a mapping"),
        ({}, None, {"min_confidence": 1.5}, "min_confidence"),
        ({}, None, {"min_confidence": -0.1}, "min_confidence"),
        ({}, None, {"max_entropy": -1}, "max_entropy"),
    ],
)
def test_gate_rejects_invalid_inputs(answers, diagnostics, kwargs, match):
    with pytest.raises(dc.DecisionError, match=match):
        dc.evaluate_confidence_gate(answers, diagnostics, **kwargs)


# ---------------------------------------------------------------------------
# SystemOne primary path
# ---------------------------------------------------------------------------


def test_decide_systemone_happy_path(keys):
    transport = StubTransport([(200, systemone_body())])
    client = make_client(transport)
    result = client.decide("THE STATE", QUESTIONS)

    assert result["ok"] is True
    assert result["backend"] == "decisions-api"
    assert result["model"] == dc.DEFAULT_SYSTEMONE_MODEL
    assert result["answers"]["category"]["choice"] == "beta"
    assert result["answers"]["needs_rca"]["noul"] == pytest.approx(0.9)
    assert isinstance(result["gate"]["needs_escalation"], bool)
    assert result["cooldown_active"] is False
    assert isinstance(result["latency_ms"], float)
    assert result["latency_ms"] >= 0.0
    assert sum(result["answers"]["category"]["probabilities"].values()) == pytest.approx(1.0)
    assert result["diagnostics"]["samples"]["policy"]["first_read_entropy"]["category"] < dc.DEFAULT_MAX_ENTROPY

    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call.url == "https://decide.example.com/v1"
    assert call.timeout == 30.0
    assert call.headers["Authorization"] == f"Bearer {keys['corp']}"
    assert call.headers["Content-Type"] == "application/json"
    assert call.payload["model"] == dc.DEFAULT_SYSTEMONE_MODEL
    assert call.payload["state"] == "THE STATE"
    assert call.payload["questions"] == QUESTIONS
    assert call.payload["questions"] is not QUESTIONS


def test_decide_accepts_flat_systemone_answers(keys):
    flat = {
        "model": dc.DEFAULT_SYSTEMONE_MODEL,
        "category": confident_choice("beta", "alpha"),
        "needs_rca": {"type": "noul", "noul": 0.9},
    }
    result = make_client(StubTransport([(200, flat)])).decide("STATE", QUESTIONS)
    assert result["answers"]["category"]["choice"] == "beta"
    assert isinstance(result["gate"]["needs_escalation"], bool)


def test_decide_systemone_provider_diagnostics_merge_and_entropy_escalation(keys):
    body = systemone_body(
        diagnostics={
            "trace": "abc",
            "samples": {"policy": {"first_read_entropy": {"category": 0.8}}},
        }
    )
    result = make_client(StubTransport([(200, body)])).decide("STATE", QUESTIONS)
    diagnostics = result["diagnostics"]
    assert diagnostics["trace"] == "abc"
    assert diagnostics["samples"]["policy"]["first_read_entropy"]["category"] == 0.8
    assert "needs_rca" not in diagnostics["samples"]["policy"]["first_read_entropy"]
    assert result["gate"]["needs_escalation"] is True
    assert any("entropy" in reason for reason in result["gate"]["reasons"])


@pytest.mark.parametrize(
    "body,match",
    [
        ({}, "missing the 'answers'"),
        ({}, "missing the 'answers'"),
        ({"_raw": "garbage"}, "non-JSON"),
        ("not-an-object", "non-object"),
    ],
)
def test_decide_systemone_malformed_bodies_raise(keys, body, match):
    if body == {}:
        body = {"model": dc.DEFAULT_SYSTEMONE_MODEL}
    with pytest.raises(dc.DecisionError, match=match):
        make_client(StubTransport([(200, body)])).decide("STATE", QUESTIONS)


def test_decide_systemone_http_error_raises_without_cooldown(keys):
    transport = StubTransport([(500, {"error": "boom"})])
    client = make_client(transport)
    with pytest.raises(dc.DecisionError, match="HTTP 500"):
        client.decide("STATE", QUESTIONS)
    assert client.cooldown_until == 0.0
    assert len(transport.calls) == 1

    transport.responses.append((200, systemone_body()))
    result = client.decide("STATE", QUESTIONS)
    assert result["backend"] == "decisions-api"
    assert len(transport.calls) == 2


def test_decide_passes_custom_timeout_and_thresholds(keys):
    transport = StubTransport(
        [
            (200, systemone_body(category={**confident_choice("beta", "alpha", 0.96), "confidence": 0.5})),
            (200, systemone_body(category={**confident_choice("beta", "alpha", 0.96), "confidence": 0.5})),
            (200, systemone_body(category=confident_choice("beta", "alpha", 0.96))),
        ]
    )
    client = make_client(transport, timeout_seconds=5.0)
    strict = client.decide("STATE", QUESTIONS)
    assert strict["gate"]["needs_escalation"] is True
    assert any("confidence" in reason for reason in strict["gate"]["reasons"])
    assert transport.calls[0].timeout == 5.0

    lenient = client.decide("STATE", QUESTIONS, min_confidence=0.4)
    assert lenient["gate"]["needs_escalation"] is False

    tight_entropy = client.decide("STATE", QUESTIONS, max_entropy=0.1)
    assert tight_entropy["gate"]["needs_escalation"] is True
    assert any("entropy" in reason for reason in tight_entropy["gate"]["reasons"])


def test_decide_normalizes_missing_probabilities_and_confidence(keys):
    body = systemone_body(
        category={"type": "choice", "choice": "beta", "confidence": 0.95},
        needs_rca=0.9,
    )
    result = make_client(StubTransport([(200, body)])).decide("STATE", QUESTIONS)
    probabilities = result["answers"]["category"]["probabilities"]
    assert probabilities["beta"] == pytest.approx(0.95)
    assert probabilities["alpha"] == pytest.approx(0.025)
    assert probabilities["gamma"] == pytest.approx(0.025)
    assert sum(probabilities.values()) == pytest.approx(1.0)
    assert result["answers"]["category"]["confidence"] == pytest.approx(0.95)
    assert isinstance(result["gate"]["needs_escalation"], bool)

    uninformed = systemone_body(category={"type": "choice", "choice": "beta"}, needs_rca=0.9)
    result = make_client(StubTransport([(200, uninformed)])).decide("STATE", QUESTIONS)
    assert result["answers"]["category"]["confidence"] == pytest.approx(1.0 / 3.0)
    assert result["gate"]["needs_escalation"] is True
    assert len(result["gate"]["reasons"]) >= 2  # low confidence and max entropy


def test_decide_missing_noul_answer_defaults_and_escalates(keys):
    body = {"model": dc.DEFAULT_SYSTEMONE_MODEL, "answers": {"category": confident_choice("beta", "alpha")}}
    result = make_client(StubTransport([(200, body)])).decide("STATE", QUESTIONS)
    assert result["answers"]["needs_rca"]["noul"] == 0.5
    assert result["gate"]["needs_escalation"] is True
    assert any("ambiguous" in reason for reason in result["gate"]["reasons"])


def test_decide_state_mapping_is_forwarded_as_json(keys):
    state = {"ticket": "TICKET-1", "count": 2}
    transport = StubTransport([(200, systemone_body())])
    make_client(transport).decide(state, QUESTIONS)
    assert transport.calls[0].payload["state"] == state
    assert transport.calls[0].payload["state"] is not state


def test_decide_normalizes_score_answers(keys):
    score_questions = {
        "severity": {"type": "score", "instructions": "Rate severity.", "criteria": ["1", "2", "3", "4", "5"]}
    }
    body = {
        "model": dc.DEFAULT_SYSTEMONE_MODEL,
        "answers": {
            "severity": {
                "type": "score",
                "score": 3,
                "confidence": 0.9,
                "probabilities": {"1": 0.025, "2": 0.025, "3": 0.9, "4": 0.025, "5": 0.025},
            }
        },
    }
    result = make_client(StubTransport([(200, body)])).decide("STATE", score_questions)
    answer = result["answers"]["severity"]
    assert answer["score"] == 3.0
    assert answer["confidence"] == pytest.approx(0.9)
    assert answer["probabilities"]["3"] == pytest.approx(0.9)
    assert sum(answer["probabilities"].values()) == pytest.approx(1.0)
    assert isinstance(result["gate"]["needs_escalation"], bool)


def test_decide_score_defaults_to_highest_numeric_level(keys):
    score_questions = {
        "severity": {"type": "score", "instructions": "Rate severity.", "criteria": [1, 2, 3]}
    }
    body = {"model": dc.DEFAULT_SYSTEMONE_MODEL, "answers": {"severity": {"type": "score"}}}
    result = make_client(StubTransport([(200, body)])).decide("STATE", score_questions)
    answer = result["answers"]["severity"]
    assert answer["score"] == 3.0
    assert answer["confidence"] == pytest.approx(1.0 / 3.0)
    assert result["gate"]["needs_escalation"] is True  # uniform distribution -> max entropy


def test_decide_choice_recovers_argmax_when_choice_is_invalid(keys):
    category = {
        "type": "choice",
        "choice": "not-an-option",
        "confidence": 0.95,
        "probabilities": {"alpha": 0.02, "beta": 0.96, "gamma": 0.02},
    }
    result = make_client(StubTransport([(200, systemone_body(category=category))])).decide("STATE", QUESTIONS)
    assert result["answers"]["category"]["choice"] == "beta"
    assert result["answers"]["category"]["confidence"] == pytest.approx(0.95)
    assert isinstance(result["gate"]["needs_escalation"], bool)


def test_decide_validates_dag_before_any_transport_call(keys):
    transport = StubTransport()
    client = make_client(transport)
    with pytest.raises(dc.DecisionError, match="invalid type"):
        client.decide("STATE", {"bad": {"type": "nope", "instructions": "x"}})
    assert transport.calls == []


# ---------------------------------------------------------------------------
# 429 / 503 cooldown spill-over
# ---------------------------------------------------------------------------


def test_429_spills_to_fallback_and_arms_cooldown(keys):
    transport = StubTransport([(429, {"error": "rate limited"}), (200, fallback_body())])
    clock = FakeClock()
    client = make_client(transport, clock=clock)

    result = client.decide("THE STATE", QUESTIONS)

    assert result["ok"] is True
    assert result["backend"] == "openai-compatible-fallback"
    assert result["model"] == dc.DEFAULT_FALLBACK_MODEL
    assert result["cooldown_active"] is True
    assert client.cooldown_until == pytest.approx(1030.0)
    assert sum(result["answers"]["category"]["probabilities"].values()) == pytest.approx(1.0)
    assert result["diagnostics"]["usage"] == {"input_tokens": 12, "output_tokens": 7}

    assert len(transport.calls) == 2
    fallback = transport.calls[1]
    assert fallback.url == dc.DEFAULT_FALLBACK_URL
    assert fallback.headers["Authorization"] == f"Bearer {keys['fallback']}"
    assert fallback.payload["model"] == dc.DEFAULT_FALLBACK_MODEL
    assert fallback.payload["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in fallback.payload
    assert fallback.payload["temperature"] == 0
    assert fallback.payload["response_format"] == {"type": "json_object"}
    prompt = fallback.payload["messages"][1]["content"]
    assert "THE STATE" in prompt
    assert "'category'" in prompt
    assert "'needs_rca'" in prompt
    assert "probabilities MUST sum to 1.0" in prompt


def test_503_also_spills_to_fallback(keys):
    transport = StubTransport([(503, {"error": "unavailable"}), (200, fallback_body())])
    result = make_client(transport).decide("STATE", QUESTIONS)
    assert result["backend"] == "openai-compatible-fallback"
    assert len(transport.calls) == 2
    assert transport.calls[1].url == dc.DEFAULT_FALLBACK_URL


def test_stays_on_fallback_during_cooldown(keys):
    transport = StubTransport([(429, {}), (200, fallback_body()), (200, fallback_body())])
    clock = FakeClock()
    client = make_client(transport, clock=clock)

    first = client.decide("STATE", QUESTIONS)
    assert first["backend"] == "openai-compatible-fallback"

    clock.advance(10.0)
    second = client.decide("STATE", QUESTIONS)
    assert second["backend"] == "openai-compatible-fallback"
    assert second["cooldown_active"] is True
    assert len(transport.calls) == 3
    assert transport.calls[2].url == dc.DEFAULT_FALLBACK_URL
    assert all(call.url != dc.DEFAULT_SYSTEMONE_URL for call in transport.calls[2:])


def test_returns_to_systemone_at_cooldown_boundary(keys):
    transport = StubTransport(
        [(429, {}), (200, fallback_body()), (200, fallback_body()), (200, systemone_body())]
    )
    clock = FakeClock()
    client = make_client(transport, clock=clock)

    client.decide("STATE", QUESTIONS)
    assert client.cooldown_until == pytest.approx(1030.0)

    clock.advance(10.0)
    during = client.decide("STATE", QUESTIONS)
    assert during["backend"] == "openai-compatible-fallback"

    clock.advance(20.0)  # exactly cooldown_until -> SystemOne again
    after = client.decide("STATE", QUESTIONS)
    assert after["backend"] == "decisions-api"
    assert after["cooldown_active"] is False
    assert transport.calls[-1].url == "https://decide.example.com/v1"


def test_missing_primary_key_fails_closed(keys, monkeypatch):
    monkeypatch.delenv("FLEX_DECIDE_API_KEY")
    transport = StubTransport([(200, fallback_body())])
    clock = FakeClock()
    client = make_client(transport, clock=clock)

    with pytest.raises(dc.DecisionError, match="primary config is incomplete"):
        client.decide("STATE", QUESTIONS)
    assert transport.calls == []


def test_both_keys_missing_raises(monkeypatch):
    transport = StubTransport()
    client = dc.DecisionClient(primary_url="", transport_fn=transport, now_fn=FakeClock())
    with pytest.raises(dc.DecisionError, match="Neither"):
        client.decide("STATE", QUESTIONS)
    assert transport.calls == []


def test_missing_corp_key_without_fallback_raises(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-secret-key")
    transport = StubTransport()
    client = dc.DecisionClient(primary_url="", transport_fn=transport, now_fn=FakeClock())
    with pytest.raises(dc.DecisionError, match="allow_fallback=False"):
        client.decide("STATE", QUESTIONS, allow_fallback=False)
    assert transport.calls == []


def test_429_with_allow_fallback_false_raises_but_arms_cooldown(keys):
    transport = StubTransport([(429, {"error": "slow down"})])
    client = make_client(transport)
    with pytest.raises(dc.DecisionError, match="allow_fallback=False"):
        client.decide("STATE", QUESTIONS, allow_fallback=False)
    assert client.cooldown_until == pytest.approx(1030.0)
    assert len(transport.calls) == 1


def test_429_without_fallback_key_raises_then_spills_once_key_appears(keys, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    transport = StubTransport([(429, {})])
    client = make_client(transport)
    with pytest.raises(dc.DecisionError, match="DEEPSEEK_API_KEY"):
        client.decide("STATE", QUESTIONS)
    assert client.cooldown_until == pytest.approx(1030.0)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-secret-key")
    transport.responses.append((200, fallback_body()))
    result = client.decide("STATE", QUESTIONS)
    assert result["backend"] == "openai-compatible-fallback"
    assert len(transport.calls) == 2
    assert transport.calls[1].url == dc.DEFAULT_FALLBACK_URL


def test_fallback_invalid_json_raises_and_cooldown_persists(keys):
    transport = StubTransport([(429, {}), (200, fallback_body(content="this is not json"))])
    clock = FakeClock()
    client = make_client(transport, clock=clock)
    with pytest.raises(dc.DecisionError, match="invalid JSON"):
        client.decide("STATE", QUESTIONS)
    assert client.cooldown_until == pytest.approx(1030.0)

    transport.responses.append((200, fallback_body()))
    result = client.decide("STATE", QUESTIONS)
    assert result["backend"] == "openai-compatible-fallback"
    assert len(transport.calls) == 3
    assert transport.calls[2].url == dc.DEFAULT_FALLBACK_URL


def test_fallback_strips_markdown_fences(keys):
    fenced = "```json\n" + json.dumps(
        {"category": confident_choice("beta", "alpha"), "needs_rca": {"type": "noul", "noul": 0.9}}
    ) + "\n```"
    transport = StubTransport([(429, {}), (200, fallback_body(content=fenced))])
    result = make_client(transport).decide("STATE", QUESTIONS)
    assert result["answers"]["category"]["choice"] == "beta"


def test_fallback_invalid_choice_forces_escalation(keys):
    answers = {
        "category": {"type": "choice", "choice": "bogus", "confidence": 0.95},
        "needs_rca": {"type": "noul", "noul": 0.9},
    }
    transport = StubTransport([(429, {}), (200, fallback_body(answers))])
    result = make_client(transport).decide("STATE", QUESTIONS)
    assert result["answers"]["category"]["choice"] == "alpha"  # schema fallback
    assert result["answers"]["category"]["confidence"] == 0.0
    assert result["gate"]["needs_escalation"] is True


def test_fallback_normalizes_probabilities_and_caps_confidence(keys):
    answers = {
        "category": {
            "type": "choice",
            "choice": "beta",
            "confidence": 0.9,
            "probabilities": {"beta": 3, "alpha": 1, "ignored": 99},
        },
        "needs_rca": {"type": "noul", "noul": 0.9},
    }
    transport = StubTransport([(429, {}), (200, fallback_body(answers))])
    result = make_client(transport).decide("STATE", QUESTIONS)
    probabilities = result["answers"]["category"]["probabilities"]
    assert probabilities == pytest.approx({"alpha": 0.25, "beta": 0.75, "gamma": 0.0})
    assert sum(probabilities.values()) == pytest.approx(1.0)
    assert result["answers"]["category"]["confidence"] == pytest.approx(0.75)
    assert result["gate"]["needs_escalation"] is True
    assert any("entropy" in reason for reason in result["gate"]["reasons"])


def test_fallback_metrics_usage(keys):
    usage = {"prompt_tokens": 21, "completion_tokens": 9}
    transport = StubTransport([(429, {}), (200, fallback_body(usage=usage))])
    result = make_client(transport).decide("STATE", QUESTIONS)
    assert result["diagnostics"]["usage"] == {"input_tokens": 21, "output_tokens": 9}


# ---------------------------------------------------------------------------
# transport & TLS
# ---------------------------------------------------------------------------


class _FakeResponse:
    status = 200

    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def getcode(self) -> int:
        return 200

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def test_default_transport_posts_json_with_tls_auth_and_timeout(monkeypatch):
    captured: dict[str, Any] = {}

    def fake_urlopen(request, context=None, timeout=None):
        captured["request"] = request
        captured["context"] = context
        captured["timeout"] = timeout
        return _FakeResponse(b'{"answers": {}}')

    monkeypatch.setattr(dc, "_urlopen_no_redirect", fake_urlopen)
    status, body = dc._default_transport(
        "https://example.invalid/v1/systemone",
        {"model": "m", "state": "s"},
        {"Authorization": "Bearer secret", "Content-Type": "application/json"},
        12.5,
    )

    assert status == 200
    assert body == {"answers": {}}
    request = captured["request"]
    assert request.full_url == "https://example.invalid/v1/systemone"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer secret"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data) == {"model": "m", "state": "s"}
    assert captured["timeout"] == 12.5
    context = captured["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_default_transport_returns_http_error_status(monkeypatch):
    def fake_urlopen(request, context=None, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url,
            429,
            "Too Many Requests",
            {},
            io.BytesIO(b'{"error": "slow down"}'),
        )

    monkeypatch.setattr(dc, "_urlopen_no_redirect", fake_urlopen)
    status, body = dc._default_transport("https://example.invalid/x", {}, {}, 5.0)
    assert status == 429
    assert body == {"error": "slow down"}


def test_ssl_context_never_disables_verification():
    context = dc._build_ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_ssl_context_rejects_unloadable_cert_file(monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", "/definitely/missing/ca-bundle.pem")
    with pytest.raises(dc.DecisionError, match="SSL_CERT_FILE"):
        dc._build_ssl_context()


def test_transport_exception_is_redacted(keys):
    transport = StubTransport([RuntimeError(f"auth failed for {keys['corp']}")])
    client = make_client(transport)
    with pytest.raises(dc.DecisionError) as excinfo:
        client.decide("STATE", QUESTIONS)
    message = str(excinfo.value)
    assert keys["corp"] not in message
    assert "***" in message
    assert "RuntimeError" in message


@pytest.mark.parametrize(
    "response,match",
    [
        ("not-a-tuple", "invalid response"),
        (("oops",), "invalid response"),
        ((True, {}), "invalid HTTP status"),
        (("nope", {}), "non-numeric HTTP status"),
    ],
)
def test_transport_invalid_shapes_raise(keys, response, match):
    with pytest.raises(dc.DecisionError, match=match):
        make_client(StubTransport([response])).decide("STATE", QUESTIONS)


def test_api_keys_never_appear_in_returned_result(keys):
    result = make_client(StubTransport([(200, systemone_body())])).decide("STATE", QUESTIONS)
    serialized = json.dumps(result)
    assert keys["corp"] not in serialized
    assert keys["fallback"] not in serialized


# ---------------------------------------------------------------------------
# classify_ticket
# ---------------------------------------------------------------------------


def test_classify_ticket_end_to_end(keys):
    transport = StubTransport([(200, {"answers": classification_answers()})])
    client = make_client(transport)

    result = client.classify_ticket(
        "TICKET-46931: batch push dropped three advisories",
        past_context="Previous ticket TICKET-46889 had the same batch drop.",
    )

    assert result["backend"] == "decisions-api"
    classification = result["classification"]
    assert classification["category"] == "routine_close"
    assert classification["category_confidence"] >= 0.0
    assert classification["specialist"] == "@triage-runner"
    assert classification["specialist_confidence"] == pytest.approx(0.95)
    assert classification["needs_rca_probability"] == pytest.approx(0.88)
    assert classification["needs_rca"] is True
    assert sum(classification["category_probabilities"].values()) == pytest.approx(1.0)
    assert isinstance(result["gate"]["needs_escalation"], bool)
    assert result["gate"]["min_observed_confidence"] >= 0.0

    assert len(transport.calls) == 1
    payload = transport.calls[0].payload
    assert "TICKET-46931" in payload["state"]
    assert "TICKET-46889" in payload["state"]

    questions = payload["questions"]
    assert list(questions) == ["category", "specialist", "needs_rca"]
    assert "routine_close" in questions["category"]["criteria"]
    assert "@triage-runner" in questions["specialist"]["criteria"]
    assert "root-cause analysis" in questions["needs_rca"]["instructions"]
    assert questions["specialist"]["depends_on"] == ["category"]

    order = dc.validate_question_dag(questions)
    assert order.index("category") < order.index("specialist")


def test_classify_ticket_low_confidence_escalates(keys):
    answers = classification_answers(category_confidence=0.5)
    transport = StubTransport([(200, {"answers": answers})])
    result = make_client(transport).classify_ticket("ticket text")
    assert result["classification"]["category"] == "routine_close"
    assert result["gate"]["needs_escalation"] is True
    assert any("confidence" in reason for reason in result["gate"]["reasons"])


def test_classify_ticket_spills_to_fallback(keys):
    transport = StubTransport([(429, {}), (200, fallback_body(classification_answers()))])
    result = make_client(transport).classify_ticket("TICKET-1: dropped advisories in a live batch push")
    assert result["backend"] == "openai-compatible-fallback"
    assert result["cooldown_active"] is True
    assert result["classification"]["category"] == "routine_close"
    assert result["classification"]["specialist"] == "@triage-runner"
    assert result["classification"]["needs_rca"] is True
    assert isinstance(result["gate"]["needs_escalation"], bool)
    prompt = transport.calls[1].payload["messages"][1]["content"]
    assert "routine_close" in prompt
    assert "@triage-runner" in prompt


@pytest.mark.parametrize("text", ["", "   ", "\n\t"])
def test_classify_ticket_rejects_empty_text(keys, text):
    transport = StubTransport()
    client = make_client(transport)
    with pytest.raises(dc.DecisionError, match="non-empty ticket text"):
        client.classify_ticket(text)
    assert transport.calls == []


# ---------------------------------------------------------------------------
# recommend_swarm_models
# ---------------------------------------------------------------------------


ROLES = [
    {"name": "implementer", "brief": "Write and test the parser", "needs": "code-only tools"},
    {"name": "reviewer", "brief": "Review the diff", "needs": "read-only second opinion"},
]


def test_recommend_swarm_models_end_to_end(keys):
    answers = {
        "role_0": confident_choice("fast-worker", "free-coder", 0.96),
        "role_1": {
            "type": "choice",
            "choice": "astra-reviewer",
            "confidence": 0.4,
            "probabilities": {"astra-reviewer": 0.4, "fast-worker": 0.6},
        },
    }
    transport = StubTransport([(200, {"answers": answers})])
    result = make_client(transport).recommend_swarm_models("Ship the parser", ROLES)

    assert result["backend"] == "decisions-api"
    recommendations = result["recommendations"]
    assert list(recommendations) == ["implementer", "reviewer"]
    assert recommendations["implementer"]["target"] == "fast-worker"
    assert recommendations["implementer"]["confidence"] == pytest.approx(0.96)
    assert recommendations["implementer"]["needs_escalation"] is False
    assert recommendations["reviewer"]["target"] == "astra-reviewer"
    assert recommendations["reviewer"]["confidence"] == pytest.approx(0.4)
    assert recommendations["reviewer"]["needs_escalation"] is True
    assert sum(recommendations["reviewer"]["probabilities"].values()) == pytest.approx(1.0)
    assert result["gate"]["needs_escalation"] is True

    payload = transport.calls[0].payload
    assert list(payload["questions"]) == ["role_0", "role_1"]
    assert list(payload["questions"]["role_0"]["criteria"]) == EXPECTED_PRESETS
    assert "implementer" in payload["questions"]["role_0"]["instructions"]
    assert "Write and test the parser" in payload["questions"]["role_0"]["instructions"]
    assert "Ship the parser" in payload["state"]
    assert "reviewer" in payload["state"]


def test_recommend_filters_by_route_catalog(keys):
    catalog = {"routes": {"fast-worker": {}, "free-coder": {}, "astra-reviewer": {}}}
    answers = {
        "role_0": confident_choice("free-coder", "fast-worker", 0.97),
        "role_1": confident_choice("astra-reviewer", "free-coder", 0.97),
    }
    transport = StubTransport([(200, {"answers": answers})])
    result = make_client(transport).recommend_swarm_models("goal", ROLES, catalog)

    criteria = transport.calls[0].payload["questions"]["role_0"]["criteria"]
    assert list(criteria) == ["fast-worker", "astra-reviewer"]
    assert result["recommendations"]["implementer"]["target"] == "fast-worker"
    assert result["recommendations"]["reviewer"]["target"] == "astra-reviewer"
    assert all(not rec["needs_escalation"] for rec in result["recommendations"].values())


def test_recommend_filters_by_provider_models(keys):
    fw = dc.SWARM_MODEL_PRESETS["fast-worker"]
    hw = dc.SWARM_MODEL_PRESETS["hydrogen-worker"]
    catalog = {
        "providers": {
            fw["provider"].removeprefix("custom:"): {"models": [fw["model"]]},
            hw["provider"].removeprefix("custom:"): {"models": [hw["model"]]},
        }
    }
    answers = {
        "role_0": confident_choice("free-coder", "fast-worker", 0.97),
        "role_1": confident_choice("fast-worker", "free-coder", 0.97),
    }
    transport = StubTransport([(200, {"answers": answers})])
    result = make_client(transport).recommend_swarm_models("goal", ROLES, catalog)

    criteria = transport.calls[0].payload["questions"]["role_0"]["criteria"]
    assert {"fast-worker", "hydrogen-worker"} <= set(criteria)
    assert set(result["recommendations"]) == {"implementer", "reviewer"}


def test_recommend_single_available_target_uses_deterministic_fast_path(keys):
    transport = StubTransport()
    result = make_client(transport).recommend_swarm_models(
        "goal", ROLES, {"routes": {"deep-architect": {}}}
    )
    assert transport.calls == []
    assert result["backend"] == "none"
    assert result["recommendations"]["implementer"] == {
        "target": "deep-architect",
        "confidence": 1.0,
        "probabilities": {"deep-architect": 1.0},
        "needs_escalation": False,
    }
    assert result["recommendations"]["reviewer"]["target"] == "deep-architect"



def test_recommend_rejects_non_mapping_catalog(keys):
    client = make_client(StubTransport())
    with pytest.raises(dc.DecisionError, match="catalog must be a mapping"):
        client.recommend_swarm_models("goal", ROLES, "not-a-catalog")


@pytest.mark.parametrize(
    "roles,match",
    [
        ([], "non-empty list"),
        ([{}], "non-empty 'name'"),
        ([{"name": "a", "brief": "x"}, {"name": "a", "brief": "y"}], "Duplicate"),
        ([{"name": "a"}], "non-empty 'brief' or 'needs'"),
        (["not-a-role"], "must be a mapping"),
        ([{"name": "a", "brief": 5}], "brief/needs must be strings"),
    ],
)
def test_recommend_rejects_bad_roles(keys, roles, match):
    transport = StubTransport()
    client = make_client(transport)
    with pytest.raises(dc.DecisionError, match=match):
        client.recommend_swarm_models("goal", roles)
    assert transport.calls == []


def test_recommend_rejects_empty_goal(keys):
    with pytest.raises(dc.DecisionError, match="non-empty goal"):
        make_client(StubTransport()).recommend_swarm_models("   ", ROLES)


# ---------------------------------------------------------------------------
# thread safety
# ---------------------------------------------------------------------------


def test_concurrent_decide_is_thread_safe(keys):
    transport = StubTransport([(200, systemone_body()) for _ in range(8)])
    client = make_client(transport)
    results: list[dict[str, Any]] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            results.append(client.decide("STATE", QUESTIONS))
        except BaseException as exc:  # noqa: BLE001 - collected for the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    assert len(results) == 8
    assert all(result["backend"] == "decisions-api" for result in results)
    assert len(transport.calls) == 8


# --------------------------------------------------------------------------- OAuth2 client-credentials flow


class _FakeHTTPResp:
    def __init__(self, body: dict[str, Any]) -> None:
        self._raw = json.dumps(body).encode("utf-8")
    def read(self) -> bytes:
        return self._raw
    def __enter__(self) -> "_FakeHTTPResp":
        return self
    def __exit__(self, *args: Any) -> None:
        return None


def test_oauth2_mints_bearer_jwt_and_caches_in_memory(monkeypatch):
    monkeypatch.setenv("FLEX_DECIDE_CLIENT_ID", "cid-123")
    monkeypatch.setenv("FLEX_DECIDE_CLIENT_SECRET", "csec-456")
    monkeypatch.setenv("FLEX_DECIDE_TOKEN_URL", "https://auth.example.com/oauth/token")
    token_calls = []
    def fake_urlopen(req, context=None, timeout=None):
        token_calls.append(req.full_url)
        return _FakeHTTPResp({"access_token": "jwt-tok-1", "expires_in": 3600})
    monkeypatch.setattr(dc, "_urlopen_no_redirect", fake_urlopen)
    clock = FakeClock(1000.0)
    monkeypatch.setattr("time.time", lambda: clock.now)
    monkeypatch.setattr(dc.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(dc.time, "time", lambda: clock.now)
    transport = StubTransport([(200, systemone_body()), (200, systemone_body())])
    client = make_client(transport, clock=clock)
    r1 = client.decide("STATE-1", QUESTIONS)
    r2 = client.decide("STATE-2", QUESTIONS)
    assert r1["backend"] == "decisions-api"
    assert r2["backend"] == "decisions-api"
    assert len(token_calls) == 1
    assert len(transport.calls) == 2
    assert transport.calls[0].headers["Authorization"] == "Bearer jwt-tok-1"
    assert transport.calls[1].headers["Authorization"] == "Bearer jwt-tok-1"


def test_oauth2_refreshes_within_30s_of_expiry(monkeypatch):
    monkeypatch.setenv("FLEX_DECIDE_CLIENT_ID", "cid-123")
    monkeypatch.setenv("FLEX_DECIDE_CLIENT_SECRET", "csec-456")
    monkeypatch.setenv("FLEX_DECIDE_TOKEN_URL", "https://auth.example.com/oauth/token")
    tokens = ["jwt-tok-1", "jwt-tok-2"]
    def fake_urlopen(req, context=None, timeout=None):
        return _FakeHTTPResp({"access_token": tokens.pop(0), "expires_in": 120})
    monkeypatch.setattr(dc, "_urlopen_no_redirect", fake_urlopen)
    clock = FakeClock(1000.0)
    monkeypatch.setattr("time.time", lambda: clock.now)
    monkeypatch.setattr(dc.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(dc.time, "time", lambda: clock.now)
    transport = StubTransport([(200, systemone_body()), (200, systemone_body())])
    client = make_client(transport, clock=clock)
    client.decide("STATE-1", QUESTIONS)
    clock.advance(125.0)  # past expiry
    client.decide("STATE-2", QUESTIONS)
    assert len(transport.calls) == 2
    assert transport.calls[0].headers["Authorization"] == "Bearer jwt-tok-1"
    assert transport.calls[1].headers["Authorization"] == "Bearer jwt-tok-2"


def test_oauth2_redacts_client_secret_and_access_token_on_error(monkeypatch):
    monkeypatch.setenv("FLEX_DECIDE_CLIENT_ID", "cid-123")
    monkeypatch.setenv("FLEX_DECIDE_CLIENT_SECRET", "super-secret-client-pw")
    monkeypatch.setenv("FLEX_DECIDE_TOKEN_URL", "https://auth.example.com/oauth/token")
    monkeypatch.setattr(
        dc,
        "_urlopen_no_redirect",
        lambda req, context=None, timeout=None: _FakeHTTPResp(
            {"access_token": "super-secret-jwt-tok", "expires_in": 3600}
        ),
    )
    transport = StubTransport(
        [
            RuntimeError("boom with super-secret-client-pw and super-secret-jwt-tok"),
        ]
    )
    client = make_client(transport)
    with pytest.raises(dc.DecisionError) as exc_info:
        client.decide("STATE", QUESTIONS)
    assert len(transport.calls) == 1
    msg = str(exc_info.value)
    assert "super-secret-client-pw" not in msg
    assert "super-secret-jwt-tok" not in msg


def test_empty_primary_url_falls_back_to_deepseek(keys):
    transport = StubTransport(
        [
            (200, fallback_body()),
        ]
    )
    client = dc.DecisionClient(
        primary_url="",
        fallback_key_env="DEEPSEEK_API_KEY",
        transport_fn=transport,
        now_fn=FakeClock(),
    )
    result = client.decide("STATE", QUESTIONS)
    assert result["backend"] == "openai-compatible-fallback"
    assert transport.calls[0].url == dc.DEFAULT_FALLBACK_URL


def test_no_redirect_handler_rejects_3xx():
    handler = dc._NoRedirectHandler()
    req = dc.urllib.request.Request("https://example.invalid/v1", method="POST")
    with pytest.raises(dc.DecisionError, match="Refusing HTTP 302 redirect"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://evil.invalid/steal")


def test_partial_primary_config_fails_closed(monkeypatch):
    monkeypatch.setenv("FLEX_DECIDE_TOKEN_URL", "https://auth.example.com/oauth/token")
    with pytest.raises(dc.DecisionError, match="FLEX_DECIDE_URL"):
        dc.DecisionClient(transport_fn=StubTransport())

    monkeypatch.setenv("FLEX_DECIDE_URL", "https://decide.example.com/v1")
    with pytest.raises(dc.DecisionError, match="FLEX_DECIDE_CLIENT_ID"):
        dc.DecisionClient(transport_fn=StubTransport())

    monkeypatch.setenv("FLEX_DECIDE_CLIENT_ID", "cid-123")
    client = dc.DecisionClient(transport_fn=StubTransport())
    with pytest.raises(dc.DecisionError, match="FLEX_DECIDE_CLIENT_SECRET"):
        client.decide("STATE", QUESTIONS)


@pytest.mark.parametrize("bad_expires", [0, -10])
def test_oauth2_rejects_non_positive_expires_in(monkeypatch, bad_expires):
    monkeypatch.setenv("FLEX_DECIDE_CLIENT_ID", "cid-123")
    monkeypatch.setenv("FLEX_DECIDE_CLIENT_SECRET", "csec-456")
    monkeypatch.setenv("FLEX_DECIDE_TOKEN_URL", "https://auth.example.com/oauth/token")
    monkeypatch.setattr(
        dc,
        "_urlopen_no_redirect",
        lambda req, context=None, timeout=None: _FakeHTTPResp(
            {"access_token": "jwt-tok-1", "expires_in": bad_expires}
        ),
    )
    client = make_client(StubTransport())
    with pytest.raises(dc.DecisionError, match="non-positive 'expires_in'"):
        client.decide("STATE", QUESTIONS)


def test_generic_fallback_omits_deepseek_thinking(keys):
    transport = StubTransport([(200, fallback_body())])
    client = dc.DecisionClient(
        primary_url="",
        fallback_url="https://api.openai.com/v1/chat/completions",
        fallback_model="gpt-4o-mini",
        transport_fn=transport,
        now_fn=FakeClock(),
    )
    result = client.decide("STATE", QUESTIONS)
    assert result["backend"] == "openai-compatible-fallback"
    payload = transport.calls[0].payload
    assert "thinking" not in payload
    assert "reasoning_effort" not in payload


def test_cooldown_checked_before_oauth2_token_minting(monkeypatch):
    monkeypatch.setenv("FLEX_DECIDE_CLIENT_ID", "cid-123")
    monkeypatch.setenv("FLEX_DECIDE_CLIENT_SECRET", "csec-456")
    monkeypatch.setenv("FLEX_DECIDE_TOKEN_URL", "https://auth.example.com/oauth/token")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-secret-key")
    token_calls = 0

    def fake_urlopen(req, context=None, timeout=None):
        nonlocal token_calls
        token_calls += 1
        return _FakeHTTPResp({"access_token": "jwt-tok-1", "expires_in": 3600})

    monkeypatch.setattr(dc, "_urlopen_no_redirect", fake_urlopen)
    transport = StubTransport([(429, {}), (200, fallback_body()), (200, fallback_body())])
    clock = FakeClock()
    client = make_client(transport, clock=clock)

    client.decide("STATE-1", QUESTIONS)
    assert token_calls == 1
    clock.advance(5.0)
    client.decide("STATE-2", QUESTIONS)
    assert token_calls == 1  # cooldown active -> did not mint token


# ---------------------------------------------------------------------------
# status reporting & Hermes profile secret scope
# ---------------------------------------------------------------------------


class FakeSecretScope:
    """Stand-in for Hermes ``agent.secret_scope`` (multiplexed gateway, per-turn profile scope)."""

    class UnscopedSecretError(RuntimeError):
        pass

    def __init__(self, mapping: dict[str, str] | None, *, multiplex: bool = True) -> None:
        self.mapping = mapping
        self.multiplex = multiplex
        self.reads: list[str] = []

    def get_secret(self, name: str, default: Any = None) -> Any:
        self.reads.append(name)
        if self.mapping is None:
            if self.multiplex:
                raise self.UnscopedSecretError(name)
            return os.environ.get(name, default)
        return self.mapping.get(name, default)

    def current_secret_scope(self) -> Any:
        return self.mapping

    def is_multiplex_active(self) -> bool:
        return self.multiplex


OAUTH_PROFILE = {
    "FLEX_DECIDE_URL": "https://gateway.example.com/providers/gemini/v1beta/decisions",
    "FLEX_DECIDE_MODEL": "gemini-decision-2",
    "FLEX_DECIDE_TOKEN_URL": "https://idp.example.com/api/oidc/token",
    "FLEX_DECIDE_CLIENT_ID": "exon-test",
    "FLEX_DECIDE_CLIENT_SECRET_ENV": "EXON_TEST_CLIENT_SECRET",
    "EXON_TEST_CLIENT_SECRET": "scope-client-secret-value",
}


def test_status_reports_oauth2_configuration_without_secret_values(monkeypatch):
    monkeypatch.setenv("FLEX_DECIDE_CLIENT_SECRET", "oauth-secret-value-xyz")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-secret-value")
    client = make_client(
        StubTransport(),
        token_url="https://auth.example.com/oauth/token",
        client_id="cid-123",
    )
    status = client.status()
    assert status["auth_mode"] == "oauth2_client_credentials"
    assert status["primary_url"] == status["systemone_url"] == "https://decide.example.com/v1"
    assert status["primary_model"] == status["systemone_model"] == "gemini-decision-2"
    assert status["token_url"] == "https://auth.example.com/oauth/token"
    assert status["client_id"] == "cid-123"
    assert status["client_secret_env"] == "FLEX_DECIDE_CLIENT_SECRET"
    assert status["client_secret_configured"] is True
    assert status["api_key_configured"] is False
    assert status["systemone_key_configured"] is True
    assert status["primary_configured"] is True
    assert status["fallback_key_env"] == "DEEPSEEK_API_KEY"
    assert status["fallback_key_configured"] is True
    assert status["config_source"] == "os.environ"
    blob = json.dumps(status)
    assert "oauth-secret-value-xyz" not in blob and "deepseek-secret-value" not in blob

    monkeypatch.delenv("FLEX_DECIDE_CLIENT_SECRET")
    status = client.status()
    assert status["client_secret_configured"] is False
    assert status["systemone_key_configured"] is False
    assert status["primary_configured"] is False


def test_status_reports_bearer_and_unconfigured_modes(monkeypatch):
    monkeypatch.setenv("FLEX_DECIDE_API_KEY", "bearer-secret-value")
    bearer = make_client(StubTransport()).status()
    assert bearer["auth_mode"] == "bearer_api_key"
    assert bearer["api_key_configured"] is True and bearer["systemone_key_configured"] is True
    assert bearer["token_url"] == "" and bearer["client_id"] == ""
    assert "bearer-secret-value" not in json.dumps(bearer)

    none = dc.DecisionClient(transport_fn=StubTransport()).status()
    assert none["auth_mode"] == "none"
    assert none["primary_url"] == "" and none["primary_configured"] is False


def test_client_resolves_config_from_hermes_profile_scope(monkeypatch):
    """A routed profile's .env lives in the secret scope, not os.environ (multiplexed gateway)."""
    monkeypatch.setenv("FLEX_DECIDE_URL", "https://launch-profile.example.com/v1")
    scope = FakeSecretScope(dict(OAUTH_PROFILE))
    monkeypatch.setattr(dc, "_SECRET_SCOPE_MODULE", scope)
    client = dc.DecisionClient(transport_fn=StubTransport(), now_fn=FakeClock())
    status = client.status()
    assert status["systemone_url"] == OAUTH_PROFILE["FLEX_DECIDE_URL"]
    assert status["systemone_model"] == "gemini-decision-2"
    assert status["auth_mode"] == "oauth2_client_credentials"
    assert status["client_secret_env"] == "EXON_TEST_CLIENT_SECRET"
    assert status["client_secret_configured"] is True
    assert status["config_source"] == "hermes_profile_scope"
    assert status["profile_scope_active"] is True and status["multiplex_active"] is True
    assert "scope-client-secret-value" not in json.dumps(status)


def test_unscoped_multiplex_read_fails_closed_to_defaults(monkeypatch):
    monkeypatch.setenv("FLEX_DECIDE_URL", "https://other-profile.example.com/v1")
    monkeypatch.setattr(dc, "_SECRET_SCOPE_MODULE", FakeSecretScope(None, multiplex=True))
    client = dc.DecisionClient(transport_fn=StubTransport())
    assert client.status()["systemone_url"] == ""
    assert client.status()["config_source"] == "os.environ"


def test_get_decision_client_is_cached_per_profile_configuration(monkeypatch):
    scope = FakeSecretScope(dict(OAUTH_PROFILE))
    monkeypatch.setattr(dc, "_SECRET_SCOPE_MODULE", scope)
    dc.reset_decision_client()
    try:
        first = dc.get_decision_client()
        assert dc.get_decision_client() is first
        assert first.status()["systemone_url"] == OAUTH_PROFILE["FLEX_DECIDE_URL"]

        scope.mapping = {}  # another profile without FLEX_DECIDE_* settings
        other = dc.get_decision_client()
        assert other is not first
        assert other.status()["systemone_url"] == ""
        assert other.status()["systemone_model"] == dc.DEFAULT_DECISION_MODEL

        scope.mapping = dict(OAUTH_PROFILE)
        assert dc.get_decision_client() is first  # cooldown/token cache survive across turns

        custom = dc.DecisionClient(transport_fn=StubTransport())
        dc.reset_decision_client(custom)
        assert dc.get_decision_client() is custom
    finally:
        dc.reset_decision_client()


def test_real_secret_scope_module_is_optional(monkeypatch):
    """Standalone (no Hermes on sys.path) resolution falls back to os.environ."""
    monkeypatch.setattr(dc, "_SECRET_SCOPE_MODULE", dc._UNSET)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", None)
    monkeypatch.setenv("FLEX_DECIDE_MODEL", "gemini-decision-x")
    assert dc._secret_scope_module() is None
    assert dc.DecisionClient(transport_fn=StubTransport()).status()["systemone_model"] == "gemini-decision-x"
