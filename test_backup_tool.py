import hashlib
import json
import os
import sqlite3
import stat
from decimal import Decimal

import pytest

from backup_tool import BackupError, SpritmonitorReader, create_backup


def _fixture_records(total=17):
    return [{"id": n, "date": f"2026-01-{(n % 28) + 1:02}", "tankid": n % 2 + 1,
             "fuelsortid": 10, "currencyid": 0,
             "note": "Keep private", "cost": Decimal("12.34567890123456789"),
             "private": n == 3, "nested": {"bearer_token": "secret", "keep": True}}
            for n in range(1, total + 1)]


class FakeResponse:
    def __init__(self, payload, status=200):
        self.status_code = status
        self.payload = payload

    def json(self, **kwargs):
        return self.payload


class FakeSession:
    def __init__(self, *, duplicate=False, changing_head=False, api_error=False,
                 missing_id=False, reported_total=None, config_error=False,
                 config_status=200, config_payload=None, page_cap=None,
                 reference_overrides=None, costnote_records=None, fueling_records=None,
                 vehicle_records=None):
        self.calls = []
        self.records = _fixture_records() if fueling_records is None else fueling_records
        self.costnote_records = [] if costnote_records is None else costnote_records
        self.vehicle_records = vehicle_records
        self.duplicate = duplicate
        self.changing_head = changing_head
        self.api_error = api_error
        self.missing_id = missing_id
        self.reported_total = reported_total
        self.config_error = config_error
        self.config_status = config_status
        self.page_cap = page_cap
        self.reference_overrides = reference_overrides or {}
        self.config_payload = config_payload or {
            "id": 42, "visibility": 6, "manufid": 12, "model": 345,
            "modelname": "Model T", "tripunit": 1, "bcunit": 2,
            "tankvolume": 50.0, "note": "selected config",
        }
        self.head_reads = 0

    def get(self, url, *, params=None, headers=None, timeout=None, allow_redirects=None):
        self.calls.append((url, params, headers, allow_redirects))
        if allow_redirects is not False:
            raise AssertionError("redirects must be disabled")
        if "/fuelings.json" in url or "/costsnotes.json" in url:
            resource = "fuelings" if "/fuelings.json" in url else "costsnotes"
            if self.api_error:
                return FakeResponse({"errors": 1, "message": "sensitive upstream text"})
            offset = params["offset"] if params else 0
            rows = self.records if resource == "fuelings" else self.costnote_records
            if self.duplicate and offset == 15:
                rows = rows[:]
                page = [rows[14]]
            else:
                limit = min(params["limit"], self.page_cap) if params and self.page_cap else (params["limit"] if params else len(rows))
                page = rows[offset:offset + limit] if params else rows
            if self.missing_id and resource == "fuelings" and offset == 0 and page:
                page = [dict(page[0]) | {"id": None}, *page[1:]]
            if self.changing_head and offset == 0:
                self.head_reads += 1
                if self.head_reads > 1:
                    page = [dict(page[0], id=999)] + page[1:]
            if self.reported_total is not None and resource == "fuelings":
                return FakeResponse({"fuelings": page, "total": self.reported_total})
            return FakeResponse(page)
        if url.endswith("/vehicles.json"):
            return FakeResponse(self.vehicle_records if self.vehicle_records is not None else [
                {"id": 42, "name": "My car", "tripunit": "km", "api_token": "not archive",
                 "application_id": "some metadata must not archive",
                 "APPLICATION-ID": "other metadata must not archive"},
                {"id": 77, "name": "UNEXPECTED OTHER VEHICLE", "sign": "OTHER-PLATE"},
            ])
        for reference in ("tanks", "units", "currencies", "fuelsorts"):
            if url.endswith(f"/{reference}.json") and reference in self.reference_overrides:
                return FakeResponse(self.reference_overrides[reference])
        if url.endswith("/tanks.json"):
            return FakeResponse([{"id": 1, "name": "main", "future_setting": {"x": True}}, {"id": 2, "name": "aux"}])
        if url.endswith("/getconfig.json"):
            if self.config_error:
                return FakeResponse({"errors": 1, "message": "secret upstream detail"})
            return FakeResponse(self.config_payload, status=self.config_status)
        if url.endswith("/units.json"):
            return FakeResponse({"currency": 1, "volume": 2, "mass": 5, "electricity": 8,
                                 "future_setting": "preserve"})
        if url.endswith("/currencies.json"):
            return FakeResponse([{"id": 0, "name": "EUR default"}, {"id": 1, "name": "EUR"}])
        if url.endswith("/fuelsorts.json"):
            return FakeResponse([{"id": 10, "name": "electric"}])
        raise AssertionError("unexpected request endpoint")


def _reader(**kwargs):
    session = FakeSession(**kwargs)
    return SpritmonitorReader("https://api.example/v1", 42, "top-secret-bearer",
                              "private-app-id", session), session


def _sqlite(path):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE state(value TEXT)")
        db.execute("INSERT INTO state VALUES ('preserve me')")


def test_backup_bundle_permissions_hashes_and_sqlite_restore(tmp_path):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, session = _reader()
    outdir = tmp_path / "private"
    bundle = create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=outdir)

    assert stat.S_IMODE(outdir.stat().st_mode) == 0o700
    assert stat.S_IMODE(bundle.stat().st_mode) == 0o700
    for path in bundle.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert {p.name for p in bundle.iterdir()} == {"spritmonitor.json", "local-state.sqlite3", "manifest.json"}
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["status"] == "complete"
    assert manifest["counts"] == {"fuelings": 17, "costsnotes": 0}
    for name, details in manifest["files"].items():
        assert hashlib.sha256((bundle / name).read_bytes()).hexdigest() == details["sha256"]
    db = sqlite3.connect(bundle / "local-state.sqlite3")
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert db.execute("SELECT value FROM state").fetchone() == ("preserve me",)
    db.close()

    snapshot = json.loads((bundle / "spritmonitor.json").read_text())
    assert len(snapshot["datasets"]["fuelings"]["records"]) == 17
    assert {r["tankid"] for r in snapshot["datasets"]["fuelings"]["records"]} == {1, 2}
    assert snapshot["datasets"]["reference"]["tanks"][1]["name"] == "aux"
    assert snapshot["datasets"]["reference"]["getconfig"]["model"] == 345
    assert snapshot["datasets"]["reference"]["getconfig"]["visibility"] == 6
    assert snapshot["privacy_filtering_detected"] is True
    assert any("visibility[hidden:odometer]" in value for value in snapshot["privacy_indicators"])
    assert snapshot["privacy_indicators"]
    assert "hidden/unverifiable fields" in snapshot["limitations"][0]
    serialized = (bundle / "spritmonitor.json").read_text()
    assert "top-secret-bearer" not in serialized
    assert "private-app-id" not in serialized
    assert "api_token" not in serialized
    assert "application_id" not in serialized
    assert "APPLICATION-ID" not in serialized
    assert "must not archive" not in serialized
    assert "bearer_token" not in serialized
    assert "UNEXPECTED OTHER VEHICLE" not in serialized
    assert "OTHER-PLATE" not in serialized
    assert "selected config" in serialized
    assert snapshot["datasets"]["reference"]["units"]["future_setting"] == "preserve"
    assert snapshot["datasets"]["reference"]["tanks"][0]["future_setting"] == {"x": True}
    assert '12.34567890123456789' in serialized
    assert all(call[3] is False for call in session.calls)
    assert any(call[0].endswith("/vehicle/42/getconfig.json") for call in session.calls)
    assert all("fueling.json" not in call[0] for call in session.calls)


def test_output_is_unique_and_never_overwrites(tmp_path):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    first = create_backup(reader=_reader()[0], vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    second = create_backup(reader=_reader()[0], vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    assert first != second
    assert first.exists() and second.exists()


@pytest.mark.parametrize("reader_kwargs", [
    {"duplicate": True},
    {"changing_head": True},
    {"api_error": True},
    {"missing_id": True},
    {"reported_total": 18},
])
def test_unreliable_api_fails_and_leaves_incomplete_marker_without_leaking(reader_kwargs, tmp_path):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, _ = _reader(**reader_kwargs)
    with pytest.raises(BackupError) as exc:
        create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    assert "sensitive" not in str(exc.value)
    markers = list((tmp_path / "out").glob("*.incomplete"))
    assert len(markers) == 1
    marker = json.loads((markers[0] / "INCOMPLETE.json").read_text())
    assert marker["status"] == "incomplete"
    assert not (markers[0] / "spritmonitor.json").exists()


def test_failure_after_api_snapshot_leaves_incomplete_and_no_complete_bundle(tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, _ = _reader()
    import backup_tool

    def fail_copy(*args):
        raise OSError("private path details")

    monkeypatch.setattr(backup_tool, "_copy_sqlite_readonly", fail_copy)
    with pytest.raises(BackupError):
        create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    bundle = next((tmp_path / "out").glob("*.incomplete"))
    marker = json.loads((bundle / "INCOMPLETE.json").read_text())
    assert marker["counts"]["fuelings"] == 17
    assert not [p for p in (tmp_path / "out").glob("spritmonitor-vehicle-42-*")
                if p.is_dir() and not p.name.endswith(".incomplete")]


def test_readonly_sqlite_copy_does_not_change_source(tmp_path):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    original = source.read_bytes()
    reader, _ = _reader()
    create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    assert source.read_bytes() == original


def test_pagination_continues_past_short_server_capped_pages_until_empty(tmp_path):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, session = _reader(page_cap=4)
    bundle = create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    snapshot = json.loads((bundle / "spritmonitor.json").read_text())
    assert snapshot["datasets"]["fuelings"]["count"] == 17
    offsets = [call[1]["offset"] for call in session.calls
               if call[1] is not None and call[0].endswith("/fuelings.json")]
    assert offsets == [0, 4, 8, 12, 16, 17, 0]


def test_valid_reference_links_include_zero_currency_and_costnote_currency(tmp_path):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, _ = _reader(costnote_records=[{
        "id": 99, "date": "01.01.2026", "costtype": 2, "currencyid": 1,
        "cost": Decimal("20.50"), "note": "service",
    }])
    bundle = create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    snapshot = json.loads((bundle / "spritmonitor.json").read_text())
    assert snapshot["datasets"]["fuelings"]["records"][0]["currencyid"] == 0
    assert snapshot["datasets"]["costsnotes"]["records"][0]["currencyid"] == 1


@pytest.mark.parametrize("references", [
    {"tanks": []},
    {"currencies": [{"id": 1, "name": "EUR"}]},  # Explicit currencyid=0 must resolve.
    {"fuelsorts": []},
])
def test_missing_tank_currency_or_fuelsort_link_fails_closed(tmp_path, references):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, _ = _reader(reference_overrides=references)
    with pytest.raises(BackupError):
        create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    incomplete = next((tmp_path / "out").glob("*.incomplete"))
    assert json.loads((incomplete / "INCOMPLETE.json").read_text())["status"] == "incomplete"
    assert not (incomplete / "spritmonitor.json").exists()


@pytest.mark.parametrize("field,value,remove", [
    ("tankid", 999, False),
    ("tankid", None, False),
    ("tankid", None, True),
    ("currencyid", 999, False),
    ("fuelsortid", 999, False),
])
def test_unknown_null_or_missing_reference_fails_closed(tmp_path, field, value, remove):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    records = _fixture_records()
    if remove:
        records[0].pop(field)
    else:
        records[0][field] = value
    reader, _ = _reader(fueling_records=records)
    with pytest.raises(BackupError):
        create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    incomplete = next((tmp_path / "out").glob("*.incomplete"))
    marker = (incomplete / "INCOMPLETE.json").read_text()
    assert "invalid_cross_reference" in marker


def test_null_or_missing_optional_currency_and_fuelsort_are_not_inferred(tmp_path):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    records = _fixture_records()
    records[0]["currencyid"] = None
    records[1].pop("currencyid")
    records[2]["fuelsortid"] = None
    records[3].pop("fuelsortid")
    reader, _ = _reader(fueling_records=records)
    bundle = create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    saved = json.loads((bundle / "spritmonitor.json").read_text())["datasets"]["fuelings"]["records"]
    assert saved[0]["currencyid"] is None and "currencyid" not in saved[1]
    assert saved[2]["fuelsortid"] is None and "fuelsortid" not in saved[3]


def test_official_upstream_vehicle_tank_fueling_and_costnote_shapes_validate(tmp_path):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, _ = _reader(
        vehicle_records=[{
            "id": 42, "make": "BMW", "model": "3er", "consumption": Decimal("5.8"),
            "consumptionunit": "l/100km", "tripsum": Decimal("23003.3"), "tripunit": "km",
            "quantitysum": Decimal("5083.9"), "maintank": 1, "maintanktype": 2,
            "sign": "M AB 1234", "picture_ts": 123, "bcconsumptionunit": "l/100km", "country": "D",
        }],
        fueling_records=[{
            "id": 101, "type": "full", "date": "24.01.2026", "odometer": Decimal("100329.0"),
            "trip": Decimal("786.6"), "fuelsortid": 10, "quantity": Decimal("65.98"),
            "quantityunitid": 1, "quantity_converted": Decimal("65.98"), "cost": Decimal("96.32"),
            "currencyid": 0, "cost_converted": Decimal("96.32"), "tankid": 1,
            "position": "48.1,11.5", "note": "original note",
        }],
        costnote_records=[{
            "id": 202, "date": "24.01.2026", "odometer": Decimal("100329.0"), "costtype": 20,
            "cost": Decimal("215.52"), "currencyid": 1, "cost_converted": Decimal("215.52"),
            "note": "maintenance",
        }],
        config_payload={
            "id": 42, "manufid": 12, "model": 345, "modelname": "320d Touring",
            "signcity": "M", "signrest": "AB 1234", "country": "D", "note": "config note",
            "visibility": 6, "type": 1, "constyear": 2015, "power": 190,
            "tankvolume": Decimal("57.0"), "tripunit": 1, "bcunit": 2,
            "transmission": 2, "fuelconfiguration": 2, "catalogmileage": Decimal("4.9"),
        },
        reference_overrides={
            "tanks": [{
                "id": 1, "fuelsorttype": 2, "quantityunittype": 1, "name": "Gasoline",
                "consumption": Decimal("6.45"), "consumptionunit": "l/100km", "consumptionunitid": 2,
                "co2": Decimal("178.34"), "co2tripsum": Decimal("54027.3"),
                "co2quantitysum": Decimal("3023.3"), "costsum": Decimal("7362.98"),
                "costsumunit": "EUR", "costtripsum": Decimal("50274.98"),
                "tripsum": Decimal("54027.3"), "tripsumunit": "km",
                "quantitysum": Decimal("5038.3"), "quantitysumunit": "l",
            }],
            "currencies": [{"id": 0, "name": "EUR"}, {"id": 1, "name": "USD"}],
            "fuelsorts": [{"id": 10, "name": "Diesel"}],
        },
    )
    bundle = create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    snapshot = json.loads((bundle / "spritmonitor.json").read_text())
    assert snapshot["datasets"]["reference"]["tanks"][0]["fuelsorttype"] == 2
    assert snapshot["datasets"]["reference"]["getconfig"]["catalogmileage"] == 4.9
    assert snapshot["datasets"]["fuelings"]["records"][0]["position"] == "48.1,11.5"
    assert snapshot["datasets"]["costsnotes"]["records"][0]["currencyid"] == 1


def test_full_live_shapes_snapshot_and_cli_preserve_original_numeric_strings(tmp_path, monkeypatch, capsys):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    vehicle = {
        "id": 42, "make": "Example", "model": "Model X", "consumption": "",
        "consumptionunit": "kWh/100km", "tripsum": "0.00", "tripunit": "km",
        "quantitysum": "12.50", "maintank": 1, "maintanktype": 5, "picture_ts": 1700000000,
        "bcconsumptionunit": "kWh/100km", "country": "NL", "sign": "EX-123",
    }
    live_config = {
        "id": 42, "manufid": 12, "modelname": "Model X", "model": 345,
        "signcity": "EX", "signrest": "123", "note": "", "country": "NL",
        "visibility": 0, "type": 1, "constyear": 2024, "power": 200,
        "tankvolume": "", "tripunit": 1, "bcunit": 2, "transmission": 2,
        "fuelconfiguration": 2, "catalogmileage": "0.00",
    }
    live_tanks = [
        {"id": 1, "fuelsorttype": 5, "quantityunittype": 3, "name": "Electricity",
         "consumption": "", "consumptionunit": "kWh/100km", "consumptionunitid": 9,
         "co2": "0.00", "co2tripsum": "", "co2quantitysum": "0.00", "costsum": "",
         "costsumunit": "EUR", "costtripsum": "0.00", "tripsum": "", "tripsumunit": "km",
         "quantitysum": "12.50", "quantitysumunit": "kWh", "maxkmpos": ""},
        {"id": 2, "fuelsorttype": 5, "quantityunittype": 3, "name": "Second",
         "consumption": "0.00", "consumptionunit": "kWh/100km", "consumptionunitid": 9,
         "co2": "0.00", "co2tripsum": "0.00", "co2quantitysum": "0.00", "costsum": "0.00",
         "costsumunit": "EUR", "costtripsum": "0.00", "tripsum": "0.00", "tripsumunit": "km",
         "quantitysum": "0.00", "quantitysumunit": "kWh", "maxkmpos": "0.00"},
    ]

    def make_reader():
        return _reader(
            vehicle_records=[vehicle],
            config_payload=live_config,
            reference_overrides={
                "tanks": live_tanks,
                "fuelsorts": [{"id": 10, "type": 5, "name": "Electricity"}],
            },
        )

    reader, _ = make_reader()
    snapshot = reader.snapshot()
    vehicle_copy = snapshot["datasets"]["reference"]["vehicles"][0]
    assert vehicle_copy["consumption"] == "" and vehicle_copy["tripsum"] == "0.00"
    assert snapshot["datasets"]["reference"]["getconfig"]["tankvolume"] == ""
    assert snapshot["datasets"]["reference"]["getconfig"]["catalogmileage"] == "0.00"
    assert snapshot["datasets"]["reference"]["tanks"][0]["consumption"] == ""
    assert snapshot["datasets"]["reference"]["tanks"][0]["maxkmpos"] == ""
    assert snapshot["datasets"]["reference"]["tanks"][1]["maxkmpos"] == "0.00"

    import backup_tool

    cli_session = make_reader()[1]
    monkeypatch.setenv("SPRITMONITOR_BEARER_TOKEN", "test-token")
    monkeypatch.setenv("SPRITMONITOR_APPLICATION_ID", "test-application")
    monkeypatch.setattr(backup_tool.requests, "Session", lambda: cli_session)
    result = backup_tool.main(["--vehicle-id", "42", "--database", str(source),
                               "--output-dir", str(tmp_path / "out"), "--api-url", "https://api.example/v1"])
    assert result == 0
    assert "Backup complete" in capsys.readouterr().out
    bundle = next(path for path in (tmp_path / "out").iterdir() if not path.name.endswith(".incomplete"))
    snapshot = json.loads((bundle / "spritmonitor.json").read_text())
    archived_vehicle = snapshot["datasets"]["reference"]["vehicles"][0]
    assert archived_vehicle["consumption"] == ""
    assert archived_vehicle["tripsum"] == "0.00"
    assert archived_vehicle["quantitysum"] == "12.50"
    assert snapshot["datasets"]["reference"]["getconfig"]["tankvolume"] == ""
    assert snapshot["datasets"]["reference"]["tanks"][0]["consumption"] == ""
    assert snapshot["datasets"]["reference"]["tanks"][0]["maxkmpos"] == ""
    assert snapshot["datasets"]["reference"]["tanks"][1]["maxkmpos"] == "0.00"
    assert snapshot["datasets"]["reference"]["fuelsorts"][0]["type"] == 5


@pytest.mark.parametrize("invalid", ["NaN", "Infinity", "0.00;drop", "1,25", "--1.0", True])
def test_invalid_vehicle_numeric_values_fail_closed(tmp_path, invalid):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, _ = _reader(vehicle_records=[{"id": 42, "consumption": invalid}])
    with pytest.raises(BackupError):
        create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    incomplete = next((tmp_path / "out").glob("*.incomplete"))
    assert json.loads((incomplete / "INCOMPLETE.json").read_text())["status"] == "incomplete"


@pytest.mark.parametrize("invalid", ["NaN", "Infinity", "0.00;drop", "1,25", False])
def test_invalid_tank_numeric_values_fail_closed(tmp_path, invalid):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, _ = _reader(reference_overrides={"tanks": [
        {"id": 1, "consumption": invalid}, {"id": 2, "name": "aux"},
    ]})
    with pytest.raises(BackupError):
        create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    incomplete = next((tmp_path / "out").glob("*.incomplete"))
    assert json.loads((incomplete / "INCOMPLETE.json").read_text())["status"] == "incomplete"


@pytest.mark.parametrize("reference,invalid", [
    ("tanks", None),
    ("tanks", [{"id": 1}, {"id": 1}]),
    ("units", None),
    ("units", {"currency": 1, "volume": 99, "mass": 5, "electricity": 8}),
    ("currencies", None),
    ("currencies", [{"id": 1, "name": "EUR"}, {"id": 1, "name": "duplicate"}]),
    ("fuelsorts", None),
    ("fuelsorts", [{"id": 2}]),
])
def test_malformed_reference_data_fails_closed(reference, invalid, tmp_path):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, _ = _reader(reference_overrides={reference: invalid})
    with pytest.raises(BackupError):
        create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    incomplete = next((tmp_path / "out").glob("*.incomplete"))
    assert json.loads((incomplete / "INCOMPLETE.json").read_text())["status"] == "incomplete"
    assert not (incomplete / "spritmonitor.json").exists()


@pytest.mark.parametrize("echo", ["top-secret-bearer", "private-app-id"])
def test_echoed_configured_credentials_fail_closed_and_never_leak_to_cli(tmp_path, monkeypatch, capsys, echo):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    import backup_tool

    session = FakeSession(config_payload={
        "id": 42, "visibility": 0, "generic_provider_field": f"provider echoed {echo} value",
    })
    monkeypatch.setenv("SPRITMONITOR_BEARER_TOKEN", "top-secret-bearer")
    monkeypatch.setenv("SPRITMONITOR_APPLICATION_ID", "private-app-id")
    monkeypatch.setattr(backup_tool.requests, "Session", lambda: session)
    result = backup_tool.main(["--vehicle-id", "42", "--database", str(source),
                               "--output-dir", str(tmp_path / "out"), "--api-url", "https://api.example/v1"])
    captured = capsys.readouterr()
    assert result == 1
    assert "top-secret-bearer" not in captured.out + captured.err
    assert "private-app-id" not in captured.out + captured.err
    incomplete = next((tmp_path / "out").glob("*.incomplete"))
    marker = (incomplete / "INCOMPLETE.json").read_text()
    assert "configured_credential_echoed" in marker
    assert "top-secret-bearer" not in marker
    assert "private-app-id" not in marker


def test_output_symlink_and_permissive_directory_are_rejected_without_modification(tmp_path):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, _ = _reader()
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    symlink = tmp_path / "linked-output"
    symlink.symlink_to(target, target_is_directory=True)
    with pytest.raises(BackupError):
        create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=symlink)
    assert list(target.iterdir()) == []

    permissive = tmp_path / "permissive"
    permissive.mkdir(mode=0o700)
    permissive.chmod(0o755)
    with pytest.raises(BackupError):
        create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=permissive)
    assert stat.S_IMODE(permissive.stat().st_mode) == 0o755


def test_symlink_in_output_ancestry_is_rejected(tmp_path):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir(mode=0o700)
    alias_parent = tmp_path / "alias-parent"
    alias_parent.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(BackupError):
        create_backup(reader=_reader()[0], vehicle_id=42, database_path=source,
                      output_dir=alias_parent / "backups")
    assert list(real_parent.iterdir()) == []


def test_post_rename_parent_fsync_failure_downgrades_published_bundle(tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    output = tmp_path / "out"
    reader, _ = _reader()
    import backup_tool

    real_fsync_directory = backup_tool._fsync_directory
    failed = False

    def fail_first_parent_fsync(path):
        nonlocal failed
        if path == output and not failed:
            failed = True
            raise OSError("private filesystem diagnostic")
        return real_fsync_directory(path)

    monkeypatch.setattr(backup_tool, "_fsync_directory", fail_first_parent_fsync)
    with pytest.raises(BackupError):
        create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=output)
    assert failed
    assert not [p for p in output.iterdir() if p.is_dir() and not p.name.endswith(".incomplete")]
    incomplete = next(output.glob("*.incomplete"))
    assert json.loads((incomplete / "manifest.json").read_text())["status"] == "incomplete"
    marker = json.loads((incomplete / "INCOMPLETE.json").read_text())
    assert marker["failure_code"] == "atomic_publish_failed"


def test_directory_publish_uses_noreplace_semantics(tmp_path):
    import backup_tool

    source = tmp_path / "stage"
    destination = tmp_path / "existing"
    source.mkdir()
    destination.mkdir()
    (destination / "preserve.txt").write_text("do not overwrite")
    with pytest.raises(BackupError):
        backup_tool._rename_noreplace(source, destination)
    assert (destination / "preserve.txt").read_text() == "do not overwrite"


def test_bundle_directory_is_synced_before_atomic_publish(tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    output = tmp_path / "out"
    reader, _ = _reader()
    import backup_tool

    real_fsync_directory = backup_tool._fsync_directory
    synced = []

    def record_sync(path):
        synced.append(path)
        return real_fsync_directory(path)

    monkeypatch.setattr(backup_tool, "_fsync_directory", record_sync)
    create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=output)
    assert synced[0].name.endswith(".partial")
    assert synced[1] == output


@pytest.mark.parametrize("session_kwargs", [
    {"config_error": True},
    {"config_status": 500},
    {"config_payload": {"id": 42, "visibility": "wrong-shape"}},
    {"config_payload": {"id": 77, "visibility": 0}},
    {"config_payload": {"visibility": 0}},
])
def test_missing_inconsistent_or_failed_getconfig_never_publishes_backup(tmp_path, session_kwargs):
    source = tmp_path / "source.sqlite3"
    _sqlite(source)
    reader, _ = _reader(**session_kwargs)
    with pytest.raises(BackupError):
        create_backup(reader=reader, vehicle_id=42, database_path=source, output_dir=tmp_path / "out")
    marker = next((tmp_path / "out").glob("*.incomplete"))
    assert json.loads((marker / "INCOMPLETE.json").read_text())["status"] == "incomplete"
    assert not (marker / "spritmonitor.json").exists()
    assert not list((tmp_path / "out").glob("spritmonitor-vehicle-42-????????T??????Z-????????????"))
