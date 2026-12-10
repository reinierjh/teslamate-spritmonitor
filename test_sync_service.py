from datetime import date
import sqlite3
import secrets

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sync_service import (Settings, StateStore, SpritmonitorApi, SyncError, Synchronizer, TeslaMateApi,
                          StrictAllowedHostMiddleware, UnsafeWrite, build_preview, make_groups)


def settings(tmp_path):
    return Settings(
        teslamate_url="http://teslamate", teslamate_car_id=1,
        sm_url="https://spritmonitor", sm_vehicle_id=2, sm_tank_id=3,
        sm_fuelsort_id=19, sm_bearer_token="not-a-real-token", sm_application_id="not-a-real-app-id",
        sync_api_token=secrets.token_urlsafe(32), timezone="UTC",
        database_path=str(tmp_path / "sync.sqlite3"),
    )


def charge(identifier, start, odo, energy, end="2026-05-01T11:00:00+02:00"):
    return {"charge_id": identifier, "start_date": start, "end_date": end,
            "odometer": odo, "charge_energy_added": energy}


def test_groups_same_kilometer_and_sums_kwh(tmp_path):
    rows = [charge(10, "2026-05-01T09:00:00+02:00", 50000.2, 8.125),
            charge(11, "2026-05-01T10:00:00+02:00", 50000.4, 4.375)]
    result = make_groups(rows, "UTC")
    assert len(result) == 1
    assert result[0]["odometer_km"] == 50000
    assert result[0]["quantity_kwh"] == 12.5
    assert result[0]["charge_ids"] == ["10", "11"]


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


class FakeSpritmonitor:
    def __init__(self, fuelings=None, fail=False):
        self._fuelings = fuelings or []
        self.fail = fail
        self.writes = []

    def fuelings(self):
        return self._fuelings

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


def test_preview_never_sends_price_and_add_uses_kwh_fields(tmp_path):
    cfg = settings(tmp_path)
    store = StateStore(cfg.database_path)
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)]), sm)
    item = sync.preview()["items"][0]
    assert item["price"] is None
    result = sync.write(item["candidate_id"], item["write_fingerprint"], True)
    assert result["status"] == "succeeded"
    sent = sm.writes[0]
    assert sent["quantityunitid"] == 5
    assert sent["quantity"] == 10.0
    assert sent["type"] == "notfull"
    assert "price" not in sent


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
    tm.rows[0]["charge_energy_added"] = 11
    changed = sync.preview()["items"][0]
    assert changed["candidate_id"] == confirmed["candidate_id"]
    assert changed["write_fingerprint"] != confirmed["write_fingerprint"]
    with pytest.raises(UnsafeWrite, match="preview content changed"):
        sync.write(confirmed["candidate_id"], confirmed["write_fingerprint"], True)
    assert sm.writes == []
    assert store.write_status(confirmed["candidate_id"]) is None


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

    write_session = RecordingSession(lambda _url, _kwargs: {"errors": 0, "id": 99})
    write_api = SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "not-a-real-token", "not-a-real-app-id", write_session)
    result = write_api.add_fueling({
        "tank_id": 2, "date": "25.01.2019", "type": "notfull", "odometer": 100100,
        "trip": 100, "quantity": 12.5, "quantityunitid": 5, "fuelsortid": 19,
        "attributes": "wintertires,trailer",
    })
    url, kwargs = write_session.calls[0]
    assert kwargs["allow_redirects"] is False
    assert url.endswith("/vehicle/7/tank/2/fueling.json")
    assert kwargs["params"]["quantityunitid"] == 5
    assert kwargs["params"]["attributes"] == "wintertires,trailer"
    assert result["errors"] == 0

    rejected = SpritmonitorApi(
        "https://api.spritmonitor.de/v1", 7, "not-a-real-token", "not-a-real-app-id",
        RecordingSession(lambda _url, _kwargs: {"errors": 1, "errormessages": {"trip": "invalid"}}),
    )
    with pytest.raises(SyncError, match="rejected"):
        rejected.add_fueling({
            "tank_id": 2, "date": "25.01.2019", "type": "notfull", "odometer": 100100,
            "trip": 100, "quantity": 12.5, "quantityunitid": 5, "fuelsortid": 19,
            "attributes": "wintertires",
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
        client.add_fueling({"tank_id": 2, "quantity": 10})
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


def test_existing_trailer_positive_only_state_migrates_as_confirmed_yes(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE trailer_days(day TEXT PRIMARY KEY)")
        db.execute("INSERT INTO trailer_days(day) VALUES ('2026-05-01')")
        db.execute("CREATE TABLE writes(candidate_id TEXT PRIMARY KEY,status TEXT NOT NULL,detail TEXT,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    store = StateStore(str(path))
    assert store.trailer_days() == [{"date": "2026-05-01", "trailer": True}]
    assert store.write_status("absent") is None
