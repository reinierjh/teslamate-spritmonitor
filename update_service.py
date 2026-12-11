"""Fail-closed one-record update flow backed by verified local archives and SQLite locks."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import stat
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import backup_tool
from sync_service import (StateStore, SyncError, _canonical_spritmonitor_id,
                          _position_readback_matches, _stable_fueling_id_map)
from update_plan import UpdatePlanError, _json_value, plan_price_update, stable_json_bytes


class UpdateConflict(SyncError):
    """Fresh source, backup, plan, or lock no longer matches."""


class UpdateOutcomeUncertain(UpdateConflict):
    """The remote mutation may have happened; keep its vehicle lock and never retry."""


class UpdateOutcomeUncertain(UpdateConflict):
    """A remote update was attempted; its result requires manual review."""


def _loads(text: str) -> Any:
    return json.loads(text, parse_float=Decimal, parse_int=int)


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _same_subset(archived: Any, current: Any) -> bool:
    if isinstance(archived, dict):
        return (isinstance(current, dict) and set(archived) == set(current)
                and all(_same_subset(value, current[key]) for key, value in archived.items()))
    if isinstance(archived, list):
        return isinstance(current, list) and len(archived) == len(current) and all(
            _same_subset(left, right) for left, right in zip(archived, current))
    if isinstance(archived, Decimal):
        try:
            return not isinstance(current, bool) and Decimal(str(current)) == archived
        except Exception:
            return False
    return type(archived) is type(current) and archived == current


def _backup_covers_current(archived: Any, current: Any) -> bool:
    """Every currently visible preservation field must be present and equal in archive."""
    if not isinstance(archived, dict) or not isinstance(current, dict):
        return False
    if not set(current).issubset(archived):
        return False
    return all(_same_subset(current[key], archived[key]) for key in current)


_NUMERIC_READ_FIELDS = frozenset({
    "odometer", "trip", "quantity", "cost", "percent", "charging_duration",
    "charging_power", "bc_consumption", "bc_quantity", "bc_speed", "id", "tankid",
    "fuelsortid", "quantityunitid", "currencyid",
})


def _same_visible_field(name: str, expected: Any, actual: Any) -> bool:
    if name == "position":
        if expected == "" or actual == "":
            return expected == actual == ""
        return _position_readback_matches(expected, actual) is True
    if name not in _NUMERIC_READ_FIELDS:
        return _same_subset(expected, actual)
    if expected is None or actual is None:
        return expected is None and actual is None
    if expected == "" or actual == "":
        return expected == actual == ""
    if isinstance(expected, bool) or isinstance(actual, bool) or isinstance(actual, float):
        return False
    try:
        left, right = Decimal(str(expected)), Decimal(str(actual))
    except Exception:
        return False
    return left.is_finite() and right.is_finite() and left == right


def _empty_error_indicator(value: Any) -> bool:
    if value is None or value == "":
        return True
    if type(value) in (bool, int):
        return value is False or value == 0
    if isinstance(value, Decimal):
        return value.is_finite() and value == 0
    if isinstance(value, (dict, list)):
        return not value
    return False


class UpdateService:
    def __init__(self, settings: Any, store: StateStore, spritmonitor: Any = None,
                 backup_root: str | Path = "/data/backups"):
        self.settings, self.store, self.spritmonitor = settings, store, spritmonitor
        self.backup_root = Path(backup_root)

    def _destination(self) -> tuple[str, str]:
        parsed = urlsplit(self.settings.sm_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise UpdateConflict("Spritmonitor API URL must be a fixed HTTPS origin")
        try:
            port = parsed.port
            host = parsed.hostname.encode("idna").decode("ascii").lower()
        except (UnicodeError, ValueError):
            raise UpdateConflict("Spritmonitor API URL is invalid") from None
        if port == 0:
            raise UpdateConflict("Spritmonitor API URL port is invalid")
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        origin = f"https://{host}" + (f":{port}" if port is not None and port != 443 else "")
        base_url = origin + parsed.path.rstrip("/")
        return origin, base_url

    def _client(self):
        if (type(self.settings.sm_vehicle_id) is not int or self.settings.sm_vehicle_id <= 0
                or not self.settings.sm_bearer_token or not self.settings.sm_application_id):
            raise UpdateConflict("Spritmonitor vehicle and API credentials must be configured")
        if not isinstance(self.settings.sync_api_token, str) or len(self.settings.sync_api_token) < 32:
            raise UpdateConflict("The local API token must be at least 32 characters")
        _origin, base_url = self._destination()
        if self.spritmonitor is not None:
            return self.spritmonitor
        from sync_service import SpritmonitorApi
        return SpritmonitorApi(base_url, self.settings.sm_vehicle_id,
                               self.settings.sm_bearer_token, self.settings.sm_application_id)

    def _backup(self, vehicle_id: int, fueling_id: int, fresh: dict[str, Any],
                live_fuelings: list[dict[str, Any]], live_costsnotes: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
        if not self.backup_root.is_dir() or self.backup_root.is_symlink():
            raise UpdateConflict("No usable backup directory is available")
        if self.backup_root.stat().st_mode & 0o077:
            raise UpdateConflict("Backup directory permissions are not private")
        prefix = f"spritmonitor-vehicle-{vehicle_id}-"
        candidates = []
        for bundle in self.backup_root.iterdir():
            if not bundle.name.startswith(prefix) or bundle.name.endswith((".incomplete", ".partial")):
                continue
            if bundle.is_symlink() or not bundle.is_dir():
                raise UpdateConflict("A backup candidate is unsafe")
            if bundle.stat().st_mode & 0o077:
                raise UpdateConflict("Backup directory permissions are not private")
            manifest_path = bundle / "manifest.json"
            if manifest_path.is_symlink() or not manifest_path.is_file():
                raise UpdateConflict("A matching backup has no complete manifest")
            if manifest_path.stat().st_mode & 0o077:
                raise UpdateConflict("Backup manifest permissions are not private")
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                raise UpdateConflict("A matching backup manifest is invalid") from None
            if (not isinstance(manifest, dict) or type(manifest.get("vehicle_id")) is not int
                    or manifest.get("vehicle_id") != vehicle_id):
                raise UpdateConflict("A matching backup belongs to a different vehicle")
            if (manifest.get("status") != "complete" or type(manifest.get("schema_version")) is not int
                    or manifest.get("schema_version") != 1):
                raise UpdateConflict("A complete backup is required")
            created = manifest.get("created_at_utc")
            try:
                parsed_created = datetime.fromisoformat(created.replace("Z", "+00:00"))
                if parsed_created.tzinfo is None:
                    raise ValueError
            except Exception:
                raise UpdateConflict("Backup capture time is invalid") from None
            candidates.append((parsed_created.timestamp(), bundle, manifest))
        if not candidates:
            raise UpdateConflict("No complete backup exists for the selected vehicle")
        _created, bundle, manifest = max(candidates, key=lambda item: item[0])
        files = manifest.get("files")
        required_files = {"spritmonitor.json", "local-state.sqlite3"}
        counts = manifest.get("counts")
        if (not isinstance(files, dict) or set(files) != required_files
                or not isinstance(counts, dict) or set(counts) != {"fuelings", "costsnotes"}
                or any(type(counts[key]) is not int or counts[key] < 0 for key in counts)
                or manifest.get("sqlite_integrity_check") != "ok"):
            raise UpdateConflict("Backup manifest is incomplete")
        for filename in required_files:
            path = bundle / filename
            info = path.lstat() if path.exists() else None
            details = files[filename]
            if (info is None or not stat.S_ISREG(info.st_mode) or not isinstance(details, dict)
                    or info.st_mode & 0o077 or type(details.get("bytes")) is not int
                    or details.get("bytes") != info.st_size
                    or not isinstance(details.get("sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", details["sha256"])
                    or details.get("sha256") != _hash(path)):
                raise UpdateConflict("Backup file validation failed")
        db_path = bundle / "local-state.sqlite3"
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as db:
                db.execute("PRAGMA query_only=ON")
                result = db.execute("PRAGMA integrity_check").fetchone()
                expected_schema = {
                    "writes": {"candidate_id": "TEXT", "status": "TEXT", "detail": "TEXT",
                               "snapshot_quantity": "REAL", "snapshot_charge_ids": "TEXT",
                               "updated_at": "TEXT"},
                    "tire_history": {"effective_date": "TEXT", "tire_type": "TEXT"},
                    "trailer_days": {"day": "TEXT", "has_trailer": "INTEGER"},
                }
                for table, columns in expected_schema.items():
                    kind = db.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchone()
                    if kind is None or kind[0] != "table":
                        raise ValueError("backup state table")
                    actual = {row[1]: (row[2] or "").upper()
                              for row in db.execute(f"PRAGMA table_info({table})")}
                    if actual != columns:
                        raise ValueError("backup state schema")
        except Exception:
            raise UpdateConflict("Backup SQLite database failed integrity validation") from None
        if result != ("ok",):
            raise UpdateConflict("Backup SQLite database failed integrity validation")
        try:
            snapshot = _loads((bundle / "spritmonitor.json").read_text(encoding="utf-8"))
            datasets = snapshot["datasets"]
            fuelings = datasets["fuelings"]
            records = fuelings["records"]
            costsnotes = datasets["costsnotes"]
            reference = datasets.get("reference")
            if (type(snapshot.get("schema_version")) is not int or snapshot.get("schema_version") != 1
                    or type(snapshot.get("vehicle_id")) is not int or snapshot.get("vehicle_id") != vehicle_id
                    or not isinstance(records, list) or type(fuelings.get("count")) is not int
                    or fuelings.get("count") != len(records)
                    or not isinstance(costsnotes, dict) or not isinstance(costsnotes.get("records"), list)
                    or type(costsnotes.get("count")) is not int
                    or costsnotes.get("count") != len(costsnotes["records"])
                    or not isinstance(reference, dict)
                    or manifest.get("counts", {}).get("fuelings") != len(records)
                    or manifest.get("counts", {}).get("costsnotes") != len(costsnotes["records"])
                    or type(snapshot.get("privacy_filtering_detected")) is not bool
                    or not isinstance(snapshot.get("privacy_indicators"), list)
                    or any(not isinstance(item, str) for item in snapshot["privacy_indicators"])
                    or snapshot.get("hidden_fields_can_be_verified") is not False):
                raise ValueError("shape")
            _stable_fueling_id_map(records)
            for dataset in (fuelings, costsnotes):
                reported = dataset.get("reported_count")
                if reported is not None and (type(reported) is not int or reported != dataset["count"]):
                    raise ValueError("reported count")
                if not isinstance(dataset.get("page_metadata"), list):
                    raise ValueError("page metadata")
            _stable_fueling_id_map(costsnotes["records"])
            required_reference = {"vehicles", "tanks", "getconfig", "units", "currencies", "fuelsorts"}
            if not required_reference.issubset(reference):
                raise ValueError("reference")
            vehicles = reference["vehicles"]
            if (not isinstance(vehicles, list) or len(vehicles) != 1
                    or not isinstance(vehicles[0], dict) or type(vehicles[0].get("id")) is not int
                    or vehicles[0]["id"] != vehicle_id):
                raise ValueError("vehicle reference")
            tanks = backup_tool._validate_tanks(reference["tanks"])
            config = backup_tool._validate_vehicle_config(reference["getconfig"], vehicle_id)
            units = backup_tool._validate_units(reference["units"])
            currencies = backup_tool._validate_reference_array(reference["currencies"], label="currencies")
            fuelsorts = backup_tool._validate_reference_array(reference["fuelsorts"], label="fuelsorts")
            backup_tool._validate_cross_references(
                fuelings, costsnotes, tanks, currencies, fuelsorts,
            )
        except Exception:
            raise UpdateConflict("Backup fueling archive is incomplete") from None
        archived_fuelings = _stable_fueling_id_map(records)
        archived_costsnotes = _stable_fueling_id_map(costsnotes["records"])
        current_fuelings = _stable_fueling_id_map(live_fuelings)
        current_costsnotes = _stable_fueling_id_map(live_costsnotes)

        def verify_complete_dataset(label: str, archived_rows: dict[str, dict[str, Any]],
                                    current_rows: dict[str, dict[str, Any]]) -> None:
            if set(archived_rows) != set(current_rows):
                raise UpdateConflict(
                    f"Verified backup {label} ID set differs from the current complete API snapshot; create a fresh backup"
                )
            for identifier, current_row in current_rows.items():
                archived_row = archived_rows[identifier]
                current_fields = {key: value for key, value in current_row.items() if key != "cost_converted"}
                archived_fields = {key: value for key, value in archived_row.items() if key != "cost_converted"}
                if not _backup_covers_current(archived_fields, current_fields):
                    raise UpdateConflict(
                        f"Verified backup {label} record differs from the current complete API snapshot; create a fresh backup"
                    )

        verify_complete_dataset("fuelings", archived_fuelings, current_fuelings)
        verify_complete_dataset("costsnotes", archived_costsnotes, current_costsnotes)
        archived_matches = [item for item in records if isinstance(item, dict)
                            and _canonical_spritmonitor_id(item.get("id")) == str(fueling_id)]
        if len(archived_matches) != 1:
            raise UpdateConflict("Backup does not contain exactly one selected existing record")
        archived = archived_matches[0]
        current_preservation_fields = {key: value for key, value in fresh.items() if key != "cost_converted"}
        archived_preservation_fields = {key: value for key, value in archived.items() if key != "cost_converted"}
        if not _backup_covers_current(archived_preservation_fields, current_preservation_fields):
            raise UpdateConflict("Selected fueling differs from the verified backup; create a fresh backup")
        metadata = {
            "bundle": bundle.name, "created_at_utc": manifest.get("created_at_utc"),
            "manifest_sha256": _hash(bundle / "manifest.json"),
            "backup_record_fields": sorted(archived),
            "backup_record_field_count": len(archived),
            "fuelings_count": len(records),
            "costsnotes_count": len(costsnotes["records"]),
            "privacy_filtering_detected": snapshot.get("privacy_filtering_detected", False),
            "privacy_indicators": snapshot.get("privacy_indicators", []),
            "hidden_fields_can_be_verified": False,
        }
        return archived, metadata

    def _read_list(self) -> list[dict[str, Any]]:
        rows = self._client().fuelings()
        if not isinstance(rows, list):
            raise UpdateConflict("Spritmonitor fueling list was incomplete")
        _stable_fueling_id_map(rows)
        return rows

    def _read_complete_lists(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        client = self._client()
        fuelings = client.fuelings()
        costsnotes_method = getattr(client, "costsnotes", None)
        if not isinstance(fuelings, list) or not callable(costsnotes_method):
            raise UpdateConflict("Complete current fueling and costsnotes snapshots are required")
        costsnotes = costsnotes_method()
        if not isinstance(costsnotes, list):
            raise UpdateConflict("Complete current fueling and costsnotes snapshots are required")
        _stable_fueling_id_map(fuelings)
        _stable_fueling_id_map(costsnotes)
        return fuelings, costsnotes

    def _signature(self, plan_id: str, fingerprint: str) -> str:
        return hmac.new(self.store.update_hmac_secret(),
                        f"{plan_id}:{fingerprint}".encode("ascii"), hashlib.sha256).hexdigest()

    @staticmethod
    def _plan_fingerprint(plan: dict[str, Any]) -> str:
        material = plan.get("fingerprint_material")
        if not isinstance(material, dict):
            raise ValueError("missing fingerprint material")
        # Cross-check every mutation/review field against the signed canonical
        # material before recomputing. This prevents editing payload or warnings
        # independently of the original plan fingerprint.
        for key in ("target", "source_snapshot", "typed_source_snapshot", "source_list_sha256",
                    "payload", "query_parameters", "before_after", "risks", "backup"):
            if key not in material or stable_json_bytes(plan.get(key)) != stable_json_bytes(material[key]):
                raise ValueError("plan material mismatch")
        return hashlib.sha256(stable_json_bytes(material)).hexdigest()

    def preview(self, fueling_id: int, price: str) -> dict[str, Any]:
        vehicle_id = self.settings.sm_vehicle_id
        api_origin, api_base_url = self._destination()
        try:
            records, costsnotes = self._read_complete_lists()
            selected = [item for item in records if _canonical_spritmonitor_id(item.get("id")) == str(fueling_id)]
            if len(selected) != 1:
                raise UpdateConflict("Selected fueling ID must match one existing record")
            _archived, backup = self._backup(vehicle_id, fueling_id, selected[0], records, costsnotes)
            plan = plan_price_update(
                fuelings=records, vehicle_id=vehicle_id,
                fueling_id=fueling_id, price=price, backup=backup,
                api_origin=api_origin, api_base_url=api_base_url,
            )
        except UpdatePlanError:
            raise
        plan_id = uuid.uuid4().hex
        signature = self._signature(plan_id, plan["fingerprint"])
        stored = dict(plan, plan_id=plan_id, signature=signature)
        self.store.store_update_plan(plan_id, plan["fingerprint"], signature,
                                     stable_json_bytes(stored).decode("utf-8"))
        return {
            "plan_id": plan_id, "fingerprint": plan["fingerprint"], "target": plan["target"],
            "record": {"fueling_id": fueling_id, "date": plan["before_after"]["date"],
                       "odometer": plan["before_after"]["odometer"],
                       "old_price": plan["before_after"]["old_price"],
                       "new_price": plan["before_after"]["new_price"],
                       "currencyid": plan["before_after"]["currencyid"]},
            "before_after": plan["before_after"], "payload": plan["payload"],
            "query_parameters": plan["query_parameters"],
            "risks": plan["risks"], "backup": backup,
            "warning": "Price only. Hidden fields may not be reconstructible; update preservation is not guaranteed. Pause external edits.",
        }

    def confirm(self, plan_id: str, fingerprint: str, *, confirm: bool, risk_ack: bool) -> dict[str, Any]:
        if confirm is not True or risk_ack is not True:
            raise UpdateConflict("confirm=true and risk_ack=true are required")
        row = self.store.update_plan(plan_id)
        if not row or row["status"] != "ready" or not hmac.compare_digest(row["fingerprint"], fingerprint):
            raise UpdateConflict("Update plan is missing, stale, or already used")
        expected = self._signature(plan_id, fingerprint)
        if not hmac.compare_digest(row["signature"], expected):
            raise UpdateConflict("Update plan authentication failed")
        plan = json.loads(row["plan_json"])
        try:
            integrity_fingerprint = self._plan_fingerprint(plan)
        except (KeyError, TypeError, ValueError):
            integrity_fingerprint = ""
        if (plan.get("plan_id") != plan_id or plan.get("fingerprint") != fingerprint
                or not hmac.compare_digest(integrity_fingerprint, fingerprint)):
            raise UpdateConflict("Stored update plan failed integrity validation")
        target = plan["target"]
        current_origin, current_base = self._destination()
        if (target.get("vehicle_id") != self.settings.sm_vehicle_id
                or target.get("api_origin") != current_origin
                or target.get("api_base_url") != current_base):
            raise UpdateConflict("Spritmonitor destination changed after preview")
        self._client()  # Revalidate the current origin and local token before reserving.
        if not self.store.reserve_update(plan_id, target["vehicle_id"]):
            raise UpdateConflict("Another write is pending or this plan was already reserved")
        try:
            # The durable shared vehicle lock is acquired before final source reads:
            # otherwise an in-process ADD could mutate between verification and lock.
            records, costsnotes = self._read_complete_lists()
            selected = [item for item in records if _canonical_spritmonitor_id(item.get("id"))
                        == str(target["fueling_id"])]
            if len(selected) != 1:
                raise UpdateConflict("Selected record changed after preview")
            _archive, backup = self._backup(
                target["vehicle_id"], target["fueling_id"], selected[0], records, costsnotes,
            )
            current_origin, current_base = self._destination()
            current = plan_price_update(
                fuelings=records, vehicle_id=target["vehicle_id"],
                fueling_id=target["fueling_id"],
                price=plan["before_after"]["new_price"], backup=backup,
                api_origin=current_origin, api_base_url=current_base,
            )
        except UpdatePlanError as exc:
            self.store.finish_update(plan_id, target["vehicle_id"], "released", "prewrite_validation_failed")
            raise UpdateConflict(str(exc)) from None
        except Exception:
            # No mutation has been issued; persisting the validation failure and
            # releasing the lock is safe, while the plan remains consumed.
            self.store.finish_update(plan_id, target["vehicle_id"], "released", "prewrite_validation_failed")
            raise
        if current["fingerprint"] != fingerprint or current["source_snapshot"] != plan["source_snapshot"]:
            self.store.finish_update(plan_id, target["vehicle_id"], "released", "prewrite_snapshot_mismatch")
            raise UpdateConflict("Selected record or backup changed after preview")
        if current["source_list_sha256"] != plan["source_list_sha256"]:
            self.store.finish_update(plan_id, target["vehicle_id"], "released", "prewrite_snapshot_mismatch")
            raise UpdateConflict("Full fueling snapshot changed after preview")

        # Revalidate the API destination and local administrative token directly
        # before the single mutation request; neither is inferred from an old plan.
        try:
            current_origin, current_base = self._destination()
            client = self._client()
        except Exception:
            self.store.finish_update(plan_id, target["vehicle_id"], "released", "pre_mutation_configuration_invalid")
            raise UpdateConflict("Spritmonitor configuration is invalid before mutation") from None
        if (current_origin != target["api_origin"] or current_base != target["api_base_url"]
                or self.settings.sm_vehicle_id != target["vehicle_id"]):
            self.store.finish_update(plan_id, target["vehicle_id"], "released", "destination_changed_pre_mutation")
            raise UpdateConflict("Spritmonitor destination changed before mutation")
        client_vehicle = getattr(client, "vehicle_id", target["vehicle_id"])
        if client_vehicle != target["vehicle_id"]:
            self.store.finish_update(plan_id, target["vehicle_id"], "released", "vehicle_destination_mismatch")
            raise UpdateConflict("Spritmonitor client vehicle changed before mutation")

        # From reservation onward any crash/network uncertainty leaves the durable
        # vehicle lock set. There is intentionally no retry or automatic expiry.
        try:
            status, response = client.update_fueling(
                target["tank_id"], target["fueling_id"], plan["payload"])
        except Exception:
            self.store.finish_update(plan_id, target["vehicle_id"], "unknown", "request_outcome_unknown")
            raise UpdateOutcomeUncertain("Update outcome is uncertain; vehicle locked for reconciliation; do not retry") from None
        if status != 200:
            self.store.finish_update(plan_id, target["vehicle_id"], "unknown", "http_status")
            raise UpdateOutcomeUncertain("Update result is uncertain; vehicle locked for reconciliation")
        if isinstance(response, dict) and type(response.get("errors")) is int and response["errors"] > 0:
            self.store.finish_update(plan_id, target["vehicle_id"], "rejected", "documented_rejection")
            raise UpdateOutcomeUncertain("Spritmonitor rejected the update; vehicle locked for reconciliation; do not retry")
        response_target_matches = False
        if isinstance(response, dict):
            documented_keys = {"errors", "errormessages", "id", "success"}
            target_id_matches = (
                "id" not in response
                or _canonical_spritmonitor_id(response["id"]) == str(target["fueling_id"])
            )
            documented_success = (
                set(response).issubset(documented_keys)
                and type(response.get("errors")) is int and response["errors"] == 0
                and ("success" not in response or response["success"] is True)
                and all(key not in response or _empty_error_indicator(response[key])
                        for key in ("errormessages",))
                and target_id_matches
            )
            id_only = (set(response) == {"id"} and target_id_matches)
            response_target_matches = documented_success or id_only

        # Always read fresh plural list after success-shaped, id-only, or ambiguous response.
        try:
            readback = self._read_list()
            reread = [item for item in readback if _canonical_spritmonitor_id(item.get("id"))
                      == str(target["fueling_id"])]
            if len(reread) != 1:
                raise ValueError("id")
            actual = reread[0]
            expected_record = plan["source_snapshot"]
            actual_record = _json_value(actual)
            for key, value in expected_record.items():
                if key in {"cost", "cost_converted"}:
                    continue
                if key not in actual_record or not _same_visible_field(key, value, actual_record[key]):
                    raise ValueError("field")
            if Decimal(str(actual.get("cost"))) != Decimal(plan["before_after"]["new_price"]):
                raise ValueError("price")
            if not response_target_matches:
                raise ValueError("response_id")
        except Exception:
            self.store.finish_update(plan_id, target["vehicle_id"], "unknown", "readback_mismatch_or_failed")
            raise UpdateOutcomeUncertain("Update outcome is unknown; vehicle locked for explicit reconciliation; do not retry") from None

        hidden = any(risk["code"] in {"hidden_fields_not_reconstructible", "unknown_fields_not_representable",
                                       "derived_field_unverified"}
                     for risk in plan["risks"])
        result_status = "succeeded_unverified" if hidden else "succeeded"
        self.store.finish_update(plan_id, target["vehicle_id"], result_status,
                                 "fresh_readback_price_and_visible_fields_match")
        return {"status": result_status, "fueling_id": target["fueling_id"],
                "price": plan["before_after"]["new_price"],
                "warning": "Readback matched non-derived visible fields; converted cost, hidden/unreturned fields and external concurrent edits remain unverified."}


__all__ = ["UpdateService", "UpdateConflict", "UpdateOutcomeUncertain"]
