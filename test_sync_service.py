from datetime import date
import sqlite3
import secrets

import pytest

from sync_service import (Settings, StateStore, SpritmonitorApi, SyncError, Synchronizer,
                          UnsafeWrite, build_preview, make_groups)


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
        sync.write(candidate["candidate_id"], False)

    sm.fail = True
    with pytest.raises(Exception, match="outcome is uncertain"):
        sync.write(candidate["candidate_id"], True)
    assert len(sm.writes) == 1
    assert store.write_status(candidate["candidate_id"])["status"] == "unknown"
    with pytest.raises(UnsafeWrite, match="already been attempted"):
        sync.write(candidate["candidate_id"], True)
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
    result = sync.write(item["candidate_id"], True)
    assert result["status"] == "succeeded"
    sent = sm.writes[0]
    assert sent["quantityunitid"] == 5
    assert sent["quantity"] == 10.0
    assert sent["type"] == "notfull"
    assert "price" not in sent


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
    assert unchecked["trailer"] is None
    assert unchecked["status"] == "review_required"


def test_same_odometer_group_stays_visible_and_reports_growth_after_write(tmp_path):
    cfg, store = settings(tmp_path), StateStore(str(tmp_path / "sync.sqlite3"))
    store.set_tire(date(2026, 1, 1), "allyeartires")
    store.set_trailer_day(date(2026, 5, 1), False)
    tm = FakeTeslaMate([charge(1, "2026-05-01T09:00:00+02:00", 50000, 10)])
    sm = FakeSpritmonitor([{"id": 8, "date": "30.04.2026", "odometer": 49900}])
    sync = Synchronizer(cfg, store, tm, sm)
    original = sync.preview()["items"][0]
    sync.write(original["candidate_id"], True)

    tm.rows.append(charge(2, "2026-05-02T10:00:00+02:00", 50000, 4,
                         end="2026-05-02T11:00:00+02:00"))
    grown = sync.preview()["items"][0]
    assert grown["candidate_id"] == original["candidate_id"]
    assert grown["quantity_kwh"] == 14.0
    assert grown["group_growth"]["new_charge_ids"] == ["2"]
    assert grown["group_growth"]["quantity_delta_kwh"] == 4.0
    assert grown["status"] == "review_required"


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class RecordingSession:
    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(self.responder(url, kwargs))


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

    write_session = RecordingSession(lambda _url, _kwargs: {"errors": 0, "id": 99})
    write_api = SpritmonitorApi("https://api.spritmonitor.de/v1", 7, "not-a-real-token", "not-a-real-app-id", write_session)
    result = write_api.add_fueling({
        "tank_id": 2, "date": "25.01.2019", "type": "notfull", "odometer": 100100,
        "trip": 100, "quantity": 12.5, "quantityunitid": 5, "fuelsortid": 19,
        "attributes": "wintertires,trailer",
    })
    url, kwargs = write_session.calls[0]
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
