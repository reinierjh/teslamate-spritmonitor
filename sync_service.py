"""Read-only-by-default TeslaMate to Spritmonitor synchronization logic."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone as datetime_timezone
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
    def charge_details(self, charge_id: Any) -> dict[str, Any]: ...


class SpritmonitorClient(Protocol):
    def fuelings(self) -> list[dict[str, Any]]: ...
    def currencies(self) -> list[dict[str, Any]]: ...
    def units(self) -> dict[str, Any]: ...
    def vehicles(self) -> list[dict[str, Any]]: ...
    def add_fueling(self, values: dict[str, Any]) -> dict[str, Any]: ...


def _validate_charge_detail_response(payload: Any, car_id: Any, charge_id: Any) -> dict[str, Any]:
    """Validate the current TeslaMateApi GET /charges/:charge_id response contract."""
    if not isinstance(payload, dict):
        raise SyncError("TeslaMateApi charge details response was not an object")
    if any(key in payload and payload[key] not in (None, [], {}, "") for key in ("error", "errors")):
        raise SyncError("TeslaMateApi charge details returned an error payload")
    data = payload.get("data")
    car = data.get("car") if isinstance(data, dict) else None
    charge = data.get("charge") if isinstance(data, dict) else None
    if not isinstance(car, dict):
        raise SyncError("TeslaMateApi charge details response did not contain data.car")
    if not isinstance(charge, dict):
        raise SyncError("TeslaMateApi charge details response did not contain data.charge")

    def same_identifier(actual: Any, expected: Any) -> bool:
        return (actual is not None and not isinstance(actual, bool)
                and str(actual) == str(expected))

    if not same_identifier(car.get("car_id"), car_id):
        raise SyncError("TeslaMateApi charge details car_id did not match the requested car")
    if not same_identifier(charge.get("charge_id"), charge_id):
        raise SyncError("TeslaMateApi charge details charge_id did not match the requested charge")
    detail_rows = charge.get("charge_details")
    if not isinstance(detail_rows, list):
        raise SyncError("TeslaMateApi data.charge.charge_details was not an array")
    for row in detail_rows:
        if not isinstance(row, dict):
            raise SyncError("TeslaMateApi charge_details entry was not an object")
        fast_info = row.get("fast_charger_info")
        charger_info = row.get("charger_details")
        if (not isinstance(fast_info, dict) or "fast_charger_present" not in fast_info
                or (fast_info["fast_charger_present"] is not None
                    and type(fast_info["fast_charger_present"]) is not bool)):
            raise SyncError("TeslaMateApi fast_charger_info.fast_charger_present had an invalid shape")
        if not isinstance(charger_info, dict) or "charger_power" not in charger_info:
            raise SyncError("TeslaMateApi charger_details.charger_power was missing")
        power = charger_info["charger_power"]
        if power is not None and (isinstance(power, bool) or not isinstance(power, (int, float))
                                  or not Decimal(str(power)).is_finite()):
            raise SyncError("TeslaMateApi charger_details.charger_power had an invalid shape")
    return charge


@dataclass(frozen=True)
class Settings:
    teslamate_url: str
    teslamate_car_id: int | None
    sm_url: str
    sm_vehicle_id: int | None
    sm_tank_id: int | None
    sm_fuelsort_id: int | None
    sm_currency_id: int | None
    teslamate_cost_currency: str
    sm_bearer_token: str
    sm_application_id: str
    sync_api_token: str
    timezone: str
    database_path: str
    default_driving_style: str = ""
    default_streets: str = ""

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
            sm_currency_id=integer("SPRITMONITOR_CURRENCY_ID"),
            teslamate_cost_currency=os.getenv("TESLAMATE_COST_CURRENCY", "").strip(),
            sm_bearer_token=os.getenv("SPRITMONITOR_BEARER_TOKEN", ""),
            sm_application_id=os.getenv("SPRITMONITOR_APPLICATION_ID", ""),
            sync_api_token=os.getenv("SYNC_API_TOKEN", ""),
            timezone=os.getenv("LOCAL_TIMEZONE", "UTC"),
            database_path=os.getenv("DATABASE_PATH", "/data/sync.sqlite3"),
            default_driving_style=os.getenv("DEFAULT_DRIVING_STYLE", "").strip(),
            default_streets=os.getenv("DEFAULT_STREETS", "").strip(),
        )

    def validate_read(self) -> None:
        _configured_spritmonitor_defaults(self.default_driving_style, self.default_streets)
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
        if self.sm_currency_id is None or self.sm_currency_id < 0:
            raise SyncError("SPRITMONITOR_CURRENCY_ID must be explicitly configured (0 is valid)")
        if not self.teslamate_cost_currency:
            raise SyncError("TESLAMATE_COST_CURRENCY is required to identify TeslaMate charge costs")
        if not self.sync_api_token:
            raise SyncError("Writes are disabled until SYNC_API_TOKEN is configured")
        if len(self.sync_api_token) < 32:
            raise SyncError("SYNC_API_TOKEN must be at least 32 characters")


def _configured_spritmonitor_defaults(driving_style: str, streets: str) -> dict[str, Any]:
    """Validate defaults and describe their API representation for preview/write."""
    if not isinstance(driving_style, str) or driving_style not in {"", "slow", "normal", "fast"}:
        raise SyncError("DEFAULT_DRIVING_STYLE must be empty or one of: slow, normal, fast")
    if not isinstance(streets, str):
        raise SyncError("DEFAULT_STREETS must be empty or a comma-separated list of: city, autobahn, land")
    tokens = [value.strip() for value in streets.split(",")] if streets.strip() else []
    allowed_streets = {"city", "autobahn", "land"}
    if any(not value or value not in allowed_streets for value in tokens) or len(set(tokens)) != len(tokens):
        raise SyncError("DEFAULT_STREETS must contain unique values from: city, autobahn, land")
    result: dict[str, Any] = {}
    if driving_style:
        # Spritmonitor encodes driving style as one of the comma-separated
        # attributes; there is no standalone drivingstyle request parameter.
        result["attributes"] = [driving_style]
    if tokens:
        result["streets"] = ",".join(tokens)
    return result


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

    def charge_details(self, charge_id: Any) -> dict[str, Any]:
        """Fetch one charge's documented detail response, without following redirects."""
        url = f"{self.base_url}/api/v1/cars/{self.car_id}/charges/{charge_id}"
        response = self.session.get(url, timeout=(5, 30), allow_redirects=False)
        _raise_for_status_without_redirects(response)
        try:
            payload = response.json()
        except Exception as exc:
            raise SyncError("TeslaMateApi charge details response was not valid JSON") from exc
        _validate_charge_detail_response(payload, self.car_id, charge_id)
        # Keep the full envelope so consumers can validate data.car.car_id as well as
        # data.charge.charge_id rather than trusting this client to have done so.
        return payload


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
                if entry_id is None or entry_id == "":
                    # Keep malformed records available to read-only reconciliation. Their
                    # identity is ambiguous; content fingerprints only help verify the page
                    # head and are not used to deduplicate legitimate identical records.
                    token = "missing-id:" + hashlib.sha256(json.dumps(
                        item, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
                    ).encode("utf-8")).hexdigest()
                else:
                    token = "id:" + str(entry_id)
                    if token in seen_ids:
                        raise SyncError("Spritmonitor pagination returned a repeated entry id; refusing an incomplete snapshot")
                    seen_ids.add(token)
                page_ids.append(token)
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
                        or any(not isinstance(item, dict) for item in first_payload)):
                    raise SyncError("Spritmonitor entries changed during pagination; retry preview")
                current_head_ids = []
                for item in first_payload:
                    if item.get("id") is None or item.get("id") == "":
                        token = "missing-id:" + hashlib.sha256(json.dumps(
                            item, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
                        ).encode("utf-8")).hexdigest()
                    else:
                        token = "id:" + str(item["id"])
                    current_head_ids.append(token)
                if current_head_ids != first_page_ids:
                    raise SyncError("Spritmonitor entries changed during pagination; retry preview")
                return all_fuelings
            offset += len(payload)
            if offset > MAX_FUELINGS_SCAN:
                raise SyncError("Spritmonitor has 10,000+ entries; refusing an incomplete duplicate check")

    def currencies(self) -> list[dict[str, Any]]:
        """Fetch the official currency ID/name mapping; never infer an ID from locale."""
        response = self.session.get(f"{self.base_url}/currencies.json", headers=self.headers,
                                    timeout=(5, 30), allow_redirects=False)
        _raise_for_status_without_redirects(response)
        payload = response.json()
        if not isinstance(payload, list) or any(
            not isinstance(item, dict) or isinstance(item.get("id"), bool)
            or not isinstance(item.get("id"), int) or not isinstance(item.get("name"), str)
            for item in payload
        ):
            raise SyncError("Spritmonitor currencies response did not match the documented id/name array")
        return payload

    def units(self) -> dict[str, Any]:
        """Fetch and validate the official user-unit settings schema."""
        response = self.session.get(f"{self.base_url}/units.json", headers=self.headers,
                                    timeout=(5, 30), allow_redirects=False)
        _raise_for_status_without_redirects(response)
        payload = response.json()
        valid = (
            isinstance(payload, dict)
            and isinstance(payload.get("currency"), int) and not isinstance(payload.get("currency"), bool)
            and payload["currency"] >= 0
            and isinstance(payload.get("volume"), int) and not isinstance(payload.get("volume"), bool)
            and payload["volume"] in {1, 2, 3, 4}
            and isinstance(payload.get("mass"), int) and not isinstance(payload.get("mass"), bool)
            and payload["mass"] in {5, 6, 7}
            and isinstance(payload.get("electricity"), int) and not isinstance(payload.get("electricity"), bool)
            and payload["electricity"] in {8, 9, 10}
        )
        if not valid:
            raise SyncError("Spritmonitor /units.json response did not match the official units schema")
        return payload

    def vehicles(self) -> list[dict[str, Any]]:
        """Fetch vehicle metadata, whose documented tripunit is km or mi."""
        response = self.session.get(f"{self.base_url}/vehicles.json", headers=self.headers,
                                    timeout=(5, 30), allow_redirects=False)
        _raise_for_status_without_redirects(response)
        payload = response.json()
        if not isinstance(payload, list) or any(
            not isinstance(item, dict) or isinstance(item.get("id"), bool)
            or not isinstance(item.get("id"), int) for item in payload
        ):
            raise SyncError("Spritmonitor /vehicles.json response did not match the official vehicle schema")
        return payload

    def add_fueling(self, values: dict[str, Any]) -> dict[str, Any]:
        price = _as_number(values.get("price"))
        if price is None or price < 0:
            raise UnsafeWrite("A known, non-negative TeslaMate total cost is required for writes")
        currency_id = values.get("currencyid")
        if isinstance(currency_id, bool) or not isinstance(currency_id, int) or currency_id < 0:
            raise UnsafeWrite("A verified Spritmonitor currency ID is required for writes")
        if values.get("pricetype") != 0:
            raise UnsafeWrite("Spritmonitor price type must explicitly be 0 (total price)")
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


def _currency_name_matches(currency_code: str, api_name: Any) -> bool:
    """Match the configured ISO code to the API's name, including a common EUR label."""
    if not isinstance(api_name, str):
        return False
    code = re.sub(r"[^A-Z0-9]+", " ", currency_code.upper()).strip()
    name = re.sub(r"[^A-Z0-9]+", " ", api_name.upper()).strip()
    if not code or not name:
        return False
    if name == code:
        return True
    # The official schema's name example is "EUR", but consumers may label that same
    # currency as "Euro". Accept this unambiguous alias without inferring any numeric ID.
    return code == "EUR" and name in {"EURO", "EUROS", "EURO EUR", "EUR EURO"}


def _charge_datetime(value: Any, timezone: ZoneInfo) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone) if dt.tzinfo is not None else dt.replace(tzinfo=timezone)
    except ValueError:
        return None


def _explicit_charge_datetime(value: Any) -> datetime | None:
    """Parse an API timestamp only when it carries an explicit timezone offset."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(datetime_timezone.utc)
    except (ValueError, OverflowError):
        return None


def _charge_end_percent(charge: dict[str, Any]) -> int | None:
    details = charge.get("battery_details")
    value = details.get("end_battery_level") if isinstance(details, dict) else None
    # TeslaMateApi's charge-list SQL selects end_battery_level directly (no COALESCE).
    # Keep an actual 0% reading; null/missing and out-of-range values are not proposals.
    return value if type(value) is int and 0 <= value <= 100 else None


def _charge_duration(charge: dict[str, Any]) -> int | None:
    value = charge.get("duration_min")
    # The API selects duration_min directly. Zero is a representable short elapsed
    # interval; booleans and non-integer values are not valid durations.
    return value if type(value) is int and value >= 0 else None


def _charge_date(charge: dict[str, Any], timezone: ZoneInfo) -> date | None:
    dt = _charge_datetime(charge.get("start_date"), timezone)
    return dt.date() if dt is not None else None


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


def _reconciliation_number(value: Any) -> Decimal | None:
    """Parse a finite API number without treating booleans as numeric values."""
    if isinstance(value, bool):
        return None
    return _as_number(value)


def _spritmonitor_attributes(fueling: dict[str, Any]) -> Any:
    """Return only the recorded attribute value; do not infer historical attributes."""
    return fueling.get("attributes")


def _validate_unit_profile(value: Any) -> bool:
    """Validate the published /units.json fields; this endpoint does not define distance units."""
    return (
        isinstance(value, dict)
        and isinstance(value.get("currency"), int) and not isinstance(value.get("currency"), bool)
        and value["currency"] >= 0
        and isinstance(value.get("volume"), int) and not isinstance(value.get("volume"), bool)
        and value["volume"] in {1, 2, 3, 4}
        and isinstance(value.get("mass"), int) and not isinstance(value.get("mass"), bool)
        and value["mass"] in {5, 6, 7}
        and isinstance(value.get("electricity"), int) and not isinstance(value.get("electricity"), bool)
        and value["electricity"] in {8, 9, 10}
    )


def _verified_spritmonitor_distance_unit(sm: SpritmonitorClient, vehicle_id: int) -> str | None:
    """Verify the official units profile and the configured vehicle's documented tripunit."""
    try:
        unit_profile = sm.units()
        if not _validate_unit_profile(unit_profile):
            return None
        vehicles = sm.vehicles()
    except Exception:
        # Keep upstream text (which may contain credentials/URLs) out of results and logs.
        return None
    if not isinstance(vehicles, list):
        return None
    matches = [vehicle for vehicle in vehicles
               if isinstance(vehicle, dict) and vehicle.get("id") == vehicle_id
               and not isinstance(vehicle.get("id"), bool)]
    if len(matches) != 1:
        return None
    distance_unit = matches[0].get("tripunit")
    return distance_unit if isinstance(distance_unit, str) and distance_unit in {"km", "mi"} else None


def _reconciliation_item(fueling: dict[str, Any], group: dict[str, Any] | None,
                         *, status: str, reasons: list[str], currency_verified: bool,
                         configured_currency_id: int | None,
                         configured_currency: str) -> dict[str, Any]:
    existing = {
        "id": fueling.get("id"),
        "date": fueling.get("date"),
        "odometer": fueling.get("odometer"),
        "quantity": fueling.get("quantity"),
        "quantityunitid": fueling.get("quantityunitid"),
        "cost": fueling.get("cost"),
        "currencyid": fueling.get("currencyid"),
        "attributes": _spritmonitor_attributes(fueling),
    }
    teslamate = None
    differences: list[dict[str, Any]] = []
    if group is not None:
        teslamate = {
            "date": group.get("date"),
            "start_date": group.get("start_date"),
            "end_date": group.get("end_date", group.get("date")),
            "start_dates": group.get("start_dates", []),
            "end_dates": group.get("end_dates", []),
            "odometer_km": group.get("odometer_km"),
            "quantity_kwh": group.get("quantity_kwh"),
            "price": group.get("price"),
            "price_currency": configured_currency.strip().upper() if currency_verified and configured_currency else None,
            "charge_ids": group.get("charge_ids", []),
        }

        old_day = _fueling_date(fueling)
        group_days = set(group.get("start_dates", [])) | set(group.get("end_dates", []))
        if not group_days:
            group_days = set(group.get("dates", []))
        if old_day is not None and old_day.isoformat() not in group_days:
            differences.append({
                "field": "date", "existing": old_day.isoformat(), "source": group.get("date"),
                "source_start_dates": sorted(group.get("start_dates", [])),
                "source_end_dates": sorted(group.get("end_dates", [])),
                "interpretation": "date matches any exact session start/end date; the proposed record date is the last session end date",
            })

        old_odo = _reconciliation_number(fueling.get("odometer"))
        source_odo = _reconciliation_number(group.get("odometer_km"))
        if old_odo is not None and source_odo is not None and abs(old_odo - source_odo) >= Decimal("0.5"):
            differences.append({
                "field": "odometer", "existing": str(old_odo), "source": str(source_odo),
                "interpretation": "odometer identity uses nearest whole km (ROUND_HALF_UP); difference is at least 0.5 km",
            })

        old_quantity = _reconciliation_number(fueling.get("quantity"))
        source_quantity = _reconciliation_number(group.get("quantity_kwh"))
        quantity_is_kwh = (fueling.get("quantityunitid") == 5
                           and not isinstance(fueling.get("quantityunitid"), bool))
        if not quantity_is_kwh:
            differences.append({
                "field": "quantity", "existing": str(old_quantity) if old_quantity is not None else None,
                "source": str(source_quantity) if source_quantity is not None else None,
                "interpretation": f"not comparable: quantityunitid={fueling.get('quantityunitid')!r}; only official unit ID 5 is kWh",
            })
        elif old_quantity is None or old_quantity <= 0 or source_quantity is None:
            differences.append({
                "field": "quantity", "existing": str(old_quantity) if old_quantity is not None else None,
                "source": str(source_quantity) if source_quantity is not None else None,
                "interpretation": "not comparable: existing or TeslaMate energy quantity is unavailable, non-positive, or invalid",
            })
        elif abs(old_quantity - source_quantity) > Decimal("0.05"):
            differences.append({
                "field": "quantity", "existing": str(old_quantity), "source": str(source_quantity),
                "interpretation": "difference exceeds the explicit 0.05 kWh comparison tolerance; TeslaMate energy is an estimate",
            })

        old_currency_id = fueling.get("currencyid")
        old_cost = _reconciliation_number(fueling.get("cost"))
        source_cost = _reconciliation_number(group.get("price"))
        currency_comparable = (currency_verified and configured_currency_id is not None
                               and not isinstance(old_currency_id, bool)
                               and old_currency_id == configured_currency_id)
        if not currency_comparable:
            differences.append({
                "field": "currency", "existing": old_currency_id,
                "source": configured_currency_id if currency_verified else None,
                "interpretation": "not comparable: Spritmonitor currency could not be verified as the TeslaMate cost currency",
            })
        elif old_cost is None or old_cost <= 0 or source_cost is None:
            differences.append({
                "field": "cost", "existing": str(old_cost) if old_cost is not None else None,
                "source": str(source_cost) if source_cost is not None else None,
                "interpretation": ("not comparable: existing Spritmonitor zero cost may mean free or missing; no meaning is inferred"
                                    if old_cost == 0 else
                                    "not comparable: existing or complete TeslaMate cost is unavailable/non-positive/invalid"),
            })
        elif abs(old_cost - source_cost) > Decimal("0.01"):
            differences.append({
                "field": "cost", "existing": str(old_cost), "source": str(source_cost),
                "interpretation": "difference exceeds the explicit 0.01 currency-unit comparison tolerance",
            })

        # Spritmonitor attributes are historical user-entered facts. The current
        # reconciliation cannot reliably reconstruct the exact interval they describe.
        differences.append({
            "field": "attributes", "existing": existing["attributes"], "source": None,
            "interpretation": "not compared: tire/trailer attribution is not reliably known for this historical interval",
        })

    return {
        "spritmonitor": existing,
        "status": status,
        "reasons": reasons,
        "teslamate": teslamate,
        "differences": differences,
    }


def build_reconciliation(charges: list[dict[str, Any]], fuelings: list[dict[str, Any]],
                         timezone_name: str, length_unit: str,
                         currency_verified: bool, currency_id: int | None,
                         currency_code: str, spritmonitor_distance_unit: str | None = None) -> dict[str, Any]:
    """Compare source snapshots without creating candidates or mutating either service."""
    normalized_charges = []
    for item in charges:
        row = dict(item)
        row["units"] = {"unit_of_length": length_unit}
        normalized_charges.append(row)
    groups = make_groups(normalized_charges, timezone_name)
    usable_groups = [group for group in groups if group.get("candidate_id")]
    invalid_groups = [group for group in groups if not group.get("candidate_id")]
    for group in usable_groups:
        if isinstance(group.get("date"), date):
            group["date"] = group["date"].isoformat()

    # The API's /units.json contains configured currency/consumption units, not odometer
    # units. Only the configured vehicle's official `tripunit` can establish km here.
    distance_unit_verified = spritmonitor_distance_unit == "km"
    # Index every actual charge date only when the Spritmonitor vehicle explicitly reports km.
    by_identity: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for group in usable_groups if distance_unit_verified else []:
        candidate_days = set(group.get("start_dates", [])) | set(group.get("end_dates", []))
        if not candidate_days:
            candidate_days = set(group.get("dates", [group["date"]]))
        for day in candidate_days:
            by_identity.setdefault((day, group["odometer_km"]), []).append(group)

    record_matches: list[list[dict[str, Any]]] = []
    records_by_identity: dict[tuple[str, int], int] = {}
    records_by_id: dict[str, int] = {}
    for fueling in fuelings:
        if fueling.get("id") is not None:
            normalized_id = str(fueling["id"])
            records_by_id[normalized_id] = records_by_id.get(normalized_id, 0) + 1
        day = _fueling_date(fueling)
        odometer = _reconciliation_number(fueling.get("odometer"))
        identity = None
        if day is not None and odometer is not None and odometer > 0:
            rounded = int(odometer.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            identity = (day.isoformat(), rounded)
            records_by_identity[identity] = records_by_identity.get(identity, 0) + 1
        record_matches.append(by_identity.get(identity, []) if identity else [])

    records_by_group: dict[str, int] = {}
    for candidates in record_matches:
        if len(candidates) == 1:
            candidate_group_id = candidates[0].get("candidate_id")
            if candidate_group_id:
                records_by_group[candidate_group_id] = records_by_group.get(candidate_group_id, 0) + 1

    matched_group_ids: set[str] = set()
    items: list[dict[str, Any]] = []
    for index, fueling in enumerate(fuelings):
        day = _fueling_date(fueling)
        odometer = _reconciliation_number(fueling.get("odometer"))
        identity = None
        if day is not None and odometer is not None and odometer > 0:
            identity = (day.isoformat(), int(odometer.quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
        candidates = record_matches[index]
        reasons: list[str] = []
        group = candidates[0] if len(candidates) == 1 else None
        if not distance_unit_verified:
            reasons.append(
                "Spritmonitor vehicle reports miles; km matching is disabled without conversion"
                if spritmonitor_distance_unit == "mi" else
                "Spritmonitor odometer unit is not verified as km; date/km matching is disabled"
            )

        missing = []
        if fueling.get("id") is None or fueling.get("id") == "" or isinstance(fueling.get("id"), bool):
            missing.append("id")
        if day is None:
            missing.append("date")
        if odometer is None or odometer <= 0:
            missing.append("odometer")
        if missing:
            reasons.append("existing Spritmonitor record has missing or invalid " + ", ".join(missing))
        duplicate_id = (fueling.get("id") is not None
                        and records_by_id.get(str(fueling["id"]), 0) > 1)
        duplicate_identity = bool(identity and records_by_identity.get(identity, 0) > 1)
        duplicate_group_records = bool(
            group and records_by_group.get(group.get("candidate_id"), 0) > 1
        )
        if duplicate_id:
            reasons.append("multiple Spritmonitor records share this record ID")
        if duplicate_identity and not record_matches[index]:
            reasons.append("multiple Spritmonitor records share this date and rounded kilometre")

        if len(candidates) > 1:
            reasons.append("multiple TeslaMate groups share this date and rounded kilometre; identity is ambiguous")
        elif group is None and not missing and distance_unit_verified:
            reasons.append("no TeslaMate completed-session group has this exact date and rounded kilometre")
        elif group is not None:
            duplicate_sm = duplicate_identity or duplicate_group_records
            if duplicate_sm:
                reasons.append("multiple Spritmonitor records share this TeslaMate start/end date and rounded kilometre")
            if group.get("multi_session_group"):
                reasons.append("TeslaMate group contains multiple sessions; overlap/double counting cannot be excluded")
            if group.get("multi_day_group"):
                reasons.append("TeslaMate group spans multiple dates; date attribution is ambiguous")
            if group.get("energy_used_status") != "valid":
                reasons.append("TeslaMate energy quantity is incomplete or invalid")
            if group.get("cost_status") != "valid":
                reasons.append("TeslaMate total cost is incomplete, invalid, or ambiguous")
            if not currency_verified:
                reasons.append("TeslaMate cost currency could not be verified against Spritmonitor")
            quantity_is_kwh = (fueling.get("quantityunitid") == 5
                               and not isinstance(fueling.get("quantityunitid"), bool))
            if not quantity_is_kwh:
                reasons.append("Spritmonitor quantityunitid is not the verified kWh ID 5; quantity comparison is withheld")
            else:
                old_quantity = _reconciliation_number(fueling.get("quantity"))
                if group.get("energy_used_status") == "valid" and (old_quantity is None or old_quantity <= 0):
                    reasons.append("existing Spritmonitor energy quantity is missing or invalid")
            if fueling.get("currencyid") is None or isinstance(fueling.get("currencyid"), bool):
                reasons.append("existing Spritmonitor currency ID is missing or invalid")
            elif currency_verified and fueling.get("currencyid") != currency_id:
                reasons.append("existing Spritmonitor currency ID differs from the verified TeslaMate cost currency")
            old_cost = _reconciliation_number(fueling.get("cost"))
            if old_cost is None or old_cost < 0:
                reasons.append("existing Spritmonitor cost is missing or invalid")
            elif old_cost == 0:
                reasons.append("existing Spritmonitor zero cost is ambiguous between free and missing; no meaning is inferred")
            if group.get("candidate_id"):
                matched_group_ids.add(group["candidate_id"])

        if group is not None:
            # Unique date+km means a possible match, never proof of record identity.
            if not reasons:
                reasons.append("unique date+rounded-kilometre match is only a possible match, not proof of identity")
                status = "matched"
            else:
                reasons.insert(0, "date+rounded-kilometre match is only a possible match, not proof of identity")
                status = "ambiguous"
        elif len(candidates) > 1 or missing or duplicate_id or duplicate_identity or not distance_unit_verified:
            status = "ambiguous"
        else:
            status = "unmatched"
        items.append(_reconciliation_item(
            fueling, group, status=status, reasons=reasons, currency_verified=currency_verified,
            configured_currency_id=currency_id, configured_currency=currency_code,
        ))

    warnings = [
        "TeslaMate charge_energy_used is an estimate, not a physical meter measurement; the inspected API can use charge_energy_added as a fallback and does not expose which input supplied the value.",
        "A unique exact date plus rounded-kilometre match is only a possible record match, not proof of identity.",
        "Date matching is exact against TeslaMate session start or end dates; the proposed record date is the timezone-local end date of the chronologically last session. Odometer matching rounds to whole km using ROUND_HALF_UP. Quantity tolerance is 0.05 kWh and cost tolerance is 0.01 currency units.",
        "Tire and trailer attributes are not inferred or treated as errors when historical attribution is unknown.",
    ]
    if length_unit == "mi":
        warnings.append("TeslaMate odometer values were reported in miles and converted to km using 1.609344 before matching.")
    if spritmonitor_distance_unit == "km":
        warnings.append("Spritmonitor /units.json profile and matching /vehicles.json tripunit=km were validated; odometer comparison is enabled.")
    elif spritmonitor_distance_unit == "mi":
        warnings.append("Spritmonitor vehicle tripunit=mi; odometer comparison is disabled (no conversion or unit guessing).")
    else:
        warnings.append("Spritmonitor /units.json profile or matching /vehicles.json tripunit could not be validated; odometer comparison is disabled (no guessing).")
    if not currency_verified:
        warnings.append("TeslaMate cost currency was not verified against Spritmonitor; cost/currency comparisons are withheld.")
    if any(fueling.get("id") is None or fueling.get("id") == "" or isinstance(fueling.get("id"), bool)
           for fueling in fuelings):
        warnings.append("At least one Spritmonitor record has no ID; that record is ambiguous and pagination cannot deduplicate it by identity.")
    if distance_unit_verified:
        unmatched_group_count = sum(group["candidate_id"] not in matched_group_ids for group in usable_groups)
        if unmatched_group_count:
            warnings.append(f"{unmatched_group_count} potential TeslaMate group(s) have no possible Spritmonitor match.")
    elif usable_groups:
        warnings.append(f"{len(usable_groups)} TeslaMate group(s) were not assessed because Spritmonitor odometer units were not verified as km.")
    if invalid_groups:
        warnings.append(f"{len(invalid_groups)} TeslaMate charge group(s) have invalid or incomplete ID/date/odometer and were not matchable.")
    return {"items": items, "warnings": warnings}


def _candidate_id(odometer: int) -> str:
    # A same-odometer group can grow as TeslaMate receives more sessions. Keep its id stable
    # even if its oldest date, charge IDs, or summed energy changes.
    identity = json.dumps([odometer], separators=(",", ":"))
    return hashlib.sha256(identity.encode()).hexdigest()[:24]


def make_groups(charges: list[dict[str, Any]], timezone_name: str) -> list[dict[str, Any]]:
    """Aggregate completed sessions with the same rounded kilometre reading."""
    timezone = ZoneInfo(timezone_name)
    grouped: dict[int, list[tuple[dict[str, Any], date, Decimal | None, str, Decimal | None, str]]] = {}
    invalid: list[dict[str, Any]] = []
    for charge in charges:
        odometer = _as_number(charge.get("odometer"))
        start_datetime = _charge_datetime(charge.get("start_date"), timezone)
        end_datetime = _charge_datetime(charge.get("end_date"), timezone)
        if odometer is None or odometer <= 0 or start_datetime is None or charge.get("charge_id") is None:
            invalid.append({"charge_id": charge.get("charge_id"), "reason": "missing or invalid charge ID, start date, or odometer"})
            continue
        if end_datetime is None:
            invalid.append({"charge_id": charge.get("charge_id"), "reason": "charge has not completed or has an invalid end date"})
            continue
        if end_datetime.astimezone(datetime_timezone.utc) < start_datetime.astimezone(datetime_timezone.utc):
            invalid.append({"charge_id": charge.get("charge_id"), "reason": "charge end date is before its start date"})
            continue
        day = start_datetime.date()
        unit = str(charge.get("units", {}).get("unit_of_length", "km")).lower() if isinstance(charge.get("units"), dict) else "km"
        # The official charges response carries units at the envelope level. An optional caller
        # may stamp this per charge; conversion is otherwise handled by build_preview().
        if unit == "mi":
            odometer *= Decimal("1.609344")
        elif unit != "km":
            raise SyncError("Unknown TeslaMate odometer unit; refusing to create kilometer records")
        km = int(odometer.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        raw_used = charge.get("charge_energy_used")
        energy_used = _as_number(raw_used)
        if raw_used in (None, ""):
            energy_used_status = "missing"
        elif energy_used is None or energy_used <= 0:
            energy_used_status = "invalid"
            energy_used = None
        else:
            energy_used_status = "valid"
        raw_cost = charge.get("cost")
        cost = _as_number(raw_cost)
        if raw_cost in (None, ""):
            cost_status = "missing"
        elif cost is None or cost < 0:
            cost_status = "invalid"
            cost = None
        elif cost == 0:
            # TeslaMateApi currently emits COALESCE(cost, 0), so the response cannot
            # distinguish a genuinely free charge from an absent source cost.
            cost_status = "ambiguous_zero"
            cost = None
        else:
            cost_status = "valid"
        grouped.setdefault(km, []).append((charge, day, energy_used, energy_used_status, cost, cost_status))

    groups = []
    for km, entries in sorted(grouped.items()):
        entries.sort(key=lambda item: (
            _charge_datetime(item[0].get("end_date"), timezone).astimezone(datetime_timezone.utc),
            _charge_datetime(item[0].get("start_date"), timezone).astimezone(datetime_timezone.utc),
            str(item[0].get("charge_id", "")),
        ))
        start_dates = sorted({day.isoformat() for _, day, _, _, _, _ in entries})
        end_dates = sorted({
            _charge_datetime(charge.get("end_date"), timezone).date().isoformat()
            for charge, _, _, _, _, _ in entries
        })
        dates = sorted(set(start_dates) | set(end_dates))
        last_end_date = _charge_datetime(entries[-1][0].get("end_date"), timezone).date()
        ids = [str(item[0].get("charge_id", "")) for item in entries]
        # Spritmonitor's percent is the end-of-charge SoC for the chronologically
        # last session, not an average or a sum across a same-odometer group.
        last_charge = entries[-1][0]
        end_percent = _charge_end_percent(last_charge)
        percent_inputs = [
            [str(charge.get("charge_id", "")), charge.get("end_date"),
             (charge.get("battery_details", {}).get("end_battery_level")
              if isinstance(charge.get("battery_details"), dict) else None),
             "valid" if _charge_end_percent(charge) is not None else "missing_or_invalid"]
            for charge, *_ in entries
        ]
        percent_input_fingerprint = hashlib.sha256(json.dumps(
            percent_inputs, separators=(",", ":"), ensure_ascii=False, default=str
        ).encode("utf-8")).hexdigest()

        # duration_min is TeslaMate's elapsed first-to-last sample duration, not
        # continuous measured charger-on time. Sum only the per-session durations;
        # never include gaps between sessions. Refuse a total if timestamps are
        # naive/invalid, sessions overlap, or IDs are duplicated.
        duration_values = [_charge_duration(charge) for charge, *_ in entries]
        duration_intervals = [
            (_explicit_charge_datetime(charge.get("start_date")),
             _explicit_charge_datetime(charge.get("end_date")))
            for charge, *_ in entries
        ]
        interval_order = sorted(
            (start, end) for start, end in duration_intervals
            if start is not None and end is not None
        )
        duplicate_charge_ids = len(ids) != len(set(ids))
        overlaps = any(
            current_start < previous_end
            for (_, previous_end), (current_start, _) in zip(interval_order, interval_order[1:])
        )
        valid_duration_total = (
            all(value is not None for value in duration_values)
            and len(interval_order) == len(entries)
            and all(start < end for start, end in duration_intervals)
            and not overlaps
            and not duplicate_charge_ids
        )
        charging_duration_min = sum(duration_values) if valid_duration_total else None
        duration_inputs = [
            [str(charge.get("charge_id", "")), charge.get("start_date"), charge.get("end_date"),
             charge.get("duration_min"), "valid" if duration is not None else "missing_or_invalid"]
            for (charge, *_), duration in zip(entries, duration_values)
        ]
        charging_duration_input_fingerprint = hashlib.sha256(json.dumps(
            duration_inputs, separators=(",", ":"), ensure_ascii=False, default=str
        ).encode("utf-8")).hexdigest()
        if charging_duration_min is not None:
            charging_duration_note = (
                "Sum of TeslaMate duration_min elapsed sample intervals; session gaps are excluded; "
                "this is not verified continuous charger-on time"
            )
        elif overlaps:
            charging_duration_note = "Omitted because TeslaMate sessions overlap"
        elif duplicate_charge_ids:
            charging_duration_note = "Omitted because duplicate charge IDs make the session set ambiguous"
        elif len(interval_order) != len(entries) or any(start >= end for start, end in duration_intervals):
            charging_duration_note = "Omitted because every session needs valid timezone-aware start/end timestamps"
        else:
            charging_duration_note = "Omitted because every session needs a valid duration_min"
        missing_used_ids = [str(charge.get("charge_id", "")) for charge, _, _, status, _, _ in entries if status == "missing"]
        invalid_used_ids = [str(charge.get("charge_id", "")) for charge, _, _, status, _, _ in entries if status == "invalid"]
        energy_used_status = "invalid" if invalid_used_ids else "missing" if missing_used_ids else "valid"
        quantity = (sum((energy for _, _, energy, _, _, _ in entries if energy is not None), Decimal("0"))
                    if energy_used_status == "valid" else None)
        missing_cost_ids = [str(charge.get("charge_id", "")) for charge, _, _, _, _, status in entries if status == "missing"]
        invalid_cost_ids = [str(charge.get("charge_id", "")) for charge, _, _, _, _, status in entries if status == "invalid"]
        ambiguous_zero_cost_ids = [str(charge.get("charge_id", "")) for charge, _, _, _, _, status in entries
                                   if status == "ambiguous_zero"]
        if ambiguous_zero_cost_ids:
            cost_status = "ambiguous_zero"
        elif invalid_cost_ids:
            cost_status = "invalid"
        elif missing_cost_ids and len(missing_cost_ids) < len(entries):
            cost_status = "incomplete"
        elif missing_cost_ids:
            cost_status = "missing"
        else:
            cost_status = "valid"
        # A cost total is only exposed when every completed session in this group has
        # a valid cost. In particular, never present a misleading partial sum.
        exact_cost = (sum((cost for _, _, _, _, cost, _ in entries if cost is not None), Decimal("0"))
                      if cost_status == "valid" else None)
        exact_used_inputs = [
            [str(charge.get("charge_id", "")), status, format(energy, "f") if energy is not None else None]
            for charge, _, energy, status, _, _ in entries
        ]
        energy_used_input_fingerprint = hashlib.sha256(json.dumps(
            exact_used_inputs, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")).hexdigest()
        exact_cost_inputs = [
            [str(charge.get("charge_id", "")), status, format(cost, "f") if cost is not None else None]
            for charge, _, _, _, cost, status in entries
        ]
        cost_input_fingerprint = hashlib.sha256(json.dumps(
            exact_cost_inputs, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")).hexdigest()
        cost_details = []
        if missing_cost_ids:
            cost_details.append("missing costs for charge IDs " + ", ".join(missing_cost_ids))
        if invalid_cost_ids:
            cost_details.append("invalid costs for charge IDs " + ", ".join(invalid_cost_ids))
        if ambiguous_zero_cost_ids:
            cost_details.append(
                "ambiguous zero costs for charge IDs " + ", ".join(ambiguous_zero_cost_ids)
                + "; TeslaMateApi COALESCE(cost,0) cannot distinguish free from missing"
            )
        used_details = []
        if missing_used_ids:
            used_details.append("missing charge_energy_used for charge IDs " + ", ".join(missing_used_ids))
        if invalid_used_ids:
            used_details.append("invalid/non-positive charge_energy_used for charge IDs " + ", ".join(invalid_used_ids))
        sessions = []
        for charge, _, energy, used_status, _, session_cost_status in entries:
            sessions.append({
                "charge_id": str(charge.get("charge_id", "")),
                "start_date": charge.get("start_date"),
                "end_date": charge.get("end_date"),
                "address": charge.get("address"),
                "charge_energy_used": charge.get("charge_energy_used"),
                "charge_energy_added": charge.get("charge_energy_added"),
                "cost": charge.get("cost"),
                "battery_details": charge.get("battery_details"),
                "duration_min": charge.get("duration_min"),
                "energy_used_uncertain": used_status != "valid",
                "cost_uncertain": session_cost_status != "valid",
                "overlap_uncertain": len(entries) > 1,
            })
        groups.append({
            "candidate_id": _candidate_id(km),
            "charge_ids": ids,
            "charge_type": None,
            "charge_type_reason": "charge details have not been checked; no AC/DC type is proposed",
            "charge_type_source": "teslamate_api_charge_details",
            "charge_type_source_uncertain": True,
            "charge_type_input_fingerprint": hashlib.sha256(b"not-checked").hexdigest(),
            "date": last_end_date,
            "start_date": start_dates[0],
            "end_date": last_end_date.isoformat(),
            "start_dates": start_dates,
            "end_dates": end_dates,
            "dates": dates,
            "odometer_km": km,
            "quantity_kwh": float(quantity.quantize(Decimal("0.001"))) if quantity is not None else None,
            "energy_used_status": energy_used_status,
            "energy_used_missing_charge_ids": missing_used_ids,
            "energy_used_invalid_charge_ids": invalid_used_ids,
            "energy_used_note": "; ".join(used_details) if used_details else "TeslaMate charge_energy_used estimate; not a physical measurement",
            "energy_used_input_fingerprint": energy_used_input_fingerprint,
            "cost_status": cost_status,
            "cost_input_fingerprint": cost_input_fingerprint,
            "cost_missing_charge_ids": missing_cost_ids,
            "cost_invalid_charge_ids": invalid_cost_ids,
            "cost_ambiguous_zero_charge_ids": ambiguous_zero_cost_ids,
            "price": float(exact_cost) if exact_cost is not None else None,
            "price_exact": format(exact_cost, "f") if exact_cost is not None else None,
            "cost_note": "; ".join(cost_details) if cost_details else "Sum of TeslaMate costs for every completed session",
            "end_percent": end_percent,
            "end_percent_note": (
                "TeslaMateApi battery_details.end_battery_level from the chronologically last session; "
                "the API selects this field directly without COALESCE"
            ),
            "end_percent_input_fingerprint": percent_input_fingerprint,
            "charging_duration_min": charging_duration_min,
            "charging_duration_note": charging_duration_note,
            "charging_duration_input_fingerprint": charging_duration_input_fingerprint,
            "multi_day_group": len(entries) > 1 and (len(start_dates) > 1 or len(end_dates) > 1),
            "multi_session_group": len(entries) > 1,
            "sessions": sessions,
        })
    for bad in invalid:
        groups.append({"charge_ids": [str(bad["charge_id"])], "status": "blocked", "reason": bad["reason"]})
    return sorted(groups, key=lambda group: (
        group.get("date", date.max), group.get("odometer_km", 0), group.get("candidate_id", "")
    ))


def _write_values(candidate: dict[str, Any], settings: Settings) -> dict[str, Any]:
    defaults = _configured_spritmonitor_defaults(
        settings.default_driving_style, settings.default_streets,
    )
    attributes = candidate.get("attributes", [])
    if isinstance(attributes, str):
        attributes = [value for value in attributes.split(",") if value]
    else:
        attributes = list(attributes)
    for value in defaults.get("attributes", []):
        if value not in attributes:
            attributes.append(value)
    values = {
        "tank_id": settings.sm_tank_id,
        "date": datetime.strptime(candidate["date"], "%Y-%m-%d").strftime("%d.%m.%Y"),
        "type": "notfull",
        "odometer": candidate["odometer_km"],
        "trip": candidate["trip_km"],
        "quantity": candidate["quantity_kwh"],
        "quantityunitid": 5,
        "fuelsortid": settings.sm_fuelsort_id,
        "attributes": ",".join(attributes),
        "price": candidate["price_exact"],
        "pricetype": 0,
        "currencyid": settings.sm_currency_id,
    }
    if "streets" in defaults:
        values["streets"] = defaults["streets"]
    if candidate.get("charge_type") in {"ac", "dc"}:
        values["charge_info"] = candidate["charge_type"]
    percent = candidate.get("end_percent")
    if type(percent) is int and 0 <= percent <= 100:
        values["percent"] = percent
    duration = candidate.get("charging_duration_min")
    if type(duration) is int and duration >= 0:
        values["charging_duration"] = duration
    return values


def _write_fingerprint(candidate: dict[str, Any], settings: Settings) -> str:
    """Bind confirmation to the displayed group, derived interval and exact write payload."""
    confirmed_content = {
        "candidate_id": candidate["candidate_id"],
        "charge_ids": candidate["charge_ids"],
        "dates": candidate["dates"],
        "quantity_kwh": candidate["quantity_kwh"],
        "odometer_km": candidate["odometer_km"],
        "trip_km": candidate["trip_km"],
        "quantity_kwh": candidate.get("quantity_kwh"),
        "energy_used_status": candidate.get("energy_used_status"),
        "energy_used_input_fingerprint": candidate.get("energy_used_input_fingerprint"),
        "tire_type": candidate["tire_type"],
        "trailer_period": candidate["trailer_period"],
        "attributes": candidate["attributes"],
        "price": candidate.get("price_exact"),
        "cost_status": candidate.get("cost_status"),
        "cost_input_fingerprint": candidate.get("cost_input_fingerprint"),
        "sessions": candidate.get("sessions", []),
        "manual_review_eligible": candidate.get("manual_review_eligible", False),
        "manual_review_reasons": candidate.get("manual_review_reasons", []),
        "multi_day_tire_consistent": candidate.get("multi_day_tire_consistent"),
        "charge_type": candidate.get("charge_type"),
        "charge_type_reason": candidate.get("charge_type_reason"),
        "charge_type_source": candidate.get("charge_type_source"),
        "charge_type_source_uncertain": candidate.get("charge_type_source_uncertain"),
        "charge_type_input_fingerprint": candidate.get("charge_type_input_fingerprint"),
        "end_percent": candidate.get("end_percent"),
        "end_percent_input_fingerprint": candidate.get("end_percent_input_fingerprint"),
        "charging_duration_min": candidate.get("charging_duration_min"),
        "charging_duration_input_fingerprint": candidate.get("charging_duration_input_fingerprint"),
        "source_currency": settings.teslamate_cost_currency,
        "destination": {
            "sm_url": settings.sm_url,
            "sm_vehicle_id": settings.sm_vehicle_id,
            "currency_id": settings.sm_currency_id,
        },
        "write_values": _write_values(candidate, settings),
    }
    encoded = json.dumps(confirmed_content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_preview(charges: list[dict[str, Any]], fuelings: list[dict[str, Any]], store: StateStore,
                  settings: Settings, length_unit: str = "km", currency_verified: bool | None = None,
                  currency_error: str | None = None, spritmonitor_distance_unit: str | None = "km") -> dict[str, Any]:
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
    if currency_verified is None:
        currency_verified = (settings.sm_currency_id is not None and settings.sm_currency_id >= 0
                             and bool(settings.teslamate_cost_currency))
    warnings: list[str] = [
        "charge_energy_used is a TeslaMate-side charging estimate, not a physical meter measurement.",
        "The inspected TeslaMateApi /charges implementation emits charge_energy_used as COALESCE(GREATEST(charge_energy_used, charge_energy_added),0); the raw used source cannot be distinguished in that API response.",
        "TeslaMateApi /charges emits cost as COALESCE(cost,0); a zero cost is ambiguous between a free charge and a missing cost, so it is never treated as a verified zero.",
        "Spritmonitor percent uses TeslaMateApi battery_details.end_battery_level from the chronologically last session; duration is the sum of non-overlapping TeslaMate elapsed sample durations and is not verified active charger-on time.",
    ]
    currency_configured = (settings.sm_currency_id is not None and settings.sm_currency_id >= 0
                           and bool(settings.teslamate_cost_currency))
    write_defaults = _configured_spritmonitor_defaults(
        settings.default_driving_style, settings.default_streets,
    )
    if not currency_configured:
        warnings.append("Set TESLAMATE_COST_CURRENCY and SPRITMONITOR_CURRENCY_ID explicitly; currency is never inferred.")
    elif not currency_verified:
        warnings.append(currency_error or "Configured cost currency could not be verified against Spritmonitor /currencies.json.")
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
    if any(group.get("multi_session_group") for group in groups):
        warnings.append("Groups containing multiple completed TeslaMate sessions require manual review; overlap or double counting cannot be excluded.")
    if any(group.get("energy_used_status") != "valid" for group in groups if group.get("candidate_id")):
        warnings.append("A charge group has missing or invalid charge_energy_used; its kWh total is omitted and writes are blocked.")
    if spritmonitor_distance_unit != "km":
        warnings.append("Spritmonitor vehicle tripunit is not verified as km; odometer/trip comparisons and writes are blocked.")

    # Every proposed interval is calculated from the real latest Spritmonitor entry.
    # Candidates are not projected as though an earlier proposal had already been written.
    last_odo = latest[2] if latest else None
    last_day = latest[1] if latest else None
    candidate_dates: set[str] = set()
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
        tire_check_dates = {date.fromisoformat(value) for value in group["dates"]}
        if tire_check_dates:
            first_session_day, last_session_day = min(tire_check_dates), max(tire_check_dates)
            tire_check_dates.update(
                effective_day for row in tire_rows
                if first_session_day <= (effective_day := date.fromisoformat(row["effective_date"])) <= last_session_day
            )
        session_date_tires = [store.tire_for(value) for value in tire_check_dates]
        group["multi_day_tire_consistent"] = (
            bool(session_date_tires) and all(value is not None for value in session_date_tires)
            and len(set(session_date_tires)) == 1
        )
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
        group["write_defaults"] = dict(write_defaults)
        group["price_currency"] = settings.teslamate_cost_currency or None
        group["price_currency_id"] = settings.sm_currency_id
        group["price_currency_verified"] = bool(currency_verified and currency_configured)
        group["trip_km"] = None
        reasons: list[str] = []
        manually_resolvable_reasons: list[str] = []
        if spritmonitor_distance_unit != "km":
            reasons.append("Spritmonitor vehicle tripunit is not verified as km")
        if group.get("cost_status") != "valid":
            cost_status = group.get("cost_status", "missing")
            cost_reason = f"TeslaMate charge cost is {cost_status}; all completed-session costs are required"
            reasons.append(cost_reason)
            manually_resolvable_reasons.append(cost_reason)
            if cost_status == "ambiguous_zero":
                zero_reason = "TeslaMateApi COALESCE(cost,0) makes zero ambiguous between a free charge and missing cost; no distinction is inferred"
                reasons.append(zero_reason)
                manually_resolvable_reasons.append(zero_reason)
        if not currency_configured:
            reasons.append("TeslaMate cost currency and Spritmonitor currency ID must both be explicitly configured")
        elif not currency_verified:
            reasons.append(currency_error or "configured currency ID does not match TeslaMate cost currency in Spritmonitor /currencies.json")
        if unknown_existing:
            reasons.append("an existing Spritmonitor record has an unknown id, date, or odometer")
        if inconsistent_existing_odometer:
            reasons.append("existing Spritmonitor odometer history is inconsistent with dates")
        if invalid_groups_exist:
            reasons.append("an earlier or unorderable TeslaMate group is missing or invalid")
        if earlier_candidate_exists and not historical_or_boundary:
            reasons.append("an earlier TeslaMate candidate has not been written; only the first safe candidate may be confirmed")
        if group["multi_day_group"]:
            if group["multi_day_tire_consistent"]:
                multi_day_reason = "multiple TeslaMate sessions span dates; latest session end date requires manual confirmation"
                reasons.append(multi_day_reason)
                manually_resolvable_reasons.append(multi_day_reason)
            else:
                reasons.append("multiple TeslaMate sessions span dates with missing or inconsistent tire attribution")
        if group["energy_used_status"] != "valid":
            energy_reason = f"TeslaMate charge_energy_used is {group['energy_used_status']}; all completed-session values must be known and positive"
            reasons.append(energy_reason)
            manually_resolvable_reasons.append(energy_reason)
        if group["multi_session_group"]:
            overlap_reason = "multiple TeslaMate sessions share this rounded odometer; possible overlap/double counting cannot be excluded and manual verification is required"
            reasons.append(overlap_reason)
            manually_resolvable_reasons.append(overlap_reason)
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
        group_boundary_dates = set(group.get("start_dates", [])) | set(group.get("end_dates", []))
        for existing, existing_day, existing_odo in parsed_existing:
            if ((existing_day is not None and existing_day.isoformat() in group_boundary_dates)
                    or (existing_odo is not None and int(existing_odo.quantize(Decimal("1"), rounding=ROUND_HALF_UP)) == group["odometer_km"])):
                reasons.append("possible duplicate matches an existing entry; existing records are never modified")
                break
        if candidate_dates.intersection(group_boundary_dates):
            reasons.append("another TeslaMate group on this date may duplicate a Spritmonitor entry")
        candidate_dates.update(group_boundary_dates)
        journal = store.write_status(group["candidate_id"])
        if journal:
            reasons.append(f"write previously attempted; journal status is {journal['status']} and it will not be retried")
            group["write_status"] = journal
            previous_ids = set(journal.get("snapshot_charge_ids") or [])
            current_ids = set(group["charge_ids"])
            previous_quantity = journal.get("snapshot_quantity")
            quantity_delta = (group["quantity_kwh"] - previous_quantity
                              if group["quantity_kwh"] is not None and previous_quantity is not None else None)
            if current_ids != previous_ids or (quantity_delta is not None and abs(quantity_delta) >= 0.001):
                group["group_growth"] = {
                    "changed_since_write_attempt": True,
                    "new_charge_ids": sorted(current_ids - previous_ids),
                    "removed_charge_ids": sorted(previous_ids - current_ids),
                    "quantity_delta_kwh": round(quantity_delta, 3) if quantity_delta is not None else None,
                    "action": "manual review; existing Spritmonitor entries are never amended and this group will not be rewritten",
                }
                reasons.append("same-odometer group changed after a write attempt; new group contents remain visible for manual review")
        group["manual_review_reasons"] = list(dict.fromkeys([
            "multi_session_date_span" if "sessions span dates" in reason else
            "multi_session_overlap" if "multiple TeslaMate sessions" in reason else
            "energy_incomplete_or_invalid" if "charge_energy_used" in reason else
            "cost_incomplete_or_invalid"
            for reason in manually_resolvable_reasons
        ]))
        group["manual_review_eligible"] = bool(manually_resolvable_reasons) and all(
            reason in manually_resolvable_reasons for reason in reasons
        )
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
        "write_defaults": write_defaults,
        "cost_contract": {
            "source": "TeslaMate charge cost",
            "aggregation": "sum every completed session at the rounded odometer; no partial sums",
            "zero_policy": "ambiguous_zero; TeslaMateApi COALESCE(cost,0) prevents distinguishing free from missing",
            "currency": settings.teslamate_cost_currency or None,
            "currency_id": settings.sm_currency_id,
            "currency_verified": bool(currency_verified and currency_configured),
            "price_type": 0,
        },
        "energy_contract": {
            "source_field": "charge_energy_used",
            "source_description": "TeslaMate-side charging estimate; not a physical measurement",
            "api_implementation_note": "Current inspected TeslaMateApi /charges source calculates this field as COALESCE(GREATEST(charge_energy_used, charge_energy_added),0); raw used-source presence is not exposed separately.",
            "aggregation": "sum only if every session in the rounded-odometer group has a finite positive charge_energy_used",
            "invalid_group_quantity": None,
            "multi_session_groups": "review_required; potential overlap/double counting cannot be ruled out",
        },
        "percent_contract": {
            "source_field": "battery_details.end_battery_level",
            "selection": "chronologically last session in the rounded-odometer group",
            "valid_range": "integer 0..100; zero is retained because TeslaMateApi selects the field directly without COALESCE",
            "invalid_value": None,
        },
        "charging_duration_contract": {
            "source_field": "duration_min",
            "aggregation": "sum only when every session has a valid duration and explicit timezone-aware non-overlapping timestamps",
            "source_description": "TeslaMate elapsed first-to-last sample interval; not verified continuous charger-on time",
            "gaps": "excluded; inter-session idle time is never counted",
            "invalid_group_duration": None,
        },
        "boundary": boundary,
        "items": groups,
        "warnings": warnings,
        "tire_history": tire_rows,
        "trailer_days": [{"date": day, "trailer": status} for day, status in sorted(trailer_days.items())],
    }


def _charge_type_proposal(tm: TeslaMateReader, group: dict[str, Any], car_id: int) -> dict[str, Any]:
    """Return a cautious AC/DC proposal and a fingerprint of its upstream evidence."""
    detail_method = getattr(tm, "charge_details", None)
    raw_results: list[Any] = []
    session_types: list[str | None] = []
    failure_reasons: list[str] = []
    if not callable(detail_method):
        failure_reasons.append("TeslaMate client does not support the charge details endpoint")
    else:
        for charge_id in group.get("charge_ids", []):
            try:
                raw = detail_method(charge_id)
                raw_results.append(raw)
                details_charge = _validate_charge_detail_response(raw, car_id, charge_id)
                samples = details_charge["charge_details"]
                if not samples:
                    session_types.append(None)
                    failure_reasons.append(f"charge {charge_id} has no charge detail samples")
                    continue
                flags = [sample["fast_charger_info"]["fast_charger_present"] for sample in samples]
                if any(flag is None for flag in flags) or len(set(flags)) != 1:
                    session_types.append(None)
                    failure_reasons.append(f"charge {charge_id} has null or inconsistent fast-charger samples")
                    continue
                has_positive_power = any(
                    sample["charger_details"]["charger_power"] is not None
                    and sample["charger_details"]["charger_power"] > 0
                    for sample in samples
                )
                if not has_positive_power:
                    session_types.append(None)
                    failure_reasons.append(f"charge {charge_id} has no positive charger_power sample")
                    continue
                session_types.append("dc" if flags[0] is True else "ac")
            except Exception as exc:
                raw_results.append({"charge_id": str(charge_id), "error_type": type(exc).__name__})
                session_types.append(None)
                failure_reasons.append(f"charge {charge_id} details unavailable or invalid ({type(exc).__name__})")

    input_fingerprint = hashlib.sha256(json.dumps(
        raw_results, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str,
    ).encode("utf-8")).hexdigest()
    if failure_reasons:
        charge_type = None
        reason = "; ".join(dict.fromkeys(failure_reasons))
    elif not session_types or any(value is None for value in session_types):
        charge_type = None
        reason = "charge details are incomplete; AC/DC type is unknown"
    elif len(set(session_types)) != 1:
        charge_type = None
        reason = "sessions have mixed AC/DC proposals; group type is unknown"
    else:
        charge_type = session_types[0]
        reason = (
            f"all sessions have strict fast_charger_present={charge_type == 'dc'} samples "
            "and at least one positive charger_power sample per session; proposal remains uncertain"
        )
    return {
        "charge_type": charge_type,
        "charge_type_reason": reason,
        "charge_type_source": "teslamate_api_charge_details",
        "charge_type_source_uncertain": True,
        "charge_type_input_fingerprint": input_fingerprint,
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

    def _verify_currency(self, sm: SpritmonitorClient) -> tuple[bool, str | None]:
        currency_id = self.settings.sm_currency_id
        source_currency = self.settings.teslamate_cost_currency.strip().upper()
        if currency_id is None or currency_id < 0 or not source_currency:
            return False, "TESLAMATE_COST_CURRENCY and a non-negative SPRITMONITOR_CURRENCY_ID are required"
        try:
            currencies = sm.currencies()
        except Exception as exc:
            return False, f"Unable to verify currency via Spritmonitor /currencies.json ({type(exc).__name__})"
        matching_ids = [item for item in currencies if item.get("id") == currency_id]
        if len(matching_ids) != 1:
            return False, f"Spritmonitor currency ID {currency_id} was not uniquely found in /currencies.json"
        name = matching_ids[0].get("name")
        if not _currency_name_matches(source_currency, name):
            return False, (f"Spritmonitor currency ID {currency_id} does not match configured TeslaMate cost currency "
                           f"{source_currency!r}")
        return True, None

    def preview(self) -> dict[str, Any]:
        tm, sm = self._clients()
        charges = tm.charges()
        fuelings = sm.fuelings()
        currency_verified, currency_error = self._verify_currency(sm)
        # TeslaMateApi reports the configured distance unit in data.units.
        length_unit = "km"
        if isinstance(tm, TeslaMateApi):
            length_unit = tm.length_unit or ""
        spritmonitor_distance_unit = _verified_spritmonitor_distance_unit(sm, self.settings.sm_vehicle_id)
        preview = build_preview(charges, fuelings, self.store, self.settings, length_unit,
                                currency_verified, currency_error, spritmonitor_distance_unit)
        # Details are only useful for the earliest candidate a user could actually write.
        # Do not multiply requests across historical or blocked groups.
        first_write_candidate = next((item for item in preview["items"]
                                      if item.get("candidate_id") and (
                                          item.get("status") == "eligible_for_explicit_write"
                                          or item.get("manual_review_eligible"))), None)
        if first_write_candidate is not None:
            first_write_candidate.update(_charge_type_proposal(
                tm, first_write_candidate, self.settings.teslamate_car_id,
            ))
            first_write_candidate["write_fingerprint"] = _write_fingerprint(
                first_write_candidate, self.settings,
            )
        return preview

    def reconciliation(self) -> dict[str, Any]:
        """Read both paginated sources and compare records; this method never writes."""
        tm, sm = self._clients()
        charges = tm.charges()
        fuelings = sm.fuelings()
        currency_verified, _currency_error = self._verify_currency(sm)
        spritmonitor_distance_unit = _verified_spritmonitor_distance_unit(sm, self.settings.sm_vehicle_id)
        length_unit = tm.length_unit if isinstance(tm, TeslaMateApi) else "km"
        return build_reconciliation(
            charges, fuelings, self.settings.timezone, length_unit or "", currency_verified,
            self.settings.sm_currency_id, self.settings.teslamate_cost_currency, spritmonitor_distance_unit,
        )

    def write(self, candidate_id: str, fingerprint: str, confirmed: bool,
              manual_values: dict[str, Any] | None = None) -> dict[str, Any]:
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
        normalized_manual_values = None
        if manual_values is not None:
            if not isinstance(manual_values, dict) or manual_values.get("confirmed") is not True:
                raise UnsafeWrite("manual_values.confirmed=true is required")
            if not candidate.get("manual_review_eligible"):
                raise UnsafeWrite("candidate is not explicitly eligible for manual review values")
            if set(manual_values) != {"quantity_kwh", "price", "confirmed"}:
                raise UnsafeWrite("manual_values must contain only quantity_kwh, price, and confirmed")
            raw_quantity, raw_price = manual_values.get("quantity_kwh"), manual_values.get("price")
            if (isinstance(raw_quantity, bool) or not isinstance(raw_quantity, (int, float, Decimal))
                    or isinstance(raw_price, bool) or not isinstance(raw_price, (int, float, Decimal))):
                raise UnsafeWrite("manual quantity_kwh and price must be JSON numbers")
            quantity = _as_number(raw_quantity)
            price = _as_number(raw_price)
            if quantity is None or quantity <= 0:
                raise UnsafeWrite("manual quantity_kwh must be a finite number greater than zero")
            if price is None or price < 0:
                raise UnsafeWrite("manual price must be a finite non-negative number")
            normalized_manual_values = {
                "quantity_kwh": format(quantity, "f"),
                "price": format(price, "f"),
            }
        elif candidate["status"] != "eligible_for_explicit_write":
            raise UnsafeWrite("candidate is not safe to write: " + "; ".join(candidate.get("reasons", [])))
        if not hmac.compare_digest(candidate["write_fingerprint"], fingerprint):
            raise UnsafeWrite("preview content changed; review the latest preview and confirm its fingerprint")
        if self.store.write_status(candidate_id):
            raise UnsafeWrite("this candidate has already been attempted; refusing retry")
        _, sm = self._clients()
        if _verified_spritmonitor_distance_unit(sm, self.settings.sm_vehicle_id) != "km":
            raise UnsafeWrite("Spritmonitor vehicle tripunit is not verified as km; refusing odometer/trip write")
        currency_verified, currency_error = self._verify_currency(sm)
        if not currency_verified:
            raise UnsafeWrite(currency_error or "Spritmonitor currency is not verified")
        reserved = self.store.reserve_write(candidate_id, candidate["quantity_kwh"], candidate["charge_ids"])
        if not reserved:
            raise UnsafeWrite("another request already reserved this candidate")
        values = _write_values(candidate, self.settings)
        if normalized_manual_values is not None:
            values["quantity"] = normalized_manual_values["quantity_kwh"]
            values["price"] = normalized_manual_values["price"]
        try:
            result = sm.add_fueling(values)
        except Exception as exc:
            # A timeout/connection loss could mean the remote service stored the record. Never retry.
            self.store.finish_write(candidate_id, "unknown", f"outcome uncertain: {type(exc).__name__}: {exc}")
            raise SyncError("Spritmonitor write outcome is uncertain; candidate is locked against retry") from exc
        self.store.finish_write(candidate_id, "succeeded", json.dumps(result, ensure_ascii=False))
        response = {"candidate_id": candidate_id, "status": "succeeded", "result": result}
        if normalized_manual_values is not None:
            response["manual_values"] = normalized_manual_values
        return response
