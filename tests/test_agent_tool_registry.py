import json
import logging
import os
import unittest
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import Mock, patch
from urllib.parse import quote_plus

import requests

from web_app.agent.tool_executor import ToolExecutor
from web_app.agent.tool_registry import build_tool_registry
from web_app.agent.tool_schemas import ToolContext
from web_app.schemas.common import Coordinates
from web_app.services import registry as services
from web_app.services.route import RouteService

KEY = "private/test+key"
PLACE = Coordinates(latitude=22.53, longitude=113.93, coordinate_system="GCJ-02")
POI = {
    "name": "测试地点", "location": "113.93,22.53", "address": "测试路",
    "type": "风景名胜;公园广场", "typecode": "110100", "distance": "0",
}
QUERY_DATE = (datetime.now(timezone(timedelta(hours=8))).date() + timedelta(days=1)).isoformat()
WEATHER = {"place_ref": "confirmed-campus", "date": QUERY_DATE, "start_hour": 8, "end_hour": 8}
NEARBY = {"center_ref": "confirmed-campus", "category": "公园"}


def upstream(body, *, status=200, headers=None):
    response = Mock(status_code=status, ok=status < 400, headers=headers or {})
    response.json.return_value = body
    return response


class AgentToolRegistryTests(unittest.TestCase):
    def setUp(self):
        self.environment = self.enterContext(patch.dict(os.environ, AMAP_KEY=KEY))
        self.location_weather_http = self.enterContext(patch("weather_mcp.get_http_session")).return_value
        self.nearby_http = self.enterContext(patch("module3_places_mcp.requests.get"))
        self.enterContext(patch("weather_mcp.get_cached_weather", return_value=None))
        self.enterContext(patch("weather_mcp.save_weather_cache"))
        self.enterContext(patch("weather_mcp.get_cooldown_remaining", return_value=0))
        self.registry = build_tool_registry()
        self.executor = ToolExecutor(self.registry)
        self.addCleanup(self.executor.close)
        self.context = ToolContext(places={"confirmed-campus": PLACE})

    def test_registry_and_function_calling_schemas(self):
        tool_names = ("search_location", "get_weather", "search_places", "route_planning", "assess_risk")
        tools = self.registry.list_tools()
        self.assertEqual(tuple(tool["name"] for tool in tools), tool_names)
        self.assertEqual([t["name"] for t in self.registry.list_tools(available_only=True)], list(tool_names[:4]))
        for tool in tools:
            self.assertFalse(tool["parameters"]["additionalProperties"])
            self.assertEqual(tool["parameters"], self.registry.argument_schema(tool["name"]))
        self.assertIn("start_hour", self.registry.argument_schema("get_weather")["required"])
        self.assertIn("mode", self.registry.argument_schema("route_planning")["required"])
        self.assertIsNone(self.registry.argument_schema("unknown"))
        with self.assertRaises(ValueError):
            self.registry.register(self.registry.get("get_weather"))

    def test_unavailable_route_and_risk_and_dynamic_key(self):
        result = self.executor.execute("assess_risk", {})
        self.assertEqual((result["status"], result["source"]), ("unavailable", "agent_tool_registry"))
        self.assertEqual(result["error"]["code"], "PROVIDER_NOT_CONFIGURED")
        self.assertIsNone(result["data"])
        self.environment["AMAP_KEY"] = ""
        for name in ("search_location", "search_places", "route_planning"):
            self.assertFalse(self.registry.is_available(name))
            self.assertEqual(self.executor.execute(name, {})["status"], "unavailable")
        self.assertTrue(self.registry.is_available("get_weather"))
        self.nearby_http.assert_not_called()
        self.location_weather_http.get.assert_not_called()

    def test_location_service_through_mock_amap_http(self):
        self.location_weather_http.get.return_value = upstream({"status": "1", "count": "1", "pois": [POI]})
        result = self.executor.execute("search_location", {"keyword": " 测试地点 "})
        self.assertEqual((result["status"], result["source"], result["error"]), ("success", "amap", None))
        candidate = result["data"]["exact_match"][0]
        self.assertEqual((candidate["latitude"], candidate["coordinate_system"]), (22.53, "GCJ-02"))
        self.assertIn("wgs84_longitude", candidate)
        self.assertNotIn("weather_tool_usage", result["data"])
        self.assertNotIn("venue_verification", candidate)
        params = self.location_weather_http.get.call_args.kwargs["params"]
        self.assertEqual((params["keywords"], params["city"]), ("测试地点", "深圳"))

    def test_weather_service_through_mock_open_meteo_http(self):
        self.location_weather_http.get.return_value = upstream({"hourly": {
            "time": [f"{QUERY_DATE}T08:00"], "temperature_2m": [23], "relative_humidity_2m": [65],
            "precipitation": [0], "precipitation_probability": [20], "wind_speed_10m": [8],
        }})
        result = self.executor.execute("get_weather", WEATHER, context=self.context)
        self.assertEqual((result["status"], result["source"]), ("success", "open_meteo"), result)
        self.assertEqual(result["data"]["weather"][0]["temperature"], 23)
        self.assertTrue(result["data"]["summary"]["data_quality"]["complete"])
        self.assertEqual(result["data"]["summary"]["period"], {"start": "08:00", "end": "08:00"})
        self.assertNotIn("analysis_guidance", result["data"])
        params = self.location_weather_http.get.call_args.kwargs["params"]
        self.assertEqual((params["start_date"], params["timezone"]), (QUERY_DATE, "Asia/Shanghai"))
        self.assertNotIn("key", params)

    def test_nearby_service_through_mock_amap_http(self):
        self.nearby_http.return_value = upstream({"status": "1", "pois": [POI]})
        result = self.executor.execute("search_places", NEARBY, context=self.context)
        self.assertEqual((result["status"], result["source"]), ("success", "amap"), result)
        place = result["data"]["places"][0]
        self.assertEqual((place["category"], place["distance_m"], place["coordinate_system"]), ("park", 0, "GCJ-02"))
        params = self.nearby_http.call_args.kwargs["params"]
        self.assertEqual((params["location"], params["types"], params["radius"]), ("113.930000,22.530000", "110100", 2000))

    def test_unknown_missing_wrong_type_and_untrusted_fields_are_rejected(self):
        self.assertEqual(self.executor.execute("confirm_plan", {})["error"]["code"], "UNKNOWN_TOOL")
        cases = [
            ("search_location", {}),
            ("search_location", {"keyword": 12}),
            ("search_location", {"keyword": "深圳大学", "user_id": 9}),
            ("get_weather", {**WEATHER, "start_hour": "8"}),
            ("get_weather", {**WEATHER, "start_hour": True}),
            ("get_weather", {**WEATHER, "date": "2026-02-30"}),
            ("get_weather", {**WEATHER, "start_hour": 9}),
            ("get_weather", {**WEATHER, "latitude": 22.5}),
            ("search_places", {"center_ref": "confirmed-campus"}),
            ("search_places", {**NEARBY, "limit": True}),
            ("search_places", {**NEARBY, "limit": 26}),
            ("search_places", {**NEARBY, "radius_m": "2000"}),
        ]
        for name, args in cases:
            with self.subTest(name=name, args=args):
                result = self.executor.execute(name, args, context=self.context)
                self.assertEqual((result["status"], result["error"]["code"]), ("error", "INVALID_ARGUMENT"))
        result = self.executor.execute("get_weather", {**WEATHER, "place_ref": "different-session"}, context=self.context)
        self.assertEqual((result["status"], result["error"]["code"]), ("error", "REFERENCE_NOT_FOUND"))
        self.nearby_http.assert_not_called()
        self.location_weather_http.get.assert_not_called()

    def test_empty_searches_are_success_but_amap_business_quota_is_error(self):
        self.location_weather_http.get.return_value = upstream({"status": "1", "pois": []})
        self.nearby_http.return_value = upstream({"status": "1", "pois": []})
        location = self.executor.execute("search_location", {"keyword": "测试地点"})
        nearby = self.executor.execute("search_places", NEARBY, context=self.context)
        self.assertEqual((location["status"], location["data"]["exact_match"]), ("success", []))
        self.assertEqual((nearby["status"], nearby["data"]["places"]), ("success", []))
        limit = upstream({"status": "0", "infocode": "10045", "info": f"RAW_{KEY}"}, headers={"Retry-After": "12"})
        self.location_weather_http.get.return_value = limit
        self.nearby_http.return_value = limit
        location = self.executor.execute("search_location", {"keyword": "测试地点"})
        nearby = self.executor.execute("search_places", NEARBY, context=self.context)
        self.assertEqual((location["status"], location["error"]["code"]), ("error", "RATE_LIMITED"))
        self.assertEqual(nearby["error"]["retry_after_seconds"], 12)
        self.assertNotIn(KEY, json.dumps([location, nearby]))

    def test_standardized_exceptions_do_not_disclose_key(self):
        self.location_weather_http.get.side_effect = requests.Timeout(KEY)
        weather = self.executor.execute("get_weather", WEATHER, context=self.context)
        self.assertEqual(weather["error"]["code"], "UPSTREAM_TIMEOUT")
        with patch.object(services.location, "search_location", side_effect=RuntimeError(KEY)):
            with self.assertNoLogs("web_app.agent"):
                failure = self.executor.execute("search_location", {"keyword": "测试地点"})
        self.assertEqual(failure["error"]["code"], "UPSTREAM_ERROR")
        self.assertNotIn(KEY, json.dumps([weather, failure]))
        self.assertNotIn(KEY, self.executor.execute(KEY, {})["tool_name"])

    def test_key_redacted_from_success_and_urllib3_request_logs(self):
        logger = logging.getLogger("urllib3.connectionpool")

        def response(url, *, params, timeout):
            logger.debug("GET /lookup?key=%s", quote_plus(params["key"]))
            logger.debug("simulated response received")
            return upstream({"status": "1", "pois": [{**POI, "address": f"地址{KEY}"}]})

        self.location_weather_http.get.side_effect = response
        with self.assertLogs(logger, level="DEBUG") as logs:
            result = self.executor.execute("search_location", {"keyword": "测试地点"})
        self.assertEqual(result["data"]["exact_match"][0]["address"], "地址[REDACTED]")
        self.assertEqual(logs.output, ["DEBUG:urllib3.connectionpool:simulated response received"])

    def test_mock_provider_not_executed(self):
        demo = Mock()
        with patch.object(services, "route", RouteService(demo, source="mock")):
            self.assertFalse(self.registry.is_available("route_planning"))
            result = self.executor.execute("route_planning", {})
            self.assertEqual((result["status"], result["error"]["code"]), ("unavailable", "MOCK_NOT_ALLOWED"))
        demo.assert_not_called()

    def test_caller_deadline_does_not_let_pending_threads_bypass_worker_limit(self):
        started, release = Event(), Event()
        executor = ToolExecutor(self.registry, timeout_s=0.1, max_workers=1)
        self.addCleanup(executor.close)

        def slow(query):
            started.set()
            release.wait(2)

        with patch.object(services.location, "search_location", side_effect=slow):
            try:
                timed_out = executor.execute("search_location", {"keyword": "测试地点"})
                self.assertTrue(started.is_set())
                self.assertEqual(timed_out["error"]["code"], "UPSTREAM_TIMEOUT")
                self.assertEqual(executor.execute("search_location", {"keyword": "测试地点"})["error"]["code"],
                                 "EXECUTOR_BUSY")
            finally:
                release.set()
