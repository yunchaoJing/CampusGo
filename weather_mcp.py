
import os
import time
import copy
import math
import threading
import requests

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from mcp.server.fastmcp import FastMCP


mcp = FastMCP("CampusGo Weather")


# ============================================================
# 1. 全局配置
# ============================================================

WEATHER_CACHE_TTL = 30 * 60
MAX_CACHE_SIZE = 256
DEFAULT_COOLDOWN = 5 * 60
MAX_FORECAST_DAYS = 16

AMAP_TIMEOUT = (5, 15)
WEATHER_TIMEOUT = (5, 20)

CHINA_TZ = timezone(timedelta(hours=8))

WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
AMAP_URL = "https://restapi.amap.com/v3/place/text"

weather_cache = OrderedDict()
weather_rate_limited_until = 0

cache_lock = threading.Lock()
weather_request_lock = threading.Lock()
thread_local = threading.local()


# ============================================================
# 2. 通用辅助函数
# ============================================================

def make_error(message, code="ERROR", **extra):
    return {
        "success": False,
        "error": message,
        "error_code": code,
        **extra
    }


def get_http_session():
    session = getattr(thread_local, "session", None)

    if session is None:
        session = requests.Session()
        session.headers.update({
            "User-Agent": "CampusGo-Weather/1.0"
        })
        thread_local.session = session

    return session


def is_finite_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


# ============================================================
# 3. 天气统计
# 所有统计必须由 weather 原始数组计算
# ============================================================

def build_weather_summary(weather_records, start_hour, end_hour):

    if not weather_records:
        raise ValueError("无法对空天气数据生成统计摘要")

    def values_for(field):
        return [float(item[field]) for item in weather_records]

    def time_at(index):
        return weather_records[index]["time"][11:16]

    def basic_stats(field):
        values = values_for(field)

        min_index = min(
            range(len(values)),
            key=values.__getitem__
        )

        max_index = max(
            range(len(values)),
            key=values.__getitem__
        )

        return {
            "min": round(min(values), 2),
            "max": round(max(values), 2),
            "average": round(sum(values) / len(values), 2),
            "min_time": time_at(min_index),
            "max_time": time_at(max_index)
        }

    precipitation = values_for("precipitation")
    probability = values_for("precipitation_probability")

    precipitation_max_index = max(
        range(len(precipitation)),
        key=precipitation.__getitem__
    )

    probability_max_index = max(
        range(len(probability)),
        key=probability.__getitem__
    )

    return {
        "record_count": len(weather_records),

        "period": {
            "start": f"{start_hour:02d}:00",
            "end": f"{end_hour:02d}:00"
        },

        "temperature": {
            **basic_stats("temperature"),
            "unit": "°C"
        },

        "humidity": {
            **basic_stats("humidity"),
            "unit": "%"
        },

        "wind_speed": {
            **basic_stats("wind_speed"),
            "unit": "km/h"
        },

        "precipitation_probability": {
            "max": round(max(probability), 2),
            "average": round(
                sum(probability) / len(probability), 2
            ),
            "max_time": time_at(probability_max_index),
            "unit": "%"
        },

        "precipitation": {
            "total": round(sum(precipitation), 2),
            "max_hourly": round(max(precipitation), 2),
            "max_hourly_time": time_at(precipitation_max_index),
            "unit": "mm"
        },

        "data_quality": {
            "complete": True,
            "expected_record_count": end_hour - start_hour + 1,
            "actual_record_count": len(weather_records),
            "missing_hours": [],
            "duplicate_hours": [],
            "chronological": True
        }
    }


def validate_weather_coverage(records, start_hour, end_hour):

    expected = list(range(start_hour, end_hour + 1))

    actual = [
        datetime.fromisoformat(item["time"]).hour
        for item in records
    ]

    seen = set()
    duplicates = []

    for hour in actual:
        if hour in seen and hour not in duplicates:
            duplicates.append(hour)
        seen.add(hour)

    missing = [
        hour for hour in expected
        if hour not in actual
    ]

    chronological = actual == sorted(actual)

    if (
        actual != expected
        or missing
        or duplicates
        or not chronological
    ):
        return make_error(
            "天气数据不完整或时间顺序异常。",
            "INCOMPLETE_WEATHER_DATA",
            expected_hours=expected,
            actual_hours=actual,
            missing_hours=missing,
            duplicate_hours=duplicates,
            chronological=chronological
        )

    return None


def validate_weather_summary(summary, records, start_hour, end_hour):

    expected_count = end_hour - start_hour + 1

    if len(records) != expected_count:
        return False

    if summary.get("record_count") != len(records):
        return False

    quality = summary.get("data_quality", {})

    if not (
        quality.get("complete") is True
        and quality.get("expected_record_count") == expected_count
        and quality.get("actual_record_count") == len(records)
        and quality.get("missing_hours") == []
        and quality.get("duplicate_hours") == []
        and quality.get("chronological") is True
    ):
        return False

    if summary.get("period") != {
        "start": f"{start_hour:02d}:00",
        "end": f"{end_hour:02d}:00"
    }:
        return False

    def close(actual, expected):
        return (
            is_finite_number(actual)
            and math.isclose(
                float(actual),
                round(float(expected), 2),
                rel_tol=0,
                abs_tol=0.001
            )
        )

    def check_basic(field, key):

        values = [float(item[field]) for item in records]
        stats = summary.get(key, {})

        min_index = min(
            range(len(values)),
            key=values.__getitem__
        )

        max_index = max(
            range(len(values)),
            key=values.__getitem__
        )

        return (
            close(stats.get("min"), min(values))
            and close(stats.get("max"), max(values))
            and close(
                stats.get("average"),
                sum(values) / len(values)
            )
            and stats.get("min_time")
            == records[min_index]["time"][11:16]
            and stats.get("max_time")
            == records[max_index]["time"][11:16]
        )

    if not (
        check_basic("temperature", "temperature")
        and check_basic("humidity", "humidity")
        and check_basic("wind_speed", "wind_speed")
    ):
        return False

    precipitation = [
        float(item["precipitation"])
        for item in records
    ]

    p_stats = summary.get("precipitation", {})

    p_max_index = max(
        range(len(precipitation)),
        key=precipitation.__getitem__
    )

    if not (
        close(p_stats.get("total"), sum(precipitation))
        and close(p_stats.get("max_hourly"), max(precipitation))
        and p_stats.get("max_hourly_time")
        == records[p_max_index]["time"][11:16]
    ):
        return False

    probabilities = [
        float(item["precipitation_probability"])
        for item in records
    ]

    probability_stats = summary.get(
        "precipitation_probability", {}
    )

    probability_max_index = max(
        range(len(probabilities)),
        key=probabilities.__getitem__
    )

    return (
        close(probability_stats.get("max"), max(probabilities))
        and close(
            probability_stats.get("average"),
            sum(probabilities) / len(probabilities)
        )
        and probability_stats.get("max_time")
        == records[probability_max_index]["time"][11:16]
    )


# ============================================================
# 4. 天气缓存
# ============================================================

def clean_expired_cache():

    now = time.monotonic()

    expired = [
        key
        for key, item in weather_cache.items()
        if now - item["time"] >= WEATHER_CACHE_TTL
    ]

    for key in expired:
        weather_cache.pop(key, None)


def get_cached_weather(key):

    with cache_lock:

        clean_expired_cache()

        cached = weather_cache.get(key)

        if cached is None:
            return None

        weather_cache.move_to_end(key)

        result = copy.deepcopy(cached["result"])
        result["cache_hit"] = True

        return result


def save_weather_cache(key, result):

    with cache_lock:

        clean_expired_cache()

        weather_cache[key] = {
            "time": time.monotonic(),
            "result": copy.deepcopy(result)
        }

        weather_cache.move_to_end(key)

        while len(weather_cache) > MAX_CACHE_SIZE:
            weather_cache.popitem(last=False)


# ============================================================
# 5. HTTP 429 限流处理
# ============================================================

def get_retry_after(response):

    value = response.headers.get("Retry-After")

    if not value:
        return DEFAULT_COOLDOWN

    try:
        return max(1, int(value.strip()))
    except (TypeError, ValueError):
        pass

    try:
        retry_time = parsedate_to_datetime(value)

        if retry_time.tzinfo is None:
            retry_time = retry_time.replace(
                tzinfo=timezone.utc
            )

        return max(
            1,
            math.ceil(
                (retry_time - datetime.now(timezone.utc)).total_seconds()
            )
        )

    except (TypeError, ValueError, OverflowError):
        return DEFAULT_COOLDOWN


def get_cooldown_remaining():

    with cache_lock:
        remaining = (
            weather_rate_limited_until - time.monotonic()
        )

    return max(0, math.ceil(remaining))


def activate_cooldown(seconds):

    global weather_rate_limited_until

    with cache_lock:

        deadline = time.monotonic() + seconds

        weather_rate_limited_until = max(
            weather_rate_limited_until,
            deadline
        )


# ============================================================
# 6. 坐标转换 GCJ-02 / WGS84
# ============================================================

PI = math.pi
EARTH_A = 6378245.0
EARTH_EE = 0.00669342162296594323


def is_out_of_china(lon, lat):

    return not (
        72.004 <= lon <= 137.8347
        and 0.8293 <= lat <= 55.8271
    )


def transform_latitude(x, y):

    result = (
        -100.0
        + 2.0 * x
        + 3.0 * y
        + 0.2 * y * y
        + 0.1 * x * y
        + 0.2 * math.sqrt(abs(x))
    )

    result += (
        20.0 * math.sin(6.0 * x * PI)
        + 20.0 * math.sin(2.0 * x * PI)
    ) * 2.0 / 3.0

    result += (
        20.0 * math.sin(y * PI)
        + 40.0 * math.sin(y * PI / 3.0)
    ) * 2.0 / 3.0

    result += (
        160.0 * math.sin(y * PI / 12.0)
        + 320.0 * math.sin(y * PI / 30.0)
    ) * 2.0 / 3.0

    return result


def transform_longitude(x, y):

    result = (
        300.0
        + x
        + 2.0 * y
        + 0.1 * x * x
        + 0.1 * x * y
        + 0.1 * math.sqrt(abs(x))
    )

    result += (
        20.0 * math.sin(6.0 * x * PI)
        + 20.0 * math.sin(2.0 * x * PI)
    ) * 2.0 / 3.0

    result += (
        20.0 * math.sin(x * PI)
        + 40.0 * math.sin(x * PI / 3.0)
    ) * 2.0 / 3.0

    result += (
        150.0 * math.sin(x * PI / 12.0)
        + 300.0 * math.sin(x * PI / 30.0)
    ) * 2.0 / 3.0

    return result


def wgs84_to_gcj02(lon, lat):

    if is_out_of_china(lon, lat):
        return lon, lat

    dlat = transform_latitude(
        lon - 105.0,
        lat - 35.0
    )

    dlon = transform_longitude(
        lon - 105.0,
        lat - 35.0
    )

    rad_lat = lat / 180.0 * PI

    magic = math.sin(rad_lat)
    magic = 1 - EARTH_EE * magic * magic

    sqrt_magic = math.sqrt(magic)

    dlat = (
        dlat * 180.0
        / (
            (EARTH_A * (1 - EARTH_EE))
            / (magic * sqrt_magic)
            * PI
        )
    )

    dlon = (
        dlon * 180.0
        / (
            EARTH_A
            / sqrt_magic
            * math.cos(rad_lat)
            * PI
        )
    )

    return lon + dlon, lat + dlat


def gcj02_to_wgs84(lon, lat):

    if is_out_of_china(lon, lat):
        return lon, lat

    wgs_lon = lon
    wgs_lat = lat

    for _ in range(10):

        converted_lon, converted_lat = wgs84_to_gcj02(
            wgs_lon,
            wgs_lat
        )

        diff_lon = converted_lon - lon
        diff_lat = converted_lat - lat

        wgs_lon -= diff_lon
        wgs_lat -= diff_lat

        if (
            abs(diff_lon) < 1e-9
            and abs(diff_lat) < 1e-9
        ):
            break

    return wgs_lon, wgs_lat


def normalize_coordinate_system(value):

    if not isinstance(value, str):
        return None

    aliases = {
        "GCJ02": "GCJ-02",
        "GCJ-02": "GCJ-02",
        "GCJ_02": "GCJ-02",
        "WGS84": "WGS84",
        "WGS-84": "WGS84",
        "WGS_84": "WGS84"
    }

    return aliases.get(value.strip().upper())


def convert_to_wgs84(lon, lat, coordinate_system):

    if coordinate_system == "WGS84":
        return lon, lat

    if coordinate_system == "GCJ-02":
        return gcj02_to_wgs84(lon, lat)

    raise ValueError("不支持的坐标系")


# ============================================================
# 7. 日期检查
# ============================================================

def validate_weather_date(date):

    today = datetime.now(CHINA_TZ).date()

    if date is None or (
        isinstance(date, str) and not date.strip()
    ):
        target = today + timedelta(days=1)

    else:

        if not isinstance(date, str):
            return None, make_error(
                "日期必须是字符串",
                "INVALID_DATE"
            )

        try:
            date = date.strip()

            parsed = datetime.strptime(
                date,
                "%Y-%m-%d"
            )

            if parsed.strftime("%Y-%m-%d") != date:
                raise ValueError

            target = parsed.date()

        except ValueError:
            return None, make_error(
                "日期格式错误，请使用 YYYY-MM-DD",
                "INVALID_DATE"
            )

    if target < today:
        return None, make_error(
            "当前天气工具不支持过去日期。",
            "PAST_DATE_NOT_SUPPORTED",
            today=str(today)
        )

    max_date = today + timedelta(
        days=MAX_FORECAST_DAYS - 1
    )

    if target > max_date:
        return None, make_error(
            "查询日期超出天气预报支持范围。",
            "DATE_OUT_OF_RANGE",
            today=str(today),
            max_supported_date=str(max_date)
        )

    return target.isoformat(), None


# ============================================================
# 8. 天气查询 MCP 工具
# ============================================================

@mcp.tool()
def get_weather(
    latitude: float,
    longitude: float,
    date: str = "",
    start_hour: int = 8,
    end_hour: int = 20,
    coordinate_system: str = "GCJ-02"
) -> dict:
    """
    查询指定地点的逐小时天气。

    GCJ-02：高德地图坐标，默认。
    WGS84：GPS / Open-Meteo 坐标。

    返回原始逐小时数据、统计摘要和完整性检查。
    后续天气分析必须以本次返回的 weather 和 summary 为准。
    """

    # 1. 坐标检查

    if isinstance(latitude, bool) or isinstance(longitude, bool):
        return make_error(
            "纬度和经度必须是有效数字",
            "INVALID_COORDINATES"
        )

    try:
        latitude = float(latitude)
        longitude = float(longitude)
    except (TypeError, ValueError):
        return make_error(
            "纬度和经度必须是有效数字",
            "INVALID_COORDINATES"
        )

    if not math.isfinite(latitude) or not -90 <= latitude <= 90:
        return make_error(
            "纬度必须是 -90 到 90 之间的有限数字",
            "INVALID_LATITUDE"
        )

    if not math.isfinite(longitude) or not -180 <= longitude <= 180:
        return make_error(
            "经度必须是 -180 到 180 之间的有限数字",
            "INVALID_LONGITUDE"
        )

    # 2. 坐标系检查

    coordinate_system = normalize_coordinate_system(
        coordinate_system
    )

    if coordinate_system is None:
        return make_error(
            "不支持的坐标系，请使用 GCJ-02 或 WGS84",
            "INVALID_COORDINATE_SYSTEM"
        )

    # 3. 坐标转换

    try:
        query_longitude, query_latitude = convert_to_wgs84(
            longitude,
            latitude,
            coordinate_system
        )
    except (ValueError, ArithmeticError):
        return make_error(
            "坐标转换失败",
            "COORDINATE_CONVERSION_ERROR"
        )

    # 4. 小时检查

    if (
        isinstance(start_hour, bool)
        or isinstance(end_hour, bool)
        or not isinstance(start_hour, int)
        or not isinstance(end_hour, int)
        or not 0 <= start_hour <= 23
        or not 0 <= end_hour <= 23
    ):
        return make_error(
            "小时必须是 0 到 23 之间的整数",
            "INVALID_HOUR"
        )

    if start_hour > end_hour:
        return make_error(
            "开始时间不能晚于结束时间",
            "INVALID_TIME_RANGE"
        )

    # 5. 日期检查

    date, date_error = validate_weather_date(date)

    if date_error:
        return date_error

    # 6. 缓存键

    # 缓存键使用用户实际输入的坐标和坐标系，避免：
    # 1. 不同地点因坐标只保留 5 位小数而误命中同一缓存；
    # 2. GCJ-02 / WGS84 请求命中同一缓存后返回错误的坐标元数据。
    cache_key = (
        coordinate_system,
        round(latitude, 7),
        round(longitude, 7),
        date,
        start_hour,
        end_hour
    )

    cached = get_cached_weather(cache_key)

    if cached is not None:
        return cached

    # 7. Open-Meteo 请求参数

    params = {
        "latitude": query_latitude,
        "longitude": query_longitude,
        "hourly": (
            "temperature_2m,"
            "relative_humidity_2m,"
            "precipitation,"
            "precipitation_probability,"
            "wind_speed_10m"
        ),
        "start_date": date,
        "end_date": date,
        "timezone": "Asia/Shanghai",
        "temperature_unit": "celsius",
        "wind_speed_unit": "kmh",
        "precipitation_unit": "mm"
    }

    # 8. 请求及限流处理

    with weather_request_lock:

        cached = get_cached_weather(cache_key)

        if cached is not None:
            return cached

        remaining = get_cooldown_remaining()

        if remaining > 0:
            return make_error(
                "Open-Meteo 天气接口处于限流冷却期。",
                "RATE_LIMITED",
                status_code=429,
                retry_after_seconds=remaining
            )

        session = get_http_session()

        try:
            response = session.get(
                WEATHER_URL,
                params=params,
                timeout=WEATHER_TIMEOUT
            )

        except requests.exceptions.Timeout:
            return make_error(
                "天气查询失败：请求超时",
                "TIMEOUT"
            )

        except requests.exceptions.RequestException:
            return make_error(
                "天气查询失败：网络请求异常。",
                "NETWORK_ERROR"
            )

        if response.status_code == 429:

            cooldown = get_retry_after(response)
            activate_cooldown(cooldown)

            return make_error(
                "Open-Meteo 返回 HTTP 429，天气接口受到限流。",
                "RATE_LIMITED",
                status_code=429,
                retry_after_seconds=cooldown,
                details=response.text[:500]
            )

        if not response.ok:
            return make_error(
                "天气接口请求失败",
                "HTTP_ERROR",
                status_code=response.status_code,
                details=response.text[:500]
            )

        # 9. JSON 检查

        try:
            data = response.json()
        except ValueError:
            return make_error(
                "API 返回的数据不是有效 JSON",
                "INVALID_JSON"
            )

        if not isinstance(data, dict):
            return make_error(
                "天气 API 返回的数据格式异常",
                "INVALID_RESPONSE"
            )

        if data.get("error"):
            return make_error(
                data.get("reason", "天气 API 返回错误"),
                "API_ERROR"
            )

        hourly = data.get("hourly")

        if not isinstance(hourly, dict):
            return make_error(
                "API 未返回逐小时天气数据",
                "MISSING_HOURLY_DATA"
            )

        # 10. 检查字段

        required_fields = [
            "time",
            "temperature_2m",
            "relative_humidity_2m",
            "precipitation",
            "precipitation_probability",
            "wind_speed_10m"
        ]

        for field in required_fields:

            if field not in hourly:
                return make_error(
                    f"天气数据缺少字段：{field}",
                    "MISSING_FIELD"
                )

            if not isinstance(hourly[field], list):
                return make_error(
                    f"天气数据字段格式异常：{field}",
                    "INVALID_FIELD"
                )

        lengths = [
            len(hourly[field])
            for field in required_fields
        ]

        if len(set(lengths)) != 1:
            return make_error(
                "逐小时数据长度不一致",
                "INVALID_DATA_LENGTH"
            )

        # 11. 整理天气数据

        field_mapping = {
            "temperature": "temperature_2m",
            "humidity": "relative_humidity_2m",
            "precipitation": "precipitation",
            "precipitation_probability": "precipitation_probability",
            "wind_speed": "wind_speed_10m"
        }

        results = []

        for i, time_value in enumerate(hourly["time"]):

            if not isinstance(time_value, str):
                return make_error(
                    "天气时间格式异常",
                    "INVALID_TIME_DATA"
                )

            try:
                time_obj = datetime.fromisoformat(time_value)
            except ValueError:
                return make_error(
                    "天气时间格式异常",
                    "INVALID_TIME_DATA"
                )

            if time_obj.minute != 0 or time_obj.second != 0:
                return make_error(
                    "天气数据不是整点数据",
                    "INVALID_TIME_DATA",
                    time=time_value
                )

            if time_obj.date().isoformat() != date:
                return make_error(
                    "天气 API 返回日期不一致",
                    "DATE_MISMATCH"
                )

            if not start_hour <= time_obj.hour <= end_hour:
                continue

            values = {}

            for output_name, api_name in field_mapping.items():

                value = hourly[api_name][i]

                if not is_finite_number(value):
                    return make_error(
                        f"天气数据无效：{api_name}",
                        "INVALID_WEATHER_VALUE",
                        time=time_value
                    )

                values[output_name] = float(value)

            # 12. 物理范围检查

            if not 0 <= values["humidity"] <= 100:
                return make_error(
                    "湿度超出合法范围",
                    "INVALID_WEATHER_VALUE",
                    time=time_value
                )

            if not 0 <= values["precipitation_probability"] <= 100:
                return make_error(
                    "降水概率超出合法范围",
                    "INVALID_WEATHER_VALUE",
                    time=time_value
                )

            if values["precipitation"] < 0:
                return make_error(
                    "降水量不能为负数",
                    "INVALID_WEATHER_VALUE",
                    time=time_value
                )

            if values["wind_speed"] < 0:
                return make_error(
                    "风速不能为负数",
                    "INVALID_WEATHER_VALUE",
                    time=time_value
                )

            results.append({
                "time": time_value,
                **values
            })

        if not results:
            return make_error(
                "没有返回指定时段内的天气数据",
                "NO_WEATHER_DATA"
            )

        # 13. 完整性检查

        coverage_error = validate_weather_coverage(
            results,
            start_hour,
            end_hour
        )

        if coverage_error:
            return coverage_error

        # 14. 自动生成统计摘要

        summary = build_weather_summary(
            results,
            start_hour,
            end_hour
        )

        # 15. 摘要二次验证

        if not validate_weather_summary(
            summary,
            results,
            start_hour,
            end_hour
        ):
            return make_error(
                "统计摘要与逐小时原始数据不一致。",
                "SUMMARY_VALIDATION_FAILED"
            )

        # 16. 模型网格坐标

        model_latitude = data.get("latitude")
        model_longitude = data.get("longitude")

        if not is_finite_number(model_latitude):
            model_latitude = None
        else:
            model_latitude = float(model_latitude)

        if not is_finite_number(model_longitude):
            model_longitude = None
        else:
            model_longitude = float(model_longitude)

        # 17. 最终结果

        result = {
            "success": True,

            "date": date,

            "latitude": latitude,
            "longitude": longitude,
            "coordinate_system": coordinate_system,

            "query_latitude": query_latitude,
            "query_longitude": query_longitude,
            "query_coordinate_system": "WGS84",

            "coordinate_conversion": {
                "performed": coordinate_system == "GCJ-02",
                "from": coordinate_system,
                "to": "WGS84",
                "method": (
                    "iterative_gcj02_inverse"
                    if coordinate_system == "GCJ-02"
                    else "none"
                )
            },

            "model_grid_coordinates": {
                "latitude": model_latitude,
                "longitude": model_longitude,
                "coordinate_system": "WGS84"
            },

            "elevation": data.get("elevation"),
            "timezone": data.get("timezone", "Asia/Shanghai"),
            "source": "Open-Meteo",

            "units": {
                "temperature": "°C",
                "humidity": "%",
                "precipitation": "mm",
                "precipitation_probability": "%",
                "wind_speed": "km/h"
            },

            "weather": results,

            "summary": summary,

            # 明确告知后续分析模块使用同一份数据
            "analysis_guidance": {
                "source_of_truth": "weather",
                "summary_source": "computed_from_weather",
                "summary_validated": True,
                "do_not_recalculate_summary": True,
                "instruction": (
                    "后续装备建议、天气报告和活动分析必须使用本次返回的 "
                    "weather 和 summary。不得重新查询或自行修改统计结果。"
                )
            },

            "cache_hit": False
        }

        save_weather_cache(cache_key, result)

        return result


# ============================================================
# 9. 地点搜索 MCP 工具
# ============================================================

@mcp.tool()
def search_location(
    keyword: str,
    city: str = "深圳"
) -> dict:
    """
    使用高德地图 POI 搜索地点。

    返回：
    名称、地址、GCJ-02 坐标、WGS84 坐标、
    POI 类型、行政区、匹配类型和确认状态。

    注意：
    POI 类型不能直接证明场地是否室内、是否有顶棚、
    是否开放或是否允许公众进入。
    """

    # 1. 输入检查

    if not isinstance(keyword, str) or not keyword.strip():
        return make_error(
            "地点关键词不能为空",
            "EMPTY_KEYWORD"
        )

    if not isinstance(city, str) or not city.strip():
        return make_error(
            "城市名称不能为空",
            "EMPTY_CITY"
        )

    keyword = keyword.strip()
    city = city.strip()

    # 2. API Key

    # AMAP_KEY 必须存在于启动 MCP 服务的进程环境中。
    # strip() 可避免复制粘贴时意外带入首尾空格。
    amap_key = (os.getenv("AMAP_KEY") or "").strip()

    if not amap_key:
        return make_error(
            "未配置高德地图 API Key",
            "MISSING_AMAP_KEY"
        )

    # 3. 请求参数

    params = {
        "key": amap_key,
        "keywords": keyword,
        "city": city,
        "citylimit": "true",
        "offset": 10,
        "page": 1,
        "extensions": "all"
    }

    # 4. 请求高德

    session = get_http_session()

    try:
        response = session.get(
            AMAP_URL,
            params=params,
            timeout=AMAP_TIMEOUT
        )

    except requests.exceptions.Timeout:
        return make_error(
            "地点搜索请求超时",
            "AMAP_TIMEOUT"
        )

    except requests.exceptions.RequestException:
        return make_error(
            "地点搜索网络请求异常",
            "AMAP_NETWORK_ERROR"
        )

    if response.status_code == 429:
        return make_error(
            "高德地图接口请求受到限流",
            "AMAP_RATE_LIMITED",
            status_code=429,
            retry_after_seconds=get_retry_after(response)
        )

    if not response.ok:
        return make_error(
            "高德地图 HTTP 请求失败",
            "AMAP_HTTP_ERROR",
            status_code=response.status_code
        )

    try:
        data = response.json()
    except ValueError:
        return make_error(
            "高德地图返回的数据不是有效 JSON",
            "AMAP_INVALID_JSON"
        )

    if not isinstance(data, dict):
        return make_error(
            "高德地图返回的数据格式异常",
            "AMAP_INVALID_RESPONSE"
        )

    if data.get("status") != "1":
        retry = {}
        if str(data.get("infocode")) == "10045" and response.headers.get("Retry-After"):
            retry["retry_after_seconds"] = get_retry_after(response)
        return make_error(
            data.get("info", "地点搜索失败"),
            "AMAP_API_ERROR",
            infocode=data.get("infocode"),
            amap_status=data.get("status"),
            **retry
        )

    pois = data.get("pois", [])

    if not isinstance(pois, list):
        return make_error(
            "高德 POI 数据格式异常",
            "AMAP_INVALID_POI_DATA"
        )

    # 5. 整理 POI

    exact_match = []
    fuzzy_match = []
    seen = set()

    for poi in pois:

        if not isinstance(poi, dict):
            continue

        name = poi.get("name", "")
        location = poi.get("location", "")

        if not isinstance(name, str) or not name.strip():
            continue

        if not isinstance(location, str) or not location.strip():
            continue

        try:
            longitude_str, latitude_str = location.split(",")
            longitude = float(longitude_str)
            latitude = float(latitude_str)

        except (ValueError, TypeError):
            continue

        if (
            not math.isfinite(longitude)
            or not math.isfinite(latitude)
            or not -180 <= longitude <= 180
            or not -90 <= latitude <= 90
        ):
            continue

        unique_key = (
            name.strip(),
            round(longitude, 7),
            round(latitude, 7)
        )

        if unique_key in seen:
            continue

        seen.add(unique_key)

        # GCJ-02 转 WGS84

        wgs_lon, wgs_lat = gcj02_to_wgs84(
            longitude,
            latitude
        )

        result = {
            "name": name.strip(),
            "address": poi.get("address") or "",

            "longitude": longitude,
            "latitude": latitude,
            "coordinate_system": "GCJ-02",

            "wgs84_longitude": wgs_lon,
            "wgs84_latitude": wgs_lat,
            "weather_coordinate_system": "WGS84",

            "type": poi.get("type") or "",
            "typecode": poi.get("typecode") or "",

            "province": poi.get("pname") or "",
            "city": poi.get("cityname") or "",
            "district": poi.get("adname") or "",

            # 不把 POI 分类误当成场地事实
            "venue_verification": {
                "indoor_confirmed": False,
                "covered_confirmed": False,
                "opening_hours_verified": False,
                "public_access_verified": False,
                "status": "UNVERIFIED",
                "message": (
                    "高德 POI 仅提供地点分类和位置，"
                    "室内属性、遮挡情况、开放时间及入场条件"
                    "尚未通过官方资料核实。"
                )
            }
        }

        if name.strip() == keyword:
            result["match_type"] = "exact"
            exact_match.append(result)
        else:
            result["match_type"] = "fuzzy"
            fuzzy_match.append(result)

    # 6. 候选数量

    total_candidates = len(exact_match) + len(fuzzy_match)

    try:
        total_available = int(data.get("count", 0))
    except (TypeError, ValueError):
        total_available = None

    # 7. 是否需要确认

    is_short_keyword = len(keyword) <= 3

    ambiguous = (
        len(exact_match) != 1
        or total_candidates > 1
    )

    requires_confirmation = (
        total_candidates > 0
        and (is_short_keyword or ambiguous)
    )

    # 8. 生成提示

    if total_candidates == 0:
        message = "没有找到相关地点，请检查关键词或城市。"

    elif requires_confirmation:
        message = (
            "找到相关地点，但结果存在歧义。"
            "请结合名称、地址、行政区和 POI 类型确认目标，"
            "未经确认不要直接使用候选坐标查询天气。"
        )

    else:
        message = (
            "找到唯一的名称精确匹配地点。"
            "使用坐标前仍应检查地址和 POI 类型。"
        )

    # 9. 返回

    return {
        "success": True,

        "keyword": keyword,
        "city": city,

        "exact_match": exact_match,
        "fuzzy_match": fuzzy_match,

        "total_candidates": total_candidates,
        "total_available": total_available,

        "requires_confirmation": requires_confirmation,
        "address_must_be_checked": True,

        "coordinate_system": "GCJ-02",
        "weather_coordinate_system": "WGS84",

        "weather_tool_usage": (
            "推荐将高德原始 latitude 和 longitude "
            "传入 get_weather，默认使用 GCJ-02。"
            "若使用 WGS84 坐标，必须指定 coordinate_system='WGS84'。"
        ),

        "venue_verification_notice": (
            "POI 类型不代表室内、遮挡或开放状态已经得到验证。"
            "这些信息必须通过可靠资料另行核实。"
        ),

        "message": message
    }


# ============================================================
# 10. 启动 MCP 服务
# ============================================================

if __name__ == "__main__":
    mcp.run(transport="stdio")
