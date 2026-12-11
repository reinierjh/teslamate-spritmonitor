from datetime import date, datetime, timedelta
from dataclasses import replace
import sqlite3
import secrets

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sync_service import (Settings, StateStore, SpritmonitorApi, SyncError, Synchronizer, TeslaMateApi,
                          StrictAllowedHostMiddleware, UnsafeWrite, build_preview, build_reconciliation,
                          make_groups, _write_values)


def settings(tmp_path):
    return Settings(
        teslamate_url="http://teslamate", teslamate_car_id=1,
        sm_url="https://spritmonitor", sm_vehicle_id=2, sm_tank_id=3,
        sm_fuelsort_id=19, sm_currency_id=0, teslamate_cost_currency="EUR",
        sm_bearer_token="not-a-real-token", sm_application_id="not-a-real-app-id",
        sync_api_token=secrets.token_urlsafe(32), timezone="UTC",
        database_path=str(tmp_path / "sync.sqlite3"),
    )


DEFAULT_USED_ENERGY = object()


def charge(identifier, start, odo, energy, end=None, cost="10.00",
           energy_used=DEFAULT_USED_ENERGY):
    if end is None:
        try:
            parsed_start = datetime.fromisoformat(start.replace("Z", "+00:00"))
            end = (parsed_start + timedelta(hours=2)).isoformat()
        except (AttributeError, ValueError):
            end = "2026-05-01T11:00:00+02:00"
    return {"charge_id": identifier, "start_date": start, "end_date": end,
            "odometer": odo, "charge_energy_added": energy,
            "charge_energy_used": energy if energy_used is DEFAULT_USED_ENERGY else energy_used, "cost": cost}


def test_groups_same_kilometer_and_sums_kwh(tmp_path):
    rows = [charge(10, "2026-05-01T09:00:00+02:00", 50000.2, 8.125),
            charge(11, "2026-05-01T10:00:00+02:00", 50000.4, 4.375)]
    result = make_groups(rows, "UTC")
    assert len(result) == 1
    assert result[0]["odometer_km"] == 50000
    assert result[0]["quantity_kwh"] == 12.5
    assert result[0]["energy_used_status"] == "valid"
    assert result[0]["charge_ids"] == ["10", "11"]


def test_group_percent_uses_latest_session_and_duration_sums_only_session_intervals():
    earlier = charge(1, "2026-05-01T09:00:00+02:00", 50000, 8,
                     end="2026-05-01T10:00:00+02:00")
    later = charge(2, "2026-05-01T14:00:00+02:00", 50000, 8,
                   end="2026-05-01T15:30:00+02:00")
    earlier.update(duration_min=55, battery_details={"end_battery_level": 42})
    later.update(duration_min=80, battery_details={"end_battery_level": 81})

    group = make_groups([later, earlier], "UTC")[0]

    assert group["end_percent"] == 81
    assert group["charging_duration_min"] == 135
    assert "gaps are excluded" in group["charging_duration_note"]
    assert "not verified continuous charger-on time" in group["charging_duration_note"]


@pytest.mark.parametrize("mutate, expected_note", [
    (lambda first, second: second.update(start_date="2026-05-01T09:30:00+02:00"), "overlap"),
    (lambda first, second: second.update(duration_min=None), "valid duration_min"),
    (lambda first, second: second.update(start_date="2026-05-01T09:00:00"), "timezone-aware"),
])
def test_group_duration_omitted_for_overlap_unknown_duration_or_naive_time(mutate, expected_note):
    first = charge(1, "2026-05-01T09:00:00+02:00", 50000, 8,
                   end="2026-05-01T10:00:00+02:00")
    second = charge(2, "2026-05-01T11:00:00+02:00", 50000, 8,
                    end="2026-05-01T12:00:00+02:00")
    first.update(duration_min=60, battery_details={"end_battery_level": 40})
    second.update(duration_min=60, battery_details={"end_battery_level": 50})
    mutate(first, second)

    group = make_groups([first, second], "UTC")[0]

    assert group["charging_duration_min"] is None
    assert expected_note in group["charging_duration_note"]


def test_group_duration_omitted_for_duplicate_charge_samples():
    first = charge(1, "2026-05-01T09:00:00+02:00", 50000, 8,
                   end="2026-05-01T10:00:00+02:00")
    duplicate = charge(1, "2026-05-01T11:00:00+02:00", 50000, 8,
                       end="2026-05-01T12:00:00+02:00")
    first["duration_min"] = duplicate["duration_min"] = 60

    group = make_groups([first, duplicate], "UTC")[0]

    assert group["charging_duration_min"] is None
    assert "duplicate charge IDs" in group["charging_duration_note"]


@pytest.mark.parametrize("soc, expected", [(0, 0), (None, None), (101, None), ("80", None)])
def test_end_percent_validates_raw_api_integer_without_coalescing(soc, expected):
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 8)
    row["battery_details"] = {"end_battery_level": soc}

    assert make_groups([row], "UTC")[0]["end_percent"] == expected


def test_write_values_include_only_valid_percent_and_duration(tmp_path):
    cfg = settings(tmp_path)
    candidate = {
        "date": "2026-05-01", "odometer_km": 50000, "trip_km": 100,
        "quantity_kwh": 8.0, "price_exact": "10.00", "end_percent": 0,
        "charging_duration_min": 45,
    }
    values = _write_values(candidate, cfg)
    assert values["percent"] == 0
    assert values["charging_duration"] == 45

    candidate.update(end_percent=None, charging_duration_min=None)
    values = _write_values(candidate, cfg)
    assert "percent" not in values
    assert "charging_duration" not in values


def test_preview_uses_timezone_local_end_date_for_overnight_session(tmp_path):
    cfg = replace(settings(tmp_path), timezone="America/New_York")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    tm = FakeTeslaMate([charge(
        1, "2026-05-01T23:30:00-04:00", 50000, 10,
        end="2026-05-02T00:30:00-04:00",
    )])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, tm, sm).preview()["items"][0]

    assert item["date"] == item["end_date"] == "2026-05-02"
    assert item["start_date"] == "2026-05-01"
    assert item["start_dates"] == ["2026-05-01"]
    assert item["end_dates"] == ["2026-05-02"]
    assert item["trailer_period"]["end_inclusive"] == "2026-05-02"
    assert item["multi_day_group"] is False


def test_preview_end_date_conversion_is_timezone_aware_across_dst(tmp_path):
    cfg = replace(settings(tmp_path), timezone="America/New_York")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    tm = FakeTeslaMate([charge(
        1, "2026-03-08T01:30:00-05:00", 50000, 10,
        end="2026-03-09T04:30:00Z",
    )])
    sm = FakeSpritmonitor([{"id": 8, "date": "07.03.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, tm, sm).preview()["items"][0]

    # 04:30 UTC is 00:30 EDT after the spring-forward transition.
    assert item["start_date"] == "2026-03-08"
    assert item["end_date"] == item["date"] == "2026-03-09"
    assert item["trailer_period"]["end_inclusive"] == "2026-03-09"


def test_fall_back_dst_repeated_hour_uses_instants_for_charge_order(tmp_path):
    cfg = replace(settings(tmp_path), timezone="America/New_York")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    # The local clock ends earlier, but the -05:00 end instant is 45 minutes later.
    tm = FakeTeslaMate([charge(
        1, "2026-11-01T01:30:00-04:00", 50000, 10,
        end="2026-11-01T01:15:00-05:00",
    )])
    sm = FakeSpritmonitor([{"id": 8, "date": "31.10.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, tm, sm).preview()["items"][0]

    assert item["start_date"] == item["end_date"] == item["date"] == "2026-11-01"
    assert item["status"] == "eligible_for_explicit_write"


def test_multisession_cross_day_group_uses_last_end_and_requires_manual_confirmation(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), True)
    store.set_trailer_day(date(2026, 5, 2), False)
    tm = FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 8,
               end="2026-05-01T10:00:00+02:00"),
        charge(2, "2026-05-02T09:00:00+02:00", 50000, 9,
               end="2026-05-02T10:00:00+02:00"),
    ])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)

    item = sync.preview()["items"][0]
    assert item["start_date"] == "2026-05-01"
    assert item["end_date"] == item["date"] == "2026-05-02"
    assert item["multi_day_group"] is True
    assert item["multi_day_tire_consistent"] is True
    assert item["manual_review_eligible"] is True
    assert "multi_session_date_span" in item["manual_review_reasons"]
    assert item["trailer_period"]["days_checked"] == ["2026-05-01", "2026-05-02"]
    assert item["trailer"] is True

    sync.write(item["candidate_id"], item["write_fingerprint"], True, {
        "quantity_kwh": 12.25, "price": 9.5, "confirmed": True,
    })
    assert sm.writes[0]["date"] == "02.05.2026"


def test_multisession_cross_day_group_with_tire_change_is_not_manual_write_eligible(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_tire(date(2026, 5, 2), "summertires")
    tm = FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 8,
               end="2026-05-01T10:00:00+02:00"),
        charge(2, "2026-05-02T09:00:00+02:00", 50000, 9,
               end="2026-05-02T10:00:00+02:00"),
    ])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)

    item = sync.preview()["items"][0]
    assert item["manual_review_eligible"] is False
    with pytest.raises(UnsafeWrite, match="manual review values"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True, {
            "quantity_kwh": 12.25, "price": 9.5, "confirmed": True,
        })
    assert sm.writes == []


def test_grouped_quantity_uses_charge_energy_used_only():
    rows = [charge(10, "2026-05-01T09:00:00+02:00", 50000, 99, energy_used="8.125"),
            charge(11, "2026-05-01T10:00:00+02:00", 50000, 88, energy_used="4.375")]
    item = make_groups(rows, "UTC")[0]
    assert item["quantity_kwh"] == 12.5
    assert item["multi_session_group"] is True
    assert item["energy_used_status"] == "valid"


@pytest.mark.parametrize(
    ("values", "status"),
    [([None], "missing"), (["invalid"], "invalid"), ([0], "invalid"), (["0"], "invalid"), ([-1], "invalid")],
)
def test_missing_invalid_or_nonpositive_used_energy_has_no_group_sum(values, status):
    rows = [charge(i + 1, f"2026-05-01T{i + 9:02d}:00:00+02:00", 50000, 42,
                   energy_used=value) for i, value in enumerate(values)]
    item = make_groups(rows, "UTC")[0]
    assert item["energy_used_status"] == status
    assert item["quantity_kwh"] is None


def test_incomplete_used_energy_does_not_emit_partial_sum_for_group():
    rows = [charge(1, "2026-05-01T09:00:00+02:00", 50000, 30, energy_used="12.5"),
            charge(2, "2026-05-01T10:00:00+02:00", 50000, 40, energy_used=None)]
    item = make_groups(rows, "UTC")[0]
    assert item["energy_used_status"] == "missing"
    assert item["quantity_kwh"] is None
    assert item["energy_used_missing_charge_ids"] == ["2"]


def test_missing_used_energy_never_falls_back_to_charge_energy_added_and_blocks_write(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 25, energy_used=None)])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)

    item = sync.preview()["items"][0]

    assert item["quantity_kwh"] is None
    assert item["energy_used_status"] == "missing"
    assert item["status"] == "review_required"
    with pytest.raises(UnsafeWrite, match="charge_energy_used"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes == []


def test_multi_session_groups_are_review_only_and_warn_of_possible_overlap(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 30, energy_used=11),
        charge(2, "2026-05-01T10:00:00+02:00", 50000, 40, energy_used=12),
    ])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)

    preview = sync.preview()
    item = preview["items"][0]

    assert item["quantity_kwh"] == 23
    assert item["multi_session_group"] is True
    assert item["status"] == "review_required"
    assert "overlap/double counting cannot be excluded" in " ".join(item["reasons"])
    assert any("overlap or double counting cannot be excluded" in warning for warning in preview["warnings"])
    assert preview["energy_contract"]["source_field"] == "charge_energy_used"
    assert "not a physical measurement" in preview["energy_contract"]["source_description"]
    with pytest.raises(UnsafeWrite, match="multiple TeslaMate sessions"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes == []


def test_manual_values_can_write_uncertain_multisession_group_with_exact_user_values(tmp_path):
    cfg = replace(settings(tmp_path), default_driving_style="normal")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    rows = [
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 30, energy_used=11),
        charge(2, "2026-05-01T10:00:00+02:00", 50000, 40, energy_used=12),
    ]
    rows[0]["address"] = "Home"
    rows[1]["address"] = "Home"
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate(rows), sm)

    item = sync.preview()["items"][0]
    assert item["manual_review_eligible"] is True
    assert item["manual_review_reasons"] == ["multi_session_overlap"]
    assert item["sessions"][0] == {
        "charge_id": "1", "start_date": "2026-05-01T09:00:00+02:00",
        "end_date": "2026-05-01T11:00:00+02:00", "address": "Home",
        "charge_energy_used": 11, "charge_energy_added": 30, "cost": "10.00",
        "battery_details": None, "duration_min": None,
        "energy_used_uncertain": False, "cost_uncertain": False, "overlap_uncertain": True,
    }

    result = sync.write(item["candidate_id"], item["write_fingerprint"], True, {
        "quantity_kwh": 19.375, "price": 7.25, "confirmed": True,
    })

    sent = sm.writes[0]
    assert sent["quantity"] == "19.375"
    assert sent["price"] == "7.25"
    assert sent["attributes"] == "allyeartires,normal"
    assert "drivingstyle" not in sent
    assert "streets" not in sent
    assert result["manual_values"] == {"quantity_kwh": "19.375", "price": "7.25"}
    assert store.write_status(item["candidate_id"])["status"] == "succeeded"


def test_manual_group_write_uses_latest_soc_and_safe_sum_duration(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    first = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10,
                   end="2026-05-01T10:00:00+02:00")
    second = charge(2, "2026-05-01T12:00:00+02:00", 50000, 11,
                    end="2026-05-01T13:00:00+02:00")
    first.update(duration_min=45, battery_details={"end_battery_level": 40})
    second.update(duration_min=50, battery_details={"end_battery_level": 72})
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([second, first]), sm)

    item = sync.preview()["items"][0]
    assert item["end_percent"] == 72
    assert item["charging_duration_min"] == 95
    sync.write(item["candidate_id"], item["write_fingerprint"], True, {
        "quantity_kwh": 21, "price": 10, "confirmed": True,
    })

    assert sm.writes[0]["percent"] == 72
    assert sm.writes[0]["charging_duration"] == 95


def test_manual_values_accept_explicit_zero_cost_and_incomplete_energy(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10,
                              energy_used=None, cost="0")])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]
    assert item["manual_review_eligible"] is True
    assert set(item["manual_review_reasons"]) == {"energy_incomplete_or_invalid", "cost_incomplete_or_invalid"}
    assert item["sessions"][0]["energy_used_uncertain"] is True
    assert item["sessions"][0]["cost_uncertain"] is True

    sync.write(item["candidate_id"], item["write_fingerprint"], True, {
        "quantity_kwh": 8.5, "price": 0, "confirmed": True,
    })
    assert sm.writes[0]["quantity"] == "8.5"
    assert sm.writes[0]["price"] == "0"


@pytest.mark.parametrize("manual_values", [
    {"quantity_kwh": 0, "price": 1, "confirmed": True},
    {"quantity_kwh": -1, "price": 1, "confirmed": True},
    {"quantity_kwh": 1, "price": -1, "confirmed": True},
    {"quantity_kwh": float("nan"), "price": 1, "confirmed": True},
    {"quantity_kwh": 1, "price": 1, "confirmed": False},
    {"quantity_kwh": "1", "price": 1, "confirmed": True},
])
def test_manual_values_invalid_inputs_are_rejected_without_write(tmp_path, manual_values):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10,
                              energy_used=None)])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]

    with pytest.raises(UnsafeWrite):
        sync.write(item["candidate_id"], item["write_fingerprint"], True, manual_values)
    assert sm.writes == []
    assert store.write_status(item["candidate_id"]) is None


def test_manual_values_cannot_bypass_duplicate_or_other_unsafe_gates(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10,
                              energy_used=None)])
    # Exact date/odometer collision is a hard duplicate safety gate.
    sm = FakeSpritmonitor([{"id": 8, "date": "01.05.2026", "odometer": 50000}])
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]
    assert item["manual_review_eligible"] is False
    with pytest.raises(UnsafeWrite, match="manual review values"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True, {
            "quantity_kwh": 8, "price": 2, "confirmed": True,
        })
    assert sm.writes == []


def test_manual_write_rejects_stale_group_fingerprint(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
        charge(2, "2026-05-01T10:00:00+02:00", 50000, 11),
    ])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]
    tm.rows[1]["address"] = "Changed after preview"

    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True, {
            "quantity_kwh": 15, "price": 9, "confirmed": True,
        })
    assert sm.writes == []
    assert store.write_status(item["candidate_id"]) is None


def test_manual_candidate_with_failed_mutation_is_locked_without_retry(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
        charge(2, "2026-05-01T10:00:00+02:00", 50000, 11),
    ])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}], fail=True)
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]
    values = {"quantity_kwh": 12, "price": 4, "confirmed": True}

    with pytest.raises(SyncError, match="outcome is uncertain"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True, values)
    with pytest.raises(UnsafeWrite, match="already been attempted"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True, values)
    assert len(sm.writes) == 1


def test_preview_and_write_block_unverified_or_mile_spritmonitor_distance_unit(tmp_path):
    for unit in ("mi", None, "yards", []):
        cfg = settings(tmp_path)
        store = StateStore(cfg.database_path)
        store.set_tire(date(2026, 1, 1), "wintertires")
        store.set_trailer_day(date(2026, 5, 1), False)
        tm = FakeTeslaMate([
            charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
            charge(2, "2026-05-01T10:00:00+02:00", 50000, 11),
        ])
        sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}],
                              vehicles=[{"id": 2, "tripunit": unit}])
        sync = Synchronizer(cfg, store, tm, sm)
        item = sync.preview()["items"][0]
        assert item["manual_review_eligible"] is False
        with pytest.raises(UnsafeWrite, match="manual review values"):
            sync.write(item["candidate_id"], item["write_fingerprint"], True, {
                "quantity_kwh": 15, "price": 9, "confirmed": True,
            })
        assert sm.writes == []


def test_same_kilometer_group_sums_all_costs_exactly_with_decimal():
    rows = [charge(10, "2026-05-01T09:00:00+02:00", 50000.2, 8.125),
            charge(11, "2026-05-01T10:00:00+02:00", 50000.4, 4.375)]
    rows[0]["cost"], rows[1]["cost"] = "0.10", "0.20"
    item = make_groups(rows, "UTC")[0]
    assert item["price_exact"] == "0.30"
    assert item["price"] == 0.3
    assert item["cost_status"] == "valid"


@pytest.mark.parametrize(
    ("costs", "expected_status"),
    [([None], "missing"), (["1.25", None], "incomplete"), (["1.25", "not-a-cost"], "invalid"),
     (["-0.01"], "invalid"), ([0], "ambiguous_zero")],
)
def test_missing_or_invalid_group_costs_never_produce_partial_sums(costs, expected_status):
    rows = [charge(i + 1, f"2026-05-01T{i + 9:02d}:00:00+02:00", 50000, 5) for i in range(len(costs))]
    for row, cost in zip(rows, costs):
        row["cost"] = cost
    item = make_groups(rows, "UTC")[0]
    assert item["cost_status"] == expected_status
    assert item["price"] is None
    assert item["price_exact"] is None


def test_latest_spritmonitor_boundary_and_unknown_tire_are_review_only(tmp_path):
    cfg, store = settings(tmp_path), StateStore(str(tmp_path / "sync.sqlite3"))
    store.set_tire(date(2026, 1, 1), "wintertires")
    charges = [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
               charge(2, "2026-05-02T09:00:00+02:00", 50100, 10)]
    fuelings = [{"id": 9, "date": "01.05.2026", "odometer": 50000}]
    preview = build_preview(charges, fuelings, store, cfg)
    assert preview["boundary"]["uncertain"] is True
    assert preview["items"][0]["status"] == "review_required"
    assert "boundary is uncertain" in " ".join(preview["items"][0]["reasons"])
    # Newer entry also can't be automatically written if it lacks a configured tire history.
    store2 = StateStore(str(tmp_path / "empty.sqlite3"))
    preview2 = build_preview(charges[1:], fuelings, store2, cfg)
    assert preview2["items"][0]["status"] == "review_required"
    assert "no tire type" in " ".join(preview2["items"][0]["reasons"])

    unknown_record = [{"id": 10, "date": "unknown-format", "odometer": 49900}]
    preview3 = build_preview(charges[1:], unknown_record, store, cfg)
    assert preview3["items"][0]["status"] == "review_required"
    assert "unknown id, date, or odometer" in " ".join(preview3["items"][0]["reasons"])


class FakeTeslaMate:
    def __init__(self, rows):
        self.rows = rows

    def charges(self):
        return self.rows


class FakeTeslaMateWithDetails(FakeTeslaMate):
    def __init__(self, rows, details):
        super().__init__(rows)
        self.details = details
        self.detail_calls = []

    def charge_details(self, charge_id):
        self.detail_calls.append(str(charge_id))
        value = self.details[str(charge_id)]
        if isinstance(value, Exception):
            raise value
        return value


def charge_detail(charge_id, *, car_id=1, samples=None):
    if samples is None:
        samples = [(False, 11)]
    return {
        "data": {
            "car": {"car_id": car_id},
            "charge": {
                "charge_id": charge_id,
                "charge_details": [
                    {"fast_charger_info": {"fast_charger_present": fast},
                     "charger_details": {"charger_power": power}}
                    for fast, power in samples
                ],
            },
        }
    }


class FakeSpritmonitor:
    def __init__(self, fuelings=None, fail=False, currencies=None, units=None, vehicles=None):
        self._fuelings = fuelings or []
        self.fail = fail
        self._currencies = currencies if currencies is not None else [
            {"id": 0, "name": "EUR"}, {"id": 1, "name": "USD"}
        ]
        self._units = units if units is not None else {
            "currency": 0, "volume": 2, "mass": 6, "electricity": 9,
        }
        self._vehicles = vehicles if vehicles is not None else [{"id": 2, "tripunit": "km"}]
        self.writes = []

    def fuelings(self):
        return self._fuelings

    def currencies(self):
        return self._currencies

    def units(self):
        return self._units

    def vehicles(self):
        return self._vehicles

    def add_fueling(self, values):
        self.writes.append(values.copy())
        if self.fail:
            raise TimeoutError("ambiguous network failure")
        return {"errors": 0, "id": 12}


def test_write_requires_explicit_confirmation_and_locks_uncertain_attempt(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    candidate = sync.preview()["items"][0]
    assert candidate["status"] == "eligible_for_explicit_write"
    with pytest.raises(UnsafeWrite):
        sync.write(candidate["candidate_id"], candidate["write_fingerprint"], False)

    sm.fail = True
    with pytest.raises(Exception, match="outcome is uncertain"):
        sync.write(candidate["candidate_id"], candidate["write_fingerprint"], True)
    assert len(sm.writes) == 1
    assert store.write_status(candidate["candidate_id"])["status"] == "unknown"
    with pytest.raises(UnsafeWrite, match="already been attempted"):
        sync.write(candidate["candidate_id"], candidate["write_fingerprint"], True)
    assert len(sm.writes) == 1


def test_preview_cost_is_sent_as_total_price_with_explicit_currency_and_kwh_fields(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 99, energy_used="8.25")
    ]), sm)
    item = sync.preview()["items"][0]
    assert item["price"] == 10.0
    assert item["price_exact"] == "10.00"
    assert item["price_currency_verified"] is True
    assert item["quantity_kwh"] == 8.25
    result = sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert result["status"] == "succeeded"
    sent = sm.writes[0]
    assert sent["quantityunitid"] == 5
    assert sent["quantity"] == 8.25
    assert sent["type"] == "notfull"
    assert sent["price"] == "10.00"
    assert sent["pricetype"] == 0
    assert sent["currencyid"] == 0
    assert "drivingstyle" not in sent
    assert "streets" not in sent


def test_optional_new_entry_driving_and_streets_defaults_are_previewed_and_sent(tmp_path):
    cfg = replace(settings(tmp_path), default_driving_style="normal", default_streets="autobahn,city")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "summertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
    ]), sm)

    preview = sync.preview()
    item = preview["items"][0]
    assert preview["write_defaults"] == {"attributes": ["normal"], "streets": "autobahn,city"}
    assert item["write_defaults"] == preview["write_defaults"]

    sync.write(item["candidate_id"], item["write_fingerprint"], True)

    assert sm.writes[0]["attributes"] == "summertires,normal"
    assert "drivingstyle" not in sm.writes[0]
    assert sm.writes[0]["streets"] == "autobahn,city"


def test_write_defaults_preserve_other_attribute_groups(tmp_path):
    cfg = replace(settings(tmp_path), default_driving_style="normal", default_streets="city")
    candidate = {
        "date": "2026-05-01", "odometer_km": 50000, "trip_km": 100,
        "attributes": ["summertires", "trailer", "customgroup"],
        "quantity_kwh": 12.5, "price_exact": "4.25",
    }

    values = _write_values(candidate, cfg)

    assert values["attributes"] == "summertires,trailer,customgroup,normal"
    assert values["streets"] == "city"
    assert "drivingstyle" not in values


def test_changed_optional_defaults_invalidate_old_preview_fingerprint(tmp_path):
    cfg = replace(settings(tmp_path), default_driving_style="slow", default_streets="autobahn,city")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
    ]), sm)
    item = sync.preview()["items"][0]
    sync.settings = replace(cfg, default_driving_style="normal")

    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes == []
    assert store.write_status(item["candidate_id"]) is None


def test_optional_defaults_load_from_environment(monkeypatch):
    monkeypatch.setenv("DEFAULT_DRIVING_STYLE", "slow")
    monkeypatch.setenv("DEFAULT_STREETS", "autobahn,city")

    cfg = Settings.from_env()

    assert cfg.default_driving_style == "slow"
    assert cfg.default_streets == "autobahn,city"


@pytest.mark.parametrize(("driving_style", "streets"), [
    ("moderate", ""),
    ("", "motorway,city"),
    ("", "city,unknown"),
    ("", "city,,autobahn"),
    ("", "city,city"),
])
def test_invalid_optional_defaults_fail_closed_before_preview_or_write(tmp_path, driving_style, streets):
    cfg = replace(settings(tmp_path), default_driving_style=driving_style, default_streets=streets)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)])
    sm = FakeSpritmonitor()
    sync = Synchronizer(cfg, StateStore(cfg.database_path), tm, sm)

    with pytest.raises(SyncError, match="DEFAULT_"):
        sync.preview()
    with pytest.raises(SyncError, match="DEFAULT_"):
        sync.write("a" * 24, "b" * 64, True)
    assert sm.writes == []


def test_ambiguous_zero_cost_blocks_write_without_claiming_free_or_missing(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10, cost="0.00")])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    preview = sync.preview()
    item = preview["items"][0]
    assert item["cost_status"] == "ambiguous_zero"
    assert item["cost_ambiguous_zero_charge_ids"] == ["1"]
    assert item["price"] is None
    assert item["price_exact"] is None
    assert item["status"] == "review_required"
    assert "free charge and missing cost" in " ".join(item["reasons"])
    assert "COALESCE(cost,0)" in " ".join(preview["warnings"])
    assert preview["cost_contract"]["zero_policy"].startswith("ambiguous_zero")
    with pytest.raises(UnsafeWrite, match="ambiguous_zero"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes == []


def test_zero_in_multi_session_cost_group_omits_entire_partial_total():
    rows = [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10, cost="1.25"),
            charge(2, "2026-05-01T10:00:00+02:00", 50000, 10, cost="0")]
    item = make_groups(rows, "UTC")[0]
    assert item["cost_status"] == "ambiguous_zero"
    assert item["cost_ambiguous_zero_charge_ids"] == ["2"]
    assert item["price"] is None
    assert item["price_exact"] is None
    assert "COALESCE(cost,0)" in item["cost_note"]


@pytest.mark.parametrize("cost", [None, "not-a-number", "-1"])
def test_incomplete_or_invalid_cost_blocks_explicit_write_but_remains_previewable(tmp_path, cost):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10, cost=cost)])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]
    assert item["status"] == "review_required"
    assert item["price"] is None
    assert item["cost_status"] in {"missing", "invalid"}
    with pytest.raises(UnsafeWrite, match="TeslaMate charge cost"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes == []


def test_missing_currency_configuration_blocks_write_without_assuming_an_id(tmp_path):
    cfg = replace(settings(tmp_path), sm_currency_id=None)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)]), sm)
    preview = sync.preview()
    item = preview["items"][0]
    assert preview["cost_contract"]["currency_id"] is None
    assert item["price_currency_verified"] is False
    assert item["status"] == "review_required"
    with pytest.raises(SyncError, match="SPRITMONITOR_CURRENCY_ID"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes == []


def test_currency_id_is_verified_against_official_currency_list(tmp_path):
    cfg = replace(settings(tmp_path), sm_currency_id=17)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}],
                         currencies=[{"id": 17, "name": "USD"}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)]), sm)
    item = sync.preview()["items"][0]
    assert item["status"] == "review_required"
    assert "does not match" in " ".join(item["reasons"])
    with pytest.raises(UnsafeWrite, match="does not match"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes == []


def test_currency_verification_accepts_eur_name_alias_from_currency_schema(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}],
                         currencies=[{"id": 0, "name": "Euro"}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)]), sm)

    item = sync.preview()["items"][0]

    assert item["price_currency_verified"] is True
    assert item["status"] == "eligible_for_explicit_write"


def test_spritmonitor_official_read_only_units_and_vehicle_unit_schemas():
    profile = {"currency": 0, "volume": 2, "mass": 6, "electricity": 9}
    session = RecordingSession(lambda url, _kwargs: (
        profile if url.endswith("/units.json") else [{"id": 7, "tripunit": "mi"}]
    ))
    client = SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "token", "app", session)

    assert client.units() == profile
    assert client.vehicles() == [{"id": 7, "tripunit": "mi"}]
    assert [call[0].rsplit("/", 1)[-1] for call in session.calls] == ["units.json", "vehicles.json"]
    assert all(call[1]["allow_redirects"] is False for call in session.calls)

    invalid_profile = SpritmonitorApi(
        "https://api.spritmonitor.de/v1", 7, "token", "app",
        RecordingSession(lambda _url, _kwargs: {**profile, "electricity": 11}),
    )
    with pytest.raises(SyncError, match="official units schema"):
        invalid_profile.units()


def test_next_candidate_becomes_writable_after_success_and_refreshed_history(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    store.set_trailer_day(date(2026, 5, 2), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
                        charge(2, "2026-05-02T09:00:00+02:00", 50100, 12)])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)

    before = sync.preview()["items"]
    first = before[0]
    assert first["status"] == "eligible_for_explicit_write"
    assert before[1]["status"] == "review_required"
    sync.write(first["candidate_id"], first["write_fingerprint"], True)
    sm._fuelings.append({"id": 12, "date": "01.05.2026", "odometer": 50000})

    refreshed = sync.preview()["items"]
    next_candidate = next(item for item in refreshed if item.get("odometer_km") == 50100)
    assert next_candidate["status"] == "eligible_for_explicit_write"
    assert next_candidate["trip_km"] == 100.0
    assert next_candidate["trailer_period"]["start_exclusive"] == "2026-05-01"


def test_trailer_confirmation_covers_every_day_since_previous_spritmonitor_entry(tmp_path):
    cfg, store = settings(tmp_path), StateStore(str(tmp_path / "sync.sqlite3"))
    store.set_tire(date(2026, 1, 1), "wintertires")
    previous = {"id": 8, "date": "30.04.2026", "odometer": 49900}
    next_charge = charge(1, "2026-05-03T09:00:00+02:00", 50000, 10)
    store.set_trailer_day(date(2026, 5, 1), False)
    store.set_trailer_day(date(2026, 5, 2), True)
    store.set_trailer_day(date(2026, 5, 3), False)
    checked = build_preview([next_charge], [previous], store, cfg)["items"][0]
    assert checked["trailer_period"]["days_checked"] == ["2026-05-01", "2026-05-02", "2026-05-03"]
    assert checked["trailer_period"]["confirmed"] is True
    assert checked["trailer"] is True
    assert "trailer" in checked["attributes"]

    store.clear_trailer_day(date(2026, 5, 2))
    unchecked = build_preview([next_charge], [previous], store, cfg)["items"][0]
    assert unchecked["trailer_period"]["missing_days"] == ["2026-05-02"]
    assert unchecked["trailer"] is False
    assert unchecked["status"] == "eligible_for_explicit_write"


def test_unrecorded_trailer_days_default_to_no_and_only_in_period_yes_counts(tmp_path):
    cfg, store = settings(tmp_path), StateStore(str(tmp_path / "sync.sqlite3"))
    store.set_tire(date(2026, 1, 1), "wintertires")
    previous = {"id": 8, "date": "30.04.2026", "odometer": 49900}
    next_charge = charge(1, "2026-05-03T09:00:00+02:00", 50000, 10)

    no_data = build_preview([next_charge], [previous], store, cfg)["items"][0]
    assert no_data["trailer"] is False
    assert no_data["status"] == "eligible_for_explicit_write"
    assert no_data["trailer_period"]["missing_days"] == [
        "2026-05-01", "2026-05-02", "2026-05-03"
    ]

    # A positive day outside the interval does not affect this charge.
    store.set_trailer_day(date(2026, 4, 30), True)
    store.set_trailer_day(date(2026, 5, 4), True)
    outside = build_preview([next_charge], [previous], store, cfg)["items"][0]
    assert outside["trailer"] is False

    # Explicit no remains stored, while any affirmative day inside the full interval wins.
    store.set_trailer_day(date(2026, 5, 1), False)
    store.set_trailer_day(date(2026, 5, 2), True)
    assert {row["date"]: row["trailer"] for row in store.trailer_days()}["2026-05-01"] is False
    inside = build_preview([next_charge], [previous], store, cfg)["items"][0]
    assert inside["trailer"] is True
    assert "trailer" in inside["attributes"]
    assert inside["write_fingerprint"] != no_data["write_fingerprint"]

    # Removing the sole in-period yes makes the period default back to no.
    store.clear_trailer_day(date(2026, 5, 2))
    removed = build_preview([next_charge], [previous], store, cfg)["items"][0]
    assert removed["trailer"] is False
    assert removed["status"] == "eligible_for_explicit_write"


def test_same_odometer_group_stays_visible_and_reports_growth_after_write(tmp_path):
    cfg, store = settings(tmp_path), StateStore(str(tmp_path / "sync.sqlite3"))
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    original = sync.preview()["items"][0]
    sync.write(original["candidate_id"], original["write_fingerprint"], True)

    tm.rows.append(charge(2, "2026-05-02T10:00:00+02:00", 50000, 4,
                         end="2026-05-02T11:00:00+02:00"))
    grown = sync.preview()["items"][0]
    assert grown["candidate_id"] == original["candidate_id"]
    assert grown["quantity_kwh"] == 14.0
    assert grown["group_growth"]["new_charge_ids"] == ["2"]
    assert grown["group_growth"]["quantity_delta_kwh"] == 4.0
    assert grown["status"] == "review_required"


def test_only_first_safe_candidate_is_writable_and_intervals_use_real_latest_entry(tmp_path):
    cfg, store = settings(tmp_path), StateStore(str(tmp_path / "sync.sqlite3"))
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    store.set_trailer_day(date(2026, 5, 2), True)
    first = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    second = charge(2, "2026-05-02T09:00:00+02:00", 50100, 12)
    previous = {"id": 8, "date": "30.04.2026", "odometer": 49900}
    preview = build_preview([first, second], [previous], store, cfg)

    assert [item["status"] for item in preview["items"]] == [
        "eligible_for_explicit_write", "review_required"
    ]
    later = preview["items"][1]
    assert later["trip_km"] == 200.0  # from the actual 49,900 km entry, not the proposed first group
    assert later["trailer_period"]["start_exclusive"] == "2026-04-30"
    assert later["trailer_period"]["days_checked"] == ["2026-05-01", "2026-05-02"]
    assert "earlier TeslaMate candidate has not been written" in " ".join(later["reasons"])


def test_historical_and_boundary_groups_do_not_block_first_new_candidate(tmp_path):
    cfg, store = settings(tmp_path), StateStore(str(tmp_path / "sync.sqlite3"))
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 4), False)
    charges = [charge(1, "2026-05-01T09:00:00+02:00", 50000, 8),
               charge(2, "2026-05-02T09:00:00+02:00", 50100, 9),
               charge(3, "2026-05-03T09:00:00+02:00", 50200, 10),
               charge(4, "2026-05-04T09:00:00+02:00", 50300, 11)]
    fuelings = [
        {"id": 8, "date": "30.04.2026", "odometer": 49900},
        {"id": 9, "date": "01.05.2026", "odometer": 50000},
        {"id": 10, "date": "02.05.2026", "odometer": 50100},
        {"id": 11, "date": "03.05.2026", "odometer": 50200},
    ]

    preview = build_preview(charges, fuelings, store, cfg)
    new_candidate = next(item for item in preview["items"] if item.get("candidate_id")
                         and item["odometer_km"] == 50300)
    assert new_candidate["status"] == "eligible_for_explicit_write"
    assert new_candidate["trip_km"] == 100.0
    assert new_candidate["trailer_period"]["start_exclusive"] == "2026-05-03"


def test_review_required_earlier_group_blocks_later_candidate(tmp_path):
    cfg, store = settings(tmp_path), StateStore(str(tmp_path / "sync.sqlite3"))
    # Tire history starts too late for the first candidate; the later one is otherwise complete.
    store.set_tire(date(2026, 5, 2), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    store.set_trailer_day(date(2026, 5, 2), False)
    charges = [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
               charge(2, "2026-05-02T09:00:00+02:00", 50100, 12)]
    previous = {"id": 8, "date": "30.04.2026", "odometer": 49900}

    preview = build_preview(charges, [previous], store, cfg)
    assert "no tire type configured" in " ".join(preview["items"][0]["reasons"])
    assert preview["items"][1]["status"] == "review_required"
    assert "earlier TeslaMate candidate has not been written" in " ".join(preview["items"][1]["reasons"])


def test_invalid_teslamate_group_blocks_all_candidate_writes(tmp_path):
    cfg, store = settings(tmp_path), StateStore(str(tmp_path / "sync.sqlite3"))
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    charges = [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
               charge(2, "not-a-date", 50100, 10)]
    previous = {"id": 8, "date": "30.04.2026", "odometer": 49900}

    preview = build_preview(charges, [previous], store, cfg)
    candidate = next(item for item in preview["items"] if item.get("candidate_id"))
    assert candidate["status"] == "review_required"
    assert "TeslaMate group is missing or invalid" in " ".join(candidate["reasons"])


def test_write_rejects_changed_preview_content_without_network_write(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    confirmed = sync.preview()["items"][0]

    # Stable odometer identity is retained, but the confirmed group contents changed.
    tm.rows[0]["charge_energy_used"] = 11
    changed = sync.preview()["items"][0]
    assert changed["candidate_id"] == confirmed["candidate_id"]
    assert changed["write_fingerprint"] != confirmed["write_fingerprint"]
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(confirmed["candidate_id"], confirmed["write_fingerprint"], True)
    assert sm.writes == []
    assert store.write_status(confirmed["candidate_id"]) is None


def test_write_rejects_changed_timezone_local_end_date_after_preview(tmp_path):
    cfg = replace(settings(tmp_path), timezone="Europe/Berlin")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    tm = FakeTeslaMate([charge(
        1, "2026-05-01T23:30:00+02:00", 50000, 10,
        end="2026-05-01T23:50:00+02:00",
    )])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    confirmed = sync.preview()["items"][0]
    assert confirmed["date"] == "2026-05-01"
    tm.rows[0]["end_date"] = "2026-05-02T00:30:00+02:00"

    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(confirmed["candidate_id"], confirmed["write_fingerprint"], True)
    assert sm.writes == []
    assert store.write_status(confirmed["candidate_id"]) is None


def test_write_fingerprint_changes_when_cost_changes(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10, cost="1.20")])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    confirmed = sync.preview()["items"][0]
    tm.rows[0]["cost"] = "1.21"
    changed = sync.preview()["items"][0]
    assert changed["candidate_id"] == confirmed["candidate_id"]
    assert changed["price_exact"] == "1.21"
    assert changed["write_fingerprint"] != confirmed["write_fingerprint"]
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(confirmed["candidate_id"], confirmed["write_fingerprint"], True)
    assert sm.writes == []
    assert store.write_status(confirmed["candidate_id"]) is None


def test_write_fingerprint_binds_each_exact_session_cost_even_when_total_is_unchanged(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 5, cost="1.00"),
        charge(2, "2026-05-01T10:00:00+02:00", 50000, 5, cost="2.00"),
    ])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    confirmed = sync.preview()["items"][0]
    tm.rows[0]["cost"], tm.rows[1]["cost"] = "1.50", "1.50"
    changed = sync.preview()["items"][0]
    assert changed["price_exact"] == confirmed["price_exact"] == "3.00"
    assert changed["write_fingerprint"] != confirmed["write_fingerprint"]
    assert sm.writes == []


def test_write_fingerprint_binds_each_exact_used_energy_even_when_total_is_unchanged(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 30, energy_used="11.00"),
        charge(2, "2026-05-01T10:00:00+02:00", 50000, 40, energy_used="12.00"),
    ])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    confirmed = sync.preview()["items"][0]
    tm.rows[0]["charge_energy_used"], tm.rows[1]["charge_energy_used"] = "11.50", "11.50"
    changed = sync.preview()["items"][0]
    assert changed["quantity_kwh"] == confirmed["quantity_kwh"] == 23
    assert changed["write_fingerprint"] != confirmed["write_fingerprint"]
    assert sm.writes == []


@pytest.mark.parametrize("changed_field", ["end_battery_level", "duration_min"])
def test_write_fingerprint_rejects_stale_soc_or_duration_source(tmp_path, changed_field):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10,
                 end="2026-05-01T10:00:00+02:00")
    row.update(duration_min=60, battery_details={"end_battery_level": 65})
    tm = FakeTeslaMate([row])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]

    if changed_field == "end_battery_level":
        row["battery_details"][changed_field] = 66
    else:
        row[changed_field] = 59
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes == []


def test_write_requires_client_supplied_preview_fingerprint(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    sync = Synchronizer(cfg, store, FakeTeslaMate([]), FakeSpritmonitor())
    with pytest.raises(UnsafeWrite, match="fingerprint is required"):
        sync.write("a" * 24, "", True)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self.payload


class RecordingSession:
    def __init__(self, responder, status_code=200):
        self.responder = responder
        self.status_code = status_code
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(self.responder(url, kwargs), self.status_code)


def test_spritmonitor_documented_response_paging_and_write_contract():
    page = [{"id": index, "date": "24.01.2019", "odometer": 100000 + index}
            for index in range(1, 16)]

    def read_responder(url, kwargs):
        offset = kwargs["params"]["offset"]
        return page if offset == 0 else ([{"id": 16, "date": "24.01.2019", "odometer": 100016}]
                                         if offset == 15 else [])

    session = RecordingSession(read_responder)
    api = SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "not-a-real-token", "not-a-real-app-id", session)
    fuelings = api.fuelings()
    assert len(fuelings) == 16
    assert [call[1]["params"] for call in session.calls] == [
        {"limit": 15, "offset": 0}, {"limit": 15, "offset": 15},
        {"limit": 15, "offset": 16}, {"limit": 15, "offset": 0},
    ]
    assert session.calls[0][1]["headers"]["Authorization"] == "Bearer not-a-real-token"
    assert session.calls[0][1]["headers"]["APPLICATION-ID"] == "not-a-real-app-id"
    assert all(call[1]["allow_redirects"] is False for call in session.calls)

    currency_session = RecordingSession(lambda _url, _kwargs: [{"id": 0, "name": "EUR"}])
    currency_api = SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "token", "app", currency_session)
    assert currency_api.currencies() == [{"id": 0, "name": "EUR"}]
    assert currency_session.calls[0][0].endswith("/currencies.json")
    assert currency_session.calls[0][1]["allow_redirects"] is False

    write_session = RecordingSession(lambda _url, _kwargs: {"errors": 0, "id": 99})
    write_api = SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "not-a-real-token", "not-a-real-app-id", write_session)
    result = write_api.add_fueling({
        "tank_id": 2, "date": "25.01.2019", "type": "notfull", "odometer": 100100,
        "trip": 100, "quantity": 12.5, "quantityunitid": 5, "fuelsortid": 19,
        "attributes": "wintertires,trailer", "price": "0.00", "pricetype": 0, "currencyid": 0,
    })
    url, kwargs = write_session.calls[0]
    assert kwargs["allow_redirects"] is False
    assert url.endswith("/vehicle/7/tank/2/fueling.json")
    assert kwargs["params"]["quantityunitid"] == 5
    assert kwargs["params"]["attributes"] == "wintertires,trailer"
    assert kwargs["params"]["price"] == "0.00"
    assert kwargs["params"]["pricetype"] == 0
    assert kwargs["params"]["currencyid"] == 0
    assert result["errors"] == 0

    rejected = SpritmonitorApi(
        "https://api.spritmonitor.de/v1", 7, "not-a-real-token", "not-a-real-app-id",
        RecordingSession(lambda _url, _kwargs: {"errors": 1, "errormessages": {"trip": "invalid"}}),
    )
    with pytest.raises(SyncError, match="rejected"):
        rejected.add_fueling({
            "tank_id": 2, "date": "25.01.2019", "type": "notfull", "odometer": 100100,
            "trip": 100, "quantity": 12.5, "quantityunitid": 5, "fuelsortid": 19,
            "attributes": "wintertires", "price": "2.50", "pricetype": 0, "currencyid": 0,
        })


def test_upstream_clients_disable_redirects_and_reject_all_3xx():
    tm_redirect = RecordingSession(
        lambda _url, _kwargs: {"data": {"charges": [], "units": {"unit_of_length": "km"}}},
        status_code=302,
    )
    with pytest.raises(SyncError, match="HTTP 302 redirect"):
        TeslaMateApi("http://teslamate", 1, tm_redirect).charges()
    assert tm_redirect.calls[0][1]["allow_redirects"] is False

    sm_read_redirect = RecordingSession(lambda _url, _kwargs: [], status_code=307)
    with pytest.raises(SyncError, match="HTTP 307 redirect"):
        SpritmonitorApi("https://spritmonitor", 7, "secret", "app", sm_read_redirect).fuelings()
    assert sm_read_redirect.calls[0][1]["allow_redirects"] is False

    sm_write_redirect = RecordingSession(lambda _url, _kwargs: {"errors": 0}, status_code=308)
    client = SpritmonitorApi("https://spritmonitor", 7, "secret", "app", sm_write_redirect)
    with pytest.raises(SyncError, match="HTTP 308 redirect"):
        client.add_fueling({"tank_id": 2, "quantity": 10, "price": 0, "pricetype": 0, "currencyid": 0})
    assert sm_write_redirect.calls[0][1]["allow_redirects"] is False


def test_strict_host_allowlist_defaults_and_explicit_testserver_configuration():
    default_hosts = ("localhost", "127.0.0.1", "[::1]")

    def test_app(allowed_hosts):
        application = FastAPI()
        application.add_middleware(StrictAllowedHostMiddleware, allowed_hosts=allowed_hosts)

        @application.get("/")
        def index():
            return {"status": "ok"}

        return application

    # Starlette TestClient's implicit Host is testserver, which is deliberately not
    # allowed by the production default.
    with TestClient(test_app(default_hosts)) as client:
        assert client.get("/").status_code == 400
        assert client.get("/", headers={"host": "localhost:8079"}).status_code == 200
        assert client.get("/", headers={"host": "[::1]:8000"}).status_code == 200
        assert client.get("/", headers={"host": "attacker.example"}).status_code == 400

    # Tests may explicitly include TestClient's host; it is never part of the default.
    with TestClient(test_app((*default_hosts, "testserver"))) as client:
        assert client.get("/").status_code == 200


def test_spritmonitor_pagination_fails_closed_on_duplicates_or_snapshot_change():
    page = [{"id": index, "date": "24.01.2019", "odometer": 100000 + index}
            for index in range(1, 16)]
    repeated = RecordingSession(lambda _url, kwargs: page if kwargs["params"]["offset"] == 0
                                else [{"id": 1, "date": "24.01.2019", "odometer": 100001}])
    with pytest.raises(SyncError, match="repeated entry id"):
        SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "secret", "app", repeated).fuelings()

    calls = 0
    def changed_head(_url, kwargs):
        nonlocal calls
        calls += 1
        offset = kwargs["params"]["offset"]
        if offset == 15:
            return []
        if calls == 1:
            return page
        return [{**page[0], "id": 100}, *page[1:]]

    changed = RecordingSession(changed_head)
    with pytest.raises(SyncError, match="changed during pagination"):
        SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "secret", "app", changed).fuelings()


def test_spritmonitor_pagination_preserves_records_missing_ids_for_reconciliation():
    missing_id_record = {"date": "01.05.2026", "odometer": 50000}
    session = RecordingSession(lambda _url, kwargs:
                               [missing_id_record] if kwargs["params"]["offset"] == 0 else [])

    fuelings = SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "secret", "app", session).fuelings()

    assert fuelings == [missing_id_record]


def test_existing_trailer_positive_only_state_migrates_as_confirmed_yes(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE trailer_days(day TEXT PRIMARY KEY)")
        db.execute("INSERT INTO trailer_days(day) VALUES ('2026-05-01')")
        db.execute("CREATE TABLE writes(candidate_id TEXT PRIMARY KEY,status TEXT NOT NULL,detail TEXT,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    store = StateStore(str(path))
    assert store.trailer_days() == [{"date": "2026-05-01", "trailer": True}]
    assert store.write_status("absent") is None


def test_reconciliation_unique_date_km_is_only_a_possible_match_and_read_only(tmp_path):
    cfg = settings(tmp_path)
    sm = FakeSpritmonitor([{
        "id": 8, "date": "01.05.2026", "odometer": 50000,
        "quantity": "10.02", "quantityunitid": 5, "cost": "10.00", "currencyid": 0,
        "attributes": "wintertires",
    }])
    sync = Synchronizer(cfg, StateStore(cfg.database_path), FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 10, cost="10.00"),
    ]), sm)

    result = sync.reconciliation()

    assert list(result) == ["items", "warnings"]
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["status"] == "matched"
    assert "only a possible match" in " ".join(item["reasons"])
    assert item["spritmonitor"] == {
        "id": 8, "date": "01.05.2026", "odometer": 50000,
        "quantity": "10.02", "quantityunitid": 5, "cost": "10.00", "currencyid": 0,
        "attributes": "wintertires",
    }
    assert item["teslamate"] == {
        "date": "2026-05-01", "start_date": "2026-05-01", "end_date": "2026-05-01",
        "start_dates": ["2026-05-01"], "end_dates": ["2026-05-01"],
        "odometer_km": 50000, "quantity_kwh": 10.0,
        "price": 10.0, "price_currency": "EUR", "charge_ids": ["1"],
    }
    assert any(d["field"] == "attributes" and "not compared" in d["interpretation"]
               for d in item["differences"])
    assert sm.writes == []


def test_reconciliation_duplicate_records_and_multi_session_are_ambiguous(tmp_path):
    cfg = settings(tmp_path)
    fueling = {"id": 8, "date": "01.05.2026", "odometer": 50000,
               "quantity": 20, "quantityunitid": 5, "cost": 10, "currencyid": 0}
    result = build_reconciliation(
        [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
         charge(2, "2026-05-01T10:00:00+02:00", 50000, 10)],
        [fueling, {**fueling, "id": 9}], "UTC", "km", True, 0, "EUR", "km",
    )

    assert [item["status"] for item in result["items"]] == ["ambiguous", "ambiguous"]
    assert all("multiple Spritmonitor records" in " ".join(item["reasons"])
               for item in result["items"])
    assert all("multiple sessions" in " ".join(item["reasons"]) for item in result["items"])


def test_reconciliation_multi_day_same_kilometer_group_is_ambiguous():
    result = build_reconciliation(
        [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
         charge(2, "2026-05-02T09:00:00+02:00", 50000, 10,
                end="2026-05-02T11:00:00+02:00")],
        [{"id": 8, "date": "02.05.2026", "odometer": 50000,
          "quantity": 20, "quantityunitid": 5, "cost": 20, "currencyid": 0}],
        "UTC", "km", True, 0, "EUR", "km",
    )

    item = result["items"][0]
    assert item["status"] == "ambiguous"
    assert item["teslamate"]["date"] == "2026-05-02"
    assert item["teslamate"]["start_dates"] == ["2026-05-01", "2026-05-02"]
    assert item["teslamate"]["end_dates"] == ["2026-05-01", "2026-05-02"]
    assert "spans multiple dates" in " ".join(item["reasons"])


def test_reconciliation_matches_start_or_end_date_but_marks_cross_date_records_duplicate():
    row = charge(1, "2026-05-01T23:30:00+02:00", 50000, 10,
                 end="2026-05-02T00:30:00+02:00", cost="10.00")
    start_record = {"id": 8, "date": "01.05.2026", "odometer": 50000,
                    "quantity": 10, "quantityunitid": 5, "cost": 10, "currencyid": 0}
    end_record = {**start_record, "id": 9, "date": "02.05.2026"}

    start_match = build_reconciliation(
        [row], [start_record], "Europe/Berlin", "km", True, 0, "EUR", "km",
    )["items"][0]
    assert start_match["status"] == "matched"
    assert start_match["teslamate"]["date"] == "2026-05-02"
    assert start_match["teslamate"]["start_dates"] == ["2026-05-01"]
    assert start_match["teslamate"]["end_dates"] == ["2026-05-02"]
    assert "only a possible match" in " ".join(start_match["reasons"])

    duplicate_matches = build_reconciliation(
        [row], [start_record, end_record], "Europe/Berlin", "km", True, 0, "EUR", "km",
    )["items"]
    assert [item["status"] for item in duplicate_matches] == ["ambiguous", "ambiguous"]
    assert all("multiple Spritmonitor records" in " ".join(item["reasons"])
               for item in duplicate_matches)


def test_start_date_collision_remains_a_hard_preview_duplicate_gate(tmp_path):
    cfg = replace(settings(tmp_path), timezone="Europe/Berlin")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    tm = FakeTeslaMate([charge(
        1, "2026-05-01T23:30:00+02:00", 50000, 10,
        end="2026-05-02T00:30:00+02:00",
    )])
    sm = FakeSpritmonitor([{"id": 8, "date": "01.05.2026", "odometer": 49950}])

    item = Synchronizer(cfg, store, tm, sm).preview()["items"][0]

    assert item["date"] == "2026-05-02"
    assert any("possible duplicate matches" in reason for reason in item["reasons"])
    assert item["manual_review_eligible"] is False


def test_reconciliation_compares_cost_only_when_existing_currency_id_matches_verified_currency():
    result = build_reconciliation(
        [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10, cost="10.00")],
        [{"id": 8, "date": "01.05.2026", "odometer": 50000,
          "quantity": 10, "quantityunitid": 5, "cost": 10, "currencyid": 1}],
        "UTC", "km", True, 0, "EUR", "km",
    )

    item = result["items"][0]
    assert item["status"] == "ambiguous"
    assert item["teslamate"]["price_currency"] == "EUR"
    assert "differs from the verified" in " ".join(item["reasons"])
    assert any(d["field"] == "currency" and d["existing"] == 1 and d["source"] == 0
               for d in item["differences"])


def test_reconciliation_no_match_invalid_existing_and_teslamate_only_group_are_visible():
    charges = [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)]
    result = build_reconciliation(charges, [
        {"id": 8, "date": "02.05.2026", "odometer": 50000},
        {"id": None, "date": "not-a-date", "odometer": None},
    ], "UTC", "km", True, 0, "EUR", "km")

    assert [item["status"] for item in result["items"]] == ["unmatched", "ambiguous"]
    assert result["items"][0]["teslamate"] is None
    assert "no TeslaMate completed-session group" in " ".join(result["items"][0]["reasons"])
    assert "missing or invalid id, date, odometer" in " ".join(result["items"][1]["reasons"])
    assert any("potential TeslaMate group(s)" in warning for warning in result["warnings"])
    assert all("2026-05-01" not in warning and "50000" not in warning for warning in result["warnings"])


def test_reconciliation_requires_kwh_quantityunit_and_verified_spritmonitor_km(tmp_path):
    charge_row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10, cost="10.00")
    fueling = {"id": 8, "date": "01.05.2026", "odometer": 50000,
               "quantity": 10, "quantityunitid": 1, "cost": 10, "currencyid": 0}

    wrong_quantity_unit = build_reconciliation(
        [charge_row], [fueling], "UTC", "km", True, 0, "EUR", "km",
    )["items"][0]
    assert wrong_quantity_unit["status"] == "ambiguous"
    assert any(d["field"] == "quantity" and "only official unit ID 5 is kWh" in d["interpretation"]
               for d in wrong_quantity_unit["differences"])

    for unit in (None, "mi", "unexpected"):
        result = build_reconciliation([charge_row], [fueling], "UTC", "km", True, 0, "EUR", unit)
        assert result["items"][0]["status"] == "ambiguous"
        assert result["items"][0]["teslamate"] is None
        assert any("odometer comparison is disabled" in warning for warning in result["warnings"])


def test_reconciliation_service_validates_vehicle_km_and_blocks_mile_or_unknown_units(tmp_path):
    cfg = settings(tmp_path)
    records = [{"id": 8, "date": "01.05.2026", "odometer": 50000,
                "quantity": 10, "quantityunitid": 5, "cost": 10, "currencyid": 0}]
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10, cost="10")])
    km_sm = FakeSpritmonitor(records, vehicles=[{"id": 2, "tripunit": "km"}])
    km_result = Synchronizer(cfg, StateStore(cfg.database_path), tm, km_sm).reconciliation()
    assert km_result["items"][0]["status"] == "matched"

    for unit in ("mi", "miles", None):
        sm = FakeSpritmonitor(records, vehicles=[{"id": 2, "tripunit": unit}])
        result = Synchronizer(cfg, StateStore(cfg.database_path), tm, sm).reconciliation()
        assert result["items"][0]["status"] == "ambiguous"
        assert result["items"][0]["teslamate"] is None
        assert any("odometer comparison is disabled" in warning for warning in result["warnings"])

    malformed_units = FakeSpritmonitor(records, units={"currency": 0, "volume": 2})
    result = Synchronizer(cfg, StateStore(cfg.database_path), tm, malformed_units).reconciliation()
    assert result["items"][0]["status"] == "ambiguous"
    assert result["items"][0]["teslamate"] is None


def test_reconciliation_null_energy_cost_currency_and_unknown_attributes_are_cautious():
    result = build_reconciliation(
        [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10,
                energy_used=None, cost="0")],
        [{"id": 8, "date": "01.05.2026", "odometer": 50000,
          "quantity": None, "quantityunitid": None, "cost": None, "currencyid": None, "attributes": None}],
        "UTC", "km", False, None, "", "km",
    )

    item = result["items"][0]
    assert item["status"] == "ambiguous"
    assert item["teslamate"]["quantity_kwh"] is None
    assert item["teslamate"]["price"] is None
    assert item["teslamate"]["price_currency"] is None
    assert any(d["field"] == "currency" and "not comparable" in d["interpretation"]
               for d in item["differences"])
    assert any("not reliably known" in d["interpretation"] for d in item["differences"]
               if d["field"] == "attributes")
    assert any("currency was not verified" in warning for warning in result["warnings"])


def test_reconciliation_converts_known_miles_and_rejects_unknown_unit_without_writing(tmp_path):
    cfg = settings(tmp_path)
    sm = FakeSpritmonitor([{"id": 8, "date": "01.05.2026", "odometer": 31068,
                           "quantity": 10, "quantityunitid": 5, "cost": 10, "currencyid": 0}])
    sync = Synchronizer(cfg, StateStore(cfg.database_path), FakeTeslaMate([
        charge(1, "2026-05-01T09:00:00+02:00", 19305, 10),
    ]), sm)
    converted = build_reconciliation(sync.teslamate.charges(), sm.fuelings(), "UTC", "mi", True, 0, "EUR", "km")
    assert converted["items"][0]["status"] == "matched"
    assert converted["items"][0]["teslamate"]["odometer_km"] == 31068
    assert any("converted to km" in warning for warning in converted["warnings"])

    with pytest.raises(SyncError, match="Unknown TeslaMate odometer unit"):
        build_reconciliation(sync.teslamate.charges(), sm.fuelings(), "UTC", "yards", True, 0, "EUR", "km")
    assert sm.writes == []


@pytest.mark.parametrize(("fast", "power", "expected"), [
    (True, 11, "dc"), (False, 11, "ac"), (1, 11, None), ("true", 11, None),
    (None, 11, None), (False, 0, None), (True, None, None),
])
def test_charge_type_requires_strict_boolean_and_positive_power(tmp_path, fast, power, expected):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    tm = FakeTeslaMateWithDetails([row], {"1": charge_detail(1, samples=[(fast, power)])})
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, tm, sm).preview()["items"][0]

    assert item["charge_type"] == expected
    assert item["charge_type_source_uncertain"] is True
    assert item["charge_type_source"] == "teslamate_api_charge_details"
    assert bool(item["charge_type_reason"])
    assert tm.detail_calls == ["1"]


def test_mixed_session_proposals_and_invalid_details_are_unknown(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    rows = [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
            charge(2, "2026-05-01T10:00:00+02:00", 50000, 11)]
    tm = FakeTeslaMateWithDetails(rows, {
        "1": charge_detail(1, samples=[(True, 11), (True, 0)]),
        "2": charge_detail(2, samples=[(False, 11)]),
    })
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, tm, sm).preview()["items"][0]

    assert item["charge_type"] is None
    assert "mixed" in item["charge_type_reason"]
    assert tm.detail_calls == ["1", "2"]


@pytest.mark.parametrize("bad_detail", [
    RuntimeError("upstream unavailable"),
    {"car_id": 99, "charge_id": 1, "charge_details": []},
    {"car_id": 1, "charge_id": 99, "charge_details": []},
    {"car_id": 1, "charge_id": 1, "charge_details": [{"fast_charger_info": {}, "charger_details": {}}]},
])
def test_charge_detail_errors_or_mismatches_are_unknown_not_write_blockers(tmp_path, bad_detail):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMateWithDetails(
        [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)], {"1": bad_detail},
    )
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]

    assert item["status"] == "eligible_for_explicit_write"
    assert item["charge_type"] is None
    sync.write(item["candidate_id"], item["write_fingerprint"], True)
    sent = sm.writes[0]
    assert "charge_info" not in sent
    assert "attributes.ac" not in sent["attributes"]
    assert "source_wallbox" not in sent


def test_known_charge_type_is_sent_only_as_charge_info(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMateWithDetails(
        [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)],
        {"1": charge_detail(1, samples=[(True, 16.5)])},
    )
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]
    assert item["charge_type"] == "dc"

    sync.write(item["candidate_id"], item["write_fingerprint"], True)

    sent = sm.writes[0]
    assert sent["charge_info"] == "dc"
    assert "attributes.ac" not in sent["attributes"]
    assert "source_wallbox" not in sent


def test_charge_detail_content_change_makes_write_confirmation_stale(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    details = {"1": charge_detail(1, samples=[(False, 11)])}
    tm = FakeTeslaMateWithDetails([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)], details)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]
    details["1"]["data"]["charge"]["charge_details"][0]["charger_details"]["charger_power"] = 12

    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert tm.detail_calls == ["1", "1"]
    assert sm.writes == []


def test_charge_details_fetch_only_first_potential_write_candidate(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 31), False)
    rows = [charge(i, f"2026-05-{i:02d}T09:00:00+02:00", 50000 + i, 10)
            for i in range(1, 31)]
    rows.append(charge(31, "2026-05-31T09:00:00+02:00", 60000, 10))
    details = {str(row["charge_id"]): charge_detail(row["charge_id"]) for row in rows}
    tm = FakeTeslaMateWithDetails(rows, details)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.05.2026", "odometer": 59900}])

    preview = Synchronizer(cfg, store, tm, sm).preview()

    assert next(item for item in preview["items"] if item.get("odometer_km") == 60000)["status"] == "eligible_for_explicit_write"
    assert tm.detail_calls == ["31"]


def test_teslamate_charge_details_endpoint_validates_response_and_disables_redirects():
    payload = charge_detail(12)
    session = RecordingSession(lambda _url, _kwargs: payload)
    api = TeslaMateApi("http://teslamate", 1, session)

    assert api.charge_details(12) == payload
    url, kwargs = session.calls[0]
    assert url.endswith("/api/v1/cars/1/charges/12")
    assert kwargs["allow_redirects"] is False

    for invalid in (
        {"error": "not found"},
        {"data": {"car": {"car_id": 2}, "charge": payload["data"]["charge"]}},
        {"data": {"car": {"car_id": 1},
                   "charge": {**payload["data"]["charge"], "charge_id": 99}}},
        {"data": {"car": {"car_id": 1},
                   "charge": {"charge_id": 12, "charge_details": "bad"}}},
    ):
        with pytest.raises(SyncError):
            TeslaMateApi("http://teslamate", 1, RecordingSession(lambda _url, _kwargs: invalid)).charge_details(12)

    redirect = RecordingSession(lambda _url, _kwargs: payload, status_code=302)
    with pytest.raises(SyncError, match="HTTP 302 redirect"):
        TeslaMateApi("http://teslamate", 1, redirect).charge_details(12)


def test_teslamate_charges_endpoint_rejects_get_errors_and_malformed_payloads():
    for payload in ({"error": "database unavailable"}, {}, {"data": {"charges": "bad"}}):
        api = TeslaMateApi("http://teslamate", 1, RecordingSession(lambda _url, _kwargs: payload))
        with pytest.raises(SyncError):
            api.charges()

    failed_get = RecordingSession(lambda _url, _kwargs: {}, status_code=503)
    with pytest.raises(RuntimeError, match="HTTP 503"):
        TeslaMateApi("http://teslamate", 1, failed_get).charges()
