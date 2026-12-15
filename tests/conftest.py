"""Test fixtures: isolated HERMES_HOME with sample providers, aliases, and profiles."""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
HERMES_SRC = Path.home() / ".hermes" / "hermes-agent"


def pin_standalone_env_resolution(monkeypatch) -> None:
    """Make every loaded decision_client read ``os.environ`` (no live Hermes profile scope).

    Tests stub env via monkeypatch; a host Hermes checkout on ``sys.path`` must not change how
    ``FLEX_DECIDE_*`` resolves. Tests that exercise the profile scope install a fake module.
    """
    for name, module in list(sys.modules.items()):
        if name.endswith(".decision_client") and hasattr(module, "_SECRET_SCOPE_MODULE"):
            monkeypatch.setattr(module, "_SECRET_SCOPE_MODULE", None)


@pytest.fixture(autouse=True)
def _standalone_decision_env(monkeypatch):
    # A developer shell or Hermes profile may export live FLEX_DECIDE_* settings; tests start clean.
    for name in list(os.environ):
        if name.startswith("FLEX_DECIDE_"):
            monkeypatch.delenv(name, raising=False)
    pin_standalone_env_resolution(monkeypatch)
    yield


def load_plugin_pkg():
    """Import flex-delegation as a package under a stable synthetic module name."""
    pkg_name = "flex_delegation_pkg"
    if pkg_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            PLUGIN_ROOT / "__init__.py",
            submodule_search_locations=[str(PLUGIN_ROOT)],
        )
        mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        sys.modules[pkg_name] = mod
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return sys.modules[pkg_name]


SAMPLE_CONFIG = """
providers:
  litellm:
    name: LiteLLM Gemini
    api: https://api.example.com/v1
    discover_models: false
    models:
      gemini-4-neon: {}
      gemini-4-argon: {}
  openrouter:
    name: OpenRouter Free
    api: https://openrouter.ai/api/v1
    discover_models: false
    models:
      glm-5-3: {}
      deepseek-chat: {}
  openai-proxy:
    name: OpenAI Proxy
    api: https://api.openai.com/v1
    discover_models: false
    models:
      gpt-6.2-sol: {}
model_aliases:
  glm:
    model: glm-5-3
    provider: custom:openrouter
  sol:
    model: gpt-6.2-sol
    provider: custom:openai-proxy
delegation:
  backend: profile_routes
  backends:
    profile_routes:
      default: deepseek
      profiles:
        - name: deepseek
          description: Read-only DeepSeek investigator
        - name: coder
          description: GLM-5.3 coder
    model_map:
      default: fast
      options:
        - name: fast
          description: Free GLM route
          provider: custom:openrouter
          model: glm-5-3
          reasoning_effort: low
"""


@pytest.fixture()
def hermes_env(tmp_path, monkeypatch):
    home = tmp_path / "hermes_home"
    home.mkdir()
    (home / "config.yaml").write_text(SAMPLE_CONFIG, encoding="utf-8")
    for pname in ("deepseek", "coder", "reviewer"):
        pdir = home / "profiles" / pname
        pdir.mkdir(parents=True)
        (pdir / "config.yaml").write_text("model:\n  default: glm-5-3\n", encoding="utf-8")

    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_FLEX_DELEGATION_DIR", str(home / "plugin-data" / "flex-delegation"))

    # Add Hermes agent source to sys.path so agent.delegation_provider imports work when present.
    if HERMES_SRC.is_dir() and str(HERMES_SRC) not in sys.path:
        sys.path.insert(0, str(HERMES_SRC))

    pkg = load_plugin_pkg()
    pin_standalone_env_resolution(monkeypatch)
    store_mod = sys.modules["flex_delegation_pkg.store"]
    guard_mod = sys.modules["flex_delegation_pkg.policy_guard"]
    wave_mod = sys.modules["flex_delegation_pkg.wave_engine"]
    swarm_mod = sys.modules["flex_delegation_pkg.swarm_board"]
    broker_mod = sys.modules["flex_delegation_pkg.swarm_broker"]
    store_mod._CATALOG_CACHE._key = None
    store_mod.reset_default_store(store_mod.FlexStore(data_dir=home / "plugin-data" / "flex-delegation", config_path=home / "config.yaml"))
    wave_mod.reset_wave_engine(wave_mod.WaveEngine(waves_dir=home / "plugin-data" / "flex-delegation" / "waves"))
    swarm_mod.reset_board_store(swarm_mod.SwarmBoardStore(base_dir=home / "plugin-data" / "flex-delegation" / "swarms"))
    broker_mod.reset_swarm_broker(broker_mod.SwarmBroker(board=swarm_mod.get_board_store()))
    guard_mod.clear_runtime_state()
    yield home, pkg, store_mod, guard_mod
    guard_mod.clear_runtime_state()
    broker_mod.reset_swarm_broker(None)
    wave_mod.reset_wave_engine(None)
    swarm_mod.reset_board_store(None)
    store_mod.reset_default_store(None)
