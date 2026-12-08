import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, HTTPException, Header, Path as PathParam, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from . import storage
from .api import agent, location, nearby, recommendation, route, trips, weather
from .auth import session_token
from .schemas.common import Capability, Module
from .services import registry
from .services.trip_repository import init_trip_storage

ROOT = Path(__file__).resolve().parent
@asynccontextmanager
async def lifespan(app):
    storage.init_db()
    init_trip_storage()
    yield


app = FastAPI(title="CampusGo Web API", version="2.4.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
for module in (location, weather, route, nearby, recommendation, agent, trips):
    app.include_router(module.router)

class Credentials(BaseModel):
    username: str = Field(min_length=3, max_length=40)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("username", mode="before")
    @classmethod
    def strip_username(cls, value):
        return value.strip() if isinstance(value, str) else value

class PlanRequest(BaseModel): title: str = Field(min_length=1, max_length=100); destination_name: str = ""; destination_lat: float | None = None; destination_lon: float | None = None; plan: dict = {}

@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    errors = [{key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)

@app.get("/")
def home(): return FileResponse(ROOT / "static" / "index.html")

@app.get("/api/health")
def health():
    nearby_ready = registry.nearby.capability == "ready"
    route_ready = registry.route.capability == "ready"
    return {
        "success": True,
        "service": "CampusGo Web API",
        "real_tools": ["search_location", "get_weather"] + (["search_places"] if nearby_ready else [])
        + (["route_planning"] if route_ready else []),
        "unavailable_tools": ([] if route_ready else ["route_planning"]) + ([] if nearby_ready else ["nearby_search"]),
    }

@app.get("/api/capabilities", response_model=dict[Module, Capability])
def capabilities():
    return registry.capabilities()

@app.post("/api/auth/register")
def create_user(body: Credentials):
    try:
        storage.register(body.username, body.password)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "用户名已存在，请登录或换一个用户名") from None
    return {"success": True, "message": "注册成功，请登录"}

@app.post("/api/auth/login")
def sign_in(body: Credentials, request: Request, response: Response):
    token = storage.login(body.username, body.password)
    if not token:
        raise HTTPException(401, "用户名或密码错误")
    response.set_cookie(
        "campusgo_session", token, httponly=True, samesite="strict",
        secure=request.url.scheme == "https", max_age=storage.session_seconds(),
    )
    return {"success": True, "token": token, "username": body.username}

@app.get("/api/auth/me")
def account(request: Request, authorization: str | None = Header(None)):
    user = storage.account_for_token(session_token(request, authorization))
    if user is None:
        raise HTTPException(401, "请先登录")
    return {"success": True, "username": user["username"]}


@app.post("/api/auth/logout")
def sign_out(request: Request, response: Response, authorization: str | None = Header(None)):
    token = session_token(request, authorization)
    storage.logout(token)
    if not authorization or token == request.cookies.get("campusgo_session"):
        response.delete_cookie("campusgo_session")
    return {"success": True}

@app.post("/api/plans")
def save_plan(body: PlanRequest, request: Request, authorization: str | None = Header(None)):
    user_id = storage.user_for_token(session_token(request, authorization))
    if not user_id: raise HTTPException(401, "登录后才能保存计划")
    with storage.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        identity = (user_id, body.title, body.destination_name, body.destination_lat, body.destination_lon)
        matches = conn.execute(
            """SELECT id, plan_json FROM travel_plans WHERE user_id=? AND title=?
               AND destination_name=? AND destination_lat IS ? AND destination_lon IS ?
               ORDER BY id DESC""", identity,
        )
        for existing in matches:
            if json.loads(existing["plan_json"]) == body.plan:
                return {"success": True, "id": existing["id"], "already_saved": True}
        cur = conn.execute(
            """INSERT INTO travel_plans
               (user_id,title,destination_name,destination_lat,destination_lon,plan_json,created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (*identity, json.dumps(body.plan, ensure_ascii=False), storage.now()),
        )
    return {"success": True, "id": cur.lastrowid}

@app.get("/api/plans")
def list_plans(request: Request, authorization: str | None = Header(None)):
    user_id = storage.user_for_token(session_token(request, authorization))
    if not user_id: raise HTTPException(401, "登录后才能查看计划")
    with storage.connection() as conn:
        rows = conn.execute("SELECT * FROM travel_plans WHERE user_id=? ORDER BY id DESC", (user_id,)).fetchall()
    return {"success": True, "plans": [{**dict(r), "plan": json.loads(r["plan_json"])} for r in rows]}


@app.delete("/api/plans/{plan_id}")
def delete_plan(
    request: Request,
    plan_id: int = PathParam(gt=0, le=2**63 - 1),
    authorization: str | None = Header(None),
):
    user_id = storage.user_for_token(session_token(request, authorization))
    if user_id is None:
        raise HTTPException(401, "登录后才能删除计划")
    with storage.connection() as conn:
        deleted = conn.execute(
            "DELETE FROM travel_plans WHERE id=? AND user_id=?", (plan_id, user_id),
        )
        if deleted.rowcount == 0:
            if conn.execute("SELECT 1 FROM travel_plans WHERE id=?", (plan_id,)).fetchone():
                raise HTTPException(403, "你没有权限删除这条出行计划")
            raise HTTPException(404, "这条出行计划不存在或已删除")
    return {"success": True, "id": plan_id}
