"""Read-only-by-default TeslaMate to Spritmonitor synchronization logic."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests
from starlette.responses import PlainTextResponse

MAX_FUELINGS_SCAN = 10_000


def _normalize_host(host: str) -> str | None:
    """Return a canonical hostname from an HTTP Host value, or None if malformed."""
    if not isinstance(host, str) or not host or host != host.strip():
        return None
    try:
        parsed = urlsplit(f"//{host}")
        if (parsed.path or parsed.query or parsed.fragment or parsed.username is not None
                or parsed.password is not None or parsed.netloc.endswith(":")):
            return None
        # Accessing port validates syntax and range. Ports do not alter host allowlisting.
        _ = parsed.port
        hostname = parsed.hostname
    except ValueError:
        return None
    if not hostname:
        return None
    hostname = hostname.lower()
    if hostname.endswith("."):
        hostname = hostname[:-1]
    try:
        return ipaddress.ip_address(hostname).compressed
    except ValueError:
        labels = hostname.split(".")
        if any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
               or not all(character.isalnum() or character == "-" for character in label)
               for label in labels):
            return None
        return hostname


class StrictAllowedHostMiddleware:
    """Reject HTTP requests unless exactly one Host header matches explicit allowlist."""

    def __init__(self, app: Any, allowed_hosts: list[str] | tuple[str, ...] | set[str]):
        self.app = app
        normalized_hosts = [_normalize_host(value) for value in allowed_hosts]
        if not normalized_hosts or any(value is None for value in normalized_hosts):
            raise ValueError("SYNC_ALLOWED_HOSTS must contain only valid hostnames")
        self.allowed_hosts = frozenset(normalized_hosts)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            host_headers = [value for name, value in scope.get("headers", []) if name.lower() == b"host"]
            try:
                host = host_headers[0].decode("ascii") if len(host_headers) == 1 else ""
            except UnicodeDecodeError:
                host = ""
            normalized = _normalize_host(host)
            if normalized not in self.allowed_hosts:
                response = PlainTextResponse("Invalid Host header", status_code=400)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _raise_for_status_without_redirects(response: requests.Response) -> None:
    status = response.status_code
    if 300 <= status < 400:
        raise SyncError(f"Upstream returned HTTP {status} redirect; refusing to follow it")
    response.raise_for_status()


class SyncError(RuntimeError):
    pass


class UnsafeWrite(SyncError):
    pass


class TeslaMateReader(Protocol):
    def charges(self) -> list[dict[str, Any]]: ...


class SpritmonitorClient(Protocol):
    def fuelings(self) -> list[dict[str, Any]]: ...
    def add_fueling(self, values: dict[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Settings:
    teslamate_url: str
    teslamate_car_id: int | None
    sm_url: str
    sm_vehicle_id: int | None
    sm_tank_id: int | None
    sm_fuelsort_id: int | None
    sm_bearer_token: str
    sm_application_id: str
    sync_api_token: str
    timezone: str
    database_path: str

    @classmethod
    def from_env(cls) -> "Settings":
        def integer(name: str) -> int | None:
            value = os.getenv(name, "").strip()
            return int(value) if value else None

        return cls(
            teslamate_url=os.getenv("TESLAMATE_API_URL", "").rstrip("/"),
            teslamate_car_id=integer("TESLAMATE_CAR_ID"),
            sm_url=os.getenv("SPRITMONITOR_API_URL", "https://api.spritmonitor.de/v1").rstrip("/"),
            sm_vehicle_id=integer("SPRITMONITOR_VEHICLE_ID"),
            sm_tank_id=integer("SPRITMONITOR_TANK_ID"),
            sm_fuelsort_id=integer("SPRITMONITOR_FUELSORT_ID"),
            sm_bearer_token=os.getenv("SPRITMONITOR_BEARER_TOKEN", ""),
            sm_application_id=os.getenv("SPRITMONITOR_APPLICATION_ID", ""),
            sync_api_token=os.getenv("SYNC_API_TOKEN", ""),
            timezone=os.getenv("LOCAL_TIMEZONE", "UTC"),
            database_path=os.getenv("DATABASE_PATH", "/data/sync.sqlite3"),
        )

    def validate_read(self) -> None:
        if not self.teslamate_url:
            raise SyncError("TESLAMATE_API_URL is required")
        if self.teslamate_car_id is None:
            raise SyncError("TESLAMATE_CAR_ID is required")
        if not self.sm_vehicle_id:
            raise SyncError("SPRITMONITOR_VEHICLE_ID is required")
        if not self.sm_bearer_token or not self.sm_application_id:
            raise SyncError("Spritmonitor bearer token and application ID are required")
        try:
            ZoneInfo(self.timezone)
        except Exception as exc:
            raise SyncError(f"Invalid LOCAL_TIMEZONE: {self.timezone}") from exc

    def validate_write(self) -> None:
        self.validate_read()
        if not self.sm_tank_id or not self.sm_fuelsort_id:
            raise SyncError("SPRITMONITOR_TANK_ID and SPRITMONITOR_FUELSORT_ID are required for writes")
        if not self.sync_api_token:
            raise SyncError("Writes are disabled until SYNC_API_TOKEN is configured")
        if len(self.sync_api_token) < 32:
            raise SyncError("SYNC_API_TOKEN must be at least 32 characters")


class TeslaMateApi:
    """Client for TeslaMateApi's documented paged /charges endpoint."""

    def __init__(self, base_url: str, car_id: int, session: requests.Session | None = None):
        self.base_url = base_url.rstrip("/")
        self.car_id = car_id
        self.session = session or requests.Session()
        self.length_unit: str | None = None

    def charges(self) -> list[dict[str, Any]]:
        all_charges: list[dict[str, Any]] = []
        seen_charge_ids: set[str] = set()
        page, page_size = 1, 100
        while page <= 100:
            url = f"{self.base_url}/api/v1/cars/{self.car_id}/charges"
            response = self.session.get(url, params={"page": page, "show": page_size},
                                        timeout=(5, 30), allow_redirects=False)
            _raise_for_status_without_redirects(response)
            payload = response.json()
            try:
                charges = payload["data"]["charges"]
                unit = payload["data"]["units"]["unit_of_length"]
            except (TypeError, KeyError) as exc:
                raise SyncError("TeslaMateApi response did not contain data.charges and data.units.unit_of_length") from exc
            if not isinstance(charges, list):
                raise SyncError("TeslaMateApi data.charges was not an array")
            if any(not isinstance(charge, dict) or charge.get("charge_id") is None for charge in charges):
                raise SyncError("TeslaMateApi charge is missing its documented charge_id")
            for charge in charges:
                charge_id = str(charge["charge_id"])
                if charge_id in seen_charge_ids:
                    raise SyncError("TeslaMateApi pagination returned a repeated charge_id; refusing to double-count kWh")
                seen_charge_ids.add(charge_id)
            if unit not in {"km", "mi"} or (self.length_unit is not None and unit != self.length_unit):
                raise SyncError("TeslaMateApi returned an unknown or inconsistent odometer unit")
            self.length_unit = unit
            all_charges.extend(charges)
            if len(charges) < page_size:
                return all_charges
            page += 1
        raise SyncError("TeslaMateApi returned 10,000+ charges; refusing an incomplete preview")


class SpritmonitorApi:
    """Spritmonitor uses Bearer + APPLICATION-ID; adding entries is a GET request."""

    def __init__(self, base_url: str, vehicle_id: int, bearer: str, application_id: str,
                 session: requests.Session | None = None):
        self.base_url = base_url.rstrip("/")
        self.vehicle_id = vehicle_id
        self.session = session or requests.Session()
        self.headers = {
            "Authorization": f"Bearer {bearer}",
            "APPLICATION-ID": application_id,
            "Accept": "application/json",
            "User-Agent": "TeslaMate-Spritmonitor-Sync/1.0",
        }

    def fuelings(self) -> list[dict[str, Any]]:
        all_fuelings: list[dict[str, Any]] = []
        # The official sample defaults to limit=15/offset=0; the API reference documents
        # these two parameters and returns a JSON array ordered newest first.
        offset, limit = 0, 15
        first_page_ids: list[str] | None = None
        seen_ids: set[str] = set()
        while True:
            url = f"{self.base_url}/vehicle/{self.vehicle_id}/fuelings.json"
            response = self.session.get(url, params={"limit": limit, "offset": offset},
                                        headers=self.headers, timeout=(5, 30), allow_redirects=False)
            _raise_for_status_without_redirects(response)
            payload = response.json()
            if not isinstance(payload, list):
                raise SyncError("Spritmonitor fuelings response was not an array")
            if len(payload) > limit or any(not isinstance(item, dict) for item in payload):
                raise SyncError("Spritmonitor fuelings response did not match the documented page shape")
            page_ids = []
            for item in payload:
                entry_id = item.get("id")
                if entry_id is None:
                    raise SyncError("Spritmonitor fueling is missing its documented id; duplicate check is unsafe")
                normalized_id = str(entry_id)
                if normalized_id in seen_ids:
                    raise SyncError("Spritmonitor pagination returned a repeated entry id; refusing an incomplete snapshot")
                seen_ids.add(normalized_id)
                page_ids.append(normalized_id)
            if first_page_ids is None:
                first_page_ids = page_ids
            all_fuelings.extend(payload)
            if not payload:
                if len(all_fuelings) >= MAX_FUELINGS_SCAN:
                    raise SyncError("Reached the Spritmonitor history scan ceiling; completeness cannot be proven")
                # Offset pagination has no snapshot token. Detect additions/removals at the head
                # while walking pages instead of trusting an inconsistent list.
                first_response = self.session.get(url, params={"limit": limit, "offset": 0},
                                                  headers=self.headers, timeout=(5, 30), allow_redirects=False)
                _raise_for_status_without_redirects(first_response)
                first_payload = first_response.json()
                if (not isinstance(first_payload, list) or len(first_payload) > limit
                        or any(not isinstance(item, dict) or item.get("id") is None for item in first_payload)
                        or [str(item["id"]) for item in first_payload] != first_page_ids):
                    raise SyncError("Spritmonitor entries changed during pagination; retry preview")
                return all_fuelings
            offset += len(payload)
            if offset > MAX_FUELINGS_SCAN:
                raise SyncError("Spritmonitor has 10,000+ entries; refusing an incomplete duplicate check")

    def add_fueling(self, values: dict[str, Any]) -> dict[str, Any]:
        if values.get("price") is not None:
            raise UnsafeWrite("This service deliberately does not invent or transfer uncertain costs")
        url = f"{self.base_url}/vehicle/{self.vehicle_id}/tank/{values.pop('tank_id')}/fueling.json"
        # No retries: Spritmonitor's mutation endpoint is GET and has no idempotency key.
        response = self.session.get(url, params=values, headers=self.headers,
                                    timeout=(5, 30), allow_redirects=False)
        _raise_for_status_without_redirects(response)
        payload = response.json()
        if not isinstance(payload, dict) or "errors" not in payload:
            raise SyncError("Spritmonitor write outcome is ambiguous (missing errors field)")
        if payload.get("errors") != 0:
            raise SyncError(f"Spritmonitor rejected the entry: {payload.get('errormessages', {})}")
        return payload


class StateStore:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tire_history (
                    effective_date TEXT PRIMARY KEY,
                    tire_type TEXT NOT NULL CHECK(tire_type IN ('summertires','wintertires','allyeartires'))
                );
                CREATE TABLE IF NOT EXISTS trailer_days (
                    day TEXT PRIMARY KEY,
                    has_trailer INTEGER NOT NULL CHECK(has_trailer IN (0,1))
                );
                CREATE TABLE IF NOT EXISTS writes (
                    candidate_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    detail TEXT,
                    snapshot_quantity REAL,
                    snapshot_charge_ids TEXT,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)
            trailer_columns = {row["name"] for row in db.execute("PRAGMA table_info(trailer_days)")}
            if "has_trailer" not in trailer_columns:
                # Rows created by the older service were explicit trailer-positive days.
                db.execute("ALTER TABLE trailer_days ADD COLUMN has_trailer INTEGER NOT NULL DEFAULT 1")
            write_columns = {row["name"] for row in db.execute("PRAGMA table_info(writes)")}
            if "snapshot_quantity" not in write_columns:
                db.execute("ALTER TABLE writes ADD COLUMN snapshot_quantity REAL")
            if "snapshot_charge_ids" not in write_columns:
                db.execute("ALTER TABLE writes ADD COLUMN snapshot_charge_ids TEXT")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def tires(self) -> list[dict[str, str]]:
        with self._connect() as db:
            return [dict(row) for row in db.execute("SELECT effective_date, tire_type FROM tire_history ORDER BY effective_date")]

    def set_tire(self, effective_date: date, tire_type: str) -> None:
        if tire_type not in {"summertires", "wintertires", "allyeartires"}:
            raise ValueError("tire_type must be summertires, wintertires, or allyeartires")
        with self._connect() as db:
            db.execute("INSERT INTO tire_history(effective_date,tire_type) VALUES (?,?) ON CONFLICT(effective_date) DO UPDATE SET tire_type=excluded.tire_type",
                       (effective_date.isoformat(), tire_type))

    def tire_for(self, day: date) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT tire_type FROM tire_history WHERE effective_date <= ? ORDER BY effective_date DESC LIMIT 1",
                             (day.isoformat(),)).fetchone()
            return row["tire_type"] if row else None

    def trailer_days(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            return [{"date": row["day"], "trailer": bool(row["has_trailer"])}
                    for row in db.execute("SELECT day, has_trailer FROM trailer_days ORDER BY day")]

    def set_trailer_day(self, day: date, enabled: bool) -> None:
        with self._connect() as db:
            db.execute("INSERT INTO trailer_days(day,has_trailer) VALUES (?,?) "
                       "ON CONFLICT(day) DO UPDATE SET has_trailer=excluded.has_trailer",
                       (day.isoformat(), int(enabled)))

    def clear_trailer_day(self, day: date) -> None:
        """Remove confirmation; absence then means unknown, not no trailer."""
        with self._connect() as db:
            db.execute("DELETE FROM trailer_days WHERE day=?", (day.isoformat(),))

    def write_status(self, candidate_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT status, detail, snapshot_quantity, snapshot_charge_ids FROM writes WHERE candidate_id=?", (candidate_id,)).fetchone()
            if not row:
                return None
            result = dict(row)
            if result["snapshot_charge_ids"]:
                result["snapshot_charge_ids"] = json.loads(result["snapshot_charge_ids"])
            return result

    def reserve_write(self, candidate_id: str, quantity: float, charge_ids: list[str]) -> bool:
        with self._connect() as db:
            cursor = db.execute("INSERT OR IGNORE INTO writes(candidate_id,status,detail,snapshot_quantity,snapshot_charge_ids) "
                                "VALUES (?, 'pending', 'request reserved before network call', ?, ?)",
                                (candidate_id, quantity, json.dumps(charge_ids)))
            return cursor.rowcount == 1

    def finish_write(self, candidate_id: str, status: str, detail: str) -> None:
        with self._connect() as db:
            db.execute("UPDATE writes SET status=?, detail=?, updated_at=CURRENT_TIMESTAMP WHERE candidate_id=?",
                       (status, detail[:1000], candidate_id))


def _as_number(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _charge_date(charge: dict[str, Any], timezone: ZoneInfo) -> date | None:
    value = charge.get("start_date")
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone)
        return dt.date()
    except ValueError:
        return None


def _fueling_date(fueling: dict[str, Any]) -> date | None:
    raw = fueling.get("date")
    if not isinstance(raw, str):
        return None
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _candidate_id(odometer: int) -> str:
    # A same-odometer group can grow as TeslaMate receives more sessions. Keep its id stable
    # even if its oldest date, charge IDs, or summed energy changes.
    identity = json.dumps([odometer], separators=(",", ":"))
    return hashlib.sha256(identity.encode()).hexdigest()[:24]


def make_groups(charges: list[dict[str, Any]], timezone_name: str) -> list[dict[str, Any]]:
    """Aggregate completed sessions with the same rounded kilometre reading."""
    timezone = ZoneInfo(timezone_name)
    grouped: dict[int, list[tuple[dict[str, Any], date, Decimal]]] = {}
    invalid: list[dict[str, Any]] = []
    for charge in charges:
        energy = _as_number(charge.get("charge_energy_added"))
        odometer = _as_number(charge.get("odometer"))
        day = _charge_date(charge, timezone)
        if energy is None or energy <= 0 or odometer is None or odometer <= 0 or day is None or charge.get("charge_id") is None:
            invalid.append({"charge_id": charge.get("charge_id"), "reason": "missing or invalid charge ID, date, odometer, or charge_energy_added"})
            continue
        if charge.get("end_date") in (None, ""):
            invalid.append({"charge_id": charge.get("charge_id"), "reason": "charge has not completed"})
            continue
        unit = str(charge.get("units", {}).get("unit_of_length", "km")).lower() if isinstance(charge.get("units"), dict) else "km"
        # The official charges response carries units at the envelope level. An optional caller
        # may stamp this per charge; conversion is otherwise handled by build_preview().
        if unit == "mi":
            odometer *= Decimal("1.609344")
        elif unit != "km":
            raise SyncError("Unknown TeslaMate odometer unit; refusing to create kilometer records")
        km = int(odometer.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        grouped.setdefault(km, []).append((charge, day, energy))

    groups = []
    for km, entries in sorted(grouped.items()):
        entries.sort(key=lambda item: (item[1], str(item[0].get("start_date", "")), str(item[0].get("charge_id", ""))))
        dates = sorted({day.isoformat() for _, day, _ in entries})
        ids = [str(item[0].get("charge_id", "")) for item in entries]
        quantity = sum((energy for _, _, energy in entries), Decimal("0"))
        groups.append({
            "candidate_id": _candidate_id(km),
            "charge_ids": ids,
            "date": entries[0][1],
            "dates": dates,
            "odometer_km": km,
            "quantity_kwh": float(quantity.quantize(Decimal("0.001"))),
            "multi_day_group": len(dates) > 1,
        })
    for bad in invalid:
        groups.append({"charge_ids": [str(bad["charge_id"])], "status": "blocked", "reason": bad["reason"]})
    return sorted(groups, key=lambda group: (
        group.get("date", date.max), group.get("odometer_km", 0), group.get("candidate_id", "")
    ))


def _write_values(candidate: dict[str, Any], settings: Settings) -> dict[str, Any]:
    return {
        "tank_id": settings.sm_tank_id,
        "date": datetime.strptime(candidate["date"], "%Y-%m-%d").strftime("%d.%m.%Y"),
        "type": "notfull",
        "odometer": candidate["odometer_km"],
        "trip": candidate["trip_km"],
        "quantity": candidate["quantity_kwh"],
        "quantityunitid": 5,
        "fuelsortid": settings.sm_fuelsort_id,
        "attributes": ",".join(candidate["attributes"]),
    }


def _write_fingerprint(candidate: dict[str, Any], settings: Settings) -> str:
    """Bind confirmation to the displayed group, derived interval and exact write payload."""
    confirmed_content = {
        "candidate_id": candidate["candidate_id"],
        "charge_ids": candidate["charge_ids"],
        "dates": candidate["dates"],
        "quantity_kwh": candidate["quantity_kwh"],
        "odometer_km": candidate["odometer_km"],
        "trip_km": candidate["trip_km"],
        "tire_type": candidate["tire_type"],
        "trailer_period": candidate["trailer_period"],
        "attributes": candidate["attributes"],
        "destination": {"sm_url": settings.sm_url, "sm_vehicle_id": settings.sm_vehicle_id},
        "write_values": _write_values(candidate, settings),
    }
    encoded = json.dumps(confirmed_content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_preview(charges: list[dict[str, Any]], fuelings: list[dict[str, Any]], store: StateStore,
                  settings: Settings, length_unit: str = "km") -> dict[str, Any]:
    # TeslaMateApi's envelope-level unit is authoritative (not present on each charge).
    normalized_charges = []
    for item in charges:
        row = dict(item)
        row["units"] = {"unit_of_length": length_unit}
        normalized_charges.append(row)
    groups = make_groups(normalized_charges, settings.timezone)
    parsed_existing = [(f, _fueling_date(f), _as_number(f.get("odometer"))) for f in fuelings]
    valid_existing = [(f, day, odo) for f, day, odo in parsed_existing if day is not None]
    unknown_existing = any(day is None or odo is None or f.get("id") is None for f, day, odo in parsed_existing)
    latest = max(valid_existing, key=lambda item: (item[1], item[2] or Decimal("-1"))) if valid_existing else None
    inconsistent_existing_odometer = bool(latest and any(
        odo is not None and latest[2] is not None and odo > latest[2] for _, _, odo in parsed_existing
    ))
    trailer_days = {entry["date"]: entry["trailer"] for entry in store.trailer_days()}
    tire_rows = store.tires()
    warnings = ["TeslaMateApi does not provide reliable cost data for this integration; price/currency are omitted."]
    boundary = None
    if latest:
        fueling, day, odo = latest
        boundary = {"uncertain": True, "date": day.isoformat(), "odometer": float(odo) if odo is not None else None,
                    "spritmonitor_id": fueling.get("id"),
                    "reason": "Latest existing entry is a boundary: same-date/same-odometer charges require manual review and are never auto-written."}
    if unknown_existing:
        warnings.append("At least one existing Spritmonitor entry has an unknown id, date, or odometer; all writes are blocked until records can be reviewed.")
    if inconsistent_existing_odometer:
        warnings.append("Spritmonitor odometers do not increase with entry dates; all writes are blocked until the history is reviewed.")

    # Every proposed interval is calculated from the real latest Spritmonitor entry.
    # Candidates are not projected as though an earlier proposal had already been written.
    last_odo = latest[2] if latest else None
    last_day = latest[1] if latest else None
    candidate_dates: set[date] = set()
    invalid_groups_exist = any(group.get("status") == "blocked" for group in groups)
    earlier_candidate_exists = False
    for group in groups:
        if group.get("status") == "blocked":
            continue
        day = group["date"]
        group_last_day = date.fromisoformat(group["dates"][-1])
        historical_or_boundary = False
        if latest:
            latest_day, latest_odo = latest[1], latest[2]
            rounded_latest_odo = (int(latest_odo.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                                  if latest_odo is not None else None)
            group_odo = Decimal(group["odometer_km"])
            # Valid groups demonstrably before the existing history, and the boundary
            # group itself, remain visible for review but are not pending writes.
            historical_or_boundary = (
                (group_last_day < latest_day and latest_odo is not None and group_odo < latest_odo)
                or (day == latest_day and group_last_day == latest_day)
                or (group_last_day <= latest_day and rounded_latest_odo == group["odometer_km"])
            )
        tire = store.tire_for(day)
        group["date"] = day.isoformat()
        group["tire_type"] = tire
        interval_days: list[date] = []
        if last_day is not None:
            current = last_day + timedelta(days=1)
            if current > day and current - timedelta(days=1) == day:
                current = day
            while current <= day:
                interval_days.append(current)
                current += timedelta(days=1)
        missing_trailer_days = [d.isoformat() for d in interval_days if d.isoformat() not in trailer_days]
        trailer_confirmed = last_day is not None and not missing_trailer_days and day >= last_day
        # Trailer days are affirmative-only: an unrecorded day defaults to no trailer.
        # Keep the legacy completeness fields in the preview for API compatibility, but
        # evaluate trailer use over the whole known interval regardless of missing rows.
        trailer_used = any(trailer_days.get(d.isoformat(), False) for d in interval_days)
        group["trailer_period"] = {
            "start_exclusive": last_day.isoformat() if last_day else None,
            "end_inclusive": day.isoformat(),
            "days_checked": [d.isoformat() for d in interval_days],
            "missing_days": missing_trailer_days if last_day is not None else [],
            "confirmed": trailer_confirmed,
            "trailer": trailer_used,
        }
        group["trailer"] = trailer_used
        group["attributes"] = [value for value in [tire, "trailer" if trailer_used is True else None] if value]
        group["price"] = None
        group["cost_note"] = "Omitted: no verified cost source"
        group["trip_km"] = None
        reasons: list[str] = []
        if unknown_existing:
            reasons.append("an existing Spritmonitor record has an unknown id, date, or odometer")
        if inconsistent_existing_odometer:
            reasons.append("existing Spritmonitor odometer history is inconsistent with dates")
        if invalid_groups_exist:
            reasons.append("an earlier or unorderable TeslaMate group is missing or invalid")
        if earlier_candidate_exists and not historical_or_boundary:
            reasons.append("an earlier TeslaMate candidate has not been written; only the first safe candidate may be confirmed")
        if group["multi_day_group"]:
            reasons.append("same odometer spans multiple dates; date/tire/trailer attribution is uncertain")
        if not tire:
            reasons.append("no tire type configured for this effective date")
        if latest and ((day == latest[1]) or (latest[2] is not None and group["odometer_km"] == int(latest[2].quantize(Decimal("1"), rounding=ROUND_HALF_UP)))):
            reasons.append("existing latest-entry boundary is uncertain")
        elif latest and (day < latest[1] or (latest[2] is not None and Decimal(group["odometer_km"]) <= latest[2])):
            reasons.append("charge is not strictly after the latest Spritmonitor record")
        if last_odo is None:
            reasons.append("no previous odometer exists to calculate trip distance")
        else:
            trip = Decimal(group["odometer_km"]) - last_odo
            if trip <= 0:
                reasons.append("trip distance is not positive")
            else:
                group["trip_km"] = float(trip.quantize(Decimal("0.1")))
        # An existing record at the same date or odometer may have been recorded with a different
        # quantity. Do not treat a fuzzy match as permission to update or create another record.
        for existing, existing_day, existing_odo in parsed_existing:
            if existing_day == day or (existing_odo is not None and int(existing_odo.quantize(Decimal("1"), rounding=ROUND_HALF_UP)) == group["odometer_km"]):
                reasons.append("possible duplicate matches an existing entry; existing records are never modified")
                break
        if day in candidate_dates:
            reasons.append("another TeslaMate group on this date may duplicate a Spritmonitor entry")
        candidate_dates.add(day)
        journal = store.write_status(group["candidate_id"])
        if journal:
            reasons.append(f"write previously attempted; journal status is {journal['status']} and it will not be retried")
            group["write_status"] = journal
            previous_ids = set(journal.get("snapshot_charge_ids") or [])
            current_ids = set(group["charge_ids"])
            previous_quantity = journal.get("snapshot_quantity")
            quantity_delta = (group["quantity_kwh"] - previous_quantity) if previous_quantity is not None else None
            if current_ids != previous_ids or (quantity_delta is not None and abs(quantity_delta) >= 0.001):
                group["group_growth"] = {
                    "changed_since_write_attempt": True,
                    "new_charge_ids": sorted(current_ids - previous_ids),
                    "removed_charge_ids": sorted(previous_ids - current_ids),
                    "quantity_delta_kwh": round(quantity_delta, 3) if quantity_delta is not None else None,
                    "action": "manual review; existing Spritmonitor entries are never amended and this group will not be rewritten",
                }
                reasons.append("same-odometer group changed after a write attempt; new group contents remain visible for manual review")
        group["status"] = "eligible_for_explicit_write" if not reasons else "review_required"
        group["reasons"] = reasons
        group["write_fingerprint"] = _write_fingerprint(group, settings)
        # Historical and boundary groups already represented by Spritmonitor do not
        # block new work. An unresolved candidate after that boundary must block later
        # candidates until a write is reflected in a fresh upstream snapshot.
        if not historical_or_boundary:
            earlier_candidate_exists = True

    return {
        "mode": "read_only_preview",
        "boundary": boundary,
        "items": groups,
        "warnings": warnings,
        "tire_history": tire_rows,
        "trailer_days": [{"date": day, "trailer": status} for day, status in sorted(trailer_days.items())],
    }


class Synchronizer:
    def __init__(self, settings: Settings, store: StateStore, teslamate: TeslaMateReader | None = None,
                 spritmonitor: SpritmonitorClient | None = None):
        self.settings, self.store = settings, store
        self.teslamate, self.spritmonitor = teslamate, spritmonitor

    def _clients(self) -> tuple[TeslaMateReader, SpritmonitorClient]:
        self.settings.validate_read()
        tm = self.teslamate or TeslaMateApi(self.settings.teslamate_url, self.settings.teslamate_car_id)
        sm = self.spritmonitor or SpritmonitorApi(self.settings.sm_url, self.settings.sm_vehicle_id,
                                                  self.settings.sm_bearer_token, self.settings.sm_application_id)
        return tm, sm

    def preview(self) -> dict[str, Any]:
        tm, sm = self._clients()
        charges = tm.charges()
        fuelings = sm.fuelings()
        # TeslaMateApi reports the configured distance unit in data.units.
        length_unit = "km"
        if isinstance(tm, TeslaMateApi):
            length_unit = tm.length_unit or ""
        return build_preview(charges, fuelings, self.store, self.settings, length_unit)

    def write(self, candidate_id: str, fingerprint: str, confirmed: bool) -> dict[str, Any]:
        if not confirmed:
            raise UnsafeWrite("confirm=true is required; writes are never triggered by preview")
        if not isinstance(fingerprint, str) or len(fingerprint) != 64:
            raise UnsafeWrite("a 64-character preview fingerprint is required")
        self.settings.validate_write()
        if self.store.write_status(candidate_id):
            raise UnsafeWrite("this candidate has already been attempted; refusing retry")
        # Always refresh both sources immediately before a write. This is a second duplicate check,
        # but cannot eliminate a concurrent external write between this check and Spritmonitor.
        preview = self.preview()
        candidate = next((item for item in preview["items"] if item.get("candidate_id") == candidate_id), None)
        if candidate is None:
            raise UnsafeWrite("candidate no longer exists in the latest preview")
        if candidate["status"] != "eligible_for_explicit_write":
            raise UnsafeWrite("candidate is not safe to write: " + "; ".join(candidate.get("reasons", [])))
        if not hmac.compare_digest(candidate["write_fingerprint"], fingerprint):
            raise UnsafeWrite("preview content changed; review the latest preview and confirm its fingerprint")
        if self.store.write_status(candidate_id):
            raise UnsafeWrite("this candidate has already been attempted; refusing retry")
        _, sm = self._clients()
        reserved = self.store.reserve_write(candidate_id, candidate["quantity_kwh"], candidate["charge_ids"])
        if not reserved:
            raise UnsafeWrite("another request already reserved this candidate")
        values = _write_values(candidate, self.settings)
        try:
            result = sm.add_fueling(values)
        except Exception as exc:
            # A timeout/connection loss could mean the remote service stored the record. Never retry.
            self.store.finish_write(candidate_id, "unknown", f"outcome uncertain: {type(exc).__name__}: {exc}")
            raise SyncError("Spritmonitor write outcome is uncertain; candidate is locked against retry") from exc
        self.store.finish_write(candidate_id, "succeeded", json.dumps(result, ensure_ascii=False))
        return {"candidate_id": candidate_id, "status": "succeeded", "result": result}
