from datetime import date, datetime, timedelta
from dataclasses import replace
import json
import sqlite3
import secrets
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient

from sync_service import (Settings, StateStore, SpritmonitorApi, SpritmonitorWriteOutcome,
                          SpritmonitorWriteReadback, SyncError, Synchronizer, TeslaMateApi,
                          StrictAllowedHostMiddleware, UnsafeWrite, build_preview, build_reconciliation,
                          make_groups, _canonical_spritmonitor_id, _diagnostic_from_journal, _readback_matches,
                          _position_readback_matches, _write_response_diagnostic, _write_values,
                          _entry_notes)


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
    rows[0]["address"] = "Residence Geofence"
    rows[1]["address"] = "Residence Geofence"
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate(rows), sm)

    item = sync.preview()["items"][0]
    assert item["manual_review_eligible"] is True
    assert item["manual_review_reasons"] == ["multi_session_overlap"]
    assert item["sessions"][0] == {
        "charge_id": "1", "start_date": "2026-05-01T09:00:00+02:00",
        "end_date": "2026-05-01T11:00:00+02:00", "address": "Residence Geofence",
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


def test_manual_write_uses_manual_note_and_note_fingerprint_binds_soc_inputs(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    first = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    second = charge(2, "2026-05-01T12:00:00+02:00", 50000, 11)
    first["battery_details"] = {"start_battery_level": 31, "end_battery_level": 40}
    second["battery_details"] = {"start_battery_level": 40, "end_battery_level": 57}
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([second, first]), sm)

    item = sync.preview()["items"][0]
    assert item["proposed_note"] == (
        "Added by TeslaMate-Spritmonitor Sync | battery 31% → 57% | estimated used energy"
    )
    assert item["manual_note"] == (
        "Added by TeslaMate-Spritmonitor Sync | battery 31% → 57% | energy and price totals confirmed manually"
    )
    original_fingerprint = item["write_fingerprint"]
    first["battery_details"]["start_battery_level"] = 32
    changed = sync.preview()["items"][0]
    assert changed["write_fingerprint"] != original_fingerprint
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(item["candidate_id"], original_fingerprint, True, {
            "quantity_kwh": 22, "price": 10, "confirmed": True,
        })
    assert sm.writes == []

    sync.write(changed["candidate_id"], changed["write_fingerprint"], True, {
        "quantity_kwh": 22, "price": 10, "confirmed": True,
    })
    sent = sm.writes[0]
    assert sent["note"] == changed["manual_note"]
    assert "energy and price totals confirmed manually" in sent["note"]
    assert "estimated used energy" not in sent["note"]
    assert "1" not in sent["note"] and "Residence Geofence" not in sent["note"]


def test_session_ids_are_private_by_default_and_normal_note_matches_write(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(27, "2026-05-01T09:00:00+02:00", 50000, 10)
    row.update(address="Private Residence", latitude=52.1, longitude=4.3)
    historical_note = "Existing note must remain untouched"
    sm = FakeSpritmonitor([{
        "id": 8, "date": "30.04.2026", "odometer": 49900, "note": historical_note,
    }])
    sync = Synchronizer(cfg, store, FakeTeslaMate([row]), sm)

    item = sync.preview()["items"][0]
    assert cfg.include_session_ids_in_note is False
    assert item["proposed_note"] == (
        "Added by TeslaMate-Spritmonitor Sync | battery percentages unavailable | estimated used energy"
    )
    sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes[0]["note"] == item["proposed_note"]
    assert sm._fuelings[0]["note"] == historical_note
    assert "27" not in sm.writes[0]["note"]
    assert "Private Residence" not in sm.writes[0]["note"]
    assert "52.1" not in sm.writes[0]["note"]


def test_opted_in_normal_note_includes_single_id_without_other_session_data(tmp_path):
    cfg = replace(settings(tmp_path), include_session_ids_in_note=True)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(27, "2026-05-01T09:00:00+02:00", 50000, 10)
    row.update(address="Private Residence", latitude=52.1, longitude=4.3)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([row]), sm)

    item = sync.preview()["items"][0]
    assert item["proposed_note"] == (
        "Added by TeslaMate-Spritmonitor Sync | battery percentages unavailable | "
        "TeslaMate session IDs: 27 | estimated used energy"
    )
    assert item["manual_note"].endswith("TeslaMate session IDs: 27 | energy and price totals confirmed manually")
    sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes[0]["note"] == item["proposed_note"]
    assert "Private Residence" not in sm.writes[0]["note"]
    assert "52.1" not in sm.writes[0]["note"]


def test_opted_in_manual_note_includes_all_ids_in_chronological_order(tmp_path):
    cfg = replace(settings(tmp_path), include_session_ids_in_note=True)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    later = charge(2, "2026-05-01T12:00:00+02:00", 50000, 10)
    earlier = charge(10, "2026-05-01T09:00:00+02:00", 50000, 11)
    earlier.update(address="Private Residence", latitude=52.1, longitude=4.3)
    later.update(address="Private Residence", latitude=52.1, longitude=4.3)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([later, earlier]), sm)

    item = sync.preview()["items"][0]
    assert "TeslaMate session IDs: 10, 2" in item["proposed_note"]
    assert "TeslaMate session IDs: 10, 2" in item["manual_note"]
    sync.write(item["candidate_id"], item["write_fingerprint"], True, {
        "quantity_kwh": 21, "price": 10, "confirmed": True,
    })
    assert sm.writes[0]["note"] == item["manual_note"]
    assert "Private Residence" not in sm.writes[0]["note"]
    assert "52.1" not in sm.writes[0]["note"]


def test_session_id_note_opt_in_change_invalidates_stale_preview_before_write(tmp_path):
    cfg = replace(settings(tmp_path), include_session_ids_in_note=True)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([
        charge(27, "2026-05-01T09:00:00+02:00", 50000, 10),
    ]), sm)
    item = sync.preview()["items"][0]
    sync.settings = replace(cfg, include_session_ids_in_note=False)

    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes == []
    assert store.write_status(item["candidate_id"]) is None


@pytest.mark.parametrize("session", [
    {"start_date": "2026-05-01T09:00:00+02:00"},
    {"charge_id": None, "start_date": "2026-05-01T09:00:00+02:00"},
    {"charge_id": True, "start_date": "2026-05-01T09:00:00+02:00"},
    {"charge_id": 0, "start_date": "2026-05-01T09:00:00+02:00"},
    {"charge_id": "01", "start_date": "2026-05-01T09:00:00+02:00"},
    {"charge_id": "1.0", "start_date": "2026-05-01T09:00:00+02:00"},
    {"charge_id": 1, "start_date": "2026-05-01T09:00:00"},
])
def test_opted_in_notes_omit_entire_id_list_when_any_id_or_ordering_is_invalid(session):
    notes = _entry_notes({"sessions": [
        {"charge_id": 9, "start_date": "2026-05-01T08:00:00+02:00"}, session,
    ]}, include_session_ids=True)

    for note in notes:
        assert "TeslaMate session IDs omitted (complete canonical IDs and chronological order unavailable)" in note
        assert "TeslaMate session IDs: 9" not in note


def test_missing_charge_id_in_invalid_source_row_never_produces_an_incomplete_note_list(tmp_path):
    cfg = replace(settings(tmp_path), include_session_ids_in_note=True)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    valid = charge(27, "2026-05-01T09:00:00+02:00", 50000, 10)
    missing_id = charge(None, "2026-05-01T10:00:00+02:00", 50000, 10)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMate([valid, missing_id]), sm).preview()["items"][0]

    assert "TeslaMate session IDs omitted (complete canonical IDs and chronological order unavailable)" in item[
        "proposed_note"
    ]
    assert "TeslaMate session IDs: 27" not in item["proposed_note"]


def test_session_id_note_does_not_truncate_canonical_ids_or_guess_a_length_limit():
    long_id = "9" * 80
    note = _entry_notes({"sessions": [
        {"charge_id": long_id, "start_date": "2026-05-01T09:00:00+02:00"},
    ]}, include_session_ids=True)[0]

    assert f"TeslaMate session IDs: {long_id}" in note


@pytest.mark.parametrize(("start_soc", "end_soc"), [
    (None, 57), (31, None), ("31", 57), (31, 101), (31.0, 57),
])
def test_entry_notes_omit_soc_percentages_unless_both_are_valid_integers(tmp_path, start_soc, end_soc):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    row["battery_details"] = {"start_battery_level": start_soc, "end_battery_level": end_soc}
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMate([row]), sm).preview()["items"][0]

    assert "battery percentages unavailable" in item["proposed_note"]
    assert "battery percentages unavailable" in item["manual_note"]
    assert "estimated used energy" in item["proposed_note"]
    assert "energy and price totals confirmed manually" in item["manual_note"]


def test_entry_note_soc_uses_utc_order_across_dst_fold_and_fails_closed_for_naive_starts(tmp_path):
    cfg = replace(settings(tmp_path), timezone="Europe/Berlin")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 10, 25), False)
    first_in_time = charge(
        1, "2026-10-25T02:50:00+02:00", 50000, 10,
        end="2026-10-25T03:00:00+02:00",
    )
    later_in_time = charge(
        2, "2026-10-25T02:10:00+01:00", 50000, 10,
        end="2026-10-25T02:20:00+01:00",
    )
    first_in_time["battery_details"] = {"start_battery_level": 31, "end_battery_level": 50}
    later_in_time["battery_details"] = {"start_battery_level": 42, "end_battery_level": 57}
    sm = FakeSpritmonitor([{"id": 8, "date": "24.10.2026", "odometer": 49900}])

    item = Synchronizer(
        cfg, store, FakeTeslaMate([later_in_time, first_in_time]), sm,
    ).preview()["items"][0]

    assert "battery 31% → 57%" in item["proposed_note"]

    naive = charge(3, "2026-10-25T02:50:00", 50100, 10,
                   end="2026-10-25T03:00:00+01:00")
    naive["battery_details"] = {"start_battery_level": 24, "end_battery_level": 45}
    store.set_trailer_day(date(2026, 10, 25), False)
    sm2 = FakeSpritmonitor([{"id": 9, "date": "24.10.2026", "odometer": 50000}])
    naive_item = Synchronizer(cfg, store, FakeTeslaMate([naive]), sm2).preview()["items"][0]
    assert "battery percentages unavailable" in naive_item["proposed_note"]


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
                    {
                        "fast_charger_info": {"fast_charger_present": sample[0]},
                        "charger_details": {"charger_power": sample[1]},
                        **({"date": sample[2]} if len(sample) > 2 else {}),
                    }
                    for sample in samples
                ],
            },
        }
    }


def dated_charge_detail(charge_id, samples, *, car_id=1, fast=False):
    return charge_detail(
        charge_id,
        car_id=car_id,
        samples=[(fast, power, timestamp) for timestamp, power in samples],
    )


def power_detail_from_offsets(charge_id, start, power_points, *, fast=False):
    start_dt = datetime.fromisoformat(start)
    return dated_charge_detail(
        charge_id,
        [( (start_dt + timedelta(seconds=offset)).isoformat(), power)
         for offset, power in power_points],
        fast=fast,
    )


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


class FakeSpritmonitorWithResponse(FakeSpritmonitor):
    def __init__(self, response, **kwargs):
        super().__init__(**kwargs)
        self.response = response

    def add_fueling(self, values):
        self.writes.append(values.copy())
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def authentic_readback_fueling(values, entry_id="123", *, include_charge_info=False):
    """Representative observed /fuelings.json record; charge_info was absent live."""
    number = lambda value: str(value) if value is not None else None
    entry = {
        "id": entry_id,
        "tankid": values["tank_id"],
        "date": values["date"],
        "odometer": number(values["odometer"]),
        "trip": number(values["trip"]),
        "quantity": number(values["quantity"]),
        "type": values["type"],
        "fuelsortid": values["fuelsortid"],
        "quantityunitid": values["quantityunitid"],
        "cost": number(values["price"]),
        "currencyid": values["currencyid"],
        "attributes": values.get("attributes"),
        "charging_duration": values.get("charging_duration"),
        "charging_power": number(values.get("charging_power")),
        "location": values.get("location"),
        "note": values.get("note"),
        "percent": number(values.get("percent")),
        "position": values.get("position"),
        "streets": values.get("streets"),
    }
    if include_charge_info and "charge_info" in values:
        entry["charge_info"] = values["charge_info"]
    return entry


class FakeSpritmonitorReadback(FakeSpritmonitor):
    def __init__(self, response, *, mutate=None, post_read_error=None, readback_id="123",
                 include_readback=True, snapshot_change_on_read=None, **kwargs):
        super().__init__(**kwargs)
        self.response = response
        self.mutate = mutate
        self.post_read_error = post_read_error
        self.readback_id = readback_id
        self.include_readback = include_readback
        self.snapshot_change_on_read = snapshot_change_on_read
        self.fueling_reads = 0
        self.initial_fuelings = list(self._fuelings)
        self.last_readback = None

    def fuelings(self):
        self.fueling_reads += 1
        if self.writes:
            if self.post_read_error is not None:
                raise self.post_read_error
            if self.include_readback and isinstance(self.response, dict) and "id" in self.response:
                record = authentic_readback_fueling(self.writes[-1], self.readback_id)
                if self.mutate is not None:
                    self.mutate(record)
                self.last_readback = record
                return self.initial_fuelings + [record]
        if self.snapshot_change_on_read is not None and self.fueling_reads == 3:
            return self.initial_fuelings + [self.snapshot_change_on_read]
        return self.initial_fuelings

    def add_fueling(self, values):
        self.writes.append(values.copy())
        if isinstance(self.response, Exception):
            raise self.response
        if isinstance(self.response, dict) and set(self.response) == {"id"}:
            diagnostic = _write_response_diagnostic("response_missing_errors", 200, self.response)
            if _canonical_spritmonitor_id(self.response.get("id")) is None:
                diagnostic["readback_stage"] = "noncanonical_id"
                raise SpritmonitorWriteOutcome("unknown", diagnostic)
            return SpritmonitorWriteReadback(
                self.response["id"],
                diagnostic,
                200,
            )
        return self.response


def make_write_sync(tmp_path, sm):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)])
    return Synchronizer(cfg, store, tm, sm), store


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
    assert store.write_status(candidate["candidate_id"])["diagnostic"]["code"] == "transport_timeout"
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


def test_documented_write_success_returns_and_journals_only_safe_diagnostic(tmp_path):
    response_body = {
        "errors": 0, "id": "remote-id-secret", "note": "private note",
        "token": "secret-token", "url": "https://private.invalid/path",
    }
    sm = FakeSpritmonitorWithResponse(response_body, fuelings=[
        {"id": 8, "date": "30.04.2026", "odometer": 49900},
    ])
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]

    result = sync.write(item["candidate_id"], item["write_fingerprint"], True)

    expected = {
        "code": "confirmed_success", "http_status": None, "response_type": "object",
        "response_keys": ["errors", "id"],
        "response_value_types": {"errors": "integer", "id": "string"},
    }
    assert result["diagnostic"] == expected
    assert store.write_status(item["candidate_id"])["diagnostic"] == expected
    assert "result" not in result
    assert "remote-id-secret" not in json.dumps(result)
    assert "private note" not in json.dumps(result)
    assert "secret-token" not in json.dumps(result)
    assert "private.invalid" not in json.dumps(result)


def test_id_only_write_reports_saved_unverified_details_for_observed_schema(tmp_path):
    secret_location = "Private Residence, 123 Example Road"
    cfg = replace(settings(tmp_path), include_charge_location=True)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    row["address"] = secret_location
    sm = FakeSpritmonitorReadback({"id": "123"}, fuelings=[
        {"id": 8, "date": "30.04.2026", "odometer": 49900},
    ])
    tm = FakeTeslaMateWithDetails([row], {
        "1": charge_detail(1, samples=[(True, 16.5)]),
    })
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]

    result = sync.write(item["candidate_id"], item["write_fingerprint"], True)

    assert result["status"] == "saved_unverified_details"
    assert result["diagnostic"]["code"] == "saved_unverified_details"
    assert result["diagnostic"]["unverified_fields"] == ["charge_info", "pricetype"]
    assert result["diagnostic"]["http_status"] == 200
    journal = store.write_status(item["candidate_id"])
    assert journal["status"] == "saved_unverified_details"
    assert journal["diagnostic"]["code"] == "saved_unverified_details"
    assert journal["diagnostic"]["unverified_fields"] == ["charge_info", "pricetype"]
    assert sm.fueling_reads == 4  # initial preview, refreshed preview, prewrite snapshot, one readback
    assert set(sm.last_readback) == {
        "id", "tankid", "date", "odometer", "trip", "quantity", "type", "fuelsortid",
        "quantityunitid", "cost", "currencyid", "attributes", "charging_duration",
        "charging_power", "location", "note", "percent", "position", "streets",
    }
    assert "charge_info" not in sm.last_readback
    safe_json = json.dumps({"result": result, "journal": journal})
    assert "123" not in safe_json
    assert secret_location not in safe_json
    assert "Added by TeslaMate" not in safe_json
    with pytest.raises(UnsafeWrite, match="already been attempted"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert len(sm.writes) == 1


def test_readback_comparator_verifies_complete_payload_including_optional_and_private_fields():
    values = {
        "tank_id": 3, "date": "01.05.2026", "odometer": 50000, "trip": 100,
        "quantity": "8.25", "type": "notfull", "fuelsortid": 19,
        "quantityunitid": 5, "price": "10.00", "currencyid": 0,
        "percent": 72, "charge_info": "ac", "note": "private note",
        "charging_duration": 95, "charging_power": 11.5,
        "attributes": "wintertires,normal", "streets": "city",
        "location": "private address", "position": "52.1,4.3",
    }
    record = authentic_readback_fueling(values, include_charge_info=True)

    assert _readback_matches(record, values) is True
    assert "charging_power" in record and "power" not in record
    assert "charge_info" in record
    assert _readback_matches(record, {**values, "pricetype": 0}) is False
    assert _readback_matches(record, {**values, "stationname": "unmapped"}) is False
    for key in ("tankid", "date", "odometer", "trip", "quantity", "type", "fuelsortid",
                "quantityunitid", "cost", "currencyid", "percent", "charge_info", "note",
                "charging_duration", "charging_power", "attributes", "streets", "location", "position"):
        changed = dict(record)
        changed[key] = None
        assert _readback_matches(changed, values) is False, key


def test_readback_numeric_strings_use_strict_exact_decimal_normalization():
    values = {
        "tank_id": 3, "date": "01.05.2026", "odometer": 50000, "trip": 100,
        "quantity": "8.25", "type": "notfull", "fuelsortid": 19,
        "quantityunitid": 5, "price": "10.00", "currencyid": 0,
    }
    record = authentic_readback_fueling(values)
    assert _readback_matches(record, values)

    trailing_zero = dict(record, quantity="8.250000")
    assert _readback_matches(trailing_zero, values)
    assert _readback_matches(dict(record, quantity=Decimal("8.25")), values)
    assert not _readback_matches(dict(record, quantity=0.1), values)
    assert _readback_matches(dict(record, odometer="50000.000"), values)

    for malformed in ("5e4", " 50000", "50000 ", "NaN", "Infinity", "50,000", "-50000"):
        assert not _readback_matches(dict(record, odometer=malformed), values), malformed
    assert not _readback_matches(dict(record, quantity="8.2500001"), values)
    assert not _readback_matches(dict(record, fuelsortid="19"), values)
    assert not _readback_matches(dict(record, quantity=True), values)


@pytest.mark.parametrize(("actual", "expected_comparison"), [
    (" 12.3000 , 45.6700 ", True),
    ("12.3001,45.6700", False),
    ("91,45.67", None),
    ("12.3,181", None),
    ("NaN,45.67", None),
    ("1e1,45.67", None),
    ("", None),
    ("  ", None),
    ("12.3;45.67", None),
    (True, None),
])
def test_position_readback_is_three_valued_for_exact_valid_coordinates(actual, expected_comparison):
    assert _position_readback_matches("12.3,45.67", actual) is expected_comparison


def test_readback_diagnostic_stage_and_field_are_strictly_allowlisted():
    safe_base = {
        "code": "readback_unconfirmed", "http_status": 200, "response_type": "object",
        "response_keys": ["id"], "response_value_types": {"id": "string"},
    }
    permitted = _diagnostic_from_journal(json.dumps({
        **safe_base, "readback_stage": "core_field_mismatch", "mismatch_field": "quantity",
    }))
    assert permitted["readback_stage"] == "core_field_mismatch"
    assert permitted["mismatch_field"] == "quantity"

    malicious = _diagnostic_from_journal(json.dumps({
        **safe_base,
        "readback_stage": "postfetch_failed https://private.invalid/?token=secret",
        "mismatch_field": "note=private address and full note",
    }))
    assert "readback_stage" not in malicious
    assert "mismatch_field" not in malicious
    assert "private.invalid" not in json.dumps(malicious)
    assert "private address" not in json.dumps(malicious)


@pytest.mark.parametrize(("response", "failure", "expected_stage"), [
    ({"id": "8"}, {}, "preexisting_id"),
    ({"id": "123"}, {"include_readback": False}, "id_missing_from_readback"),
    ({"id": "123"}, {"readback_id": "invalid-id"}, "postfetch_failed"),
    ({"id": "123"}, {"mutate": lambda entry: entry.update(id=8)}, "postfetch_failed"),
    ({"id": "123"}, {"mutate": lambda entry: entry.pop("id")}, "postfetch_failed"),
    ({"id": "123"}, {"post_read_error": TimeoutError("https://private.invalid/?token=secret")}, "postfetch_failed"),
    ({"id": "123"}, {"post_read_error": RuntimeError("private network detail")}, "postfetch_failed"),
])
def test_id_only_write_readback_failures_have_safe_stage_and_remain_locked(tmp_path, response, failure,
                                                                            expected_stage):
    sm = FakeSpritmonitorReadback(response, fuelings=[
        {"id": 8, "date": "30.04.2026", "odometer": 49900},
    ], **failure)
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]

    with pytest.raises(SyncError, match="outcome is uncertain"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)

    journal = store.write_status(item["candidate_id"])
    assert journal["status"] == "unknown"
    assert journal["diagnostic"]["code"] == "readback_unconfirmed"
    assert journal["diagnostic"]["readback_stage"] == expected_stage
    assert "private.invalid" not in json.dumps(journal)
    assert "private network detail" not in json.dumps(journal)
    assert len(sm.writes) == 1
    with pytest.raises(UnsafeWrite, match="already been attempted"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert len(sm.writes) == 1


def test_unstable_prewrite_snapshot_aborts_without_a_mutation(tmp_path):
    sm = FakeSpritmonitorReadback({"id": "123"}, snapshot_change_on_read={
        "id": 9, "date": "29.04.2026", "odometer": 49800,
    }, fuelings=[{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]

    with pytest.raises(UnsafeWrite, match="snapshot changed"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)

    assert sm.writes == []
    assert store.write_status(item["candidate_id"]) is None


@pytest.mark.parametrize("fuelings", [
    [{"id": 8, "date": "30.04.2026", "odometer": 49900},
     {"id": 8, "date": "29.04.2026", "odometer": 49800}],
    [{"date": "30.04.2026", "odometer": 49900}],
])
def test_ambiguous_prewrite_snapshot_aborts_without_a_mutation(tmp_path, fuelings):
    sm = FakeSpritmonitorReadback({"id": "123"}, fuelings=fuelings)
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]

    with pytest.raises((UnsafeWrite, SyncError)):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)

    assert sm.writes == []
    assert store.write_status(item["candidate_id"]) is None


@pytest.mark.parametrize(("mutation", "expected_stage", "expected_field", "expected_status"), [
    (lambda entry: entry.__setitem__("cost", "9.99"), "core_field_mismatch", "cost", "unknown"),
    (lambda entry: entry.__setitem__("quantity", "9.99"), "core_field_mismatch", "quantity", "unknown"),
    (lambda entry: entry.__setitem__("note", "different private note"), "optional_field_mismatch", "note",
     "saved_with_mismatched_details"),
    (lambda entry: entry.__setitem__("attributes", "summer tires"), "optional_field_mismatch", "attributes",
     "saved_with_mismatched_details"),
    (lambda entry: entry.pop("cost"), "core_field_missing", "cost", "unknown"),
])
def test_id_only_readback_mismatch_has_safe_stage_and_field_then_locks(tmp_path, mutation,
                                                                      expected_stage, expected_field,
                                                                      expected_status):
    sm = FakeSpritmonitorReadback({"id": "123"}, mutate=mutation, fuelings=[
        {"id": 8, "date": "30.04.2026", "odometer": 49900},
    ])
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]

    if expected_status == "unknown":
        with pytest.raises(SyncError, match="outcome is uncertain"):
            sync.write(item["candidate_id"], item["write_fingerprint"], True)
    else:
        result = sync.write(item["candidate_id"], item["write_fingerprint"], True)
        assert result["status"] == expected_status

    assert store.write_status(item["candidate_id"])["status"] == expected_status
    diagnostic = store.write_status(item["candidate_id"])["diagnostic"]
    assert diagnostic["code"] == (
        "readback_unconfirmed" if expected_status == "unknown" else "saved_with_mismatched_details"
    )
    assert diagnostic["readback_stage"] == expected_stage
    assert diagnostic["mismatch_field"] == expected_field
    if expected_status == "saved_with_mismatched_details":
        assert diagnostic["mismatch_fields"] == [expected_field]
    else:
        assert "mismatch_fields" not in diagnostic
    assert len(sm.writes) == 1


@pytest.mark.parametrize("response_id", ["0", "-1", "01", " 123", "+123", 0, -1, True, "12x"])
def test_missing_errors_response_rejects_noncanonical_or_nonpositive_ids_without_readback(tmp_path, response_id):
    sm = FakeSpritmonitorReadback({"id": response_id}, fuelings=[
        {"id": 8, "date": "30.04.2026", "odometer": 49900},
    ])
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]

    with pytest.raises(SyncError, match="outcome is uncertain"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)

    assert store.write_status(item["candidate_id"])["status"] == "unknown"
    assert store.write_status(item["candidate_id"])["diagnostic"]["code"] == (
        "response_missing_errors" if _canonical_spritmonitor_id(response_id) is None else "readback_unconfirmed"
    )
    if _canonical_spritmonitor_id(response_id) is None:
        assert store.write_status(item["candidate_id"])["diagnostic"]["readback_stage"] == "noncanonical_id"
    assert sm.fueling_reads == 3  # no post-write GET for an invalid ID
    assert len(sm.writes) == 1


@pytest.mark.parametrize(("body", "expected_status", "expected_code", "safe_keys", "safe_types"), [
    ({"message": "sensitive", "note": "private note", "id": "remote-id", "url": "https://secret",
      "dynamic_private_field": "must not expose"},
     "unknown", "response_missing_errors", ["id", "message"], {"id": "string", "message": "string"}),
    ([{"errors": 0, "id": "remote-id"}], "unknown", "response_not_object", [], {}),
    ({"errors": False, "id": "remote-id"}, "unknown", "response_invalid_errors_type",
     ["errors", "id"], {"errors": "boolean", "id": "string"}),
    ({"errors": "0", "note": "private note"}, "unknown", "response_invalid_errors_type",
     ["errors"], {"errors": "string"}),
    ({"errors": -1}, "unknown", "response_invalid_errors_value", ["errors"], {"errors": "integer"}),
    ({"errors": 2, "errormessages": {"note": "private note", "id": "remote-id"},
     "token": "secret-token", "url": "https://secret", "dynamic_private_field": "must not expose"},
     "rejected", "documented_rejection", ["errormessages", "errors"],
     {"errors": "integer", "errormessages": "object"}),
    ({"id": 7, "success": False, "status": 500, "result": {}, "data": [], "error": None,
      "message": "private message", "code": "failure", "dynamic_private_field": "hidden"},
     "unknown", "response_missing_errors",
     ["code", "data", "error", "id", "message", "result", "status", "success"],
     {"code": "string", "data": "array", "error": "null", "id": "integer", "message": "string",
      "result": "object", "status": "integer", "success": "boolean"}),
])
def test_unknown_and_documented_rejected_write_responses_are_sanitized_and_locked(
        tmp_path, body, expected_status, expected_code, safe_keys, safe_types):
    sm = FakeSpritmonitorWithResponse(body, fuelings=[
        {"id": 8, "date": "30.04.2026", "odometer": 49900},
    ])
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]

    message = "rejected the entry" if expected_status == "rejected" else "outcome is uncertain"
    with pytest.raises(SyncError, match=message):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)

    journal = store.write_status(item["candidate_id"])
    assert journal["status"] == expected_status
    diagnostic = journal["diagnostic"]
    assert diagnostic["code"] == expected_code
    assert diagnostic["http_status"] is None
    assert diagnostic["response_type"] == ("array" if isinstance(body, list) else "object")
    assert diagnostic["response_keys"] == safe_keys
    assert diagnostic["response_value_types"] == safe_types
    safe_json = json.dumps(diagnostic)
    for secret in ("sensitive", "private note", "remote-id", "secret-token", "https://secret",
                   "dynamic_private_field", "must not expose", "private message"):
        assert secret not in safe_json
    assert sm.writes and len(sm.writes) == 1

    with pytest.raises(UnsafeWrite, match="already been attempted"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert len(sm.writes) == 1


def test_timeout_diagnostic_is_safe_and_preview_never_exposes_old_raw_journal_detail(tmp_path):
    sm = FakeSpritmonitorWithResponse(
        TimeoutError("https://sensitive.invalid/?note=private&token=secret"),
        fuelings=[{"id": 8, "date": "30.04.2026", "odometer": 49900}],
    )
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]
    with pytest.raises(SyncError, match="outcome is uncertain"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    journal = store.write_status(item["candidate_id"])
    assert journal["diagnostic"]["code"] == "transport_timeout"
    assert journal["diagnostic"]["http_status"] is None
    assert "sensitive.invalid" not in json.dumps(journal)
    assert "private" not in json.dumps(journal)
    assert "secret" not in json.dumps(journal)

    # Simulate a legacy raw journal row. Preview hides its old detail without rewriting it.
    raw_legacy_detail = "old URL=https://legacy.invalid/?note=legacy-private token=legacy-secret"
    store.finish_write(item["candidate_id"], "unknown", raw_legacy_detail)
    preview_item = sync.preview()["items"][0]
    assert preview_item["write_status"]["diagnostic"]["code"] == "legacy_unknown"
    assert "detail" not in preview_item["write_status"]
    assert raw_legacy_detail not in json.dumps(preview_item)
    with store._connect() as db:
        saved = db.execute("SELECT detail FROM writes WHERE candidate_id=?", (item["candidate_id"],)).fetchone()[0]
    assert saved == raw_legacy_detail


def test_http_error_diagnostic_is_persisted_safely_and_timeout_exception_text_is_discarded(tmp_path):
    http_diagnostic = {
        "code": "http_error", "http_status": 503, "response_type": None,
        "response_keys": ["errors"], "response_value_types": {"errors": "integer"},
    }
    sm = FakeSpritmonitorWithResponse(
        SpritmonitorWriteOutcome("unknown", http_diagnostic),
        fuelings=[{"id": 8, "date": "30.04.2026", "odometer": 49900}],
    )
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]
    with pytest.raises(SyncError, match="outcome is uncertain"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert store.write_status(item["candidate_id"])["diagnostic"] == http_diagnostic
    assert len(sm.writes) == 1

    timeout_session = RecordingSession(
        lambda _url, _kwargs: (_ for _ in ()).throw(
            TimeoutError("https://sensitive.invalid/?note=private&token=secret")
        ),
    )
    timeout_api = SpritmonitorApi(
        "https://spritmonitor", 7, "token", "app", timeout_session,
    )
    with pytest.raises(SpritmonitorWriteOutcome) as timeout:
        timeout_api.add_fueling({
            "tank_id": 2, "date": "25.01.2019", "type": "notfull", "odometer": 100100,
            "trip": 100, "quantity": 12.5, "quantityunitid": 5, "fuelsortid": 19,
            "attributes": "wintertires", "price": "2.50", "pricetype": 0, "currencyid": 0,
        })
    assert timeout.value.journal_status == "unknown"
    assert timeout.value.diagnostic["code"] == "transport_timeout"
    assert "sensitive.invalid" not in str(timeout.value)
    assert "private" not in json.dumps(timeout.value.diagnostic)


def test_spritmonitor_http_write_errors_are_unknown_with_sanitized_schema_metadata():
    secret_payload = {
        "errors": 0, "errormessages": {"note": "private note"}, "id": "remote-id",
        "url": "https://sensitive.invalid/secret", "token": "sensitive-token",
    }
    session = RecordingSession(lambda _url, _kwargs: secret_payload, status_code=503)
    client = SpritmonitorApi("https://spritmonitor", 7, "secret", "app", session)

    with pytest.raises(SpritmonitorWriteOutcome) as failure:
        client.add_fueling({
            "tank_id": 2, "date": "25.01.2019", "type": "notfull", "odometer": 100100,
            "trip": 100, "quantity": 12.5, "quantityunitid": 5, "fuelsortid": 19,
            "attributes": "wintertires", "price": "2.50", "pricetype": 0, "currencyid": 0,
        })

    diagnostic = failure.value.diagnostic
    assert failure.value.journal_status == "unknown"
    assert diagnostic == {
        "code": "http_error", "http_status": 503, "response_type": "object",
        "response_keys": ["errormessages", "errors", "id"],
        "response_value_types": {"errors": "integer", "errormessages": "object", "id": "string"},
    }
    assert "sensitive.invalid" not in str(failure.value)
    assert "private note" not in json.dumps(diagnostic)
    assert "remote-id" not in json.dumps(diagnostic)
    assert session.calls[0][1]["allow_redirects"] is False


@pytest.mark.parametrize(("soc", "expected_type"), [
    (100, "full"), (99, "notfull"), (0, "notfull"),
    (None, "notfull"), ("invalid", "notfull"),
])
def test_preview_fueling_type_matches_normal_write_payload(tmp_path, soc, expected_type):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    row["battery_details"] = {"end_battery_level": soc}
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([row]), sm)

    item = sync.preview()["items"][0]
    assert item["fueling_type"] == expected_type
    sync.write(item["candidate_id"], item["write_fingerprint"], True)

    assert sm.writes[0]["type"] == item["fueling_type"] == expected_type


def test_manual_values_keep_soc_and_fueling_type_from_preview_and_fingerprint_binds_payload(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    first = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    second = charge(2, "2026-05-01T12:00:00+02:00", 50000, 11)
    first["battery_details"] = {"end_battery_level": 40}
    second["battery_details"] = {"end_battery_level": 100}
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([first, second]), sm)

    item = sync.preview()["items"][0]
    assert item["manual_review_eligible"] is True
    assert item["fueling_type"] == "full"
    fingerprint = item["write_fingerprint"]
    second["battery_details"]["end_battery_level"] = 99
    changed = sync.preview()["items"][0]
    assert changed["fueling_type"] == "notfull"
    assert changed["write_fingerprint"] != fingerprint

    sync.write(changed["candidate_id"], changed["write_fingerprint"], True, {
        "quantity_kwh": 123.45, "price": 6.78, "confirmed": True,
    })
    sent = sm.writes[0]
    assert sent["type"] == changed["fueling_type"] == "notfull"
    assert sent["percent"] == 99
    assert sent["quantity"] == "123.45"
    assert sent["price"] == "6.78"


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


def test_measurement_source_loads_from_environment_and_defaults_empty(monkeypatch):
    monkeypatch.delenv("MEASUREMENT_SOURCE", raising=False)
    assert Settings.from_env().measurement_source == ""
    monkeypatch.setenv("MEASUREMENT_SOURCE", "vehicle")
    assert Settings.from_env().measurement_source == "vehicle"


def test_charge_location_flag_defaults_false_and_loads_explicit_true(monkeypatch):
    monkeypatch.delenv("INCLUDE_CHARGE_LOCATION", raising=False)
    assert Settings.from_env().include_charge_location is False
    monkeypatch.setenv("INCLUDE_CHARGE_LOCATION", "true")
    assert Settings.from_env().include_charge_location is True


def test_charge_position_settings_default_off_and_load_local_exclusions(monkeypatch):
    monkeypatch.delenv("INCLUDE_CHARGE_POSITION", raising=False)
    monkeypatch.delenv("GPS_EXCLUDED_LOCATION_NAMES", raising=False)
    cfg = Settings.from_env()
    assert cfg.include_charge_position is False
    assert cfg.gps_excluded_location_names == ""
    monkeypatch.setenv("INCLUDE_CHARGE_POSITION", "true")
    monkeypatch.setenv("GPS_EXCLUDED_LOCATION_NAMES", "Private Base,Family Place")
    cfg = Settings.from_env()
    assert cfg.include_charge_position is True
    assert cfg.gps_excluded_location_names == "Private Base,Family Place"


def test_session_id_note_setting_defaults_off_and_loads_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("INCLUDE_SESSION_IDS_IN_NOTE", raising=False)
    assert Settings.from_env().include_session_ids_in_note is False
    monkeypatch.setenv("INCLUDE_SESSION_IDS_IN_NOTE", "true")
    assert Settings.from_env().include_session_ids_in_note is True
    monkeypatch.setenv("INCLUDE_SESSION_IDS_IN_NOTE", "")
    with pytest.raises(SyncError, match="INCLUDE_SESSION_IDS_IN_NOTE"):
        Settings.from_env()


@pytest.mark.parametrize("value", ["yes", "1", "on", "sometimes"])
def test_session_id_note_flag_rejects_non_boolean_environment_values(monkeypatch, value):
    monkeypatch.setenv("INCLUDE_SESSION_IDS_IN_NOTE", value)
    with pytest.raises(SyncError, match="INCLUDE_SESSION_IDS_IN_NOTE"):
        Settings.from_env()


@pytest.mark.parametrize("value", ["yes", "1", "on", "sometimes"])
def test_charge_location_flag_rejects_non_boolean_environment_values(monkeypatch, value):
    monkeypatch.setenv("INCLUDE_CHARGE_LOCATION", value)
    with pytest.raises(SyncError, match="INCLUDE_CHARGE_LOCATION"):
        Settings.from_env()


@pytest.mark.parametrize("value", ["yes", "1", "on", "sometimes"])
def test_charge_position_flag_rejects_non_boolean_environment_values(monkeypatch, value):
    monkeypatch.setenv("INCLUDE_CHARGE_POSITION", value)
    with pytest.raises(SyncError, match="INCLUDE_CHARGE_POSITION"):
        Settings.from_env()


def test_gps_exclusion_configuration_rejects_empty_members_without_echoing_names(tmp_path):
    cfg = replace(settings(tmp_path), gps_excluded_location_names="Private Base,,Other Place")
    with pytest.raises(SyncError, match="empty geofence name") as error:
        cfg.validate_read()
    assert "Private Base" not in str(error.value)


@pytest.mark.parametrize("measurement_source", ["wallbox", "source_vehicle", "vehicle,wallbox", "unknown"])
def test_invalid_measurement_source_fails_closed(tmp_path, measurement_source):
    cfg = replace(settings(tmp_path), measurement_source=measurement_source)
    with pytest.raises(SyncError, match="MEASUREMENT_SOURCE"):
        cfg.validate_read()


@pytest.mark.parametrize(("charge_type", "measurement_source", "expected"), [
    ("ac", "", "ac"), ("dc", "", "dc"), (None, "", None),
    ("ac", "vehicle", "ac,source_vehicle"),
    ("dc", "vehicle", "dc,source_vehicle"),
    (None, "vehicle", "source_vehicle"),
])
def test_measurement_source_charge_info_combinations_are_deduplicated_and_not_attributes(
        tmp_path, charge_type, measurement_source, expected):
    cfg = replace(settings(tmp_path), measurement_source=measurement_source)
    candidate = {
        "date": "2026-05-01", "odometer_km": 50000, "trip_km": 100,
        "attributes": ["wintertires", "trailer"], "quantity_kwh": 12.5, "price_exact": "4.25",
        "end_percent": None, "charge_type": charge_type,
        "measurement_source": measurement_source or None,
    }

    values = _write_values(candidate, cfg)

    if expected is None:
        assert "charge_info" not in values
    else:
        assert values["charge_info"] == expected
    assert values["attributes"] == "wintertires,trailer"
    assert "source_wallbox" not in values


def test_measurement_source_preview_payload_warning_and_stale_configuration(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    item = sync.preview()["items"][0]
    assert item["measurement_source"] is None
    sync.settings = replace(cfg, measurement_source="vehicle")
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes == []

    vehicle_sync = Synchronizer(replace(cfg, measurement_source="vehicle"), store, tm, sm)
    preview = vehicle_sync.preview()
    item = preview["items"][0]
    assert item["measurement_source"] == "vehicle"
    assert any("may include charging losses" in warning and "excluding losses" in warning
               for warning in preview["warnings"])
    vehicle_sync.write(item["candidate_id"], item["write_fingerprint"], True)
    sent = sm.writes[0]
    assert sent["charge_info"] == "source_vehicle"
    assert "source_vehicle" not in sent["attributes"]
    assert "source_wallbox" not in sent


def test_manual_vehicle_energy_never_claims_source_vehicle_but_normal_write_keeps_opt_in(tmp_path):
    cfg = replace(settings(tmp_path), measurement_source="vehicle", include_charge_position=True,
                  gps_excluded_location_names="Private Base")
    normal_store = StateStore(str(tmp_path / "normal.sqlite3"))
    normal_store.set_tire(date(2026, 1, 1), "wintertires")
    normal_store.set_trailer_day(date(2026, 5, 1), False)
    normal_tm = FakeTeslaMateWithDetails(
        [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)],
        {"1": charge_detail(1, samples=[(False, 11)])},
    )
    normal_tm.rows[0].update(address="Work Geofence", latitude=51.2, longitude=4.2)
    normal_sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    normal_sync = Synchronizer(cfg, normal_store, normal_tm, normal_sm)
    normal_item = normal_sync.preview()["items"][0]
    normal_sync.write(normal_item["candidate_id"], normal_item["write_fingerprint"], True,
                      include_position=True)
    assert normal_sm.writes[0]["charge_info"] == "ac,source_vehicle"
    assert normal_sm.writes[0]["position"] == "51.2,4.2"

    manual_store = StateStore(str(tmp_path / "manual.sqlite3"))
    manual_store.set_tire(date(2026, 1, 1), "wintertires")
    manual_store.set_trailer_day(date(2026, 5, 1), False)
    rows = [
        charge(2, "2026-05-01T09:00:00+02:00", 50000, 10),
        charge(3, "2026-05-01T12:00:00+02:00", 50000, 11),
    ]
    for row in rows:
        row.update(address="Work Geofence", latitude=51.2, longitude=4.2)
    manual_tm = FakeTeslaMateWithDetails(rows, {
        "2": charge_detail(2, samples=[(False, 11)]),
        "3": charge_detail(3, samples=[(False, 11)]),
    })
    manual_sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    manual_sync = Synchronizer(cfg, manual_store, manual_tm, manual_sm)
    manual_item = manual_sync.preview()["items"][0]
    assert manual_item["measurement_source"] == "vehicle"
    assert manual_item["manual_measurement_source"] is None
    assert manual_item["position"] == "51.2,4.2"
    original_fingerprint = manual_item["write_fingerprint"]

    manual_sync.settings = replace(cfg, measurement_source="")
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        manual_sync.write(manual_item["candidate_id"], original_fingerprint, True, {
            "quantity_kwh": 20, "price": 5, "confirmed": True,
        }, include_position=True)
    assert manual_sm.writes == []

    manual_sync.settings = cfg
    manual_item = manual_sync.preview()["items"][0]
    manual_sync.write(manual_item["candidate_id"], manual_item["write_fingerprint"], True, {
        "quantity_kwh": 20, "price": 5, "confirmed": True,
    }, include_position=True)
    assert manual_sm.writes[0]["charge_info"] == "ac"
    assert "source_vehicle" not in manual_sm.writes[0]["charge_info"]
    assert manual_sm.writes[0]["position"] == "51.2,4.2"


def test_charge_location_is_private_by_default_and_sent_only_when_opted_in(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    row.update(address="Residence Geofence", latitude=51.0, longitude=4.0,
               stationname="Private Charger", country="Private Country")
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    default_sync = Synchronizer(cfg, store, FakeTeslaMate([row]), sm)
    default_preview = default_sync.preview()
    default_item = default_preview["items"][0]
    assert default_preview["include_charge_location"] is False
    assert default_item["location"] is None
    assert "false" in default_item["location_reason"]
    default_sync.write(default_item["candidate_id"], default_item["write_fingerprint"], True)
    assert "location" not in sm.writes[0]

    opted_cfg = replace(cfg, include_charge_location=True)
    opted_store = StateStore(str(tmp_path / "opted.sqlite3"))
    opted_store.set_tire(date(2026, 1, 1), "wintertires")
    opted_store.set_trailer_day(date(2026, 5, 1), False)
    opted_sync = Synchronizer(opted_cfg, opted_store, FakeTeslaMate([row]), sm)
    opted_preview = opted_sync.preview()
    opted_item = opted_preview["items"][0]
    assert opted_item["location"] == "Residence Geofence"
    assert "unchanged first TeslaMateApi address" in opted_item["location_reason"]
    assert any("addresses may identify private locations" in warning for warning in opted_preview["warnings"])
    opted_sync.write(opted_item["candidate_id"], opted_item["write_fingerprint"], True)
    sent = sm.writes[1]
    assert sent["location"] == "Residence Geofence"
    assert "position" not in sent and "stationname" not in sent and "country" not in sent
    assert "Private Charger" not in sent["note"] and "Private Country" not in sent["note"]


@pytest.mark.parametrize(("addresses", "expected_reason"), [
    (["Residence Geofence", "Work Geofence"], "addresses differ"),
    (["Residence Geofence", None], "every session"),
    (["Residence Geofence", "  "], "every session"),
])
def test_charge_location_omitted_for_mixed_or_missing_group_addresses(tmp_path, addresses, expected_reason):
    cfg = replace(settings(tmp_path), include_charge_location=True)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    rows = [
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
        charge(2, "2026-05-01T12:00:00+02:00", 50000, 11),
    ]
    rows[0]["address"], rows[1]["address"] = addresses
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMate(rows), sm).preview()["items"][0]

    assert item["location"] is None
    assert expected_reason in item["location_reason"]


def test_charge_location_group_normalizes_for_comparison_preserves_original_and_works_for_manual_write(tmp_path):
    cfg = replace(settings(tmp_path), include_charge_location=True)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    first = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    second = charge(2, "2026-05-01T12:00:00+02:00", 50000, 11)
    first["address"], second["address"] = "Private Depot", " private   depot "
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([second, first]), sm)

    item = sync.preview()["items"][0]
    assert item["manual_review_eligible"] is True
    assert item["location"] == "Private Depot"
    sync.write(item["candidate_id"], item["write_fingerprint"], True, {
        "quantity_kwh": 21, "price": 10, "confirmed": True,
    })
    sent = sm.writes[0]
    assert sent["location"] == "Private Depot"
    assert sent["note"] == item["manual_note"]
    assert "Private Depot" not in sent["attributes"]


def test_charge_location_source_and_opt_in_are_fingerprint_bound(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    row["address"] = "Residence Geofence"
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([row]), sm)
    item = sync.preview()["items"][0]

    sync.settings = replace(cfg, include_charge_location=True)
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert sm.writes == []


def test_gps_position_reads_official_flat_charge_coordinates_and_is_independent_of_text_location(tmp_path):
    cfg = replace(settings(tmp_path), include_charge_position=True,
                  gps_excluded_location_names="Private Base", include_charge_location=False)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    row.update(address="Work Geofence", latitude=51.234, longitude=4.567,
               stationname="Sensitive Station", country="Sensitive Country", note="Sensitive Note")
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([row]), sm)

    preview = sync.preview()
    item = preview["items"][0]
    assert item["position"] == "51.234,4.567"
    assert item["position_context"] == "Work Geofence"
    assert item["position_context"] == "Work Geofence"
    assert item["location"] is None
    assert preview["include_charge_position"] is True
    assert any("not an absolute home-location guarantee" in warning for warning in preview["warnings"])
    assert "position" not in item["sessions"][0]
    assert "Sensitive Station" not in item["position_reason"]
    assert "Sensitive Country" not in item["position_reason"]
    assert "Sensitive Note" not in item["proposed_note"]
    assert all("Sensitive" not in warning for warning in preview["warnings"])

    with pytest.raises(UnsafeWrite, match="explicit boolean"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True, include_position=1)
    default_write = sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert default_write["include_position"] is False
    sent = sm.writes[0]
    assert "position" not in sent
    assert "position_context" not in sent
    assert "location" not in sent
    assert sent["note"] == item["proposed_note"]
    assert "stationname" not in sent and "country" not in sent

    explicit_store = StateStore(str(tmp_path / "explicit-position.sqlite3"))
    explicit_store.set_tire(date(2026, 1, 1), "wintertires")
    explicit_store.set_trailer_day(date(2026, 5, 1), False)
    explicit_sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    explicit_sync = Synchronizer(cfg, explicit_store, FakeTeslaMate([row]), explicit_sm)
    explicit_item = explicit_sync.preview()["items"][0]
    explicit_result = explicit_sync.write(
        explicit_item["candidate_id"], explicit_item["write_fingerprint"], True,
        include_position=True,
    )
    assert explicit_result["include_position"] is True
    assert explicit_sm.writes[0]["position"] == "51.234,4.567"
    assert "position_context" not in explicit_sm.writes[0]
    assert "Work Geofence" not in explicit_sm.writes[0]["note"]
    assert "Work Geofence" not in explicit_sm.writes[0]["note"]

    # Text-location sharing is a separate opt-in; it does not switch GPS on.
    text_cfg = replace(settings(tmp_path), include_charge_location=True, include_charge_position=False)
    text_store = StateStore(str(tmp_path / "text.sqlite3"))
    text_store.set_tire(date(2026, 1, 1), "wintertires")
    text_store.set_trailer_day(date(2026, 5, 1), False)
    text_sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    text_sync = Synchronizer(text_cfg, text_store, FakeTeslaMate([row]), text_sm)
    text_item = text_sync.preview()["items"][0]
    assert text_item["location"] == "Work Geofence"
    assert text_item["position"] is None
    with pytest.raises(UnsafeWrite, match="disabled for this installation"):
        text_sync.write(text_item["candidate_id"], text_item["write_fingerprint"], True,
                        include_position=True)
    assert text_sm.writes == []
    text_sync.write(text_item["candidate_id"], text_item["write_fingerprint"], True)
    assert text_sm.writes[0]["location"] == "Work Geofence"
    assert "position" not in text_sm.writes[0]


def test_gps_exclusion_is_normalized_privately_and_empty_list_fails_closed(tmp_path):
    cfg = replace(settings(tmp_path), include_charge_position=True,
                  gps_excluded_location_names="PRIVATE   BASE")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    row.update(address=" private base ", latitude=51.2, longitude=4.2)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    item = Synchronizer(cfg, store, FakeTeslaMate([row]), sm).preview()["items"][0]
    assert item["position"] is None
    assert item["position_context"] is None
    assert "locally excluded" in item["position_reason"]
    assert "private base" not in item["position_reason"].casefold()
    assert "51.2" not in item["position_reason"]
    with pytest.raises(UnsafeWrite, match="no validated, privacy-checked GPS position"):
        Synchronizer(cfg, store, FakeTeslaMate([row]), sm).write(
            item["candidate_id"], item["write_fingerprint"], True, include_position=True,
        )
    assert sm.writes == []

    empty_cfg = replace(cfg, gps_excluded_location_names="", include_charge_location=True)
    empty_store = StateStore(str(tmp_path / "empty-exclusions.sqlite3"))
    empty_store.set_tire(date(2026, 1, 1), "wintertires")
    empty_store.set_trailer_day(date(2026, 5, 1), False)
    empty_sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    empty_sync = Synchronizer(empty_cfg, empty_store, FakeTeslaMate([row]), empty_sm)
    preview = empty_sync.preview()
    candidate = preview["items"][0]
    assert candidate["position"] is None
    assert candidate["position_context"] is None
    assert "GPS_EXCLUDED_LOCATION_NAMES" in candidate["position_reason"]
    assert any("No coordinates are proposed" in warning for warning in preview["warnings"])
    with pytest.raises(UnsafeWrite, match="requires GPS_EXCLUDED_LOCATION_NAMES"):
        empty_sync.write(candidate["candidate_id"], candidate["write_fingerprint"], True,
                         include_position=True)
    assert empty_sm.writes == []
    empty_sync.write(candidate["candidate_id"], candidate["write_fingerprint"], True)
    assert "position" not in empty_sm.writes[0]
    assert empty_sm.writes[0]["location"] == " private base "


@pytest.mark.parametrize(("address", "coordinates", "reason"), [
    (None, {"latitude": 51.2, "longitude": 4.2}, "known, non-empty"),
    ("", {"latitude": 51.2, "longitude": 4.2}, "known, non-empty"),
    ("Work Geofence", None, "complete valid coordinates are unavailable"),
    ("Work Geofence", {"latitude": 91, "longitude": 4.2}, "complete valid coordinates are unavailable"),
    ("Work Geofence", {"latitude": 51.2, "longitude": 181}, "complete valid coordinates are unavailable"),
    ("Work Geofence", {"latitude": 0, "longitude": 4.2}, "complete valid coordinates are unavailable"),
    ("Work Geofence", {"latitude": 51.2, "longitude": 0.0}, "complete valid coordinates are unavailable"),
    ("Work Geofence", {"latitude": float("nan"), "longitude": 4.2}, "complete valid coordinates are unavailable"),
    ("Work Geofence", {"latitude": float("inf"), "longitude": 4.2}, "complete valid coordinates are unavailable"),
    ("Work Geofence", {"latitude": "51.2", "longitude": 4.2}, "complete valid coordinates are unavailable"),
    ("Work Geofence", {"latitude": True, "longitude": 4.2}, "complete valid coordinates are unavailable"),
])
def test_gps_position_fails_closed_for_missing_or_invalid_name_and_coordinates(
        tmp_path, address, coordinates, reason):
    cfg = replace(settings(tmp_path), include_charge_position=True,
                  gps_excluded_location_names="Private Base")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    coordinates = coordinates or {}
    row.update(address=address, latitude=coordinates.get("latitude"), longitude=coordinates.get("longitude"))
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    item = Synchronizer(cfg, store, FakeTeslaMate([row]), sm).preview()["items"][0]

    assert item["position"] is None
    assert reason in item["position_reason"]


@pytest.mark.parametrize(("addresses", "positions", "reason"), [
    (["Work Geofence", "Elsewhere"],
     [{"latitude": 51.2, "longitude": 4.2}, {"latitude": 51.2, "longitude": 4.2}],
     "names differ"),
    (["Work Geofence", "Work Geofence"],
     [{"latitude": 51.2, "longitude": 4.2}, {"latitude": 51.21, "longitude": 4.2}],
     "complete valid coordinates are unavailable"),
    (["Work Geofence", "Work Geofence"],
     [{"latitude": 51.2, "longitude": 4.2}, None],
     "complete valid coordinates are unavailable"),
])
def test_gps_group_requires_same_geofence_and_exact_coordinates(tmp_path, addresses, positions, reason):
    cfg = replace(settings(tmp_path), include_charge_position=True,
                  gps_excluded_location_names="Private Base")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    rows = [
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
        charge(2, "2026-05-01T12:00:00+02:00", 50000, 10),
    ]
    for row, address, coordinates in zip(rows, addresses, positions):
        coordinates = coordinates or {}
        row.update(address=address, latitude=coordinates.get("latitude"), longitude=coordinates.get("longitude"))
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMate(rows), sm).preview()["items"][0]

    assert item["position"] is None
    assert reason in item["position_reason"]


def test_gps_position_does_not_guess_unsupported_nested_coordinate_shape(tmp_path):
    cfg = replace(settings(tmp_path), include_charge_position=True,
                  gps_excluded_location_names="Private Base")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    row.update(address="Work Geofence", position={"latitude": 51.2, "longitude": 4.2})
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMate([row]), sm).preview()["items"][0]

    assert item["position"] is None
    assert "complete valid coordinates are unavailable" in item["position_reason"]
    assert "position" not in item["sessions"][0]
    with pytest.raises(UnsafeWrite, match="no validated, privacy-checked GPS position"):
        Synchronizer(cfg, store, FakeTeslaMate([row]), sm).write(
            item["candidate_id"], item["write_fingerprint"], True, include_position=True,
        )
    assert sm.writes == []


def test_gps_group_sends_one_identical_coordinate_pair_without_averaging_and_fingerprints_source(tmp_path):
    cfg = replace(settings(tmp_path), include_charge_position=True,
                  gps_excluded_location_names="Private Base")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    first = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    second = charge(2, "2026-05-01T12:00:00+02:00", 50000, 10)
    first.update(address="Work Geofence", latitude=51.2, longitude=4.2)
    second.update(address=" work   geofence ", latitude=51.20, longitude=4.200)
    tm = FakeTeslaMate([second, first])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)

    item = sync.preview()["items"][0]
    assert item["position"] == "51.2,4.2"
    confirmed_fingerprint = item["write_fingerprint"]
    second["longitude"] = 4.21
    changed = sync.preview()["items"][0]
    assert changed["position"] is None
    assert changed["write_fingerprint"] != confirmed_fingerprint
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(item["candidate_id"], confirmed_fingerprint, True, {
            "quantity_kwh": 20, "price": 10, "confirmed": True,
        }, include_position=True)
    assert sm.writes == []


def test_omitted_gps_coordinates_and_detail_envelope_locations_do_not_affect_public_preview_hashes(tmp_path):
    for index, (enabled, excluded_names, address) in enumerate((
        (False, "", "Work Geofence"),
        (True, "Private Base", "Private Base"),
    )):
        cfg = replace(settings(tmp_path), include_charge_position=enabled,
                      gps_excluded_location_names=excluded_names)
        store = StateStore(str(tmp_path / f"privacy-{index}.sqlite3"))
        store.set_tire(date(2026, 1, 1), "wintertires")
        store.set_trailer_day(date(2026, 5, 1), False)
        sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

        previews = []
        for latitude, longitude, detail_address in [
            (51.2, 4.2, "detail-only place alpha"),
            (51.3, 4.3, "detail-only place beta"),
        ]:
            row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
            row.update(address=address, latitude=latitude, longitude=longitude)
            detail = charge_detail(1, samples=[(False, 11, "2026-05-01T09:00:00+02:00")])
            detail["data"]["charge"].update(
                address=detail_address, latitude=latitude, longitude=longitude,
                position={"latitude": latitude, "longitude": longitude},
            )
            detail["data"]["charge"]["charge_details"][0]["address"] = detail_address
            tm = FakeTeslaMateWithDetails([row], {"1": detail})
            previews.append(Synchronizer(cfg, store, tm, sm).preview()["items"][0])

        assert previews[0]["position"] is None
        assert previews[1]["position"] is None
        assert previews[0]["position_context"] is None
        assert previews[1]["position_context"] is None
        assert previews[0]["write_fingerprint"] == previews[1]["write_fingerprint"]
        assert previews[0]["charge_type_input_fingerprint"] == previews[1]["charge_type_input_fingerprint"]
        public_json = json.dumps(previews[0])
        for private_fragment in ("51.2,4.2", "51.3,4.3", "detail-only place alpha", "detail-only place beta"):
            assert private_fragment not in public_json


def test_position_context_change_stales_accepted_position_confirmation(tmp_path):
    cfg = replace(settings(tmp_path), include_charge_position=True,
                  gps_excluded_location_names="Private Base")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    row.update(address="Work Geofence", latitude=51.2, longitude=4.2)
    tm = FakeTeslaMate([row])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    confirmed = sync.preview()["items"][0]
    assert confirmed["position"] == "51.2,4.2"
    assert confirmed["position_context"] == "Work Geofence"

    row["address"] = "Garage Geofence"
    changed = sync.preview()["items"][0]
    assert changed["position"] == confirmed["position"]
    assert changed["position_context"] == "Garage Geofence"
    assert changed["write_fingerprint"] != confirmed["write_fingerprint"]
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(confirmed["candidate_id"], confirmed["write_fingerprint"], True,
                   include_position=True)
    assert sm.writes == []


def test_gps_position_setting_and_exclusion_config_are_fingerprint_bound(tmp_path):
    cfg = replace(settings(tmp_path), include_charge_position=True,
                  gps_excluded_location_names="Private Base")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)
    row.update(address="Work Geofence", latitude=51.2, longitude=4.2)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([row]), sm)
    candidate = sync.preview()["items"][0]

    sync.settings = replace(cfg, gps_excluded_location_names="Another Private Place")
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(candidate["candidate_id"], candidate["write_fingerprint"], True)
    assert sm.writes == []

    current = sync.preview()["items"][0]
    sync.settings = replace(sync.settings, include_charge_position=False)
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(current["candidate_id"], current["write_fingerprint"], True)
    assert sm.writes == []

    sync.settings = replace(cfg, include_charge_location=True)
    current = sync.preview()["items"][0]
    row["address"] = "Work"
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(current["candidate_id"], current["write_fingerprint"], True)
    assert sm.writes == []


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

    def json(self, **kwargs):
        if isinstance(self.payload, RawJson):
            return json.loads(str(self.payload), **kwargs)
        if kwargs:
            return json.loads(json.dumps(self.payload), **kwargs)
        return self.payload


class RawJson(str):
    """JSON wire text fixture for lexical-number precision regression tests."""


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
    assert result.diagnostic == {
        "code": "confirmed_success", "http_status": 200,
        "response_type": "object", "response_keys": ["errors", "id"],
        "response_value_types": {"errors": "integer", "id": "integer"},
    }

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


def test_real_http_200_id_only_write_result_keeps_id_transient_for_readback():
    session = RecordingSession(lambda _url, _kwargs: {"id": "123"}, status_code=200)
    api = SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "token", "app", session)

    result = api.add_fueling({
        "tank_id": 2, "date": "25.01.2019", "type": "notfull", "odometer": 100100,
        "trip": 100, "quantity": 12.5, "quantityunitid": 5, "fuelsortid": 19,
        "price": "2.50", "pricetype": 0, "currencyid": 0,
    })

    assert result.response_id == "123"
    assert result.http_status == 200
    assert result.diagnostic["code"] == "response_missing_errors"
    assert "123" not in json.dumps(result.diagnostic)
    assert "123" not in str(result)
    assert session.calls[0][1]["allow_redirects"] is False


@pytest.mark.parametrize(("wire_quantity", "wire_position", "note_mismatch", "expected_status",
                         "expected_stage", "expected_mismatch_field", "expected_mismatch_fields",
                         "expected_unverified_fields"), [
    ("0.10000000000000001", " 12.3000 , 45.6700 ", False, "unknown",
     "core_field_mismatch", "quantity", [], []),
    ("0.1", " 12.3000 , 45.6700 ", False, "saved_unverified_details",
     None, None, [], ["pricetype"]),
    ("0.1", "12.3001,45.6700", False, "saved_with_mismatched_details",
     "optional_field_mismatch", "position", ["position"], ["pricetype"]),
    ("0.1", "1e1,45.67", False, "saved_unverified_details",
     None, None, [], ["position", "pricetype"]),
    ("0.1", "", False, "saved_unverified_details",
     None, None, [], ["position", "pricetype"]),
    ("0.1", "12.3;45.67", False, "saved_unverified_details",
     None, None, [], ["position", "pricetype"]),
    ("0.1", "91,45.67", False, "saved_unverified_details",
     None, None, [], ["position", "pricetype"]),
    ("0.1", None, False, "saved_unverified_details",
     None, None, [], ["position", "pricetype"]),
    ("0.1", "1e1,45.67", True, "saved_with_mismatched_details",
     "optional_field_mismatch", "note", ["note"], ["position", "pricetype"]),
    ("0.1", "12.3001,45.6700", True, "saved_with_mismatched_details",
     "optional_field_mismatch", "note", ["note", "position"], ["pricetype"]),
])
def test_synchronizer_real_client_preserves_wire_values_and_locks(
        tmp_path, wire_quantity, wire_position, note_mismatch, expected_status, expected_stage,
        expected_mismatch_field, expected_mismatch_fields, expected_unverified_fields):
    cfg = replace(settings(tmp_path), include_charge_position=True,
                  gps_excluded_location_names="Home")
    initial_fuelings = [{"id": 8, "date": "30.04.2026", "odometer": 49900}]
    mutation_params = {}

    class InspectingSpritmonitorApi(SpritmonitorApi):
        def add_fueling(self, values):
            self.values_reference = values
            result = super().add_fueling(values)
            self.values_after_call = values.copy()
            return result

    def recorded_fueling():
        params = mutation_params
        return {
            "id": "123", "tankid": 3, "date": params["date"],
            "odometer": str(params["odometer"]), "trip": str(params["trip"]),
            "quantity": str(params["quantity"]), "type": params["type"],
            "fuelsortid": int(params["fuelsortid"]),
            "quantityunitid": int(params["quantityunitid"]),
            "cost": str(params["price"]), "currencyid": int(params["currencyid"]),
            "attributes": params.get("attributes"), "charging_duration": None,
            "charging_power": None, "location": None,
            "note": "different private note" if note_mismatch else params.get("note"),
            "percent": None, "position": wire_position, "streets": None,
        }

    def respond(url, kwargs):
        if url.endswith("/fuelings.json"):
            current = initial_fuelings + ([recorded_fueling()] if mutation_params else [])
            if kwargs["params"]["offset"] != 0:
                return []
            if mutation_params:
                raw = json.dumps(current)
                needle = '"quantity": "0.1"'
                assert needle in raw
                return RawJson(raw.replace(needle, f'"quantity": {wire_quantity}', 1))
            return current
        if url.endswith("/currencies.json"):
            return [{"id": 0, "name": "EUR"}]
        if url.endswith("/units.json"):
            return {"currency": 0, "volume": 2, "mass": 6, "electricity": 9}
        if url.endswith("/vehicles.json"):
            return [{"id": 2, "tripunit": "km"}]
        if url.endswith("/vehicle/2/tank/3/fueling.json"):
            mutation_params.update(kwargs["params"])
            return {"id": "123"}
        raise AssertionError(f"Unexpected recorded endpoint: {url}")

    session = RecordingSession(respond)
    sm = InspectingSpritmonitorApi(cfg.sm_url, cfg.sm_vehicle_id, "test-bearer", "test-app", session)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(1, "2026-05-01T09:00:00+02:00", 50000, 0.1)
    row.update(address="Public charging location", latitude=12.3, longitude=45.67)
    tm = FakeTeslaMate([row])
    sync = Synchronizer(cfg, store, tm, sm)
    candidate = sync.preview()["items"][0]
    assert candidate["position"] == "12.3,45.67"

    if expected_status == "unknown":
        with pytest.raises(SyncError, match="outcome is uncertain"):
            sync.write(candidate["candidate_id"], candidate["write_fingerprint"], True, include_position=True)
        result = {
            "status": "unknown",
            "diagnostic": store.write_status(candidate["candidate_id"])["diagnostic"],
        }
    else:
        result = sync.write(candidate["candidate_id"], candidate["write_fingerprint"], True,
                            include_position=True)

    assert result["status"] == expected_status
    diagnostic = result["diagnostic"]
    if expected_status == "unknown":
        assert diagnostic["code"] == "readback_unconfirmed"
    else:
        assert diagnostic["code"] == expected_status
    assert diagnostic.get("unverified_fields", []) == expected_unverified_fields
    if expected_stage:
        assert diagnostic["readback_stage"] == expected_stage
    if expected_mismatch_field:
        assert diagnostic["mismatch_field"] == expected_mismatch_field
    if expected_mismatch_fields:
        assert diagnostic["mismatch_fields"] == expected_mismatch_fields
    status = store.write_status(candidate["candidate_id"])
    assert status["status"] == expected_status
    assert status["diagnostic"]["code"] == result["diagnostic"]["code"]
    assert sm.values_reference is not None
    assert sm.values_after_call["tank_id"] == 3
    assert sm.values_reference["tank_id"] == 3
    assert "/vehicle/2/tank/3/fueling.json" in session.calls[
        next(i for i, call in enumerate(session.calls) if call[0].endswith("/fueling.json"))
    ][0]
    mutation_call = next(call for call in session.calls if call[0].endswith("/fueling.json"))
    assert "tank_id" not in mutation_call[1]["params"]  # tank ID is in the path, not a query field
    assert mutation_call[1]["params"]["position"] == "12.3,45.67"
    assert mutation_call[1]["headers"]["Authorization"] == "Bearer test-bearer"
    assert mutation_call[1]["headers"]["APPLICATION-ID"] == "test-app"
    readback = recorded_fueling()
    assert set(readback) == {
        "id", "tankid", "date", "odometer", "trip", "quantity", "type", "fuelsortid",
        "quantityunitid", "cost", "currencyid", "attributes", "charging_duration",
        "charging_power", "location", "note", "percent", "position", "streets",
    }
    assert "charge_info" not in readback
    # FastAPI's normal response encoder can serialize exact Decimal readback values
    # returned by the actual API client through both read-only surfaces.
    assert isinstance(jsonable_encoder(sync.preview()), dict)
    assert isinstance(jsonable_encoder(sync.reconciliation()), dict)
    safe = json.dumps({"response": result, "journal": status})
    assert "123" not in safe
    if isinstance(wire_position, str) and wire_position:
        assert wire_position not in safe
    assert "Public charging location" not in safe
    assert "different private note" not in safe
    calls_before_retry = len(session.calls)
    with pytest.raises(UnsafeWrite, match="already been attempted"):
        sync.write(candidate["candidate_id"], candidate["write_fingerprint"], True, include_position=True)
    assert len(session.calls) == calls_before_retry
    assert sum(call[0].endswith("/fueling.json") for call in session.calls) == 1


def test_http_200_id_only_write_with_invalid_candidate_id_is_unknown_not_readback_candidate():
    session = RecordingSession(lambda _url, _kwargs: {"id": "remote-id"}, status_code=200)
    api = SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "token", "app", session)
    with pytest.raises(SpritmonitorWriteOutcome) as failure:
        api.add_fueling({
            "tank_id": 2, "date": "25.01.2019", "type": "notfull", "odometer": 100100,
            "trip": 100, "quantity": 12.5, "quantityunitid": 5, "fuelsortid": 19,
            "price": "2.50", "pricetype": 0, "currencyid": 0,
        })

    assert failure.value.journal_status == "unknown"
    assert failure.value.diagnostic["code"] == "response_missing_errors"
    assert failure.value.diagnostic["readback_stage"] == "noncanonical_id"
    assert "remote-id" not in json.dumps(failure.value.diagnostic)


@pytest.mark.parametrize("payload", [
    {"id": "123", "success": False},
    {"id": "123", "error": "rejected"},
    {"id": "123", "data": {"stored": False}},
    {"id": "123", "message": "private upstream message"},
])
def test_http_200_id_with_contradictory_or_additional_fields_is_never_readback_candidate(payload):
    session = RecordingSession(lambda _url, _kwargs: payload, status_code=200)
    api = SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "token", "app", session)

    with pytest.raises(SpritmonitorWriteOutcome) as failure:
        api.add_fueling({
            "tank_id": 2, "date": "25.01.2019", "type": "notfull", "odometer": 100100,
            "trip": 100, "quantity": 12.5, "quantityunitid": 5, "fuelsortid": 19,
            "price": "2.50", "pricetype": 0, "currencyid": 0,
        })

    assert failure.value.journal_status == "unknown"
    assert failure.value.diagnostic["code"] == "response_missing_errors"
    safe = json.dumps(failure.value.diagnostic)
    assert "123" not in safe
    assert "rejected" not in safe
    assert "private upstream message" not in safe
    assert len(session.calls) == 1  # mutation response only; no readback was attempted


def test_http_200_id_with_extra_error_fields_is_locked_unknown_in_synchronizer(tmp_path):
    sm = FakeSpritmonitorWithResponse({
        "id": "123", "success": False, "error": "rejected", "data": {"private": "secret"},
    }, fuelings=[{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]

    with pytest.raises(SyncError, match="outcome is uncertain"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)

    journal = store.write_status(item["candidate_id"])
    assert journal["status"] == "unknown"
    assert journal["diagnostic"]["code"] == "response_missing_errors"
    assert "123" not in json.dumps(journal)
    assert "secret" not in json.dumps(journal)
    with pytest.raises(UnsafeWrite, match="already been attempted"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert len(sm.writes) == 1


@pytest.mark.parametrize(("body", "diagnostic_code", "secret"), [
    ({"errors": 0, "success": False, "message": "private rejection"},
     "response_contradictory_success", "private rejection"),
    ({"errors": 0, "error": "rejected: private address"},
     "response_contradictory_error", "private address"),
    ({"errors": 0, "errormessages": {"note": "private note"}},
     "response_contradictory_error", "private note"),
])
def test_errors_zero_with_explicit_contradiction_is_unknown_sanitized_and_locked(
        tmp_path, body, diagnostic_code, secret):
    sm = FakeSpritmonitorWithResponse(body, fuelings=[
        {"id": 8, "date": "30.04.2026", "odometer": 49900},
    ])
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]

    with pytest.raises(SyncError, match="outcome is uncertain"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)

    journal = store.write_status(item["candidate_id"])
    assert journal["status"] == "unknown"
    assert journal["diagnostic"]["code"] == diagnostic_code
    assert secret not in json.dumps(journal)
    assert len(sm.writes) == 1
    with pytest.raises(UnsafeWrite, match="already been attempted"):
        sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert len(sm.writes) == 1


def test_errors_zero_with_only_empty_error_indicators_remains_documented_success(tmp_path):
    sm = FakeSpritmonitorWithResponse({
        "errors": 0, "success": True, "error": None, "errormessages": {},
    }, fuelings=[{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync, store = make_write_sync(tmp_path, sm)
    item = sync.preview()["items"][0]

    result = sync.write(item["candidate_id"], item["write_fingerprint"], True)

    assert result["status"] == "succeeded"
    assert result["diagnostic"]["code"] == "confirmed_success"
    assert store.write_status(item["candidate_id"])["status"] == "succeeded"
    assert len(sm.writes) == 1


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
    with pytest.raises(SyncError, match="outcome is uncertain"):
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


@pytest.mark.parametrize(("samples", "expected"), [
    ([(True, 120), (False, 0), (None, None)], "dc"),
    ([(False, 11), (True, 0), (None, None)], "ac"),
])
def test_charge_type_uses_only_positive_power_samples_and_reports_limitation(tmp_path, samples, expected):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMateWithDetails(
        [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)],
        {"1": charge_detail(1, samples=samples)},
    )

    item = Synchronizer(
        cfg, store, tm, FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}]),
    ).preview()["items"][0]

    assert item["charge_type"] == expected
    assert "inferred from positive-power samples" in item["charge_type_reason"].lower()
    assert "zero-power samples ignored" in item["charge_type_reason"]
    assert "not actual measured proof" in item["charge_type_reason"]
    assert item["charge_type_source_uncertain"] is True
    assert tm.detail_calls == ["1"]


@pytest.mark.parametrize(("samples", "expected_reason"), [
    ([(True, 11), (False, 12), (True, 0)], "inconsistent"),
    ([(True, 0), (False, None)], "no positive charger_power"),
    ([(None, 11), (False, 0)], "null or inconsistent"),
])
def test_charge_type_requires_consistent_boolean_evidence_during_active_samples(
        tmp_path, samples, expected_reason):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMateWithDetails(
        [charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)],
        {"1": charge_detail(1, samples=samples)},
    )

    item = Synchronizer(
        cfg, store, tm, FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}]),
    ).preview()["items"][0]

    assert item["charge_type"] is None
    assert expected_reason in item["charge_type_reason"]


@pytest.mark.parametrize(("second_fast", "expected"), [(True, "dc"), (False, None)])
def test_charge_type_group_requires_every_session_to_agree(tmp_path, second_fast, expected):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    rows = [
        charge(1, "2026-05-01T09:00:00+02:00", 50000, 10),
        charge(2, "2026-05-01T10:00:00+02:00", 50000, 10),
    ]
    tm = FakeTeslaMateWithDetails(rows, {
        "1": charge_detail(1, samples=[(True, 120), (False, 0)]),
        "2": charge_detail(2, samples=[(second_fast, 80), (not second_fast, None)]),
    })

    item = Synchronizer(
        cfg, store, tm, FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}]),
    ).preview()["items"][0]

    assert item["charge_type"] == expected
    if expected is None:
        assert "mixed" in item["charge_type_reason"]
    else:
        assert "all sessions agree" in item["charge_type_reason"]
    assert tm.detail_calls == ["1", "2"]


def test_changed_charge_type_sample_evidence_stales_preview_fingerprint(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    row = charge(809, "2026-05-01T09:00:00+02:00", 50000, 10)
    detail = charge_detail(809, samples=[(True, 120), (False, 0), (None, None)])
    tm = FakeTeslaMateWithDetails([row], {"809": detail})
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    confirmed = sync.preview()["items"][0]
    assert confirmed["charge_type"] == "dc"

    detail["data"]["charge"]["charge_details"][0]["fast_charger_info"]["fast_charger_present"] = False
    changed = sync.preview()["items"][0]
    assert changed["charge_type"] == "ac"
    assert changed["charge_type_input_fingerprint"] != confirmed["charge_type_input_fingerprint"]
    assert changed["write_fingerprint"] != confirmed["write_fingerprint"]
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(confirmed["candidate_id"], confirmed["write_fingerprint"], True)
    assert sm.writes == []


def test_charging_power_uses_highest_observed_sample_and_is_written_once(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    start = "2026-05-01T09:00:00+02:00"
    row = charge(1, start, 50000, 10, end="2026-05-01T09:10:00+02:00")
    row["battery_details"] = {"start_battery_level": 31, "end_battery_level": 57}
    tm = FakeTeslaMateWithDetails([row], {
        "1": power_detail_from_offsets(1, start, [(0, 10), (300, 20), (600, 30)]),
    })
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)

    preview = sync.preview()
    item = preview["items"][0]
    assert item["charging_power_kw"] == 30.0
    assert "highest observed sample" in item["charging_power_reason"].lower()
    assert "true peak or charger rating may differ" in item["charging_power_reason"]
    assert "at least one finite positive" in preview["charging_power_contract"]["quality_policy"]
    assert item["proposed_note"] == (
        "Added by TeslaMate-Spritmonitor Sync | battery 31% → 57% | estimated used energy"
    )
    assert item["manual_note"] == (
        "Added by TeslaMate-Spritmonitor Sync | battery 31% → 57% | energy and price totals confirmed manually"
    )
    assert tm.detail_calls == ["1"]

    sync.write(item["candidate_id"], item["write_fingerprint"], True)

    sent = sm.writes[0]
    assert sent["charging_power"] == 30.0
    assert sent["note"] == item["proposed_note"]
    assert sent["type"] == item["fueling_type"] == "notfull"
    assert "source_wallbox" not in sent and "source_vehicle" not in sent
    assert tm.detail_calls == ["1", "1"]


def test_charging_power_fingerprint_binds_raw_timing_even_if_rounded_payload_is_unchanged(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    start = "2026-05-01T09:00:00+02:00"
    row = charge(1, start, 50000, 10, end="2026-05-01T09:10:00+02:00")
    detail = power_detail_from_offsets(1, start, [(0, 11), (300, 11), (600, 11)])
    tm = FakeTeslaMateWithDetails([row], {"1": detail})
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    confirmed = sync.preview()["items"][0]
    detail["data"]["charge"]["charge_details"][0]["charger_details"]["charger_power"] = 10
    detail["data"]["charge"]["charge_details"][1]["date"] = "2026-05-01T09:04:59+02:00"
    detail["data"]["charge"]["charge_details"][2]["date"] = "2026-05-01T09:09:59+02:00"
    changed = sync.preview()["items"][0]

    assert changed["charging_power_kw"] == confirmed["charging_power_kw"] == 11.0
    assert changed["write_fingerprint"] != confirmed["write_fingerprint"]
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(confirmed["candidate_id"], confirmed["write_fingerprint"], True)
    assert tm.detail_calls == ["1", "1", "1"]
    assert sm.writes == []


@pytest.mark.parametrize(("samples", "expected"), [
    ([(0, 0), (300, 0), (600, 0)], None),
    ([(0, None), (300, None), (600, None)], None),
    ([(0, 0), (300, 12.5), (600, 0)], 12.5),
    ([(0, 4), (300, 12.5), (600, 9)], 12.5),
])
def test_charging_power_is_maximum_positive_sample_and_ignores_missing_zero_samples(tmp_path, samples, expected):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    start = "2026-05-01T09:00:00+02:00"
    row = charge(1, start, 50000, 10, end="2026-05-01T09:10:00+02:00")
    detail = power_detail_from_offsets(1, start, samples)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMateWithDetails([row], {"1": detail}), sm).preview()["items"][0]

    assert item["charging_power_kw"] == expected
    if expected is not None:
        assert "true peak or charger rating may differ" in item["charging_power_reason"]


def test_duplicate_power_sample_timestamps_invalidate_power_proposal(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    start = "2026-05-01T09:00:00+02:00"
    row = charge(1, start, 50000, 10, end="2026-05-01T09:10:00+02:00")
    detail = dated_charge_detail(1, [
        (start, 10), ("2026-05-01T09:05:00+02:00", 12),
        ("2026-05-01T09:05:00+02:00", 15),
    ])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMateWithDetails([row], {"1": detail}), sm).preview()["items"][0]

    assert item["charging_power_kw"] is None
    assert "duplicate sample timestamps" in item["charging_power_reason"]


@pytest.mark.parametrize(("points", "end", "expected_power"), [
    ([(0, 10), (300, 0), (600, 20)], 600, 20.0),
    ([(0, 10), (300, None), (600, 20)], 600, 20.0),
    ([(0, 10), (300, 20), (300, 30)], 600, None),
    ([(0, 10), (301, 20), (600, 30)], 600, 30.0),
    ([(0, 10), (300, 20), (600, 30)], 700, 30.0),
    ([(0, 10), (300, 20), (601, 30)], 600, None),
    ([(301, 10), (450, 20), (600, 30)], 600, 30.0),
    ([(0, 10), (300, 20)], 600, 20.0),
])
def test_charging_power_uses_samples_only_when_timestamps_and_values_are_valid(tmp_path, points, end, expected_power):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    start = "2026-05-01T09:00:00+02:00"
    row = charge(1, start, 50000, 10,
                 end=(datetime.fromisoformat(start) + timedelta(seconds=end)).isoformat())
    tm = FakeTeslaMateWithDetails([row], {
        "1": power_detail_from_offsets(1, start, points),
    })
    item = Synchronizer(cfg, store, tm, FakeSpritmonitor([
        {"id": 8, "date": "30.04.2026", "odometer": 49900},
    ])).preview()["items"][0]

    assert item["charging_power_kw"] == expected_power
    if expected_power is None:
        assert "Unavailable:" in item["charging_power_reason"]


def test_power_estimate_accepts_one_coalesced_non_positive_sample_at_99_1_percent_coverage(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    start = "2026-05-01T09:00:00+02:00"
    row = charge(987, start, 50000, 10, end="2026-05-01T09:05:33+02:00")
    points = [(offset, 0 if index == 0 else 119.6)
              for index, offset in enumerate(range(0, 334, 3))]
    detail = power_detail_from_offsets(987, start, points)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMateWithDetails([row], {"987": detail}), sm).preview()["items"][0]

    assert len(points) == 112
    assert item["charging_power_kw"] == 119.6
    assert "highest observed sample" in item["charging_power_reason"].lower()


def test_charging_power_ignores_one_interior_zero_without_bridging_and_uses_full_session_coverage(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    start = "2026-05-01T09:00:00+02:00"
    row = charge(799, start, 50000, 10, end="2026-05-01T09:05:00+02:00")
    points = [(index, 0 if index == 150 else 119.6) for index in range(301)]
    detail = power_detail_from_offsets(799, start, points)
    # API order may not be chronological; sorting uses original timestamps without filtering rows.
    detail["data"]["charge"]["charge_details"].reverse()
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMateWithDetails([row], {"799": detail}), sm).preview()["items"][0]

    assert item["charging_power_kw"] == 119.6
    assert "true peak or charger rating may differ" in item["charging_power_reason"]


@pytest.mark.parametrize("missing_side", ["early", "late"])
def test_charging_power_coverage_includes_missing_early_and_late_session_intervals(tmp_path, missing_side):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    start = "2026-05-01T09:00:00+02:00"
    row = charge(800, start, 50000, 10, end="2026-05-01T09:05:00+02:00")
    powers = [None, 10, 10, 10] if missing_side == "early" else [10, 10, 10, None]
    points = [(index * 100, power) for index, power in enumerate(powers)]
    detail = power_detail_from_offsets(800, start, points)
    # Put the last sample at the actual session end; each missing edge interval is 100s.
    if missing_side == "late":
        detail["data"]["charge"]["charge_details"][-1]["date"] = "2026-05-01T09:05:00+02:00"
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMateWithDetails([row], {"800": detail}), sm).preview()["items"][0]

    assert item["charging_power_kw"] == 10.0


def test_charging_power_does_not_bridge_holes_and_rejects_long_contiguous_missing_outage(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    start = "2026-05-01T09:00:00+02:00"
    row = charge(801, start, 50000, 10, end="2026-05-01T09:05:00+02:00")
    points = [(0, 10), (100, None), (200, 10), (300, 10)]
    details = power_detail_from_offsets(801, start, points)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    hole_item = Synchronizer(cfg, store, FakeTeslaMateWithDetails([row], {"801": details}), sm).preview()["items"][0]
    assert hole_item["charging_power_kw"] == 10.0

    row_long = charge(802, start, 50000, 10, end="2026-05-01T09:16:40+02:00")
    long_points = [(index * 10, 0 if 20 <= index <= 60 else 10) for index in range(101)]
    long_detail = power_detail_from_offsets(802, start, long_points)
    long_item = Synchronizer(
        cfg, store, FakeTeslaMateWithDetails([row_long], {"802": long_detail}), sm,
    ).preview()["items"][0]
    assert long_item["charging_power_kw"] == 10.0


def test_charging_power_rejects_naive_sample_timestamp_and_rounds_half_up(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    start = "2026-05-01T09:00:00+02:00"
    row = charge(1, start, 50000, 10, end="2026-05-01T09:10:00+02:00")
    naive = dated_charge_detail(1, [
        ("2026-05-01T09:00:00", 10),
        ("2026-05-01T09:05:00+02:00", 10),
        ("2026-05-01T09:10:00+02:00", 10),
    ])
    tm = FakeTeslaMateWithDetails([row], {"1": naive})
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    item = Synchronizer(cfg, store, tm, sm).preview()["items"][0]
    assert item["charging_power_kw"] is None
    assert "timezone-naive" in item["charging_power_reason"]

    tm.details["1"] = power_detail_from_offsets(
        1, start, [(0, 10.05), (300, 10.05), (600, 10.05)],
    )
    rounded = Synchronizer(cfg, store, tm, sm).preview()["items"][0]
    assert rounded["charging_power_kw"] == 10.05


def test_charging_power_uses_actual_elapsed_time_across_dst_transition(tmp_path):
    cfg = replace(settings(tmp_path), timezone="America/New_York")
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 3, 8), False)
    start = "2026-03-08T01:55:00-05:00"
    row = charge(1, start, 50000, 10, end="2026-03-08T03:05:00-04:00")
    detail = dated_charge_detail(1, [
        ("2026-03-08T01:55:00-05:00", 10),
        ("2026-03-08T03:00:00-04:00", 20),
        ("2026-03-08T03:05:00-04:00", 30),
    ])
    sm = FakeSpritmonitor([{"id": 8, "date": "07.03.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMateWithDetails([row], {"1": detail}), sm).preview()["items"][0]

    assert item["charging_power_kw"] == 30.0


def test_charging_power_uses_maximum_observed_sample_across_sessions(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    first_start, second_start = "2026-05-01T09:00:00+02:00", "2026-05-01T12:00:00+02:00"
    rows = [
        charge(1, first_start, 50000, 10, end="2026-05-01T09:10:00+02:00"),
        charge(2, second_start, 50000, 10, end="2026-05-01T12:05:00+02:00"),
    ]
    details = {
        "1": power_detail_from_offsets(1, first_start, [(0, 10), (300, 20), (600, 30)]),
        "2": power_detail_from_offsets(2, second_start, [(0, 30), (150, 30), (300, 30)]),
    }
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])

    item = Synchronizer(cfg, store, FakeTeslaMateWithDetails(rows, details), sm).preview()["items"][0]

    assert item["charging_power_kw"] == 30.0


def test_charging_power_requires_every_session_and_allows_mixed_session_maxima(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "wintertires")
    store.set_trailer_day(date(2026, 5, 1), False)
    first_start, second_start = "2026-05-01T09:00:00+02:00", "2026-05-01T12:00:00+02:00"
    good = charge(1, first_start, 50000, 10, end="2026-05-01T09:10:00+02:00")
    second = charge(2, second_start, 50000, 10, end="2026-05-01T12:10:00+02:00")
    details = {
        "1": power_detail_from_offsets(1, first_start, [(0, 10), (300, 20), (600, 30)]),
        "2": dated_charge_detail(2, [(second_start, 10), ("2026-05-01T12:05:00+02:00", None),
                                     ("2026-05-01T12:10:00+02:00", 30)]),
    }
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    multi = Synchronizer(cfg, store, FakeTeslaMateWithDetails([good, second], details), sm).preview()["items"][0]
    assert multi["charging_power_kw"] == 30.0
    assert multi["status"] == "review_required"

    overlap = charge(2, "2026-05-01T09:05:00+02:00", 50000, 10,
                     end="2026-05-01T09:15:00+02:00")
    overlap_details = {
        "1": power_detail_from_offsets(1, first_start, [(0, 10), (300, 20), (600, 30)]),
        "2": power_detail_from_offsets(2, "2026-05-01T09:05:00+02:00", [(0, 10), (300, 20), (600, 30)]),
    }
    overlap_item = Synchronizer(
        cfg, store, FakeTeslaMateWithDetails([good, overlap], overlap_details), sm,
    ).preview()["items"][0]
    assert overlap_item["charging_power_kw"] == 30.0

    duplicate = charge(1, "2026-05-01T12:00:00+02:00", 50000, 10,
                       end="2026-05-01T12:10:00+02:00")
    duplicate_item = Synchronizer(
        cfg, store, FakeTeslaMateWithDetails([good, duplicate], details), sm,
    ).preview()["items"][0]
    assert duplicate_item["charging_power_kw"] is None
    assert "charge IDs are duplicated" in duplicate_item["charging_power_reason"]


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
    assert item["charging_power_kw"] is None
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
    assert item["charging_power_kw"] is None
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
