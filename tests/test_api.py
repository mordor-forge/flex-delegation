"""REST backend tests: load dashboard/plugin_api.py by file path (the way Hermes mounts it)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def client(hermes_env):
    home, _, store_mod, _ = hermes_env
    sys.modules["hermes_flex_delegation_store"] = store_mod
    sys.modules.pop("hermes_dashboard_plugin_flex_delegation", None)
    spec = importlib.util.spec_from_file_location(
        "hermes_dashboard_plugin_flex_delegation", ROOT / "dashboard" / "plugin_api.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_dashboard_plugin_flex_delegation"] = mod
    spec.loader.exec_module(mod)
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/flex-delegation")
    return TestClient(app)


def test_state_and_route_crud(client):
    st = client.get("/api/plugins/flex-delegation/state").json()
    assert st["allow_direct_catalog"] is True
    assert "litellm" in st["providers"]
    assert "deepseek" in st["profiles"]

    r = client.put(
        "/api/plugins/flex-delegation/routes/neon",
        json={
            "kind": "model",
            "provider": "litellm",
            "model": "gemini-4-neon",
            "reasoning_effort": "medium",
            "default_policy": "read-only",
            "description": "Gemini 4 Neon",
            "scope": "persistent",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["route"]["provider"] == "custom:litellm"

    r_def = client.put(
        "/api/plugins/flex-delegation/default",
        json={"target": "route:neon", "scope": "persistent"},
    )
    assert r_def.status_code == 200 and r_def.json()["default_target"] == "route:neon"

    r_bad = client.put(
        "/api/plugins/flex-delegation/default",
        json={"target": "does-not-exist", "scope": "persistent"},
    )
    assert r_bad.status_code == 400

    assert client.delete("/api/plugins/flex-delegation/routes/neon").status_code == 200
    assert client.delete("/api/plugins/flex-delegation/routes/neon").status_code == 404


def test_policy_crud_settings_and_import(client):
    r = client.put(
        "/api/plugins/flex-delegation/policies/docs-only",
        json={"mode": "allow", "allow_tools": ["read_file"], "description": "Docs"},
    )
    assert r.status_code == 200
    assert client.delete("/api/plugins/flex-delegation/policies/docs-only").status_code == 200

    r_set = client.put("/api/plugins/flex-delegation/settings", json={"allow_direct_catalog": False})
    assert r_set.status_code == 200 and r_set.json()["allow_direct_catalog"] is False

    r_imp = client.post("/api/plugins/flex-delegation/import-advanced")
    assert r_imp.status_code == 200
    assert "fast" in r_imp.json()["imported_routes"]

    r_seed = client.post("/api/plugins/flex-delegation/seed-presets", json={"overwrite": False})
    assert r_seed.status_code == 200
    assert "fast-worker" in r_seed.json()["added"]
    assert "astra-reviewer" in r_seed.json()["added"]
