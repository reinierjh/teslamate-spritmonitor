from __future__ import annotations

import hmac
import os
from datetime import date
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr

from sync_service import (Settings, StateStore, StrictAllowedHostMiddleware, SyncError,
                          Synchronizer, UnsafeWrite)
from update_service import UpdateConflict, UpdateOutcomeUncertain, UpdateService


settings = Settings.from_env()
store = StateStore(settings.database_path)
sync = Synchronizer(settings, store)
updates = UpdateService(settings, store)
app = FastAPI(title="TeslaMate-Spritmonitor Sync API", version="1.0.0")
default_allowed_hosts = ("localhost", "127.0.0.1", "[::1]")
configured_hosts = os.getenv("SYNC_ALLOWED_HOSTS")
allowed_hosts = (tuple(host.strip() for host in configured_hosts.split(",") if host.strip())
                 if configured_hosts and configured_hosts.strip() else default_allowed_hosts)
if not allowed_hosts:
    raise ValueError("SYNC_ALLOWED_HOSTS must contain at least one hostname")
app.add_middleware(StrictAllowedHostMiddleware, allowed_hosts=allowed_hosts)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.middleware("http")
async def prevent_api_caching(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/v1/"):
        response.headers["Cache-Control"] = "private, no-store"
        response.headers.add_vary_header("Authorization")
        response.headers.add_vary_header("X-Sync-API-Token")
    return response


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse("static/index.html")


class TireInput(BaseModel):
    effective_date: date
    tire_type: Literal["summertires", "wintertires", "allyeartires"]


class TrailerDayInput(BaseModel):
    date: date
    trailer: StrictBool


class ManualValuesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quantity_kwh: StrictInt | StrictFloat = Field(gt=0, allow_inf_nan=False)
    price: StrictInt | StrictFloat = Field(ge=0, allow_inf_nan=False)
    confirmed: Literal[True]


class WriteInput(BaseModel):
    candidate_id: str = Field(min_length=24, max_length=24, pattern="^[a-f0-9]+$")
    fingerprint: str = Field(min_length=64, max_length=64, pattern="^[a-f0-9]{64}$")
    confirm: bool = False
    manual_values: ManualValuesInput | None = None
    include_position: StrictBool = False


class UpdatePreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fueling_id: StrictInt = Field(gt=0)
    price: StrictStr = Field(min_length=1, max_length=64)


class UpdateConfirmInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: StrictStr = Field(pattern=r"^[a-f0-9]{32}$")
    fingerprint: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    confirm: StrictBool
    risk_ack: StrictBool


def require_admin(
    authorization: str | None = Header(default=None),
    api_token: str | None = Header(default=None, alias="X-Sync-API-Token"),
) -> None:
    if not settings.sync_api_token:
        raise HTTPException(status_code=403, detail="Administrative/write API is disabled: SYNC_API_TOKEN is not configured")
    supplied_tokens = (
        api_token or "",
        authorization.removeprefix("Bearer ") if authorization else "",
    )
    expected = settings.sync_api_token.encode("utf-8")
    if not any(hmac.compare_digest(token.encode("utf-8"), expected) for token in supplied_tokens):
        raise HTTPException(status_code=401, detail="Invalid API token")


@app.get("/healthz")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/v1/ui-config")
def ui_config() -> dict[str, bool]:
    # Presentation hint only: this never changes require_admin or the protected routes.
    proxy_managed_auth = os.getenv("UI_PROXY_MANAGED_AUTH", "false").strip().lower() == "true"
    return {"proxy_managed_auth": proxy_managed_auth}


@app.get("/api/v1/preview", dependencies=[Depends(require_admin)])
def preview() -> dict:
    try:
        return sync.preview()
    except SyncError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Upstream request failed: {type(exc).__name__}") from exc


@app.get("/api/v1/reconciliation", dependencies=[Depends(require_admin)])
def reconciliation() -> dict:
    try:
        return sync.reconciliation()
    except SyncError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        # Keep upstream exception text (which may contain URLs or credentials) out of responses.
        raise HTTPException(status_code=502, detail=f"Upstream request failed: {type(exc).__name__}") from exc


@app.get("/api/v1/tyres", dependencies=[Depends(require_admin)])
def get_tires() -> dict:
    return {"items": store.tires()}


@app.put("/api/v1/tyres", dependencies=[Depends(require_admin)])
def set_tire(payload: TireInput) -> dict:
    store.set_tire(payload.effective_date, payload.tire_type)
    return {"effective_date": payload.effective_date.isoformat(), "tire_type": payload.tire_type}


@app.get("/api/v1/trailer-days", dependencies=[Depends(require_admin)])
def get_trailer_days() -> dict:
    return {"items": store.trailer_days()}


@app.put("/api/v1/trailer-days", dependencies=[Depends(require_admin)])
def add_trailer_day(payload: TrailerDayInput) -> dict:
    store.set_trailer_day(payload.date, payload.trailer)
    return {"date": payload.date.isoformat(), "trailer": payload.trailer, "confirmed": True}


@app.delete("/api/v1/trailer-days/{day}", dependencies=[Depends(require_admin)])
def remove_trailer_day(day: date) -> dict:
    store.clear_trailer_day(day)
    return {"date": day.isoformat(), "trailer": None, "confirmed": False}


@app.post("/api/v1/write", dependencies=[Depends(require_admin)])
def write(payload: WriteInput) -> dict:
    try:
        manual_values = payload.manual_values.model_dump() if payload.manual_values is not None else None
        return sync.write(
            payload.candidate_id, payload.fingerprint, payload.confirm, manual_values,
            include_position=payload.include_position,
        )
    except UnsafeWrite as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Write failed or outcome uncertain: {type(exc).__name__}") from exc


@app.post("/api/v1/updates/preview", dependencies=[Depends(require_admin)])
def update_preview(payload: UpdatePreviewInput) -> dict:
    try:
        return updates.preview(payload.fueling_id, payload.price)
    except UpdateConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Update preview failed: {type(exc).__name__}") from None


@app.post("/api/v1/updates/confirm", dependencies=[Depends(require_admin)])
def update_confirm(payload: UpdateConfirmInput) -> dict:
    try:
        return updates.confirm(payload.plan_id, payload.fingerprint,
                               confirm=payload.confirm, risk_ack=payload.risk_ack)
    except UpdateOutcomeUncertain as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    except UpdateConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except SyncError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Update failed or outcome uncertain: {type(exc).__name__}") from None
