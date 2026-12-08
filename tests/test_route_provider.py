import asyncio
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote_plus, urlencode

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
            "type": "普通公交线路", "departure_stop": {"name": "校园站"}, "arrival_stop": {"name": "公园站"},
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
        self.assertEqual(route.steps[1].transit.departure_stop, "校园站")
        self.assertEqual(route.steps[1].transit.arrival_stop, "公园站")
        self.assertEqual(len(route.geometry), 3)
        self.assertTrue(all(point.coordinate_system == "GCJ-02" for point in route.geometry))
        params = self.get.call_args.kwargs["params"]
        self.assertEqual((params["city"], params["extensions"], params["origin"]), ("深圳", "all", "113.930000,22.530000"))

    async def test_transit_selects_first_supported_candidate_with_valid_geometry(self):
        valid = TRANSIT["route"]["transits"][0]
        rail = {**valid, "segments": [{"railway": {"name": "测试铁路"}}]}
        no_geometry = {**valid, "segments": [{"bus": {"buslines": [{
            "name": "缺少轨迹", "distance": "900", "duration": "390",
        }]}}]}
        next_valid = {**valid, "cost": "5.00"}
        cases = (
            ("unsupported first", [rail, valid], 200, 2.5),
            ("incomplete first", [no_geometry, valid], 200, 2.5),
            ("invalid candidates", [rail, no_geometry, None], 502, "INVALID_PROVIDER_RESPONSE"),
            ("valid first", [valid, next_valid], 200, 2.5),
            ("empty list", [], 404, "NO_ROUTE"),
            ("missing list", None, 404, "NO_ROUTE"),
        )
        for name, candidates, status, expected in cases:
            with self.subTest(name=name):
                self.get.reset_mock()
                route = {} if candidates is None else {"transits": candidates}
                self.get.return_value = response({"status": "1", "route": route})
                reply = await self.query(mode="transit")
                self.assertEqual(reply.status_code, status)
                payload = reply.json()
                if status == 200:
                    self.assertEqual(payload["data"]["routes"][0]["cost_cny"], expected)
                else:
                    self.assertEqual(payload["error"]["code"], expected)
                self.get.assert_called_once()

    async def test_route_logging_and_exceptions_are_protected_across_entry_points(self):
        secret = "route fixture/+secret"
        self.environment["AMAP_KEY"] = secret
        encoded = quote_plus(secret)
        loggers = [logging.getLogger(name) for name in ("urllib3.connectionpool", "urllib3.util.retry")]

        def upstream_timeout(url, *, params, **_):
            request_url = f"{url}?{urlencode(params)}"
            for logger in loggers:
                logger.debug("sensitive request %s", request_url)
            loggers[0].debug("mock route request")
            raise requests.Timeout(f"fixture exception: {request_url}")

        self.get.side_effect = upstream_timeout
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(storage, "DB_PATH", Path(directory) / "route-log.sqlite"))
        storage.init_db()
        init_trip_storage()
        storage.register("route-owner", "route-test-password")
        token = storage.login("route-owner", "route-test-password")
        executor = ToolExecutor()
        self.addCleanup(executor.close)
        context = ToolContext(places={
            "start": Coordinates.model_validate(ORIGIN), "end": Coordinates.model_validate(DEST),
        })
        with self.assertLogs(level="DEBUG") as logs:
            web = await self.query()
            trip = await self.client.post(
                "/api/v3/trips",
                headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "route-log"},
                json={"title": "路线诊断", "stops": [
                    {"name": "起点", "coordinates": ORIGIN, "outbound_mode": "walking"},
                    {"name": "终点", "coordinates": DEST},
                ]},
            )
            agent = await asyncio.to_thread(
                executor.execute, "route_planning",
                {"origin_ref": "start", "destination_ref": "end", "mode": "walking"}, context=context,
            )
        self.assertEqual((web.status_code, web.json()["error"]["code"]), (504, "AMAP_TIMEOUT"))
        self.assertEqual(trip.status_code, 201)
        leg = trip.json()["data"]["candidate"]["legs"][0]
        self.assertEqual((leg["route_status"], leg["route_error_code"]), ("unavailable", "AMAP_TIMEOUT"))
        self.assertEqual(agent["error"]["code"], "UPSTREAM_TIMEOUT")
        self.assertEqual(logs.output.count("DEBUG:urllib3.connectionpool:mock route request"), 3)
        captured = "\n".join([*logs.output, web.text, trip.text, repr(agent)])
        for private in (secret, encoded, "fixture exception", "sensitive request", "key="):
            self.assertNotIn(private, captured)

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
