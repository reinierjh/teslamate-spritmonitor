"""Pure planner for one explicitly selected, price-only fueling update."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any


class UpdatePlanError(ValueError):
    pass


class StaleUpdateError(UpdatePlanError):
    pass


_DECIMAL = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z")
_FIELD_MAP = {
    "date": "date", "odometer": "odometer", "trip": "trip", "quantity": "quantity",
    "type": "type", "fuelsortid": "fuelsortid", "quantityunitid": "quantityunitid",
    "cost": "price", "currencyid": "currencyid", "percent": "percent",
    "charge_info": "charge_info", "note": "note", "charging_duration": "charging_duration",
    "charging_power": "charging_power", "attributes": "attributes", "streets": "streets",
    "location": "location", "position": "position", "stationname": "stationname",
    "country": "country", "bc_consumption": "bc_consumption", "bc_quantity": "bc_quantity",
    "bc_speed": "bc_speed",
}
_CORE = {"id", "tankid", "date", "odometer", "trip", "quantity", "type", "fuelsortid",
         "quantityunitid", "cost", "currencyid"}
_NUMERIC_FIELDS = {"odometer", "trip", "quantity", "cost", "percent", "charging_power",
                   "bc_consumption", "bc_quantity", "bc_speed"}
_INTEGER_FIELDS = {"id", "tankid", "fuelsortid", "quantityunitid", "currencyid", "charging_duration"}
_STRING_FIELDS = set(_FIELD_MAP) - _NUMERIC_FIELDS - _INTEGER_FIELDS
_NULLABLE = {"odometer", "trip", "quantity", "percent", "charging_duration", "charging_power",
             "charge_info", "note", "attributes", "streets", "location", "position",
             "stationname", "country", "bc_consumption", "bc_quantity", "bc_speed"}
_INTEGER_TEXT = re.compile(r"[+-]?[0-9]+\Z")
_NUMBER_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
_DATE_FORMAT = re.compile(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}\Z")
_POSITION_FORMAT = re.compile(r"[ \t]*([+-]?[0-9]+(?:\.[0-9]+)?)[ \t]*,[ \t]*([+-]?[0-9]+(?:\.[0-9]+)?)[ \t]*\Z")
_KNOWN_ATTRIBUTES = frozenset({"wintertires", "summertires", "allyeartires", "trailer",
                               "slow", "normal", "fast", "ac", "heating"})
_KNOWN_STREETS = frozenset({"city", "autobahn", "land"})


def _exact_decimal(value: Any, field: str) -> Decimal:
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise UpdatePlanError(f"{field} must be a finite non-negative exact decimal string")
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise UpdatePlanError(f"{field} must be a finite non-negative exact decimal string") from exc
    if not amount.is_finite() or amount < 0:
        raise UpdatePlanError(f"{field} must be a finite non-negative exact decimal string")
    return amount


def _source_wire_value(field: str, value: Any) -> Any:
    if value is None:
        raise UpdatePlanError(f"source field {field} is explicitly null and cannot be safely preserved")
    if field in _INTEGER_FIELDS:
        if value == "" and field in _NULLABLE:
            return ""
        if type(value) is int:
            return value
        if isinstance(value, str) and _INTEGER_TEXT.fullmatch(value):
            return int(value)
        if isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value():
            return int(value)
        raise UpdatePlanError(f"source field {field} is not a representable integer")
    if field in _NUMERIC_FIELDS:
        if value == "" and field in _NULLABLE:
            return ""
        if type(value) is int or isinstance(value, Decimal):
            number = Decimal(value)
        elif isinstance(value, str) and _NUMBER_TEXT.fullmatch(value):
            number = Decimal(value)
        else:
            raise UpdatePlanError(f"source field {field} is not a representable exact number")
        if not number.is_finite():
            raise UpdatePlanError(f"source field {field} is not a finite exact number")
        if number < 0:
            raise UpdatePlanError(f"source field {field} is outside its non-negative range")
        if field == "percent" and number > 100:
            raise UpdatePlanError("source percent is outside the 0..100 range")
        if field == "odometer":
            if number != number.to_integral_value():
                raise UpdatePlanError("fractional odometer cannot be represented by the update API")
            return str(int(number))
        return format(number, "f")
    if field in _STRING_FIELDS:
        if not isinstance(value, str):
            raise UpdatePlanError(f"source field {field} is not a representable string")
        if field == "date":
            if not _DATE_FORMAT.fullmatch(value):
                raise UpdatePlanError("source date must use DD.MM.YYYY")
            try:
                if datetime.strptime(value, "%d.%m.%Y").strftime("%d.%m.%Y") != value:
                    raise ValueError
            except ValueError as exc:
                raise UpdatePlanError("source date is not a valid calendar date") from exc
        if field == "type" and value not in {"full", "notfull"}:
            raise UpdatePlanError("source fueling type is unsupported")
        if field == "attributes" and value:
            tokens = value.split(",")
            if (any(not token or token.strip() != token or token not in _KNOWN_ATTRIBUTES for token in tokens)
                    or len(set(tokens)) != len(tokens)
                    or len(set(tokens) & {"wintertires", "summertires", "allyeartires"}) > 1
                    or len(set(tokens) & {"slow", "normal", "fast"}) > 1):
                raise UpdatePlanError("source attributes contain unsupported or ambiguous tokens")
        if field == "streets" and value:
            tokens = value.split(",")
            if (any(not token or token.strip() != token or token not in _KNOWN_STREETS for token in tokens)
                    or len(set(tokens)) != len(tokens)):
                raise UpdatePlanError("source streets contain unsupported tokens")
        if field == "position" and value:
            match = _POSITION_FORMAT.fullmatch(value)
            if not match:
                raise UpdatePlanError("source position is not a representable latitude,longitude pair")
            try:
                latitude, longitude = Decimal(match.group(1)), Decimal(match.group(2))
            except InvalidOperation as exc:
                raise UpdatePlanError("source position is invalid") from exc
            if (not latitude.is_finite() or not longitude.is_finite()
                    or not Decimal("-90") <= latitude <= Decimal("90")
                    or not Decimal("-180") <= longitude <= Decimal("180")):
                raise UpdatePlanError("source position is outside coordinate ranges")
        return value
    raise UpdatePlanError(f"source field {field} is unsupported")


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_value(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_json_value(child) for child in value]
    if isinstance(value, float):
        raise UpdatePlanError("source snapshot contains an imprecise binary float")
    if value is None or type(value) in (str, int, bool):
        return value
    raise UpdatePlanError("source snapshot contains an unsupported value")


def typed_json_value(value: Any) -> Any:
    """Tag every JSON node so Decimal tokens never collide with numeric strings."""
    if value is None:
        return ["null"]
    if type(value) is bool:
        return ["boolean", value]
    if type(value) is int:
        return ["integer", str(value)]
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise UpdatePlanError("source snapshot contains a non-finite decimal")
        return ["decimal", str(value)]
    if isinstance(value, str):
        return ["string", value]
    if isinstance(value, float):
        raise UpdatePlanError("source snapshot contains an imprecise binary float")
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise UpdatePlanError("source snapshot object keys must be strings")
        return ["object", [[key, typed_json_value(value[key])] for key in sorted(value)]]
    if isinstance(value, list):
        return ["array", [typed_json_value(child) for child in value]]
    raise UpdatePlanError("source snapshot contains an unsupported value")


def stable_json_bytes(value: Any) -> bytes:
    """Canonical JSON shared by planner and persisted-plan verification."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def plan_price_update(*, fuelings: list[dict[str, Any]], vehicle_id: int,
                      fueling_id: int, price: str, backup: dict[str, Any],
                      api_origin: str, api_base_url: str) -> dict[str, Any]:
    """Validate source identity and build a frozen complete transmittable payload."""
    if type(vehicle_id) is not int or vehicle_id <= 0 or type(fueling_id) is not int or fueling_id <= 0:
        raise UpdatePlanError("vehicle_id and fueling_id must be positive integers")
    if (not isinstance(api_origin, str) or not api_origin.startswith("https://")
            or not isinstance(api_base_url, str) or not api_base_url.startswith(api_origin)):
        raise UpdatePlanError("configured Spritmonitor HTTPS destination is required")
    new_price = _exact_decimal(price, "price")
    matches = [item for item in fuelings if isinstance(item, dict) and str(item.get("id")) == str(fueling_id)]
    if len(matches) != 1:
        raise UpdatePlanError("selected fueling ID must match exactly one existing record")
    record = matches[0]
    missing = sorted(_CORE - set(record))
    if missing:
        raise UpdatePlanError("selected fueling record lacks required fields: " + ", ".join(missing))
    for field in ("date", "trip", "quantity", "type", "fuelsortid", "quantityunitid", "cost", "currencyid"):
        if record[field] is None:
            raise UpdatePlanError(f"selected fueling record has unknown required field {field}")
    if ((type(record.get("id")) is not int and not (isinstance(record.get("id"), str)
          and re.fullmatch(r"[1-9][0-9]*", record["id"])))
            or str(record["id"]) != str(fueling_id)):
        raise UpdatePlanError("selected fueling ID did not match")
    if type(record["tankid"]) is not int or record["tankid"] <= 0:
        raise UpdatePlanError("selected record has an invalid tank ID")
    old_price = record.get("cost")
    if isinstance(old_price, (bool, float)) or old_price is None:
        raise UpdatePlanError("existing total price is unknown")
    try:
        old_price = Decimal(str(old_price))
    except InvalidOperation as exc:
        raise UpdatePlanError("existing total price is invalid") from exc
    if not old_price.is_finite() or old_price < 0:
        raise UpdatePlanError("existing total price is invalid")
    if new_price == old_price:
        raise UpdatePlanError("new price is unchanged")

    payload: dict[str, Any] = {}
    missing_optional = []
    for source, target in _FIELD_MAP.items():
        if source in record:
            payload[target] = _source_wire_value(source, record[source])
        else:
            missing_optional.append(source)
    for core_id in ("fuelsortid", "quantityunitid"):
        if payload[core_id] <= 0:
            raise UpdatePlanError(f"source field {core_id} must be a positive ID")
    if payload["currencyid"] < 0:
        raise UpdatePlanError("source currencyid must be a non-negative ID")
    payload["price"] = price
    payload["pricetype"] = 0
    record_json = _json_value(record)
    summary = {
        "date": record_json.get("date"), "odometer": record_json.get("odometer"),
        "old_price": str(old_price), "new_price": price,
        "currencyid": record_json.get("currencyid"),
    }
    fields: dict[str, Any] = {}
    for source, before in record_json.items():
        target_field = _FIELD_MAP.get(source)
        after = payload.get(target_field) if target_field else None
        if source == "cost":
            after = price
        elif source == "id":
            after = before
        elif source == "tankid":
            after = before
        fields[source] = {
            "before": before, "after": after,
            "selected": source == "cost", "representable": bool(target_field or source in {"id", "tankid"}),
        }
    for source, target_field in _FIELD_MAP.items():
        if source not in fields:
            fields[source] = {"before": None, "after": None,
                              "selected": False, "representable": False}
    fields["pricetype"] = {"before": record_json.get("pricetype"), "after": 0,
                           "selected": False, "representable": True}
    before_after = {**summary, "fields": fields}
    risks = [
        {"code": "update_preservation_undocumented", "detail":
         "Spritmonitor update replacement/merge and null semantics are undocumented; no preservation guarantee is possible."},
        {"code": "hidden_fields_not_reconstructible", "detail":
         "The backup/API may omit privacy-filtered or hidden fields. A price update can alter fields that are not visible here."},
        {"code": "pause_external_edits", "detail":
         "Pause external edits to this fueling and vehicle until readback completes; Spritmonitor offers no compare-and-swap."},
        {"code": "price_representation", "detail":
         "Read-side cost is total paid; the proposed update uses price with pricetype=0 and original currencyid."},
    ]
    if missing_optional:
        risks.append({"code": "optional_fields_not_in_source", "fields": sorted(missing_optional),
                      "detail": "Fields absent from the fresh response cannot be reconstructed or replayed."})
    derived_fields = {"cost_converted"}
    unknown = sorted(set(record) - set(_FIELD_MAP) - {"id", "tankid", "pricetype"} - derived_fields)
    if unknown:
        risks.append({"code": "unknown_fields_not_representable", "fields": unknown,
                      "detail": "Unknown source fields are not represented in the update request and cannot be guaranteed preserved."})
    if "pricetype" in record and (type(record["pricetype"]) is not int or record["pricetype"] != 0):
        risks.append({"code": "source_pricetype_conflict", "fields": ["pricetype"],
                      "detail": "Source pricetype is not the total-paid representation; the update must send pricetype=0."})
    if "cost_converted" in record:
        risks.append({"code": "derived_field_unverified", "fields": ["cost_converted"],
                      "detail": "Spritmonitor cost_converted is derived and may change with cost; it is not replayed or considered preserved."})
    risks.append({"code": "backup_checksums_not_source_authentication", "detail":
                  "SHA-256 checksums detect bundle corruption but do not cryptographically authenticate backup provenance."})
    if any(value == "" for key, value in record.items() if key in _FIELD_MAP):
        risks.append({"code": "empty_string_wire_semantics_unverified", "detail":
                      "An existing empty string is sent explicitly; Spritmonitor update interpretation is undocumented."})

    source_list_sha256 = hashlib.sha256(stable_json_bytes(typed_json_value(fuelings))).hexdigest()
    data = {
        "target": {"vehicle_id": vehicle_id, "tank_id": record["tankid"], "fueling_id": fueling_id,
                   "api_origin": api_origin, "api_base_url": api_base_url},
        "source_snapshot": record_json,
        "typed_source_snapshot": typed_json_value(record),
        "source_list_sha256": source_list_sha256,
        "payload": payload,
        "query_parameters": [{"name": key, "value": str(payload[key])} for key in sorted(payload)],
        "before_after": before_after, "risks": risks, "backup": backup,
    }
    fingerprint = hashlib.sha256(stable_json_bytes(data)).hexdigest()
    return {
        "target": data["target"], "source_snapshot": record_json,
        "typed_source_snapshot": data["typed_source_snapshot"],
        "source_list_sha256": data["source_list_sha256"], "payload": payload,
        "query_parameters": data["query_parameters"],
        "before_after": before_after, "risks": risks, "backup": backup,
        "fingerprint_material": data, "fingerprint": fingerprint,
    }


__all__ = ["UpdatePlanError", "StaleUpdateError", "plan_price_update",
           "stable_json_bytes", "typed_json_value"]
