import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from httpx import ASGITransport, AsyncClient

from web_app import storage
from web_app.api import trips
from web_app.main import app
from web_app.schemas.route import RouteResult
from web_app.schemas.trips import TripFailure
from web_app.services.trip_engine import TripPlanEngine
from web_app.services.trip_repository import TripRepository, init_trip_storage, transaction

TRIPS = "/api/v3/trips"
PROPOSALS = "/api/v3/plan-proposals"

DRAFT = {
    "title": "深圳周末出行",
    "travel_date": "2027-01-02",
    "budget": "120.00",
    "preferences": {"party_size": 2},
    "stops": [
        {"name": "深圳大学粤海校区", "coordinates": {
            "latitude": 22.532641, "longitude": 113.936577, "coordinate_system": "GCJ-02",
        }},
        {"name": "梧桐山", "coordinates": {
            "latitude": 22.574, "longitude": 114.209, "coordinate_system": "GCJ-02",
        }},
    ],
}


class TripEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(storage, "DB_PATH", Path(directory) / "trip-tests.sqlite"))
        storage.init_db()
        storage.register("owner", "trip-test-password")
        storage.register("other", "trip-test-password")
        self.owner_token = storage.login("owner", "trip-test-password")
        self.owner = {"Authorization": f"Bearer {self.owner_token}"}
        self.other = {"Authorization": f"Bearer {storage.login('other', 'trip-test-password')}"}
        init_trip_storage()
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver",
        ))

    async def post(self, path, body, *, actor=None, key=None):
        headers = {**(actor if actor is not None else self.owner), "Idempotency-Key": key or str(uuid4())}
        return await self.client.post(path, json=body, headers=headers)

    async def get(self, path, actor=None):
        return await self.client.get(path, headers=actor if actor is not None else self.owner)

    def data(self, response, status=200):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        self.assertTrue(response.json()["success"])
        return response.json()["data"]

    def error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.json()["error"]["code"], code)

    async def draft(self, **changes):
        return self.data(await self.post(TRIPS, {**DRAFT, **changes}), 201)

    async def confirm(self, proposal, **kwargs):
        return await self.post(f"{PROPOSALS}/{proposal['id']}/confirm", {
            "expected_base_revision_no": proposal["base_revision_no"], "preview_token": proposal["preview_token"],
        }, **kwargs)

    async def create_plan(self):
        proposal = await self.draft()
        applied = self.data(await self.confirm(proposal))
        path = f"{TRIPS}/{applied['trip_id']}"
        return path, self.data(await self.get(path))

    async def change_stop(self, path, trip, name="莲花山公园"):
        return self.data(await self.post(f"{path}/proposals", {
            "base_revision_no": trip["current_revision"],
            "operations": [{"op": "replace_stop", "stop_id": trip["stops"][1]["id"], "stop": {"name": name}}],
        }), 201)

    async def test_openapi_matches_runtime_trip_validation_errors(self):
        openapi = (await self.client.get("/openapi.json")).json()
        documented = openapi["components"]["schemas"]["TripFailure"]
        for path, methods in openapi["paths"].items():
            if path.startswith("/api/v3/"):
                for method, operation in methods.items():
                    with self.subTest(path=path, method=method):
                        actual_schema = operation["responses"]["422"]["content"]["application/json"]["schema"]
                        self.assertEqual(actual_schema, {"$ref": "#/components/schemas/TripFailure"})
        for response in (await self.post(TRIPS, {}), await self.get(f"{TRIPS}/invalid-id")):
            self.error(response, 422, "INVALID_INPUT")
            body = response.json()
            self.assertEqual(set(body), set(documented["required"]))
            self.assertEqual(TripFailure.model_validate(body).model_dump(mode="json"), body)
            self.assertTrue(body["error"]["details"]["fields"])

    async def test_pending_two_stop_draft_and_confirmation(self):
        proposal = await self.draft()
        candidate = proposal["candidate"]
        self.assertEqual([stop["name"] for stop in candidate["stops"]], ["深圳大学粤海校区", "梧桐山"])
        self.assertEqual(len(candidate["legs"]), 1)
        leg = candidate["legs"][0]
        self.assertEqual(leg["route_status"], "pending")
        for field in ("transport_mode", "route", "distance_m", "duration_s"):
            self.assertIsNone(leg[field])
        self.assertEqual(candidate["alerts"][0]["leg_id"], leg["id"])
        self.assertEqual(self.data(await self.get(TRIPS))["items"], [])
        self.assertEqual(self.data(await self.get(f"{PROPOSALS}?status=pending"))["items"][0]["id"], proposal["id"])
        with transaction() as conn:
            for table in ("trip_plans", "trip_plan_revisions", "trip_stops", "trip_legs"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        init_trip_storage()
        reopened = self.data(await self.get(f"{PROPOSALS}/{proposal['id']}"))
        self.assertEqual(reopened["preview_token"], proposal["preview_token"])
        applied = self.data(await self.confirm(reopened))
        trip = self.data(await self.get(f"{TRIPS}/{applied['trip_id']}"))
        self.assertEqual(applied["revision_no"], 1)
        self.assertEqual(trip["status"], "active")
        self.assertEqual(trip["stops"], candidate["stops"])
        self.assertEqual(trip["legs"], candidate["legs"])
        self.assertEqual(trip["preferences"]["party_size"], 2)
        self.assertEqual(trip["budget"], "120.00")

    async def test_permissions_and_actor_cannot_be_supplied_in_body(self):
        self.error(await self.post(TRIPS, DRAFT, actor={}), 401, "AUTH_REQUIRED")
        self.error(await self.post(TRIPS, {**DRAFT, "user_id": 2}), 422, "INVALID_INPUT")
        proposal = await self.draft()
        self.error(await self.confirm(proposal, actor={}), 401, "AUTH_REQUIRED")
        self.error(await self.confirm(proposal, actor=self.other), 404, "NOT_FOUND")
        self.error(await self.get(f"{PROPOSALS}/{proposal['id']}", self.other), 404, "NOT_FOUND")
        applied = self.data(await self.confirm(proposal))
        path = f"{TRIPS}/{applied['trip_id']}"
        for subpath in ("", "/revisions", "/revisions/1"):
            self.error(await self.get(path + subpath, self.other), 404, "NOT_FOUND")
        self.error(await self.post(f"{path}/proposals", {
            "base_revision_no": 1, "operations": [{"op": "rename", "title": "别人的计划"}],
        }, actor=self.other), 404, "NOT_FOUND")
        self.error(await self.client.delete(path, headers=self.other), 404, "NOT_FOUND")
        self.client.cookies.set("campusgo_session", self.owner_token)
        self.error(await self.post(TRIPS, DRAFT, actor={"Origin": "http://other.example"}), 403, "ORIGIN_DENIED")
        self.data(await self.post(TRIPS, DRAFT, actor={"Origin": "http://testserver"}), 201)

    async def test_apply_edit_compare_and_restore_as_new_revision(self):
        path, initial = await self.create_plan()
        edit = await self.change_stop(path, initial)
        changes = [item for item in edit["diff"] if item["entity"] == "stop" and item["field"] == "name"]
        self.assertEqual([(item["before"], item["after"]) for item in changes], [("梧桐山", "莲花山公园")])
        self.assertEqual(self.data(await self.get(path))["stops"], initial["stops"])
        self.assertEqual(self.data(await self.confirm(edit))["revision_no"], 2)
        self.error(await self.confirm(edit), 409, "PROPOSAL_ALREADY_APPLIED")
        edited = self.data(await self.get(path))
        third = await self.change_stop(path, edited, "深圳湾公园")
        self.assertEqual(self.data(await self.confirm(third))["revision_no"], 3)
        self.assertEqual(self.data(await self.get(f"{path}/revisions/1"))["stops"], initial["stops"])
        proposal = self.data(await self.post(f"{path}/revisions/1/restore-proposals", {"base_revision_no": 3}), 201)
        self.assertEqual(self.data(await self.get(path))["current_revision"], 3)
        self.assertEqual(self.data(await self.confirm(proposal))["revision_no"], 4)
        restored = self.data(await self.get(path))
        for field in ("stops", "legs", "alerts", "preferences", "budget", "travel_date", "title"):
            self.assertEqual(restored[field], initial[field])
        self.assertEqual(restored["revision"]["restored_from_revision_no"], 1)
        page = self.data(await self.get(f"{path}/revisions?limit=2"))
        rest = self.data(await self.get(f"{path}/revisions?cursor={page['next_cursor']}"))
        self.assertEqual([r["revision_number"] for r in page["items"] + rest["items"]], [4, 3, 2, 1])
        self.assertEqual(self.data(await self.get(f"{path}/revisions/2"))["stops"][1]["name"], "莲花山公园")

    async def test_idempotent_draft_and_duplicate_and_stale_confirmation(self):
        first = self.data(await self.post(TRIPS, DRAFT, key="same-draft"), 201)
        self.assertEqual(self.data(await self.post(TRIPS, DRAFT, key="same-draft"), 201)["id"], first["id"])
        self.error(await self.post(TRIPS, {**DRAFT, "title": "新的标题"}, key="same-draft"),
                   409, "IDEMPOTENCY_KEY_REUSED")
        one, two = await asyncio.gather(self.confirm(first, key="confirm"), self.confirm(first, key="confirm"))
        self.assertEqual(sorted([one.status_code, two.status_code]), [200, 409])
        self.assertEqual(len(self.data(await self.get(TRIPS))["items"]), 1)
        applied = (one if one.status_code == 200 else two).json()["data"]
        path = f"{TRIPS}/{applied['trip_id']}"
        trip = self.data(await self.get(path))
        left, right = await self.change_stop(path, trip), await self.change_stop(path, trip, "红树林")
        responses = await asyncio.gather(self.confirm(left), self.confirm(right))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        self.error(next(r for r in responses if r.status_code == 409), 409, "STALE_REVISION")

    async def test_rollback_leaves_draft_retryable(self):
        proposal = await self.draft()
        with transaction(write=True) as conn:
            conn.execute(
                "CREATE TRIGGER fail_leg BEFORE INSERT ON trip_legs BEGIN SELECT RAISE(ABORT, 'test'); END"
            )
        self.error(await self.confirm(proposal), 500, "STORAGE_ERROR")
        with transaction(write=True) as conn:
            for table in ("trip_plans", "trip_plan_revisions", "trip_stops", "trip_legs", "trip_alerts"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(TripRepository(conn).proposal(1, proposal["id"])["status"], "pending")
            conn.execute("DROP TRIGGER fail_leg")
        self.assertEqual(self.data(await self.confirm(proposal))["revision_no"], 1)

    async def test_delete_retains_audit_history_and_legacy_plan_behavior(self):
        legacy = {"title": "旧计划", "destination_name": "图书馆", "plan": {"date": "2026-12-08"}}
        saved = await self.client.post("/api/plans", headers=self.owner, json=legacy)
        self.assertEqual(saved.status_code, 200)
        legacy_id = saved.json()["id"]
        init_trip_storage()
        path, trip = await self.create_plan()
        self.assertEqual(self.data(await self.client.delete(path, headers=self.owner))["status"], "deleted")
        self.error(await self.get(path), 404, "NOT_FOUND")
        self.error(await self.get(f"{path}/revisions/1"), 404, "NOT_FOUND")
        self.assertEqual(self.data(await self.get(TRIPS))["items"], [])
        previous = (await self.get("/api/plans")).json()["plans"]
        self.assertEqual([(row["id"], row["plan"]) for row in previous], [(legacy_id, legacy["plan"])])
        self.assertEqual((await self.client.delete(f"/api/plans/{legacy_id}", headers=self.owner)).status_code, 200)
        with transaction() as conn:
            self.assertIsNotNone(TripRepository(conn).revision(trip["id"], 1))
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    async def test_token_expiry_discard_and_pagination(self):
        time = datetime(2027, 1, 1, tzinfo=timezone.utc)
        engine = TripPlanEngine(clock=lambda: time)
        app.dependency_overrides[trips._engine] = lambda: engine
        self.addCleanup(app.dependency_overrides.pop, trips._engine)
        first, second = await self.draft(), await self.draft(title="另一草案")
        result = await self.post(f"{PROPOSALS}/{first['id']}/confirm", {
            "expected_base_revision_no": None, "preview_token": "0" * 64,
        })
        self.error(result, 422, "INVALID_PREVIEW_TOKEN")
        page = self.data(await self.get(f"{PROPOSALS}?limit=1"))
        rest = self.data(await self.client.get(PROPOSALS, params={"cursor": page["next_cursor"]}, headers=self.owner))
        self.assertEqual({page["items"][0]["id"], rest["items"][0]["id"]}, {first["id"], second["id"]})
        discarded = self.data(await self.post(f"{PROPOSALS}/{first['id']}/discard", {}))
        self.assertEqual(discarded["status"], "discarded")
        self.error(await self.confirm(first), 409, "PROPOSAL_NOT_PENDING")
        time += timedelta(hours=24)
        self.assertEqual(self.data(await self.get(f"{PROPOSALS}/{second['id']}"))["status"], "expired")
        self.assertIsNone(self.data(await self.get(f"{PROPOSALS}/{second['id']}"))["preview_token"])
        self.error(await self.confirm(second), 410, "PROPOSAL_EXPIRED")

    async def test_injected_fixture_route_and_strict_input(self):
        # Synthetic route only. No calls to a live route API.
        def fixture(query):
            return RouteResult.model_validate({"mode": query.mode, "routes": [{
                "duration_s": 1800, "distance_m": 1000, "coordinate_system": "GCJ-02",
                "geometry": [query.origin.model_dump(), query.destination.model_dump()],
                "steps": [{"instruction": "测试路线", "distance_m": 1000, "duration_s": 1800}],
            }]})

        provider = Mock(side_effect=fixture)
        engine = TripPlanEngine(route_provider=provider)
        app.dependency_overrides[trips._engine] = lambda: engine
        self.addCleanup(app.dependency_overrides.pop, trips._engine)
        plan = await self.draft(preferences={"allowed_modes": ["walking"]})
        self.assertEqual(plan["candidate"]["legs"][0]["route_status"], "available")
        self.assertEqual(plan["candidate"]["legs"][0]["duration_s"], 1800)
        provider.assert_called_once()
        self.data(await self.confirm(plan))
        provider.assert_called_once()
        provider.side_effect = trips.ServiceError(504, "UPSTREAM_TIMEOUT", "模拟超时")
        unavailable = await self.draft(preferences={"allowed_modes": ["walking"]})
        self.assertEqual(unavailable["candidate"]["legs"][0]["route_status"], "unavailable")
        self.assertIsNone(unavailable["candidate"]["legs"][0]["distance_m"])
        self.data(await self.confirm(unavailable))
        misordered = {"stops": [
            {**DRAFT["stops"][0], "arrival_at": "2027-01-02T10:00:00+08:00"},
            {**DRAFT["stops"][1], "arrival_at": "2027-01-02T09:00:00+08:00"},
        ]}
        self.error(await self.post(TRIPS, {**DRAFT, **misordered}), 422, "INVALID_INPUT")
