import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from httpx import ASGITransport, AsyncClient

from web_app import storage
from web_app.agent.tool_executor import ToolExecutor
from web_app.agent.tool_schemas import ToolContext
from web_app.main import app
from web_app.schemas.common import Coordinates, Success
from web_app.schemas.route import RouteResult
from web_app.schemas.trips import TripDraftInput
from web_app.services import registry
from web_app.services.trip_draft import build_snapshot, new_stops
from web_app.services.trip_repository import init_trip_storage

KEY = "route-fixture-only"
ORIGIN = {"latitude": 22.53, "longitude": 113.93, "coordinate_system": "GCJ-02"}
DEST = {"latitude": 22.54, "longitude": 113.94, "coordinate_system": "GCJ-02"}
BODY = {"origin": ORIGIN, "destination": DEST}
STEP = {"instruction": "向东步行", "distance": "1100", "duration": "660",
        "polyline": "113.93,22.53;113.935,22.535;113.94,22.54"}
WALK = {"status": "1", "route": {"paths": [{"distance": "1100", "duration": "660", "steps": [STEP]}]}}
TRANSIT = {"status": "1", "route": {"distance": "12345", "transits": [{
    "duration": "390", "cost": "2.50", "segments": [{
        "walking": {"distance": "100", "duration": "90", "steps": [{
            "polyline": "113.93,22.53;113.931,22.531",
        }]},
        "bus": {"buslines": [{
            "name": "测试公交 101", "distance": "800", "duration": "300",
            "polyline": "113.931,22.531;113.94,22.54",
        }, {
            "name": "备选公交", "distance": "3000", "duration": "900",
            "polyline": "113.931,22.531;113.99,22.80",
        }]},
    }],
}]}}


def response(data, status=200, headers=None):
    return Mock(status_code=status, headers=headers or {}, **{"json.return_value": data})


class RouteProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.environment = self.enterContext(patch.dict(os.environ, {"AMAP_KEY": KEY}))
        self.get = self.enterContext(patch("route_planner.requests.get"))
        self.get.return_value = response(WALK)
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver",
        ))

    async def query(self, **changes):
        return await self.client.post("/api/routes", json={**BODY, **changes})

    async def test_walking_validates_full_v3_shape_and_preserves_geometry(self):
        reply = await self.query()
        self.assertEqual(reply.status_code, 200, reply.text)
        value = Success[RouteResult].model_validate(reply.json())
        self.assertEqual(value.meta.source, "real")
        route = value.data.routes[0]
        self.assertEqual((route.distance_m, route.duration_s), (1100, 660))
        self.assertEqual(route.steps[0].instruction, "向东步行")
        self.assertEqual(route.coordinate_system, "GCJ-02")
        self.assertEqual([(p.longitude, p.latitude) for p in route.geometry],
                         [(113.93, 22.53), (113.935, 22.535), (113.94, 22.54)])
        self.assertEqual(self.get.call_args.kwargs["params"]["origin"], "113.930000,22.530000")
        self.assertEqual((await self.client.get("/api/capabilities")).json()["route"], "ready")

    async def test_transit_uses_component_distances_fare_and_wgs84_conversion_once(self):
        self.get.return_value = response(TRANSIT)
        with patch("web_app.services.route_provider.wgs84_to_gcj02", return_value=(113.93, 22.53)) as convert:
            reply = await self.query(mode="transit", origin={**ORIGIN, "coordinate_system": "WGS84"})
        self.assertEqual(reply.status_code, 200, reply.text)
        convert.assert_called_once_with(113.93, 22.53)
        route = Success[RouteResult].model_validate(reply.json()).data.routes[0]
        self.assertEqual((route.distance_m, route.duration_s, route.cost_cny), (900, 390, 2.5))
        self.assertEqual([step.instruction for step in route.steps], ["步行换乘", "测试公交 101"])
        self.assertEqual(len(route.geometry), 3)
        self.assertTrue(all(point.coordinate_system == "GCJ-02" for point in route.geometry))
        params = self.get.call_args.kwargs["params"]
        self.assertEqual((params["city"], params["extensions"], params["origin"]), ("深圳", "all", "113.930000,22.530000"))

    async def test_driving_missing_key_and_invalid_input_stop_before_http(self):
        reply = await self.query(mode="driving")
        self.assertEqual((reply.status_code, reply.json()["error"]["code"]), (501, "UNSUPPORTED_TRANSPORT_MODE"))
        for invalid in (True, 91):
            reply = await self.query(origin={**ORIGIN, "latitude": invalid})
            self.assertEqual((reply.status_code, reply.json()["error"]["code"]), (422, "INVALID_INPUT"))
        self.environment["AMAP_KEY"] = ""
        reply = await self.query()
        self.assertEqual((reply.status_code, reply.json()["error"]["code"]), (503, "MISSING_AMAP_KEY"))
        self.assertEqual((await self.client.get("/api/capabilities")).json()["route"], "unavailable")
        self.get.assert_not_called()

    async def test_limit_timeout_empty_and_malformed_responses(self):
        for data, upstream, status, code in [
            ({}, 429, 429, "RATE_LIMITED"),
            ({"status": "0", "infocode": "10045", "info": KEY}, 200, 429, "RATE_LIMITED"),
            ({"status": "1", "route": {"paths": []}}, 200, 404, "NO_ROUTE"),
            ({"status": "1", "route": {"paths": [{"distance": "100", "duration": "20",
              "steps": [{"instruction": "步行", "distance": "100", "duration": "20"}]}]}}, 200, 502,
             "INVALID_PROVIDER_RESPONSE"),
        ]:
            self.get.return_value = response(data, upstream, {"Retry-After": "17"})
            reply = await self.query()
            self.assertEqual((reply.status_code, reply.json()["error"]["code"]), (status, code))
            self.assertNotIn(KEY, reply.text)
            if upstream == 429:
                self.assertEqual(reply.json()["error"]["details"]["retry_after_seconds"], 17)
        self.get.side_effect = requests.Timeout(KEY)
        reply = await self.query()
        self.assertEqual((reply.status_code, reply.json()["error"]["code"]), (504, "AMAP_TIMEOUT"))
        self.assertNotIn(KEY, reply.text)

    async def test_agent_routes_share_provider_and_show_driving_unavailable(self):
        context = ToolContext(places={
            "start": Coordinates.model_validate(ORIGIN), "end": Coordinates.model_validate(DEST),
        })
        executor = ToolExecutor()
        self.addCleanup(executor.close)
        args = {"origin_ref": "start", "destination_ref": "end"}
        result = await asyncio.to_thread(
            executor.execute, "route_planning", {**args, "mode": "walking"}, context=context,
        )
        self.assertEqual((result["status"], result["source"]), ("success", "amap"))
        self.assertEqual(RouteResult.model_validate(result["data"]).routes[0].duration_s, 660)
        result = await asyncio.to_thread(
            executor.execute, "route_planning", {**args, "mode": "driving"}, context=context,
        )
        self.assertEqual((result["status"], result["error"]["code"]), ("unavailable", "UNSUPPORTED_TRANSPORT_MODE"))
        self.get.assert_called_once()

    async def test_multi_stop_draft_and_confirmation_keep_unaffected_legs(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(storage, "DB_PATH", Path(directory) / "route.sqlite"))
        storage.init_db()
        init_trip_storage()
        storage.register("route-owner", "route-test-password")
        key = storage.login("route-owner", "route-test-password")
        headers = {"Authorization": f"Bearer {key}", "Idempotency-Key": "mixed-leg-fixture"}
        self.get.side_effect = [response(WALK), response({"status": "0", "infocode": "10045"}), response(WALK)]
        draft = await self.client.post("/api/v3/trips", headers=headers, json={
            "title": "多站行程",
            "stops": [
                {"name": name, "coordinates": {**ORIGIN, "longitude": 113.93 + i / 100}, "outbound_mode": mode}
                for i, (name, mode) in enumerate([("深圳大学", "walking"), ("梧桐山", "transit"),
                                                   ("餐厅", "walking"), ("地铁站", None)])
            ],
        })
        self.assertEqual(draft.status_code, 201, draft.text)
        proposal = draft.json()["data"]
        legs = proposal["candidate"]["legs"]
        self.assertEqual([leg["route_status"] for leg in legs], ["available", "unavailable", "available"])
        self.assertEqual([leg["requested_mode"] for leg in legs], ["walking", "transit", "walking"])
        self.assertEqual(legs[1]["route_error_code"], "RATE_LIMITED")
        self.assertIsNone(legs[1]["distance_m"])
        self.assertEqual(self.get.call_count, 3)
        self.assertEqual([call.args[0].rsplit("/", 1)[-1] for call in self.get.call_args_list],
                         ["walking", "integrated", "walking"])
        committed = await self.client.post(f"/api/v3/plan-proposals/{proposal['id']}/confirm", headers=headers, json={
            "expected_base_revision_no": None, "preview_token": proposal["preview_token"],
        })
        self.assertEqual(committed.status_code, 200, committed.text)
        trip_id = committed.json()["data"]["trip_id"]
        saved = await self.client.get(f"/api/v3/trips/{trip_id}", headers=headers)
        self.assertEqual(saved.json()["data"]["legs"], legs)
        self.assertEqual(self.get.call_count, 3)

    async def test_route_that_does_not_fit_time_window_only_marks_affected_leg(self):
        draft = TripDraftInput.model_validate({
            "title": "行程时间约束",
            "preferences": {"allowed_modes": ["walking"]},
            "stops": [
                {"name": "深圳大学", "coordinates": ORIGIN, "departure_at": "2026-12-08T08:00:00+08:00"},
                {"name": "地铁站", "coordinates": DEST, "arrival_at": "2026-12-08T08:03:00+08:00"},
                {"name": "餐厅", "coordinates": DEST},
            ],
        })
        snapshot = build_snapshot(draft.model_dump(exclude={"stops"}), new_stops(draft),
                                  lambda query: registry.route.get_route(query).data)
        self.assertEqual([leg.route_status for leg in snapshot.legs], ["unavailable", "available"])
        self.assertEqual(snapshot.legs[0].route_error_code, "INSUFFICIENT_TRAVEL_TIME")
        self.assertEqual(snapshot.legs[1].route.distance_m, 1100)
