import hashlib
import json
import os
import sqlite3
import threading
from dataclasses import replace
from dataclasses import replace
from decimal import Decimal

import pytest

from sync_service import Settings, StateStore, SpritmonitorApi, SyncError, UnsafeWrite
from update_plan import UpdatePlanError
from update_service import UpdateConflict, UpdateOutcomeUncertain, UpdateService, _same_visible_field


def source_record():
    return {
        "id": 123, "tankid": 7, "date": "15.04.2026", "odometer": Decimal("50123.00"),
        "trip": Decimal("312.5"), "quantity": Decimal("42.125"), "type": "full",
        "fuelsortid": 19, "quantityunitid": 5, "cost": Decimal("25.50"), "currencyid": 0,
        "charge_info": "ac", "attributes": "wintertires", "note": "synthetic note 🚘",
        "country": "NL", "bc_consumption": Decimal("15.5"), "position": "52.1,4.3",
        "percent": "", "charging_duration": 45, "charging_power": Decimal("11.5"),
        "streets": "city", "location": "Synthetic location", "stationname": "",
        "bc_quantity": "", "bc_speed": Decimal("77.25"),
    }


def json_bytes(value):
    def encode(item):
        if isinstance(item, Decimal):
            return str(item)
        if isinstance(item, dict):
            return "{" + ",".join(json.dumps(key) + ":" + encode(child)
                                    for key, child in item.items()) + "}"
        if isinstance(item, list):
            return "[" + ",".join(encode(child) for child in item) + "]"
        return json.dumps(item, separators=(",", ":"))
    return encode(value).encode()


def make_backup(root, record=None, costsnotes=None):
    bundle = root / "spritmonitor-vehicle-88-20261211T120000Z-test"
    bundle.mkdir(parents=True, mode=0o700)
    data = {"schema_version": 1, "vehicle_id": 88,
            "privacy_filtering_detected": False, "privacy_indicators": [],
            "hidden_fields_can_be_verified": False,
            "datasets": {
                "fuelings": {"records": [record or source_record()], "count": 1,
                             "reported_count": None, "page_metadata": []},
                "costsnotes": {"records": costsnotes or [], "count": len(costsnotes or []),
                               "reported_count": None, "page_metadata": []},
                "reference": {
                    "vehicles": [{"id": 88}], "tanks": [{"id": 7}],
                    "getconfig": {"id": 88, "visibility": 0},
                    "units": {"currency": 0, "volume": 2, "mass": 5, "electricity": 8},
                    "currencies": [{"id": 0, "name": "EUR"}],
                    "fuelsorts": [{"id": 19, "name": "electric"}],
                },
            }}
    sm_path = bundle / "spritmonitor.json"
    sm_path.write_bytes(json_bytes(data))
    os.chmod(sm_path, 0o600)
    db_path = bundle / "local-state.sqlite3"
    StateStore(str(db_path))
    os.chmod(db_path, 0o600)
    files = {}
    for path in (sm_path, db_path):
        files[path.name] = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                            "bytes": path.stat().st_size}
    manifest = {"schema_version": 1, "status": "complete", "vehicle_id": 88,
                "created_at_utc": "2026-12-11T12:00:00+00:00",
                "counts": {"fuelings": 1, "costsnotes": len(costsnotes or [])},
                "files": files, "sqlite_integrity_check": "ok"}
    manifest_path = bundle / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    os.chmod(manifest_path, 0o600)
    return bundle


class FakeSpritmonitor:
    def __init__(self, record=None, response=None, mutate=True):
        self.records = [record or source_record()]
        self.costnote_records = []
        self.response = response if response is not None else {"errors": 0}
        self.mutate = mutate
        self.reads = 0
        self.updates = []
        self.mutate_derived_cost = False
        self.normalize_position = False

    def fuelings(self):
        self.reads += 1
        return self.records

    def costsnotes(self):
        self.costnote_reads = getattr(self, "costnote_reads", 0) + 1
        return self.costnote_records

    def update_fueling(self, tank_id, fueling_id, values):
        self.updates.append((tank_id, fueling_id, values.copy()))
        if self.mutate:
            record = {**self.records[0], "cost": Decimal(values["price"])}
            if self.mutate_derived_cost and "cost_converted" in record:
                record["cost_converted"] = Decimal("999.99")
            if self.normalize_position and isinstance(record.get("position"), str):
                record["position"] = "52.1000,4.3000"
            self.records[0] = record
        return 200, self.response


@pytest.fixture
def fixture(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    os.chmod(backups, 0o700)
    make_backup(backups)
    settings = Settings(
        teslamate_url="http://unused", teslamate_car_id=1,
        sm_url="https://unused", sm_vehicle_id=88, sm_tank_id=7, sm_fuelsort_id=19,
        sm_currency_id=0, teslamate_cost_currency="EUR", sm_bearer_token="synthetic",
        sm_application_id="synthetic", sync_api_token="x" * 32, timezone="UTC",
        database_path=str(tmp_path / "state.sqlite3"),
    )
    store = StateStore(settings.database_path)
    sm = FakeSpritmonitor()
    return UpdateService(settings, store, sm, backups), store, sm, backups


def test_verified_preview_then_one_mutation_and_mandatory_plural_readback(fixture):
    service, store, sm, _backups = fixture
    plan = service.preview(123, "27.125")
    assert plan["record"]["old_price"] == "25.50"
    assert plan["record"]["new_price"] == "27.125"
    assert plan["backup"]["bundle"].startswith("spritmonitor-vehicle-88-")
    assert plan["target"] == {
        "vehicle_id": 88, "tank_id": 7, "fueling_id": 123,
        "api_origin": "https://unused", "api_base_url": "https://unused",
    }
    assert list(plan).count("query_parameters") == 1
    assert "unknown" not in plan["warning"]

    result = service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert result["status"] == "succeeded_unverified"
    assert "synthetic note" not in json.dumps(result)
    assert len(sm.updates) == 1
    tank, entry, payload = sm.updates[0]
    assert (tank, entry) == (7, 123)
    assert payload["price"] == "27.125" and payload["pricetype"] == 0
    assert payload["country"] == "NL" and payload["charge_info"] == "ac"
    assert payload["position"] == "52.1,4.3" and payload["bc_consumption"] == "15.5"
    assert payload["charging_duration"] == 45 and payload["charging_power"] == "11.5"
    assert payload["streets"] == "city" and payload["location"] == "Synthetic location"
    assert payload["stationname"] == "" and payload["bc_quantity"] == ""
    assert plan["query_parameters"] == [
        {"name": key, "value": str(payload[key])} for key in sorted(payload)
    ]
    assert sm.reads == 3  # preview, locked pre-mutation snapshot, mandatory readback
    assert store.update_plan(plan["plan_id"])["status"] == "reserved"


@pytest.mark.parametrize("damage", ["stale", "corrupt", "sqlite-corrupt", "missing"])
def test_backup_proof_failure_blocks_mutation(fixture, damage):
    service, _store, sm, backups = fixture
    if damage == "missing":
        for child in backups.iterdir():
            if child.is_dir():
                import shutil
                shutil.rmtree(child)
    elif damage == "corrupt":
        bundle = next(backups.iterdir())
        (bundle / "spritmonitor.json").write_text("corrupt")
    elif damage == "sqlite-corrupt":
        bundle = next(backups.iterdir())
        sqlite_file = bundle / "local-state.sqlite3"
        sqlite_file.write_bytes(b"not a sqlite database")
        manifest_path = bundle / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["files"][sqlite_file.name] = {
            "sha256": hashlib.sha256(sqlite_file.read_bytes()).hexdigest(),
            "bytes": sqlite_file.stat().st_size,
        }
        manifest_path.write_text(json.dumps(manifest))
    else:
        # Rewrite archive contents/hashes consistently but with a different existing value.
        import shutil
        shutil.rmtree(next(backups.iterdir()))
        altered = source_record()
        altered["note"] = "stale backup"
        make_backup(backups, altered)
    with pytest.raises(UpdateConflict):
        service.preview(123, "27")
    assert sm.updates == []


def test_backup_missing_visible_field_cannot_authorize_update(fixture, tmp_path):
    original_service, store, sm, _ = fixture
    backup_root = tmp_path / "incomplete-backup"
    backup_root.mkdir(mode=0o700)
    record = source_record()
    del record["position"]
    make_backup(backup_root, record)
    service = UpdateService(original_service.settings, store, sm, backup_root)
    with pytest.raises(UpdateConflict, match="differs"):
        service.preview(123, "27")
    assert sm.updates == []


def test_current_full_fueling_set_must_match_archive_not_just_selected_record(fixture):
    service, _store, sm, _ = fixture
    sm.records.append({**source_record(), "id": 124, "note": "second synthetic record"})
    with pytest.raises(UpdateConflict, match="fuelings ID set"):
        service.preview(123, "27")
    assert sm.updates == []


def test_current_costsnotes_set_and_each_visible_value_must_match_archive(fixture, tmp_path):
    service, _store, sm, backups = fixture
    added = {"id": 55, "date": "01.03.2026", "costtype": 2, "currencyid": 0,
             "cost": Decimal("10.00"), "note": "synthetic costsnote"}
    sm.costnote_records = [added]
    with pytest.raises(UpdateConflict, match="costsnotes ID set"):
        service.preview(123, "27")

    import shutil
    shutil.rmtree(next(backups.iterdir()))
    old = {**added, "note": "archived note"}
    make_backup(backups, source_record(), [old])
    with pytest.raises(UpdateConflict, match="costsnotes record differs"):
        service.preview(123, "27")
    assert sm.updates == []


def test_duplicate_or_missing_current_costnote_ids_fail_closed(fixture):
    service, _store, sm, _ = fixture
    sm.costnote_records = [{"id": 55}, {"id": 55}]
    with pytest.raises(SyncError, match="ambiguous"):
        service.preview(123, "27")
    sm.costnote_records = [{"note": "missing ID"}]
    with pytest.raises(SyncError, match="ambiguous"):
        service.preview(123, "27")
    assert sm.updates == []


def test_costnotes_client_uses_only_stable_plural_read_endpoint():
    row = {"id": 55, "date": "01.03.2026", "costtype": 2, "currencyid": 0,
           "cost": Decimal("10.00"), "note": "synthetic"}

    class Response:
        status_code = 200

        def __init__(self, payload):
            self.payload = payload

        def json(self, **_kwargs):
            return self.payload

        def raise_for_status(self):
            return None

    class Session:
        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            offset = kwargs["params"]["offset"]
            return Response([row] if offset == 0 else [])

    session = Session()
    api = SpritmonitorApi("https://api.example/v1", 88, "x" * 40, "app", session)
    assert api.costsnotes() == [row]
    assert len(session.calls) == 3  # page, completion page, stable-head recheck
    assert all(call[0] == "https://api.example/v1/vehicle/88/costsnotes.json" for call in session.calls)
    assert all(call[1]["allow_redirects"] is False for call in session.calls)


def test_unrelated_sqlite_backup_cannot_authorize_update(fixture):
    service, _store, sm, backups = fixture
    bundle = next(backups.iterdir())
    db_path = bundle / "local-state.sqlite3"
    db_path.unlink()
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE unrelated(value TEXT)")
    os.chmod(db_path, 0o600)
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][db_path.name] = {
        "sha256": hashlib.sha256(db_path.read_bytes()).hexdigest(),
        "bytes": db_path.stat().st_size,
    }
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(UpdateConflict, match="SQLite"):
        service.preview(123, "27")
    assert sm.updates == []


def test_id_only_response_still_readback_and_mismatch_leaves_durable_lock(fixture):
    service, store, sm, _ = fixture
    sm.response = {"id": 123}
    sm.mutate = False
    plan = service.preview(123, "27")
    with pytest.raises(UpdateConflict, match="do not retry"):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert len(sm.updates) == 1
    assert sm.reads == 3
    with store._connect() as db:
        assert db.execute("SELECT status FROM vehicle_write_locks WHERE vehicle_id=88").fetchone()[0] == "unknown"
    with pytest.raises(UpdateConflict, match="already used"):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)


def test_id_only_response_with_matching_fresh_readback_is_success(fixture):
    service, _store, sm, _ = fixture
    sm.response = {"id": 123}
    plan = service.preview(123, "27")
    result = service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert result["status"] == "succeeded_unverified"
    assert sm.reads == 3 and len(sm.updates) == 1


def test_derived_cost_conversion_can_change_and_position_compares_numeric_coordinates(fixture):
    service, _store, sm, backups = fixture
    import shutil
    shutil.rmtree(next(backups.iterdir()))
    record = {**source_record(), "cost_converted": Decimal("30.00")}
    sm.records = [record]
    make_backup(backups, record)
    sm.mutate_derived_cost = True
    sm.normalize_position = True
    plan = service.preview(123, "27")
    assert any(risk["code"] == "derived_field_unverified" for risk in plan["risks"])
    result = service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert result["status"] == "succeeded_unverified"
    assert sm.records[0]["cost_converted"] == Decimal("999.99")
    assert sm.records[0]["position"] == "52.1000,4.3000"


def test_contradictory_errors_zero_response_still_reads_back_but_remains_unknown(fixture):
    service, store, sm, _ = fixture
    sm.response = {"errors": 0, "success": False}
    plan = service.preview(123, "27")
    with pytest.raises(UpdateConflict, match="do not retry"):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert sm.reads == 3 and len(sm.updates) == 1
    with store._connect() as db:
        assert db.execute("SELECT status FROM vehicle_write_locks WHERE vehicle_id=88").fetchone()[0] == "unknown"


def test_documented_remote_rejection_is_journaled_and_keeps_vehicle_lock(fixture):
    service, store, sm, _ = fixture
    sm.response = {"errors": 1, "errormessages": ["synthetic rejection"]}
    plan = service.preview(123, "27")
    with pytest.raises(UpdateOutcomeUncertain, match="rejected"):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert len(sm.updates) == 1
    with store._connect() as db:
        assert db.execute("SELECT status FROM vehicle_write_locks WHERE vehicle_id=88").fetchone()[0] == "rejected"
        assert db.execute("SELECT status FROM update_attempts WHERE plan_id=?", (plan["plan_id"],)).fetchone()[0] == "rejected"


def test_prewrite_validation_releases_durable_lock_but_consumes_plan(fixture):
    service, store, sm, _ = fixture
    plan = service.preview(123, "27")
    # External change after preview is detected under the shared lock, before mutation.
    sm.records[0] = {**sm.records[0], "trip": Decimal("999")}
    with pytest.raises(UpdateConflict):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert sm.updates == []
    with store._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM vehicle_write_locks WHERE vehicle_id=88").fetchone()[0] == 0
        assert db.execute("SELECT status FROM update_attempts WHERE plan_id=?", (plan["plan_id"],)).fetchone()[0] == "released"


def test_unrelated_teslamate_configuration_is_not_required_and_sync_token_minimum_is_enforced(fixture):
    service, _store, sm, _ = fixture
    service.settings = replace(service.settings, teslamate_url="", teslamate_car_id=None)
    plan = service.preview(123, "27")
    assert plan["plan_id"]
    reads_before = sm.reads
    service.settings = replace(service.settings, sync_api_token="short")
    with pytest.raises(UpdateConflict, match="32 characters"):
        service.preview(123, "28")
    assert sm.reads == reads_before


def test_api_origin_and_vehicle_are_bound_and_rechecked_before_mutation(fixture):
    service, store, sm, backups = fixture
    original_settings = service.settings
    plan = service.preview(123, "27")
    plan_target = store.update_plan(plan["plan_id"])
    assert plan_target is not None
    service.settings = replace(service.settings, sm_url="https://other.example/v1")
    with pytest.raises(UpdateConflict, match="destination changed"):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert sm.updates == []

    vehicle_service = UpdateService(original_settings, store, sm, backups)
    vehicle_plan = vehicle_service.preview(123, "28")
    vehicle_service.settings = replace(original_settings, sm_vehicle_id=89)
    with pytest.raises(UpdateConflict, match="destination changed"):
        vehicle_service.confirm(vehicle_plan["plan_id"], vehicle_plan["fingerprint"], confirm=True, risk_ack=True)

    alternate = UpdateService(replace(original_settings, sm_url="http://other.example/v1"), store, sm, backups)
    with pytest.raises(UpdateConflict, match="HTTPS"):
        alternate.preview(123, "28")
    assert sm.updates == []


def test_prewrite_failure_releases_vehicle_lock_without_mutation(fixture):
    service, store, sm, _ = fixture
    plan = service.preview(123, "27")
    sm.records[0] = {**sm.records[0], "note": "changed after preview"}
    with pytest.raises(UpdateConflict):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert sm.updates == []
    with store._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM vehicle_write_locks").fetchone()[0] == 0


def test_remote_rejection_keeps_vehicle_locked(fixture):
    service, store, sm, _ = fixture
    sm.response = {"errors": 1}
    sm.mutate = False
    plan = service.preview(123, "27")
    with pytest.raises(UpdateConflict, match="do not retry"):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    with store._connect() as db:
        assert db.execute("SELECT status FROM vehicle_write_locks WHERE vehicle_id=88").fetchone()[0] == "rejected"


def test_cost_converted_may_change_but_remains_unverified(fixture, tmp_path):
    original_service, store, _sm, _ = fixture
    backup_root = tmp_path / "other-backups"
    backup_root.mkdir(mode=0o700)
    record = {**source_record(), "cost_converted": Decimal("25.50")}
    make_backup(backup_root, record)

    class ConvertedCostSpritmonitor(FakeSpritmonitor):
        def update_fueling(self, tank_id, fueling_id, values):
            result = super().update_fueling(tank_id, fueling_id, values)
            self.records[0]["cost_converted"] = Decimal(values["price"])
            return result

    sm = ConvertedCostSpritmonitor(record)
    service = UpdateService(original_service.settings, store, sm, backup_root)
    plan = service.preview(123, "27")
    result = service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert result["status"] == "succeeded_unverified"
    assert "converted cost" in result["warning"]


def test_empty_position_is_preserved_during_price_update(fixture, tmp_path):
    original_service, store, _sm, _ = fixture
    backup_root = tmp_path / "empty-position-backup"
    backup_root.mkdir(mode=0o700)
    record = {**source_record(), "position": ""}
    make_backup(backup_root, record)
    sm = FakeSpritmonitor(record)
    service = UpdateService(original_service.settings, store, sm, backup_root)
    plan = service.preview(123, "27")
    result = service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert result["status"] == "succeeded_unverified"
    assert sm.records[0]["position"] == ""


@pytest.mark.parametrize("attributes", ["wintertires,summertires", "slow,fast"])
def test_conflicting_attribute_groups_fail_before_an_update_request(fixture, attributes):
    service, _store, sm, backups = fixture
    import shutil
    shutil.rmtree(next(backups.iterdir()))
    record = {**source_record(), "attributes": attributes}
    sm.records = [record]
    make_backup(backups, record)
    with pytest.raises(UpdatePlanError, match="unsupported or ambiguous"):
        service.preview(123, "27")
    assert sm.updates == []


def test_position_readback_compares_numeric_coordinates_and_empty_values_exactly():
    assert _same_visible_field("position", "", "") is True
    assert _same_visible_field("position", "", "52.1,4.3") is False
    assert _same_visible_field("position", "52.1,4.3", "52.1000,4.3000") is True
    assert _same_visible_field("position", "52.1,4.3", "52.1001,4.3") is False


@pytest.mark.parametrize("response", [None, [], {}, {"errors": "0"},
                                       {"id": 123, "success": True}, {"id": 999},
                                       {"errors": 0, "error": "rejected"}, {"errors": False},
                                       {"errors": 0, "status": "ok"},
                                       {"errors": 0, "id": 123, "extra": "unexpected"}])
def test_unrecognized_response_remains_locked_even_with_matching_readback(fixture, response):
    service, store, sm, _ = fixture
    sm.response = response
    plan = service.preview(123, "27")
    with pytest.raises(UpdateConflict, match="do not retry"):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert sm.reads == 3 and len(sm.updates) == 1
    with store._connect() as db:
        assert db.execute("SELECT status FROM vehicle_write_locks WHERE vehicle_id=88").fetchone()[0] == "unknown"


def test_plan_cannot_replay_or_accept_missing_risk_ack(fixture):
    service, _store, sm, _ = fixture
    plan = service.preview(123, "27")
    with pytest.raises(UpdateConflict, match="risk_ack"):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=False)
    service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    with pytest.raises(UpdateConflict, match="already used"):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert len(sm.updates) == 1


def test_server_stored_plan_tampering_fails_before_any_request(fixture):
    service, store, sm, _ = fixture
    plan = service.preview(123, "27")
    row = store.update_plan(plan["plan_id"])
    altered = json.loads(row["plan_json"])
    altered["payload"]["price"] = "99"
    with store._connect() as db:
        db.execute("UPDATE update_plans SET plan_json=? WHERE plan_id=?",
                   (json.dumps(altered), plan["plan_id"]))
    with pytest.raises(UpdateConflict, match="integrity"):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert sm.updates == []


@pytest.mark.parametrize("change", [
    {"sm_vehicle_id": 89},
    {"sm_url": "https://other.example/v1"},
    {"sync_api_token": "short"},
])
def test_changed_destination_or_weak_token_blocks_update(fixture, change):
    service, _store, sm, _ = fixture
    plan = service.preview(123, "27")
    service.settings = replace(service.settings, **change)
    with pytest.raises(UpdateConflict):
        service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    assert sm.updates == []


def test_crash_after_durable_reservation_does_not_expire_or_retry(fixture):
    service, store, sm, _ = fixture
    plan = service.preview(123, "27")
    assert store.reserve_update(plan["plan_id"], 88)
    restarted_store = StateStore(store.path)
    restarted_service = UpdateService(service.settings, restarted_store, sm, service.backup_root)
    with pytest.raises(UpdateConflict, match="already used"):
        restarted_service.confirm(plan["plan_id"], plan["fingerprint"], confirm=True, risk_ack=True)
    with restarted_store._connect() as db:
        locked = db.execute("SELECT status FROM vehicle_write_locks WHERE vehicle_id=88").fetchone()
        assert locked[0] == "pending"
    assert sm.updates == []


def test_vehicle_lock_is_atomic_across_store_instances_and_add_update_lane(fixture):
    _service, store, _sm, _ = fixture
    second = StateStore(store.path)
    barrier = threading.Barrier(2)
    outcomes = []
    def reserve(state, owner):
        barrier.wait()
        outcomes.append(state.reserve_vehicle_write(88, owner))
    threads = [threading.Thread(target=reserve, args=(store, "add-candidate")),
               threading.Thread(target=reserve, args=(second, "update:plan"))]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    assert sorted(outcomes) == [False, True]
    with store._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM vehicle_write_locks WHERE vehicle_id=88").fetchone()[0] == 1


def test_update_client_uses_one_get_update_path_and_explicit_null_query_values():
    class Response:
        status_code = 200

        def json(self):
            return {"errors": 0}

    class Session:
        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return Response()

    session = Session()
    api = SpritmonitorApi("https://api.example/v1", 88, "synthetic-token", "synthetic-app", session)
    result = api.update_fueling(7, 123, {"price": "27.50", "pricetype": 0, "note": ""})
    assert result == (200, {"errors": 0})
    assert len(session.calls) == 1
    url, kwargs = session.calls[0]
    assert url == "https://api.example/v1/vehicle/88/tank/7/fueling/123.json"
    assert kwargs["params"] == [("note", ""), ("price", "27.50"), ("pricetype", "0")]
    assert kwargs["allow_redirects"] is False
    assert kwargs["timeout"] == (5, 30)

    with pytest.raises(UnsafeWrite, match="non-null"):
        api.update_fueling(7, 123, {"price": "27.50", "note": None})
    assert len(session.calls) == 1
