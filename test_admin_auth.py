from dataclasses import replace
import importlib

import pytest
from fastapi.testclient import TestClient

from sync_service import StateStore


@pytest.fixture
def admin_client(tmp_path, monkeypatch):
    token = "test-sync-api-token-that-is-long-enough"
    monkeypatch.setenv("SYNC_API_TOKEN", token)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "sync.sqlite3"))
    module = importlib.import_module("app")
    original_settings, original_store = module.settings, module.store
    module.settings = replace(module.settings, sync_api_token=token)
    module.store = StateStore(str(tmp_path / "sync.sqlite3"))
    try:
        with TestClient(module.app, base_url="http://localhost") as client:
            yield client, module, token
    finally:
        module.settings, module.store = original_settings, original_store


def test_mutation_route_accepts_sync_api_token_header(admin_client):
    client, _module, token = admin_client

    response = client.put(
        "/api/v1/tyres",
        headers={"X-Sync-API-Token": token},
        json={"effective_date": "2026-01-01", "tire_type": "wintertires"},
    )

    assert response.status_code == 200
    assert response.json()["tire_type"] == "wintertires"


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Sync-API-Token": "incorrect-token"},
        {"Authorization": "Basic dXNlcjpwYXNzd29yZA=="},
    ],
)
def test_invalid_sync_token_and_basic_auth_are_rejected(admin_client, headers):
    client, _module, _token = admin_client

    response = client.put(
        "/api/v1/tyres",
        headers=headers,
        json={"effective_date": "2026-01-01", "tire_type": "wintertires"},
    )

    assert response.status_code == 401


def test_bearer_token_remains_supported(admin_client):
    client, _module, token = admin_client

    response = client.put(
        "/api/v1/tyres",
        headers={"Authorization": f"Bearer {token}"},
        json={"effective_date": "2026-01-01", "tire_type": "wintertires"},
    )

    assert response.status_code == 200


def test_mutation_is_disabled_when_api_token_is_not_configured(admin_client):
    client, module, token = admin_client
    module.settings = replace(module.settings, sync_api_token="")

    response = client.put(
        "/api/v1/tyres",
        headers={"X-Sync-API-Token": token},
        json={"effective_date": "2026-01-01", "tire_type": "wintertires"},
    )

    assert response.status_code == 403


def test_ui_config_defaults_to_proxy_auth_disabled(admin_client, monkeypatch):
    client, _module, _token = admin_client
    monkeypatch.delenv("UI_PROXY_MANAGED_AUTH", raising=False)

    response = client.get("/api/v1/ui-config")

    assert response.status_code == 200
    assert response.json() == {"proxy_managed_auth": False}


def test_ui_config_opt_in_does_not_bypass_admin_token(admin_client, monkeypatch):
    client, _module, _token = admin_client
    monkeypatch.setenv("UI_PROXY_MANAGED_AUTH", "true")

    config = client.get("/api/v1/ui-config")
    protected = client.put(
        "/api/v1/tyres",
        json={"effective_date": "2026-01-01", "tire_type": "wintertires"},
    )

    assert config.status_code == 200
    assert config.json() == {"proxy_managed_auth": True}
    assert protected.status_code == 401


def test_reconciliation_get_is_read_only_and_uses_existing_host_security(admin_client, monkeypatch):
    client, module, _token = admin_client

    class ReadOnlySync:
        def __init__(self):
            self.called = False

        def reconciliation(self):
            self.called = True
            return {"items": [], "warnings": ["synthetic"]}

    sync = ReadOnlySync()
    monkeypatch.setattr(module, "sync", sync)

    response = client.get("/api/v1/reconciliation")
    rejected_host = client.get("/api/v1/reconciliation", headers={"host": "attacker.example"})

    assert response.status_code == 200
    assert response.json() == {"items": [], "warnings": ["synthetic"]}
    assert sync.called is True
    assert rejected_host.status_code == 400


def test_reconciliation_upstream_failure_does_not_expose_exception_text(admin_client, monkeypatch):
    client, module, _token = admin_client

    class FailingSync:
        def reconciliation(self):
            raise RuntimeError("secret-token-at-private-upstream")

    monkeypatch.setattr(module, "sync", FailingSync())
    response = client.get("/api/v1/reconciliation")

    assert response.status_code == 502
    assert "secret-token-at-private-upstream" not in response.text
    assert response.json()["detail"] == "Upstream request failed: RuntimeError"
