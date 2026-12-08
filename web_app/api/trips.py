import base64
import binascii
import logging
import sqlite3
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from .. import storage
from ..auth import session_token
from ..schemas.trips import ConfirmInput, EditInput, RestoreInput, TripDraftInput, TripFailure
from ..services import registry
from ..services.base import ServiceError
from ..services.trip_engine import TripPlanEngine

logger = logging.getLogger(__name__)
PREFIX = "/api/v3"


def response(request, data=None, *, status=200, error=None, location=None):
    headers = {"Cache-Control": "no-store"}
    if location:
        headers["Location"] = location
    payload = {"success": error is None, "data": data, "error": error,
               "meta": {"api_version": "3", "request_id": request.state.trip_request_id}}
    if error is not None:
        payload = TripFailure.model_validate(payload).model_dump(mode="json")
    return JSONResponse(status_code=status, headers=headers, content=payload)


class TripRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            request.state.trip_request_id = str(uuid4())
            try:
                return await handler(request)
            except ServiceError as exc:
                return response(request, status=exc.status, error=exc.error.model_dump())
            except RequestValidationError as exc:
                details = {"fields": [".".join(map(str, item["loc"])) for item in exc.errors()]}
                return response(request, status=422, error={
                    "code": "INVALID_INPUT", "message": "请检查请求参数", "details": details,
                })
            except sqlite3.Error as exc:
                logger.error("Trip storage failure (%s)", type(exc).__name__)
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                busy = code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                return response(request, status=503 if busy else 500, error={
                    "code": "SERVICE_UNAVAILABLE" if busy else "STORAGE_ERROR",
                    "message": "行程存储暂时不可用" if busy else "行程数据操作失败", "details": None,
                })

        return handle


router = APIRouter(
    prefix=PREFIX, tags=["trips-v3"], route_class=TripRoute,
    responses={status: {"model": TripFailure} for status in (401, 403, 404, 409, 410, 422, 500, 503)},
)


def _actor(request: Request, authorization: Annotated[str | None, Header()] = None):
    user_id = storage.user_for_token(session_token(request, authorization))
    if user_id is None:
        raise ServiceError(401, "AUTH_REQUIRED", "请先登录")
    if not authorization and request.method in {"POST", "DELETE"}:
        origin = f"{request.url.scheme}://{request.url.netloc}"
        if request.headers.get("origin") != origin:
            raise ServiceError(403, "ORIGIN_DENIED", "请求来源不受信任")
    return user_id


def _engine():
    route = registry.route
    provider = (lambda query: route.get_route(query).data) if route.capability == "ready" else None
    return TripPlanEngine(provider)


def _cursor(value):
    if value is None:
        return None
    try:
        timestamp, item_id = _decode_cursor(value).split("/", 1)
        parsed = datetime.fromisoformat(timestamp)
        if parsed.utcoffset() is None:
            raise ValueError("Cursor must include a timezone")
        return timestamp, str(UUID(item_id))
    except ValueError:
        raise ServiceError(422, "INVALID_INPUT", "分页游标无效") from None


def _revision_cursor(value):
    if value is None:
        return None
    value = _decode_cursor(value)
    if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 2**63 - 1:
        raise ServiceError(422, "INVALID_INPUT", "分页游标无效")
    return int(value)


def _decode_cursor(value):
    try:
        return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True).decode("ascii")
    except (binascii.Error, UnicodeError, ValueError):
        raise ServiceError(422, "INVALID_INPUT", "分页游标无效") from None


Actor = Annotated[int, Depends(_actor)]
Engine = Annotated[TripPlanEngine, Depends(_engine)]
Key = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
Limit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(max_length=128)]
Version = Annotated[int, Path(ge=1, le=2**63 - 1)]
ProposalStatus = Literal["pending", "applied", "discarded", "expired"]


def _created(request, proposal):
    return response(request, proposal, status=201, location=f"{PREFIX}/plan-proposals/{proposal['id']}")


@router.post("/trips", status_code=201)
def create(request: Request, body: TripDraftInput, actor: Actor, engine: Engine, key: Key):
    return _created(request, engine.create_proposal(actor, body, key))


@router.get("/trips")
def list_trips(request: Request, actor: Actor, engine: Engine, limit: Limit = 20, cursor: Cursor = None):
    return response(request, engine.trips(actor, limit, _cursor(cursor)))


@router.get("/trips/{trip_id}")
def trip(request: Request, trip_id: UUID, actor: Actor, engine: Engine):
    return response(request, engine.trip(actor, str(trip_id)))


@router.delete("/trips/{trip_id}")
def delete(request: Request, trip_id: UUID, actor: Actor, engine: Engine):
    return response(request, engine.delete(actor, str(trip_id)))


@router.post("/trips/{trip_id}/proposals", status_code=201)
def edit(request: Request, trip_id: UUID, body: EditInput, actor: Actor, engine: Engine, key: Key):
    return _created(request, engine.edit_proposal(actor, str(trip_id), body, key))


@router.get("/trips/{trip_id}/revisions")
def revisions(
    request: Request, trip_id: UUID, actor: Actor, engine: Engine, limit: Limit = 20, cursor: Cursor = None,
):
    return response(request, engine.revisions(actor, str(trip_id), limit, _revision_cursor(cursor)))


@router.get("/trips/{trip_id}/revisions/{revision_no}")
def revision(request: Request, trip_id: UUID, revision_no: Version, actor: Actor, engine: Engine):
    return response(request, engine.trip(actor, str(trip_id), revision_no))


@router.post("/trips/{trip_id}/revisions/{revision_no}/restore-proposals", status_code=201)
def restore(request: Request, trip_id: UUID, revision_no: Version, body: RestoreInput,
            actor: Actor, engine: Engine, key: Key):
    return _created(request, engine.restore_proposal(actor, str(trip_id), revision_no, body, key))


@router.get("/plan-proposals")
def proposals(
    request: Request, actor: Actor, engine: Engine, limit: Limit = 20, cursor: Cursor = None,
    trip_id: UUID | None = None, status: ProposalStatus | None = None,
):
    return response(request, engine.proposals(actor, limit, _cursor(cursor), str(trip_id) if trip_id else None, status))


@router.get("/plan-proposals/{proposal_id}")
def proposal(request: Request, proposal_id: UUID, actor: Actor, engine: Engine):
    return response(request, engine.proposal(actor, str(proposal_id)))


@router.post("/plan-proposals/{proposal_id}/confirm")
def confirm(request: Request, proposal_id: UUID, body: ConfirmInput, actor: Actor, engine: Engine, key: Key):
    return response(request, engine.confirm(actor, str(proposal_id), body))


@router.post("/plan-proposals/{proposal_id}/discard")
def discard(request: Request, proposal_id: UUID, actor: Actor, engine: Engine, key: Key):
    return response(request, engine.discard(actor, str(proposal_id)))
