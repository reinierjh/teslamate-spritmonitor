from dataclasses import replace
import importlib

import pytest
from fastapi.testclient import TestClient

from sync_service import StateStore
from update_service import UpdateConflict, UpdateOutcomeUncertain


@pytest.fixture
def admin_client(tmp_path, monkeypatch):
    token = "test-sync-api-token-that-is-long-enough"
    monkeypatch.setenv("SYNC_API_TOKEN", token)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "sync.sqlite3"))
    module = importlib.import_module("app")
    original_settings, original_store, original_updates = module.settings, module.store, module.updates
    module.settings = replace(module.settings, sync_api_token=token, include_charge_position=False)
    module.store = StateStore(str(tmp_path / "sync.sqlite3"))
    try:
        with TestClient(module.app, base_url="http://localhost") as client:
            yield client, module, token
    finally:
        module.settings, module.store, module.updates = original_settings, original_store, original_updates


def test_mutation_route_accepts_sync_api_token_header(admin_client):
    client, _module, token = admin_client

    response = client.put(
        "/api/v1/tyres",
        headers={"X-Sync-API-Token": token},
        json={"effective_date": "2026-01-01", "tire_type": "wintertires"},
    )

    assert response.status_code == 200
    assert response.json()["tire_type"] == "wintertires"


def test_sensitive_api_responses_are_not_cacheable(admin_client):
    client, _module, token = admin_client
    for headers in ({}, {"X-Sync-API-Token": token}):
        response = client.get("/api/v1/tyres", headers=headers)
        assert response.status_code in (200, 401)
        assert "no-store" in response.headers["cache-control"]
        assert "Authorization" in response.headers["vary"]
        assert "X-Sync-API-Token" in response.headers["vary"]


def test_uncertain_update_outcome_returns_502(admin_client):
    from update_service import UpdateOutcomeUncertain

    client, module, token = admin_client

    class UncertainUpdater:
        def confirm(self, plan_id, fingerprint, *, confirm, risk_ack):
            raise UpdateOutcomeUncertain("Outcome uncertain; do not retry")

    module.updates = UncertainUpdater()
    response = client.post(
        "/api/v1/updates/confirm",
        headers={"X-Sync-API-Token": token},
        json={"plan_id": "a" * 32, "fingerprint": "b" * 64, "confirm": True, "risk_ack": True},
    )
    assert response.status_code == 502


def test_update_routes_are_admin_only_no_store_and_reject_unassigned_confirm_values(admin_client):
    client, module, token = admin_client
    preview_body = {"fueling_id": 123, "price": "27.50"}
    confirm_body = {"plan_id": "a" * 32, "fingerprint": "b" * 64,
                    "confirm": True, "risk_ack": True}
    for path, body in (("/api/v1/updates/preview", preview_body),
                       ("/api/v1/updates/confirm", confirm_body)):
        response = client.post(path, json=body)
        assert response.status_code == 401
        assert "no-store" in response.headers["cache-control"]

    class FakeUpdater:
        def preview(self, fueling_id, price):
            assert (fueling_id, price) == (123, "27.50")
            return {"ok": True}

        def confirm(self, plan_id, fingerprint, *, confirm, risk_ack):
            assert (plan_id, fingerprint, confirm, risk_ack) == ("a" * 32, "b" * 64, True, True)
            return {"confirmed": True}

    module.updates = FakeUpdater()
    response = client.post("/api/v1/updates/preview", headers={"X-Sync-API-Token": token}, json=preview_body)
    assert response.status_code == 200 and response.json() == {"ok": True}
    response = client.post("/api/v1/updates/confirm", headers={"X-Sync-API-Token": token}, json=confirm_body)
    assert response.status_code == 200 and response.json() == {"confirmed": True}
    extra_value = client.post("/api/v1/updates/confirm", headers={"X-Sync-API-Token": token},
                              json={**confirm_body, "price": "1"})
    assert extra_value.status_code == 422

    class PrewriteConflict:
        def confirm(self, *_args, **_kwargs):
            raise UpdateConflict("stale preview")

    module.updates = PrewriteConflict()
    stale = client.post("/api/v1/updates/confirm", headers={"X-Sync-API-Token": token}, json=confirm_body)
    assert stale.status_code == 409
    assert "no-store" in stale.headers["cache-control"]

    class PostwriteUnknown:
        def confirm(self, *_args, **_kwargs):
            raise UpdateOutcomeUncertain("outcome unknown; do not retry")

    module.updates = PostwriteUnknown()
    unknown = client.post("/api/v1/updates/confirm", headers={"X-Sync-API-Token": token}, json=confirm_body)
    assert unknown.status_code == 502
    assert unknown.json()["detail"] == "outcome unknown; do not retry"
    assert "no-store" in unknown.headers["cache-control"]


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

    response = client.get("/api/v1/reconciliation", headers={"X-Sync-API-Token": _token})
    rejected_host = client.get("/api/v1/reconciliation", headers={
        "host": "attacker.example", "X-Sync-API-Token": _token,
    })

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
    response = client.get("/api/v1/reconciliation", headers={"X-Sync-API-Token": _token})

    assert response.status_code == 502
    assert "secret-token-at-private-upstream" not in response.text
    assert response.json()["detail"] == "Upstream request failed: RuntimeError"


@pytest.mark.parametrize("gps_enabled", [False, True])
@pytest.mark.parametrize("path", [
    "/api/v1/preview", "/api/v1/reconciliation", "/api/v1/tyres", "/api/v1/trailer-days",
])
def test_sensitive_get_routes_require_admin_before_downstream_calls(admin_client, monkeypatch, gps_enabled, path):
    client, module, token = admin_client

    class ReadOnlySync:
        def __init__(self):
            self.calls = []

        def preview(self):
            self.calls.append("preview")
            return {"items": [{"position": "synthetic-coordinate"}]}

        def reconciliation(self):
            self.calls.append("reconciliation")
            return {"items": [], "warnings": []}

    class ReadOnlyStore:
        def __init__(self):
            self.calls = []

        def tires(self):
            self.calls.append("tyres")
            return []

        def trailer_days(self):
            self.calls.append("trailer-days")
            return []

    sync, store = ReadOnlySync(), ReadOnlyStore()
    monkeypatch.setattr(module, "sync", sync)
    monkeypatch.setattr(module, "store", store)
    module.settings = replace(module.settings, include_charge_position=gps_enabled, sync_api_token=token)

    denied = client.get(path)
    assert denied.status_code == 401
    assert "synthetic-coordinate" not in denied.text
    assert sync.calls == [] and store.calls == []

    authorized = client.get(path, headers={"X-Sync-API-Token": token})
    assert authorized.status_code == 200
    assert len(sync.calls) + len(store.calls) == 1


@pytest.mark.parametrize("path", [
    "/api/v1/preview", "/api/v1/reconciliation", "/api/v1/tyres", "/api/v1/trailer-days",
])
def test_sensitive_get_routes_fail_closed_when_admin_token_is_disabled(admin_client, monkeypatch, path):
    client, module, _token = admin_client

    class NeverCallSync:
        called = False

        def preview(self):
            self.called = True
            return {"items": []}

        def reconciliation(self):
            self.called = True
            return {"items": []}

    class NeverCallStore:
        called = False

        def tires(self):
            self.called = True
            return []

        def trailer_days(self):
            self.called = True
            return []

    sync, store = NeverCallSync(), NeverCallStore()
    monkeypatch.setattr(module, "sync", sync)
    monkeypatch.setattr(module, "store", store)
    module.settings = replace(module.settings, include_charge_position=True, sync_api_token="")

    response = client.get(path, headers={"X-Sync-API-Token": "some-token"})

    assert response.status_code == 403
    assert sync.called is False and store.called is False


@pytest.mark.parametrize("headers", [{}, {"X-Sync-API-Token": "wrong"},
                                      {"Authorization": "Basic dXNlcjpwYXNzd29yZA=="}])
def test_preview_with_gps_enabled_requires_admin_before_calling_sync(admin_client, monkeypatch, headers):
    client, module, token = admin_client

    class NeverCallSync:
        called = False

        def preview(self):
            self.called = True
            return {"items": [{"position": "51.1,4.2", "position_context": "synthetic geofence"}]}

    sync = NeverCallSync()
    monkeypatch.setattr(module, "sync", sync)
    module.settings = replace(module.settings, include_charge_position=True, sync_api_token=token)

    response = client.get("/api/v1/preview", headers=headers)

    assert response.status_code == 401
    assert "51.1,4.2" not in response.text
    assert "synthetic geofence" not in response.text
    assert sync.called is False


@pytest.mark.parametrize("header_name", ["X-Sync-API-Token", "Authorization"])
def test_gps_preview_accepts_existing_x_token_and_bearer_auth(admin_client, monkeypatch, header_name):
    client, module, token = admin_client

    class ReadOnlySync:
        called = False

        def preview(self):
            self.called = True
            return {"items": [{"position": "synthetic-only"}]}

    sync = ReadOnlySync()
    monkeypatch.setattr(module, "sync", sync)
    module.settings = replace(module.settings, include_charge_position=True, sync_api_token=token)
    header_value = token if header_name == "X-Sync-API-Token" else f"Bearer {token}"

    response = client.get("/api/v1/preview", headers={header_name: header_value})

    assert response.status_code == 200
    assert response.json() == {"items": [{"position": "synthetic-only"}]}
    assert sync.called is True


def test_gps_preview_fails_closed_when_admin_token_is_disabled(admin_client, monkeypatch):
    client, module, _token = admin_client

    class NeverCallSync:
        called = False

        def preview(self):
            self.called = True
            return {"items": []}

    sync = NeverCallSync()
    monkeypatch.setattr(module, "sync", sync)
    module.settings = replace(module.settings, include_charge_position=True, sync_api_token="")

    response = client.get("/api/v1/preview", headers={"X-Sync-API-Token": "some-token"})

    assert response.status_code == 403
    assert sync.called is False


def test_write_route_accepts_confirmed_manual_values_and_passes_them_to_sync(admin_client, monkeypatch):
    client, module, token = admin_client

    class CapturingSync:
        def write(self, candidate_id, fingerprint, confirm, manual_values, include_position=False):
            return {"candidate_id": candidate_id, "fingerprint": fingerprint,
                    "confirm": confirm, "manual_values": manual_values,
                    "include_position": include_position}

    monkeypatch.setattr(module, "sync", CapturingSync())
    payload = {
        "candidate_id": "a" * 24,
        "fingerprint": "b" * 64,
        "confirm": True,
        "manual_values": {"quantity_kwh": 8.25, "price": 0, "confirmed": True},
    }

    response = client.post("/api/v1/write", headers={"X-Sync-API-Token": token}, json=payload)

    assert response.status_code == 200
    assert response.json()["manual_values"] == payload["manual_values"]
    assert response.json()["include_position"] is False


def test_write_route_passes_explicit_position_confirmation_to_sync(admin_client, monkeypatch):
    client, module, token = admin_client

    class CapturingSync:
        def write(self, candidate_id, fingerprint, confirm, manual_values, include_position=False):
            return {"candidate_id": candidate_id, "include_position": include_position}

    monkeypatch.setattr(module, "sync", CapturingSync())
    response = client.post("/api/v1/write", headers={"X-Sync-API-Token": token}, json={
        "candidate_id": "a" * 24, "fingerprint": "b" * 64, "confirm": True,
        "include_position": True,
    })
    assert response.status_code == 200
    assert response.json()["include_position"] is True


@pytest.mark.parametrize("invalid_value", [1, "true", None])
def test_write_route_requires_strict_include_position_boolean(admin_client, monkeypatch, invalid_value):
    client, module, token = admin_client

    class UnexpectedSync:
        called = False

        def write(self, *_args, **_kwargs):
            self.called = True
            raise AssertionError("invalid include_position must not reach sync")

    sync = UnexpectedSync()
    monkeypatch.setattr(module, "sync", sync)
    response = client.post("/api/v1/write", headers={"X-Sync-API-Token": token}, json={
        "candidate_id": "a" * 24, "fingerprint": "b" * 64, "confirm": True,
        "include_position": invalid_value,
    })
    assert response.status_code == 422
    assert sync.called is False


@pytest.mark.parametrize("manual_values", [
    {"quantity_kwh": 0, "price": 1, "confirmed": True},
    {"quantity_kwh": 1, "price": -1, "confirmed": True},
    {"quantity_kwh": 1, "price": 1, "confirmed": False},
    {"quantity_kwh": "1", "price": 1, "confirmed": True},
    {"quantity_kwh": True, "price": 1, "confirmed": True},
])
def test_write_route_rejects_invalid_manual_value_payload(admin_client, manual_values):
    client, _module, token = admin_client
    response = client.post("/api/v1/write", headers={"X-Sync-API-Token": token}, json={
        "candidate_id": "a" * 24, "fingerprint": "b" * 64, "confirm": True,
        "manual_values": manual_values,
    })
    assert response.status_code == 422


def test_unconfirmed_manual_values_are_rejected_before_sync_call(admin_client, monkeypatch):
    client, module, token = admin_client

    class UnexpectedSyncCall:
        called = False

        def write(self, *_args):
            self.called = True
            raise AssertionError("unconfirmed manual values must not reach sync")

    sync = UnexpectedSyncCall()
    monkeypatch.setattr(module, "sync", sync)
    response = client.post("/api/v1/write", headers={"X-Sync-API-Token": token}, json={
        "candidate_id": "a" * 24, "fingerprint": "b" * 64, "confirm": True,
        "manual_values": {"quantity_kwh": 1, "price": 1, "confirmed": False},
    })

    assert response.status_code == 422
    assert sync.called is False
