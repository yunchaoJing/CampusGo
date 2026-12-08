import json
import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from web_app.main import app
from web_app.schemas.agent import AgentQuery
from web_app.schemas.common import Failure
from web_app.schemas.location import LocationQuery
from web_app.schemas.nearby import NearbyFlatQuery
from web_app.schemas.recommendation import RecommendationQuery
from web_app.schemas.route import RouteOption, RouteQuery
from web_app.schemas.weather import WeatherQuery
from web_app.services import registry
from web_app.services.recommendation import RecommendationService
from web_app.services.route import RouteService


CONTRACT = Path(__file__).resolve().parents[1] / "docs" / "API_CONTRACTS.md"
EXAMPLES = [json.loads(sample) for sample in re.findall(r"```json\s+(.*?)\s+```", CONTRACT.read_text(encoding="utf-8"), re.S)]
ROUTES = {
    "location": ("/api/location", LocationQuery, EXAMPLES[1]),
    "weather": ("/api/weather/forecast", WeatherQuery, EXAMPLES[2]),
    "route": ("/api/routes", RouteQuery, EXAMPLES[3]),
    "nearby": ("/api/nearby", NearbyFlatQuery, EXAMPLES[4]),
    "recommendation": ("/api/recommendations", RecommendationQuery, EXAMPLES[5]),
    "agent": ("/api/agent", AgentQuery, EXAMPLES[6]),
}


def route_result(query):
    return {
        "mode": query.mode,
        "routes": [{
            "distance_m": 100, "duration_s": 60, "coordinate_system": query.origin.coordinate_system,
            "geometry": [query.origin, query.destination],
            "steps": [{"instruction": "沿当前路段行进", "distance_m": 100, "duration_s": 60}],
        }],
    }


class SchemaTests(unittest.TestCase):
    def test_documented_bodies_match_request_schemas(self):
        Failure.model_validate(EXAMPLES[0])
        for name, (_, schema, body) in ROUTES.items():
            with self.subTest(name=name):
                schema.model_validate(body)

    def test_invalid_coordinates_units_and_evidence(self):
        weather = ROUTES["weather"][2]
        route = RouteQuery.model_validate(ROUTES["route"][2])
        geometry = route_result(route)["routes"][0]
        with self.assertRaises(ValidationError):
            WeatherQuery.model_validate({**weather, "latitude": 91})
        with self.assertRaises(ValidationError):
            WeatherQuery.model_validate({**weather, "date": 1800000000})
        with self.assertRaises(ValidationError):
            WeatherQuery.model_validate({**weather, "start_hour": 18})
        with self.assertRaises(ValidationError):
            RouteOption.model_validate({**geometry, "coordinate_system": "WGS84"})
        with self.assertRaises(ValidationError):
            RouteOption.model_validate({**geometry, "distance_m": -10})
        with self.assertRaises(ValidationError):
            RecommendationQuery.model_validate({"purpose": "步行"})


class ModuleApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver",
        ))

    async def test_states_and_unimplemented_routes(self):
        with patch.dict(os.environ, {"AMAP_KEY": " "}):
            response = await self.client.get("/api/capabilities")
            self.assertEqual(response.json(), {
                "location": "unavailable", "weather": "ready", "route": "unavailable",
                "nearby": "unavailable", "recommendation": "not_implemented",
                "agent": "not_implemented",
            })
            route = await self.client.post("/api/routes", json=ROUTES["route"][2])
            self.assertEqual(route.status_code, 503)
            self.assertEqual(Failure.model_validate(route.json()).error.code, "MISSING_AMAP_KEY")
            for module in ("recommendation", "agent"):
                path, _, body = ROUTES[module]
                response = await self.client.post(path, json=body)
                self.assertEqual(response.status_code, 501)
                payload = Failure.model_validate(response.json())
                self.assertEqual(payload.error.code, "SERVICE_UNAVAILABLE")
                self.assertEqual(payload.meta.module, module)
                self.assertIsNone(payload.data)
        with patch.dict(os.environ, {"AMAP_KEY": "unit-test-config"}):
            response = await self.client.get("/api/capabilities")
            self.assertEqual(response.json()["location"], "ready")
            self.assertEqual(response.json()["route"], "ready")

    async def test_registered_provider_controls_capability_and_source(self):
        path, _, body = ROUTES["route"]
        for source, status in [("mock", "mock"), ("real", "ready")]:
            with patch.object(registry, "route", RouteService(route_result, source=source)):
                self.assertEqual((await self.client.get("/api/capabilities")).json()["route"], status)
                result = await self.client.post(path, json=body)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()["meta"], {"source": source, "module": "route"})
                self.assertEqual(result.json()["data"]["routes"][0]["duration_s"], 60)

        with patch.object(registry, "route", RouteService(lambda _: {"routes": []})):
            result = await self.client.post(path, json=body)
            self.assertEqual(result.status_code, 502)
            self.assertEqual(result.json()["error"]["code"], "INVALID_PROVIDER_RESPONSE")

        def failing_provider(_):
            raise RuntimeError("private-upstream-diagnostic")

        with patch.object(registry, "route", RouteService(failing_provider)):
            result = await self.client.post(path, json=body)
            self.assertEqual(result.status_code, 502)
            self.assertEqual(result.json()["error"]["code"], "PROVIDER_ERROR")
            self.assertNotIn("private-upstream-diagnostic", result.text)

        path, _, body = ROUTES["recommendation"]

        def recommend(query):
            self.assertEqual(query.weather.source, "mock")
            return {"suitability": "suitable", "risks": [], "suggestions": ["按计划出行"], "precautions": []}
        with patch.object(registry, "recommendation", RecommendationService(recommend)):
            result = await self.client.post(path, json=body)
            self.assertEqual(result.json()["meta"]["source"], "mock")

    async def test_validation_and_location_errors(self):
        response = await self.client.post("/api/nearby", json={})
        payload = Failure.model_validate(response.json())
        self.assertEqual((response.status_code, payload.error.code), (422, "INVALID_INPUT"))
        response = await self.client.post("/api/weather", json={})
        self.assertEqual(response.status_code, 422)
        self.assertIn("detail", response.json())

        path, _, body = ROUTES["location"]
        with patch.dict(os.environ, {"AMAP_KEY": ""}):
            response = await self.client.post(path, json=body)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["error"]["code"], "MISSING_AMAP_KEY")
        quota = {"success": False, "error": "USER_ABROAD_DAILY_QUERY_OVER_LIMIT",
                 "error_code": "AMAP_API_ERROR", "infocode": "10045"}
        with patch("weather_mcp.search_location", return_value=quota):
            response = await self.client.post(path, json=body)
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.json()["error"]["details"]["infocode"], "10045")

        empty = {"success": True, "exact_match": [], "fuzzy_match": [], "requires_confirmation": False}
        with patch("weather_mcp.search_location", return_value=empty):
            response = await self.client.post(path, json=body)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json()["error"]["code"], "NO_RESULTS")

    async def test_existing_tool_output_preserved_on_both_interfaces(self):
        path, _, body = ROUTES["location"]
        candidate = {"name": "测试地点", "address": "深圳", "type": "学校",
                     "latitude": 22.5, "longitude": 113.9, "coordinate_system": "GCJ-02",
                     "match_type": "exact"}
        original = {"success": True, "exact_match": [candidate], "fuzzy_match": [],
                    "requires_confirmation": False, "total_candidates": 1}
        with patch("weather_mcp.search_location", return_value=original) as tool:
            legacy = await self.client.post("/api/location/search", json=body)
            self.assertEqual(legacy.json(), original)
            result = await self.client.post(path, json=body)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["data"]["total_candidates"], 1)
            self.assertEqual(result.json()["data"]["exact_match"][0]["match_type"], "exact")
            tool.assert_called_with(body["keyword"], body["city"])

        path, _, body = ROUTES["weather"]
        forecast = {"success": True, **EXAMPLES[5]["weather"]["data"],
                    "units": {"temperature": "°C"}, "cache_hit": False}
        with patch("weather_mcp.get_weather", return_value=forecast) as tool:
            legacy = await self.client.post("/api/weather", json=body)
            self.assertEqual(legacy.json(), forecast)
            result = await self.client.post(path, json=body)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["data"]["units"], forecast["units"])
            self.assertEqual(result.json()["data"]["weather"], forecast["weather"])
            tool.assert_called_with(**body)

    async def test_openapi_publishes_new_routes_and_error_schemas(self):
        schema = (await self.client.get("/openapi.json")).json()
        for path, _, _ in ROUTES.values():
            operation = schema["paths"][path]["post"]
            self.assertIn("requestBody", operation)
            self.assertEqual(operation["responses"]["422"]["content"]["application/json"]["schema"],
                             {"$ref": "#/components/schemas/Failure"})
