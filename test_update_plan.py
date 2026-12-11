from decimal import Decimal

import pytest

from update_plan import UpdatePlanError, plan_price_update

DESTINATION = {"api_origin": "https://api.example", "api_base_url": "https://api.example/v1"}


@pytest.fixture
def fueling():
    return {
        "id": 321, "tankid": 7, "date": "15.04.2026", "odometer": Decimal("50123.00"),
        "trip": Decimal("312.5"), "quantity": Decimal("42.125"), "type": "full",
        "fuelsortid": 19, "quantityunitid": 5, "cost": Decimal("25.50"), "currencyid": 0,
        "charge_info": "ac", "attributes": "wintertires", "note": "synthetic",
        "country": "NL", "bc_consumption": Decimal("15.5"), "position": "52.1,4.3",
        "percent": "",
    }


def test_price_only_plan_replays_visible_source_and_exposes_risks(fueling):
    plan = plan_price_update(fuelings=[fueling], vehicle_id=88, fueling_id=321,
                             price="27.125", backup={"bundle": "synthetic-bundle"}, **DESTINATION)
    assert plan["payload"]["price"] == "27.125"
    assert plan["payload"]["pricetype"] == 0
    assert plan["payload"]["currencyid"] == 0
    assert plan["payload"]["charge_info"] == "ac"
    assert plan["payload"]["country"] == "NL"
    assert plan["payload"]["bc_consumption"] == "15.5"
    assert plan["payload"]["position"] == "52.1,4.3"
    assert plan["payload"]["percent"] == ""
    assert "tankid" not in plan["payload"] and "id" not in plan["payload"]
    assert plan["before_after"]["old_price"] == "25.50"
    assert plan["before_after"]["new_price"] == "27.125"
    assert {risk["code"] for risk in plan["risks"]} >= {
        "update_preservation_undocumented", "hidden_fields_not_reconstructible", "pause_external_edits",
    }


@pytest.mark.parametrize("bad_price", ["", "NaN", "Infinity", "-1", "1e3", "1,20", " 2.5", "2.5 ", "01.5"])
def test_invalid_price_strings_rejected(fueling, bad_price):
    with pytest.raises(UpdatePlanError):
        plan_price_update(fuelings=[fueling], vehicle_id=88, fueling_id=321,
                          price=bad_price, backup={"bundle": "synthetic"}, **DESTINATION)


def test_noop_duplicate_missing_or_stale_records_fail(fueling):
    args = dict(fuelings=[fueling], vehicle_id=88, fueling_id=321,
                backup={"bundle": "synthetic"}, **DESTINATION)
    with pytest.raises(UpdatePlanError, match="unchanged"):
        plan_price_update(**args, price="25.50")
    with pytest.raises(UpdatePlanError, match="exactly one"):
        plan_price_update(**{**args, "fuelings": [fueling, fueling]}, price="26")
    with pytest.raises(UpdatePlanError, match="exactly one"):
        plan_price_update(**{**args, "fuelings": []}, price="26")


def test_unknown_fields_are_not_claimed_preserved(fueling):
    fueling["hidden_extension"] = {"private": True}
    plan = plan_price_update(fuelings=[fueling], vehicle_id=88, fueling_id=321,
                             price="26", backup={"bundle": "synthetic"}, **DESTINATION)
    assert "hidden_extension" not in plan["payload"]
    assert any(risk["code"] == "unknown_fields_not_representable" for risk in plan["risks"])


def test_fingerprint_binds_decimal_tokens_differently_from_numeric_strings(fueling):
    backup = {"bundle": "synthetic", "backup_record_fields": sorted(fueling)}
    decimal_plan = plan_price_update(fuelings=[fueling], vehicle_id=88, fueling_id=321,
                                     price="26", backup=backup, **DESTINATION)
    string_record = {**fueling, "odometer": "50123.00", "trip": "312.5",
                     "quantity": "42.125", "cost": "25.50", "bc_consumption": "15.5"}
    string_plan = plan_price_update(fuelings=[string_record], vehicle_id=88, fueling_id=321,
                                    price="26", backup=backup, **DESTINATION)

    assert decimal_plan["payload"] == string_plan["payload"]
    assert decimal_plan["source_snapshot"] == string_plan["source_snapshot"]
    assert decimal_plan["source_list_sha256"] != string_plan["source_list_sha256"]
    assert decimal_plan["fingerprint"] != string_plan["fingerprint"]


def test_canonical_plan_material_survives_unicode_json_roundtrip(fueling):
    import hashlib
    import json

    from update_plan import stable_json_bytes

    fueling["note"] = "synthetic 🚘"
    plan = plan_price_update(fuelings=[fueling], vehicle_id=88, fueling_id=321,
                             price="26", backup={"bundle": "synthetic"}, **DESTINATION)
    persisted = json.loads(json.dumps(plan, ensure_ascii=True))
    canonical_digest = hashlib.sha256(stable_json_bytes(persisted["fingerprint_material"])).hexdigest()
    assert canonical_digest == persisted["fingerprint"]


@pytest.mark.parametrize(("field", "bad_value", "message"), [
    ("percent", None, "explicitly null"),
    ("odometer", Decimal("50123.5"), "fractional odometer"),
    ("attributes", "wintertires,unknown-tag", "unsupported"),
    ("attributes", "customgroup", "unsupported"),
    ("attributes", "wintertires,summertires", "unsupported or ambiguous"),
    ("attributes", "slow,fast", "unsupported or ambiguous"),
    ("date", "31.02.2026", "valid calendar date"),
    ("date", "2026-02-31", "DD.MM.YYYY"),
    ("position", "91,4.3", "coordinate ranges"),
    ("position", "52.1,181", "coordinate ranges"),
    ("fuelsortid", 0, "positive ID"),
    ("currencyid", -1, "non-negative ID"),
    ("quantity", Decimal("-1"), "non-negative range"),
    ("type", "partial", "unsupported"),
])
def test_unrepresentable_null_unknown_token_and_invalid_source_ranges_fail(fueling, field, bad_value, message):
    fueling[field] = bad_value
    with pytest.raises(UpdatePlanError, match=message):
        plan_price_update(fuelings=[fueling], vehicle_id=88, fueling_id=321, price="26",
                          backup={"bundle": "synthetic"}, **DESTINATION)


def test_destination_and_exact_query_wire_image_are_bound_to_plan(fueling):
    first = plan_price_update(fuelings=[fueling], vehicle_id=88, fueling_id=321, price="26",
                              backup={"bundle": "synthetic"}, **DESTINATION)
    other_destination = {"api_origin": "https://other.example", "api_base_url": "https://other.example/v1"}
    second = plan_price_update(fuelings=[fueling], vehicle_id=88, fueling_id=321, price="26",
                               backup={"bundle": "synthetic"}, **other_destination)
    assert first["target"]["api_origin"] == DESTINATION["api_origin"]
    assert first["target"]["api_base_url"] == DESTINATION["api_base_url"]
    assert first["query_parameters"] == [
        {"name": key, "value": str(first["payload"][key])} for key in sorted(first["payload"])
    ]
    assert first["fingerprint"] != second["fingerprint"]


def test_known_attribute_tokens_are_replayed_exactly(fueling):
    attributes = "wintertires,normal,ac,heating"
    fueling["attributes"] = attributes
    plan = plan_price_update(fuelings=[fueling], vehicle_id=88, fueling_id=321, price="26",
                             backup={"bundle": "synthetic"}, **DESTINATION)
    assert plan["payload"]["attributes"] == attributes
    assert plan["query_parameters"][[item["name"] for item in plan["query_parameters"]].index("attributes")]["value"] == attributes
