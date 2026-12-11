"""Authenticated, read-only Spritmonitor data and local SQLite backup utility.

Backups are archival copies, not a restore/rollback guarantee. API pagination has
no server-side snapshot token and privacy-filtered fields cannot be reconstructed.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import requests

PAGE_SIZE = 15  # Spritmonitor's documented/default fueling page size.
MAX_RECORDS = 10_000
SAFE_FAILURE = "Backup failed; an incomplete local marker was written when possible."
SAFE_FAILURE_CODES = frozenset({
    "api_error_payload", "atomic_publish_failed", "atomic_publish_unavailable", "output_collision",
    "changing_reported_count", "configured_credential_echoed", "duplicate_currency_id",
    "duplicate_fuelsort_id", "duplicate_record_id", "duplicate_tank_id", "http_status",
    "config_shape_invalid", "config_vehicle_mismatch", "inconsistent_reported_count",
    "invalid_currencies_shape", "invalid_fuelsorts_shape", "invalid_tanks_shape", "invalid_units_shape",
    "invalid_page_shape", "invalid_vehicles_shape",
    "invalid_cross_reference",
    "pagination_snapshot_changed", "page_limit_exceeded", "record_id_missing",
    "reported_count_exceeded", "reported_count_mismatch", "request_failed", "scan_ceiling",
    "sqlite_backup_failed", "sqlite_integrity_failed", "sqlite_source_missing",
    "unsafe_api_url", "unsafe_output_path", "output_directory_not_private",
    "vehicle_not_uniquely_found", "vehicle_mismatch",
})
LIMITATIONS = [
    "The API may omit or privacy-filter fields; hidden/unverifiable fields are not recoverable.",
    "The selected vehicle's getconfig visibility bitmask is preserved and flags categories hidden from other users; it cannot reveal data withheld by the API.",
    "Only configured API credentials are detected; arbitrary secrets in user notes or API data may remain in the private backup.",
    "Offset pagination has no snapshot token; head rechecks detect some, not all, concurrent changes.",
    "A successful export is not proof that a complete or transactionally consistent API snapshot exists.",
    "This backup is not a restore guarantee, rollback, or deletion mechanism.",
]
SENSITIVE_KEY_FRAGMENTS = (
    "token", "authorization", "password", "secret", "api_key", "apikey", "credential",
    "application_id", "applicationid",
)


class BackupError(Exception):
    """Safe error: messages never contain upstream response or exception data."""


class PublishedBackupError(BackupError):
    """Rename succeeded, but parent-directory durability could not be confirmed."""


def _json_bytes(value: Any) -> bytes:
    """Serialize JSON while retaining Decimal API number tokens as JSON numbers."""
    def encode(item: Any) -> str:
        if item is None:
            return "null"
        if item is True:
            return "true"
        if item is False:
            return "false"
        if isinstance(item, str):
            return json.dumps(item, ensure_ascii=False)
        if isinstance(item, int):
            return str(item)
        if isinstance(item, Decimal):
            if not item.is_finite():
                raise BackupError("invalid_json_number")
            return str(item)
        if isinstance(item, float):
            if item != item or item in (float("inf"), float("-inf")):
                raise BackupError("invalid_json_number")
            return json.dumps(item, allow_nan=False)
        if isinstance(item, list):
            return "[" + ",".join(encode(part) for part in item) + "]"
        if isinstance(item, dict):
            if any(not isinstance(key, str) for key in item):
                raise BackupError("invalid_json_object")
            return "{" + ",".join(
                json.dumps(key, ensure_ascii=False) + ":" + encode(part)
                for key, part in item.items()
            ) + "}"
        raise BackupError("invalid_json_value")

    return encode(value).encode("utf-8")


def _remove_secrets(value: Any) -> Any:
    """Copy API content, dropping credential/token properties recursively."""
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            if any(fragment in normalized for fragment in SENSITIVE_KEY_FRAGMENTS):
                continue
            clean[key] = _remove_secrets(item)
        return clean
    if isinstance(value, list):
        return [_remove_secrets(item) for item in value]
    return value


def _contains_configured_credential(value: Any, credentials: tuple[str, ...]) -> bool:
    needles = tuple(item.casefold() for item in credentials if item)
    if isinstance(value, dict):
        for key, item in value.items():
            if any(secret in str(key).casefold() for secret in needles):
                return True
            if _contains_configured_credential(item, credentials):
                return True
    elif isinstance(value, list):
        return any(_contains_configured_credential(item, credentials) for item in value)
    elif isinstance(value, str):
        lowered = value.casefold()
        return any(secret in lowered for secret in needles)
    return False


def _privacy_indicators(value: Any, prefix: str = "") -> list[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for key, child in value.items():
            key_text = str(key).lower()
            path = f"{prefix}.{key}" if prefix else str(key)
            if key_text in {"private", "is_private", "hidden", "is_hidden", "privacy"}:
                if child is True or (isinstance(child, str) and child.lower() in {"private", "hidden", "restricted"}):
                    found.add(path)
            if key_text == "visibility" and type(child) is int:
                hidden = [name for bit, name in (
                    (1, "cost_column"), (2, "fuel_costs"), (4, "odometer"),
                    (8, "cost_entries"), (16, "note_column"),
                ) if child & bit]
                found.update(f"{path}[hidden:{name}]" for name in hidden)
            found.update(_privacy_indicators(child, path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.update(_privacy_indicators(child, f"{prefix}[{index}]"))
    return sorted(found)


def _check_api_errors(payload: Any) -> None:
    """Reject API-level failures even when the server returned HTTP 200."""
    if isinstance(payload, dict):
        for key in ("error", "errors", "errormessages"):
            if key in payload:
                value = payload[key]
                if value not in (None, "", [], {}, 0, False):
                    raise BackupError("api_error_payload")


def _canonical_id(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, str)) and str(value).isdigit() and int(value) > 0:
        return str(int(value))
    return None


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        # Spritmonitor can use an empty string for an unset optional numeric setting.
        if value == "":
            return True
        if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", value) is None:
            return False
    if not isinstance(value, (str, int, float, Decimal)):
        return False
    try:
        return Decimal(str(value)).is_finite()
    except Exception:
        return False


def _validate_reference_array(payload: Any, *, label: str) -> list[dict[str, Any]]:
    """Validate a documented ID/name lookup array and reject duplicate identifiers."""
    if not isinstance(payload, list):
        raise BackupError(f"invalid_{label}_shape")
    seen: set[int] = set()
    for row in payload:
        if (not isinstance(row, dict) or type(row.get("id")) is not int
                or row["id"] < 0 or not isinstance(row.get("name"), str)):
            raise BackupError(f"invalid_{label}_shape")
        if row["id"] in seen:
            raise BackupError(f"duplicate_{label}_id")
        seen.add(row["id"])
        if label == "fuelsorts" and "type" in row and row["type"] is not None and type(row["type"]) is not int:
            raise BackupError("invalid_fuelsorts_shape")
    return payload


def _validate_tanks(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        raise BackupError("invalid_tanks_shape")
    seen: set[int] = set()
    numeric_fields = {"id", "fuelsorttype", "quantityunittype", "consumptionunitid"}
    numeric_values = {"consumption", "co2", "co2tripsum", "co2quantitysum", "costsum",
                      "costtripsum", "tripsum", "quantitysum"}
    string_fields = {"name", "consumptionunit", "costsumunit", "tripsumunit", "quantitysumunit", "maxkmpos"}
    for tank in payload:
        if not isinstance(tank, dict) or type(tank.get("id")) is not int or tank["id"] <= 0:
            raise BackupError("invalid_tanks_shape")
        if tank["id"] in seen:
            raise BackupError("duplicate_tank_id")
        seen.add(tank["id"])
        for key in numeric_fields:
            if key in tank and tank[key] is not None and type(tank[key]) is not int:
                raise BackupError("invalid_tanks_shape")
        for key in numeric_values:
            if key in tank and tank[key] is not None and not _is_finite_number(tank[key]):
                raise BackupError("invalid_tanks_shape")
        for key in string_fields:
            if key in tank and tank[key] is not None and not isinstance(tank[key], str):
                raise BackupError("invalid_tanks_shape")
    return payload


def _validate_units(payload: Any) -> dict[str, Any]:
    valid = (
        isinstance(payload, dict)
        and type(payload.get("currency")) is int and payload["currency"] >= 0
        and type(payload.get("volume")) is int and payload["volume"] in {1, 2, 3, 4}
        and type(payload.get("mass")) is int and payload["mass"] in {5, 6, 7}
        and type(payload.get("electricity")) is int and payload["electricity"] in {8, 9, 10}
    )
    if not valid:
        raise BackupError("invalid_units_shape")
    return payload


def _validate_cross_references(fuelings: dict[str, Any], costsnotes: dict[str, Any],
                               tanks: list[dict[str, Any]], currencies: list[dict[str, Any]],
                               fuelsorts: list[dict[str, Any]]) -> None:
    tank_ids = {tank["id"] for tank in tanks}
    currency_ids = {currency["id"] for currency in currencies}
    fuelsort_ids = {fuelsort["id"] for fuelsort in fuelsorts}

    def check_optional_reference(record: dict[str, Any], field: str, known: set[int], *, allow_zero: bool) -> None:
        # Omitted/null optional values remain exactly as returned; never infer a default.
        if field not in record or record[field] is None:
            return
        value = record[field]
        if type(value) is not int or value < (0 if allow_zero else 1) or value not in known:
            raise BackupError("invalid_cross_reference")

    for fueling in fuelings["records"]:
        tank_id = fueling.get("tankid")
        if type(tank_id) is not int or tank_id <= 0 or tank_id not in tank_ids:
            raise BackupError("invalid_cross_reference")
        check_optional_reference(fueling, "currencyid", currency_ids, allow_zero=True)
        check_optional_reference(fueling, "fuelsortid", fuelsort_ids, allow_zero=False)
    for costnote in costsnotes["records"]:
        check_optional_reference(costnote, "currencyid", currency_ids, allow_zero=True)


def _canonical_page_fingerprint(rows: list[dict[str, Any]]) -> str:
    def ordered(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: ordered(value[key]) for key in sorted(value)}
        if isinstance(value, list):
            return [ordered(item) for item in value]
        return value

    sanitized = _remove_secrets(rows)
    return hashlib.sha256(_json_bytes(ordered(sanitized))).hexdigest()


def _validate_vehicle_config(payload: Any, vehicle_id: int) -> dict[str, Any]:
    """Validate official getconfig object shape and ensure it belongs to this vehicle."""
    if not isinstance(payload, dict):
        raise BackupError("config_shape_invalid")
    # These fields anchor both identity and the official visibility bitmask. A config
    # lacking either cannot safely substantiate which settings/privacy were archived.
    if "id" not in payload or "visibility" not in payload:
        raise BackupError("config_shape_invalid")
    if type(payload.get("id")) is not int:
        raise BackupError("config_shape_invalid")
    if payload["id"] != vehicle_id:
        raise BackupError("config_vehicle_mismatch")
    if type(payload.get("visibility")) is not int or payload["visibility"] < 0:
        raise BackupError("config_shape_invalid")

    integer_fields = {
        "manufid", "model", "type", "constyear", "power", "tripunit", "bcunit",
        "transmission", "fuelconfiguration",
    }
    string_fields = {"modelname", "signcity", "signrest", "country", "note"}
    numeric_fields = {"tankvolume", "catalogmileage"}
    for key in integer_fields:
        if key in payload and payload[key] is not None and type(payload[key]) is not int:
            raise BackupError("config_shape_invalid")
    for key in string_fields:
        if key in payload and payload[key] is not None and not isinstance(payload[key], str):
            raise BackupError("config_shape_invalid")
    for key in numeric_fields:
        value = payload.get(key)
        if value is not None and not _is_finite_number(value):
            raise BackupError("config_shape_invalid")
    return payload


def _page_parts(payload: Any, resource: str) -> tuple[list[dict[str, Any]], Any]:
    _check_api_errors(payload)
    if isinstance(payload, list):
        records, metadata = payload, None
    elif isinstance(payload, dict):
        data = payload.get("data", payload)
        if isinstance(data, dict):
            records = data.get(resource)
            metadata = {key: value for key, value in payload.items() if key != "data"}
            if isinstance(payload.get("data"), dict):
                metadata["data_metadata"] = {
                    key: value for key, value in payload["data"].items() if key != resource
                }
        elif isinstance(data, list):
            records, metadata = data, {key: value for key, value in payload.items() if key != "data"}
        else:
            raise BackupError("invalid_page_shape")
    else:
        raise BackupError("invalid_page_shape")
    if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
        raise BackupError("invalid_page_shape")
    return records, metadata


def _reported_total(metadata: Any) -> int | None:
    if not isinstance(metadata, dict):
        return None
    values: list[int] = []
    candidates = [metadata]
    if isinstance(metadata.get("data_metadata"), dict):
        candidates.append(metadata["data_metadata"])
    for obj in candidates:
        for key in ("total", "count", "total_count", "totalcount", "records_total"):
            value = obj.get(key)
            if type(value) is int and value >= 0:
                values.append(value)
    if values and any(value != values[0] for value in values):
        raise BackupError("inconsistent_reported_count")
    return values[0] if values else None


class SpritmonitorReader:
    """Restrictive GET-only reader for the selected vehicle and reference data."""

    def __init__(self, base_url: str, vehicle_id: int, bearer_token: str,
                 application_id: str, session: Any = None):
        parsed = urlsplit(base_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise BackupError("unsafe_api_url")
        self.base_url = base_url.rstrip("/")
        self.vehicle_id = vehicle_id
        self.session = session or requests.Session()
        self._credentials = (bearer_token, application_id)
        self.headers = {
            "Authorization": f"Bearer {bearer_token}",
            "APPLICATION-ID": application_id,
            "Accept": "application/json",
        }

    def _get(self, path: str, params: dict[str, int] | None = None) -> Any:
        # Every request path is an internal fixed route; never follow redirect responses.
        try:
            response = self.session.get(
                f"{self.base_url}{path}", params=params, headers=self.headers,
                timeout=(5, 30), allow_redirects=False,
            )
            status = getattr(response, "status_code", None)
            if type(status) is not int or not 200 <= status < 300:
                raise BackupError("http_status")
            payload = response.json(parse_float=Decimal)
            if _contains_configured_credential(payload, self._credentials):
                raise BackupError("configured_credential_echoed")
            _check_api_errors(payload)
            return payload
        except BackupError:
            raise
        except Exception:
            # Do not chain or expose requests exceptions (URLs/headers can be sensitive).
            raise BackupError("request_failed") from None

    def _paged(self, path: str, resource: str) -> dict[str, Any]:
        all_rows: list[dict[str, Any]] = []
        page_metadata: list[Any] = []
        seen: set[str] = set()
        offset = 0
        first_page_tokens: list[str] | None = None
        first_page_fingerprint: str | None = None
        expected_total: int | None = None
        while True:
            payload = self._get(path, {"limit": PAGE_SIZE, "offset": offset})
            rows, metadata = _page_parts(payload, resource)
            total = _reported_total(metadata)
            if total is not None:
                if expected_total is not None and total != expected_total:
                    raise BackupError("changing_reported_count")
                expected_total = total
            if len(rows) > PAGE_SIZE:
                raise BackupError("page_limit_exceeded")
            tokens: list[str] = []
            for row in rows:
                identifier = _canonical_id(row.get("id"))
                if identifier is None:
                    raise BackupError("record_id_missing")
                if identifier in seen:
                    raise BackupError("duplicate_record_id")
                seen.add(identifier)
                tokens.append(identifier)
            if first_page_tokens is None:
                first_page_tokens = tokens
                first_page_fingerprint = _canonical_page_fingerprint(rows)
            page_metadata.append(metadata)
            all_rows.extend(rows)
            if len(all_rows) > MAX_RECORDS:
                raise BackupError("scan_ceiling")
            if expected_total is not None and len(all_rows) > expected_total:
                raise BackupError("reported_count_exceeded")
            if not rows:
                if expected_total is not None and len(all_rows) != expected_total:
                    raise BackupError("reported_count_mismatch")
                break
            offset += len(rows)
        # Offset pagination does not guarantee a snapshot. Recheck head to catch common races.
        head_payload = self._get(path, {"limit": PAGE_SIZE, "offset": 0})
        head_rows, head_metadata = _page_parts(head_payload, resource)
        head_tokens = [_canonical_id(row.get("id")) for row in head_rows]
        head_total = _reported_total(head_metadata)
        if (head_tokens != first_page_tokens
                or _canonical_page_fingerprint(head_rows) != first_page_fingerprint
                or (expected_total is not None and head_total is not None and head_total != expected_total)):
            raise BackupError("pagination_snapshot_changed")
        return {"records": all_rows, "page_metadata": page_metadata,
                "reported_count": expected_total, "count": len(all_rows)}

    def snapshot(self) -> dict[str, Any]:
        vehicle_path = "/vehicles.json"
        vehicles_raw = self._get(vehicle_path)
        if not isinstance(vehicles_raw, list) or any(not isinstance(v, dict) for v in vehicles_raw):
            raise BackupError("invalid_vehicles_shape")
        vehicle_ids: set[int] = set()
        for vehicle in vehicles_raw:
            identifier = vehicle.get("id")
            if type(identifier) is not int or identifier <= 0 or identifier in vehicle_ids:
                raise BackupError("invalid_vehicles_shape")
            vehicle_ids.add(identifier)
            for key in ("make", "model", "consumptionunit", "tripunit", "sign", "bcconsumptionunit", "country"):
                if key in vehicle and vehicle[key] is not None and not isinstance(vehicle[key], str):
                    raise BackupError("invalid_vehicles_shape")
            for key in ("consumption", "tripsum", "quantitysum"):
                if key in vehicle and vehicle[key] is not None and not _is_finite_number(vehicle[key]):
                    raise BackupError("invalid_vehicles_shape")
            for key in ("maintank", "maintanktype", "picture_ts"):
                if key in vehicle and vehicle[key] is not None and type(vehicle[key]) is not int:
                    raise BackupError("invalid_vehicles_shape")
        selected = [v for v in vehicles_raw if v["id"] == self.vehicle_id]
        if len(selected) != 1:
            raise BackupError("vehicle_not_uniquely_found")

        vehicle_segment = quote(str(self.vehicle_id), safe="")
        fuelings_path = f"/vehicle/{vehicle_segment}/fuelings.json"
        costs_path = f"/vehicle/{vehicle_segment}/costsnotes.json"
        tanks_path = f"/vehicle/{vehicle_segment}/tanks.json"
        config_path = f"/vehicle/{vehicle_segment}/getconfig.json"
        fuelings = self._paged(fuelings_path, "fuelings")
        costsnotes = self._paged(costs_path, "costsnotes")
        # Reference endpoints and vehicle/tank configuration are archived unfiltered.
        tanks = _validate_tanks(self._get(tanks_path))
        vehicle_config = _validate_vehicle_config(self._get(config_path), self.vehicle_id)
        if (selected[0].get("maintank") is not None
                and selected[0]["maintank"] not in {tank["id"] for tank in tanks}):
            raise BackupError("invalid_vehicles_shape")
        units = _validate_units(self._get("/units.json"))
        currencies = _validate_reference_array(self._get("/currencies.json"), label="currencies")
        fuelsorts = _validate_reference_array(self._get("/fuelsorts.json"), label="fuelsorts")
        _validate_cross_references(fuelings, costsnotes, tanks, currencies, fuelsorts)
        reference = {"vehicles": [selected[0]], "tanks": tanks, "getconfig": vehicle_config, "units": units,
                     "currencies": currencies, "fuelsorts": fuelsorts}
        datasets = {"fuelings": fuelings, "costsnotes": costsnotes, "reference": reference}
        safe_datasets = _remove_secrets(datasets)
        privacy = _privacy_indicators(safe_datasets)
        return {
            "schema_version": 1,
            "vehicle_id": self.vehicle_id,
            "captured_at_utc": datetime.now(timezone.utc).isoformat(),
            "datasets": safe_datasets,
            "privacy_indicators": privacy,
            "privacy_filtering_detected": bool(privacy),
            "hidden_fields_can_be_verified": False,
            "limitations": LIMITATIONS,
        }


def _secure_directory(path: Path) -> None:
    path = Path(os.path.abspath(path))
    owner = os.geteuid()
    current = Path(path.anchor)
    components = path.parts[1:]
    for index, component in enumerate(components):
        current = current / component
        is_leaf = index == len(components) - 1
        try:
            info = current.lstat()
        except FileNotFoundError:
            if not is_leaf:
                raise BackupError("unsafe_output_path") from None
            try:
                os.mkdir(current, 0o700)
            except Exception:
                raise BackupError("unsafe_output_path") from None
            info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise BackupError("unsafe_output_path")
        mode = stat.S_IMODE(info.st_mode)
        if is_leaf:
            if info.st_uid != owner or mode & 0o077 or mode & 0o700 != 0o700:
                raise BackupError("output_directory_not_private")
        else:
            if info.st_uid not in {0, owner}:
                raise BackupError("unsafe_output_path")
            if mode & 0o022 and not (info.st_uid == 0 and mode & stat.S_ISVTX):
                raise BackupError("unsafe_output_path")


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _rename_noreplace(source: Path, destination: Path) -> None:
    try:
        renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2")
    except (AttributeError, OSError):
        raise BackupError("atomic_publish_unavailable") from None
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    result = renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1)  # RENAME_NOREPLACE
    if result != 0:
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise BackupError("output_collision")
        raise BackupError("atomic_publish_failed")


def _atomic_publish(stage: Path, final: Path) -> None:
    # Sync the completed bundle directory before exposing it under its final name.
    _fsync_directory(stage)
    _rename_noreplace(stage, final)
    try:
        _fsync_directory(final.parent)
    except Exception:
        # The rename happened, so callers must explicitly downgrade this bundle.
        raise PublishedBackupError("atomic_publish_failed") from None


def _mark_published_incomplete(final: Path, incomplete: Path, marker: dict[str, Any]) -> None:
    """Downgrade a renamed bundle after durability failure; never leave complete status."""
    try:
        manifest_path = final / "manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict):
                manifest = {}
        except Exception:
            manifest = {}
        manifest.update({"status": "incomplete", "failure_code": marker["failure_code"]})
        temp_manifest = final / f".manifest-incomplete-{secrets.token_hex(6)}"
        _write_private(temp_manifest, _json_bytes(manifest))
        os.replace(temp_manifest, manifest_path)
        _write_private(final / "INCOMPLETE.json", _json_bytes(marker))
        _fsync_directory(final)
    except Exception:
        try:
            (final / "manifest.json").unlink()
        except OSError:
            pass
        try:
            if not (final / "INCOMPLETE.json").exists():
                _write_private(final / "INCOMPLETE.json", _json_bytes(marker))
        except Exception:
            pass
    try:
        _rename_noreplace(final, incomplete)
        _fsync_directory(incomplete.parent)
    except Exception:
        # If rename fails, final still contains an incomplete marker or lacks a manifest.
        pass


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _clean_stage_files(stage: Path) -> None:
    # Only remove this tool's fixed output names from its freshly-created stage directory.
    for name in ("spritmonitor.json", "local-state.sqlite3", "local-state.sqlite3-journal",
                 "local-state.sqlite3-wal", "local-state.sqlite3-shm", "manifest.json"):
        try:
            (stage / name).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _write_private(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _copy_sqlite_readonly(source_path: Path, target_path: Path) -> None:
    if not source_path.is_file():
        raise BackupError("sqlite_source_missing")
    uri = source_path.resolve().as_uri() + "?mode=ro"
    try:
        source = sqlite3.connect(uri, uri=True, timeout=10)
        try:
            source.execute("PRAGMA query_only=ON")
            # Pre-create securely with O_EXCL; SQLite then writes only into this private file.
            fd = os.open(target_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            destination = sqlite3.connect(target_path)
            try:
                source.backup(destination)
                result = destination.execute("PRAGMA integrity_check").fetchone()
                if not result or result[0] != "ok":
                    raise BackupError("sqlite_integrity_failed")
            finally:
                destination.close()
            _fsync_file(target_path)
        finally:
            source.close()
    except BackupError:
        raise
    except Exception:
        raise BackupError("sqlite_backup_failed") from None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_backup(*, reader: SpritmonitorReader, vehicle_id: int, database_path: str | Path,
                  output_dir: str | Path) -> Path:
    """Write a private, unique backup bundle. Exceptions expose only safe error codes."""
    output = Path(os.path.abspath(Path(output_dir).expanduser()))
    _secure_directory(output)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    suffix = secrets.token_hex(6)
    basename = f"spritmonitor-vehicle-{vehicle_id}-{stamp}-{suffix}"
    stage = output / f".{basename}.partial"
    final = output / basename
    incomplete = output / f"{basename}.incomplete"
    stage.mkdir(mode=0o700)
    os.chmod(stage, 0o700)
    completed_data: dict[str, Any] = {}
    try:
        snapshot = reader.snapshot()
        if snapshot.get("vehicle_id") != vehicle_id:
            raise BackupError("vehicle_mismatch")
        completed_data = snapshot
        data_path = stage / "spritmonitor.json"
        _write_private(data_path, _json_bytes(snapshot))
        sqlite_path = stage / "local-state.sqlite3"
        _copy_sqlite_readonly(Path(database_path).expanduser(), sqlite_path)
        counts = {
            "fuelings": snapshot["datasets"]["fuelings"]["count"],
            "costsnotes": snapshot["datasets"]["costsnotes"]["count"],
        }
        manifest = {
            "schema_version": 1, "status": "complete", "vehicle_id": vehicle_id,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "counts": counts,
            "files": {
                data_path.name: {"sha256": _sha256(data_path), "bytes": data_path.stat().st_size},
                sqlite_path.name: {"sha256": _sha256(sqlite_path), "bytes": sqlite_path.stat().st_size},
            },
            "sqlite_integrity_check": "ok",
            "limitations": LIMITATIONS,
        }
        _write_private(stage / "manifest.json", _json_bytes(manifest))
        _atomic_publish(stage, final)
        return final
    except Exception as exc:
        # Preserve a conspicuous local marker; never serialize API payloads or exception text.
        candidate = exc.args[0] if isinstance(exc, BackupError) and exc.args else None
        safe_code = candidate if isinstance(candidate, str) and candidate in SAFE_FAILURE_CODES else "backup_failed"
        marker = {
            "schema_version": 1, "status": "incomplete", "vehicle_id": vehicle_id,
            "failure_code": safe_code,
            "counts": {
                "fuelings": completed_data.get("datasets", {}).get("fuelings", {}).get("count"),
                "costsnotes": completed_data.get("datasets", {}).get("costsnotes", {}).get("count"),
            },
            "limitations": LIMITATIONS,
        }
        if isinstance(exc, PublishedBackupError):
            _mark_published_incomplete(final, incomplete, marker)
        else:
            try:
                _clean_stage_files(stage)
                _write_private(stage / "INCOMPLETE.json", _json_bytes(marker))
                _atomic_publish(stage, incomplete)
            except Exception:
                # An extant .partial directory remains a visible indication of interrupted work.
                pass
        raise BackupError("backup_failed") from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Create a read-only Spritmonitor vehicle backup.")
    parser.add_argument("--vehicle-id", required=True, type=int)
    parser.add_argument("--database", required=True, help="Local SQLite database to copy read-only")
    parser.add_argument("--output-dir", required=True, help="Private local directory for backup bundles")
    parser.add_argument("--api-url", default=os.getenv("SPRITMONITOR_API_URL", "https://api.spritmonitor.de/v1"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    token = os.getenv("SPRITMONITOR_BEARER_TOKEN", "")
    application_id = os.getenv("SPRITMONITOR_APPLICATION_ID", "")
    if not token or not application_id or args.vehicle_id <= 0:
        print(SAFE_FAILURE, file=sys.stderr)
        return 1
    try:
        reader = SpritmonitorReader(args.api_url, args.vehicle_id, token, application_id)
        create_backup(reader=reader, vehicle_id=args.vehicle_id, database_path=args.database,
                      output_dir=args.output_dir)
    except Exception:
        print(SAFE_FAILURE, file=sys.stderr)
        return 1
    print("Backup complete. Keep the local bundle private; it is not a restore guarantee.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
