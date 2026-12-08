import os
import unittest
from unittest.mock import Mock, patch

import requests

import route_planner
import server


POINTS = (22.53, 113.93, 22.54, 113.94)
TEST_KEY = "fixture-only-key"


def mock_response(payload, *, status=200, headers=None):
    return Mock(status_code=status, headers=headers or {}, **{"json.return_value": payload})


class RouteMCPTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"AMAP_KEY": TEST_KEY}))
        self.http = self.enterContext(patch("route_planner.requests.get"))

    def test_walking_uses_amap_coordinate_order_and_units(self):
        self.http.return_value = mock_response({"status": "1", "route": {"paths": [{
            "distance": "1100", "duration": "660",
            "steps": [{"instruction": "向东", "distance": "1100", "duration": "660"}],
        }]}})
        result = server.get_route(*POINTS)
        self.assertTrue(result["success"])
        self.assertEqual((result["distance_m"], result["duration_s"]), (1100, 660))
        self.assertEqual(result["steps"][0]["instruction"], "向东")
        call = self.http.call_args
        self.assertTrue(call.args[0].endswith("/v3/direction/walking"))
        self.assertEqual(call.kwargs["params"]["origin"], "113.930000,22.530000")
        self.assertEqual(call.kwargs["params"]["destination"], "113.940000,22.540000")
        self.assertEqual(call.kwargs["timeout"], 10)

    def test_transit_passes_city_and_maps_bus_stops(self):
        self.http.return_value = mock_response({"status": "1", "route": {"transits": [{
            "duration": "900", "segments": [{"bus": {"buslines": [{
                "name": "测试公交", "departure_stop": {"name": "校园站"},
                "arrival_stop": {"name": "公园站"}, "distance": "900", "duration": "700",
            }]}}],
        }]}})
        result = server.get_route(*POINTS, mode="transit", city=" 深圳 ")
        self.assertTrue(result["success"])
        self.assertEqual(result["distance_m"], 900)
        self.assertEqual(result["segments"][0]["buslines"][0]["arrival_stop"], "公园站")
        self.assertEqual(self.http.call_args.kwargs["params"]["city"], "深圳")

    def test_no_credentials_city_or_valid_coordinates_stop_before_network(self):
        with patch.dict(os.environ, {"AMAP_KEY": ""}):
            self.assertEqual(server.get_route(*POINTS)["error_code"], "MISSING_API_KEY")
        self.assertEqual(server.get_route(*POINTS, mode="transit")["error_code"], "MISSING_CITY")
        for latitude in (True, 200, float("nan"), float("inf")):
            self.assertEqual(server.get_route(latitude, *POINTS[1:])["error_code"], "INVALID_COORDINATE")
        self.assertEqual(server.get_route(*POINTS, mode="driving")["error_code"], "UNSUPPORTED_MODE")
        self.http.assert_not_called()

    def test_transit_mcp_skips_unsupported_candidates(self):
        railway = {"duration": "100", "segments": [{"railway": {"id": "fixture"}}]}
        bus = {"duration": "700", "segments": [{"bus": {"buslines": [{
            "name": "测试公交", "distance": "900", "duration": "700",
        }]}}]}
        self.http.return_value = mock_response({"status": "1", "route": {"transits": [railway, bus]}})
        result = server.get_route(*POINTS, mode="transit", city="深圳")
        self.assertTrue(result["success"])
        self.assertEqual((result["distance_m"], result["duration_s"], result["raw_route_count"]), (900, 700, 2))
        self.http.assert_called_once()

    def test_quota_is_distinct_from_empty_result(self):
        self.http.return_value = mock_response({}, status=429, headers={"Retry-After": "17"})
        result = server.get_route(*POINTS)
        self.assertEqual((result["error_code"], result["details"]), ("RATE_LIMITED", {"retry_after_seconds": 17}))
        self.http.return_value = mock_response({"status": "0", "infocode": "10045", "info": TEST_KEY})
        result = server.get_route(*POINTS)
        self.assertEqual((result["error_code"], result["details"]), ("RATE_LIMITED", {"infocode": "10045"}))
        self.assertNotIn(TEST_KEY, repr(result))
        self.http.return_value = mock_response({"status": "1", "route": {"paths": []}})
        self.assertEqual(server.get_route(*POINTS)["error_code"], "NO_ROUTE")

    def test_request_exceptions_and_http_errors_never_echo_secret(self):
        for exc, code in ((requests.Timeout, "HTTP_TIMEOUT"), (requests.ConnectionError, "HTTP_CONNECTION_ERROR"),
                          (requests.RequestException, "HTTP_ERROR")):
            self.http.side_effect = exc(f"https://fixture.invalid/?key={TEST_KEY}")
            response = server.get_route(*POINTS)
            self.assertEqual(response["error_code"], code)
            self.assertNotIn(TEST_KEY, repr(response))
        self.http.side_effect = None
        self.http.return_value = mock_response({}, status=500)
        self.http.return_value.text = TEST_KEY
        self.assertNotIn(TEST_KEY, repr(server.get_route(*POINTS)))

    def test_malformed_upstream_payloads_do_not_escape_mcp(self):
        self.http.return_value = mock_response([])
        self.assertEqual(server.get_route(*POINTS)["error_code"], "INVALID_PROVIDER_RESPONSE")
        self.http.return_value.json.side_effect = ValueError(TEST_KEY)
        result = server.get_route(*POINTS)
        self.assertEqual(result["error_code"], "JSON_PARSE_ERROR")
        self.assertNotIn(TEST_KEY, repr(result))
        with patch.object(server, "plan_route", side_effect=ValueError(TEST_KEY)):
            result = server.get_route(*POINTS)
        self.assertEqual(result["error_code"], "INTERNAL_ERROR")
        self.assertNotIn(TEST_KEY, repr(result))
