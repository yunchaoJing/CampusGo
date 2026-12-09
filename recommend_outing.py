# -*- coding: utf-8 -*-
"""CampusGo 出行建议与决策模块（Decision Service）。

零外部依赖：仅使用 Python 标准库，不调用任何外部 API，不使用机器学习模型。
只消费上游模块传入的 weather / route 数据与 activity_type，用集中、可解释、
易修改的确定性规则生成建议。

============================================================
函数签名与返回结构
============================================================
recommend_outing(weather: dict, route: dict, activity_type: str) -> dict

返回一个 dict，核心字段：
    suitable   bool | None   是否适合出行；None 表示信息不足/无法判断
    level      str           建议等级：good / fair / poor / unknown
    suggestion str           总体建议（一句话）
    tips       list[str]     行动提示
    reasons    list[str]     触发原因（含具体数值与阈值）
    project_contract dict    项目契约映射，便于适配器转成 RecommendationResult

============================================================
类型与取值约定（来自项目现有 schema / API 契约）
============================================================
weather —— 裸 WeatherResult（成功响应的 data 部分）：
    {
      "latitude": float, "longitude": float,
      "coordinate_system": "GCJ-02" | "WGS84",
      "date": "YYYY-MM-DD", "timezone": "Asia/Shanghai",
      "weather": [  # 至少 1 条逐小时记录
        {
          "time": "YYYY-MM-DDTHH:MM",
          "temperature": 24.0,               # °C
          "humidity": 60.0,                  # %
          "precipitation": 0.0,              # mm
          "precipitation_probability": 10.0, # %
          "wind_speed": 9.0                  # km/h
        }, ...
      ],
      "summary": {"data_quality": {"complete": true}, ...}
    }
    兼容失败信号：success=false / error 非空 / meta.source="none" /
    data_quality.complete=false / 关键字段缺失 —— 任一命中按"信息不足"处理。

route —— 裸 RouteResult（成功响应的 data 部分）：
    {
      "mode": "walking" | "transit" | "driving",
      "routes": [  # 至少 1 条方案
        {
          "distance_m": 1500.0, "duration_s": 900,
          "steps": [{"instruction": "...", "distance_m": ..., "duration_s": ...}, ...],
          "geometry": [{"latitude": ..., "longitude": ..., "coordinate_system": ...}, ...],
          "coordinate_system": "GCJ-02" | "WGS84"
        }, ...
      ]
    }
    None / 失败包络 / routes 为空 / 无有效耗时与距离 → 路线不可用 → 无法判断。
    多条方案：按 duration_s 最小者作为评估对象（项目自定义选路规则，见 RULES）。

activity_type —— 项目自定义取值（本模块自行约定，项目原 purpose 为自由文本）：
    "outdoor"  户外活动（徒步、露营等）
    "exercise" 运动健身（跑步、骑行等）
    "commute"  通勤出行（上课、班车等）
    "indoor"   室内活动（图书馆、教室等）
    "other"    其他活动
    同时接受中文别名/自由文本，内部归一化；无法识别时按 "other" 并在 reasons 注明。

============================================================
输入输出示例
============================================================
>>> w = make_weather(temperature=24, precipitation_probability=10, wind_speed=9)
>>> r = make_route(duration_s=900, distance_m=1500)
>>> out = recommend_outing(w, r, "outdoor")
>>> out["suitable"], out["level"]
(True, 'good')
>>> out2 = recommend_outing(make_weather(precipitation_probability=65), r, "outdoor")
>>> out2["level"], bool(out2["tips"])
('fair', True)
>>> out2b = recommend_outing(make_weather(precipitation_probability=85), r, "outdoor")
>>> out2b["level"], out2b["suitable"]
('poor', False)
>>> out3 = recommend_outing(None, r, "commute")
>>> out3["suitable"], out3["level"]
(None, 'unknown')

运行测试：python recommend_outing.py  或  python -m unittest recommend_outing -v
"""

from __future__ import annotations

import unittest
from typing import Any, Optional

# =============================================================
# 1) 项目自定义阈值 —— 集中定义，唯一可修改点
#    说明：下列数值均为【项目自定义阈值】，仅用于本校园出行 Demo 的
#    确定性规则判定，不代表任何专业气象、安全或行业标准。
#    修改阈值只需改这里，规则函数与文档无需改动。
# =============================================================
THRESHOLDS: dict[str, float] = {
    # 降雨概率（%）：概率与降水量任一命中即触发对应等级
    "rain_prob_high_pct": 50.0,        # 中风险：高降雨概率
    "rain_prob_severe_pct": 80.0,      # 高风险：极端降雨概率
    "precip_high_mm": 0.5,             # 中风险：小时降水量 mm
    "precip_severe_mm": 2.0,           # 高风险：小时降水量 mm
    # 气温（°C）
    "temp_high_c": 35.0,               # 高温起点
    "temp_severe_c": 38.0,             # 极端高温
    "temp_low_c": 5.0,                 # 低温起点
    "temp_severe_low_c": 0.0,          # 极端低温
    # 风速（km/h）
    "wind_medium_kmh": 20.0,           # 中风
    "wind_high_kmh": 35.0,             # 大风
    # 路线
    "duration_long_s": 1800.0,         # 耗时较长：30 分钟
    "duration_severe_s": 3600.0,       # 耗时过长：60 分钟
    "distance_long_m": 3000.0,         # 步行距离较长：3 公里
}

# =============================================================
# 2) 项目自定义活动类型与风险上限
#    risk_cap：该活动类型允许的最高风险级别（1=提示, 2=中等, 3=严重）
#    —— 同为【项目自定义阈值】，室内活动天然削弱天气类风险，但不消除路线耗时风险。
# =============================================================
ACTIVITY_TYPES: tuple[str, ...] = ("outdoor", "exercise", "commute", "indoor", "other")
ACTIVITY_PROFILE: dict[str, dict[str, Any]] = {
    "outdoor":  {"label": "户外活动", "weather_risk_cap": 3},
    "exercise": {"label": "运动健身", "weather_risk_cap": 3},
    "commute":  {"label": "通勤出行", "weather_risk_cap": 2},
    "indoor":   {"label": "室内活动", "weather_risk_cap": 1},
    "other":    {"label": "其他活动", "weather_risk_cap": 2},
}
ACTIVITY_ALIASES: dict[str, str] = {
    "户外": "outdoor", "徒步": "outdoor", "outing": "outdoor", "outdoors": "outdoor",
    "运动": "exercise", "健身": "exercise", "跑步": "exercise", "sport": "exercise", "exercise": "exercise",
    "通勤": "commute", "上课": "commute", "上班": "commute", "commute": "commute",
    "室内": "indoor", "图书馆": "indoor", "教室": "indoor", "indoor": "indoor",
    "其他": "other", "other": "other",
}

# 等级 -> 项目契约 suitability 的映射（项目自定义映射，非气象标准）
LEVEL_TO_SUITABILITY: dict[str, str] = {
    "good": "suitable",
    "fair": "caution",
    "poor": "avoid",
    "unknown": "unknown",
}


# =============================================================
# 3) 输入校验与指标抽取
# =============================================================
def _is_failure_signal(obj: Any) -> bool:
    """识别上游失败状态：success=false / error 非空 / meta.source='none'。"""
    if not isinstance(obj, dict):
        return True
    if obj.get("success") is False:
        return True
    if obj.get("error") not in (None, "", {}, []):
        return True
    meta = obj.get("meta")
    if isinstance(meta, dict) and meta.get("source") == "none":
        return True
    return False


def _num(value: Any) -> Optional[float]:
    """宽松转数值；None / 空串 / 非法值返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_activity(activity_type: str) -> tuple[str, bool]:
    """归一化活动类型，返回 (规范值, 是否被识别)。"""
    if not isinstance(activity_type, str) or not activity_type.strip():
        return "other", False
    text = activity_type.strip().lower()
    if text in ACTIVITY_TYPES:
        return text, True
    if text in ACTIVITY_ALIASES:
        return ACTIVITY_ALIASES[text], True
    return "other", False


def _extract_weather_metrics(weather: Any) -> tuple[Optional[dict], Optional[str]]:
    """从 weather 抽取决策指标；失败返回 (None, 原因)。"""
    if weather is None:
        return None, "weather 未提供"
    if _is_failure_signal(weather):
        return None, "weather 处于上游失败状态（success=false / error / meta.source=none）"
    if not isinstance(weather, dict):
        return None, "weather 不是 dict"

    summary = weather.get("summary")
    if isinstance(summary, dict):
        quality = summary.get("data_quality")
        if isinstance(quality, dict) and quality.get("complete") is False:
            return None, "weather.summary.data_quality.complete=false，上游标记数据不完整"

    records = weather.get("weather")
    if not isinstance(records, (list, tuple)) or not records:
        return None, "weather.weather 为空或缺失"

    temps: list[float] = []
    probs: list[float] = []
    precips: list[float] = []
    winds: list[float] = []
    missing_rows: list[int] = []
    required = ("temperature", "precipitation", "precipitation_probability", "wind_speed")

    for idx, row in enumerate(records):
        if not isinstance(row, dict):
            missing_rows.append(idx)
            continue
        vals = {k: _num(row.get(k)) for k in required}
        if any(v is None for v in vals.values()):
            missing_rows.append(idx)
            continue
        # 项目自定义字段约束：概率 0-100，降水/风速非负
        if vals["precipitation_probability"] < 0 or vals["precipitation_probability"] > 100:
            missing_rows.append(idx)
            continue
        if vals["precipitation"] < 0 or vals["wind_speed"] < 0:
            missing_rows.append(idx)
            continue
        temps.append(vals["temperature"])
        probs.append(vals["precipitation_probability"])
        precips.append(vals["precipitation"])
        winds.append(vals["wind_speed"])

    if missing_rows:
        return None, f"weather.weather 第 {missing_rows} 行缺少有效必需字段（temperature/precipitation/precipitation_probability/wind_speed）"
    if not temps:
        return None, "weather.weather 无任何有效记录"

    return {
        "record_count": len(temps),
        "temp_max": max(temps),
        "temp_min": min(temps),
        "rain_prob_max": max(probs),
        "rain_prob_avg": sum(probs) / len(probs),
        "precip_max": max(precips),
        "precip_total": sum(precips),
        "wind_max": max(winds),
    }, None


def _extract_route_metrics(route: Any) -> tuple[Optional[dict], Optional[str]]:
    """从 route 抽取决策指标；路线不可用返回 (None, 原因)。"""
    if route is None:
        return None, "route 未提供（路线不可用）"
    if _is_failure_signal(route):
        return None, "route 处于上游失败状态（success=false / error / meta.source=none）"
    if not isinstance(route, dict):
        return None, "route 不是 dict"

    routes = route.get("routes")
    if not isinstance(routes, (list, tuple)) or not routes:
        return None, "route.routes 为空或缺失（无可用路线方案）"

    candidates: list[tuple[int, float, float]] = []
    invalid_rows: list[int] = []
    for idx, item in enumerate(routes):
        if not isinstance(item, dict):
            invalid_rows.append(idx)
            continue
        dur = _num(item.get("duration_s"))
        dist = _num(item.get("distance_m"))
        if dur is None or dist is None or dur < 0 or dist < 0:
            invalid_rows.append(idx)
            continue
        candidates.append((idx, dur, dist))

    if not candidates:
        return None, f"route.routes 第 {invalid_rows} 行缺少有效的 duration_s / distance_m"

    # 项目自定义选路：多条方案取耗时最短者用于评估
    chosen = min(candidates, key=lambda x: x[1])
    return {
        "selected_route_index": chosen[0],
        "duration_s": chosen[1],
        "distance_m": chosen[2],
        "mode": route.get("mode", "walking"),
        "option_count": len(candidates),
        "invalid_option_count": len(invalid_rows),
    }, None


# =============================================================
# 4) 规则表 —— 每条规则一个函数，触发返回 (severity, reason, tip)
#    severity: 1=提示, 2=中等, 3=严重
#    集中登记在 RULES 中，新增/删除/调阈值只动 THRESHOLDS 与本表。
# =============================================================
def rule_rain(m: dict, t: dict) -> Optional[tuple[int, str, str]]:
    """规则1 降雨：降雨概率或降水量命中阈值。"""
    p, q = m["rain_prob_max"], m["precip_max"]
    if p >= t["rain_prob_severe_pct"] or q >= t["precip_severe_mm"]:
        return (3,
                f"最高降雨概率 {p:g}%（严重阈值 {t['rain_prob_severe_pct']:g}%）或最大降水量 {q:g}mm（严重阈值 {t['precip_severe_mm']:g}mm）",
                "建议改期或改乘公共交通，并携带雨具")
    if p >= t["rain_prob_high_pct"] or q >= t["precip_high_mm"]:
        return (2,
                f"最高降雨概率 {p:g}%（高阈值 {t['rain_prob_high_pct']:g}%）或最大降水量 {q:g}mm（高阈值 {t['precip_high_mm']:g}mm）",
                "携带雨具；户外活动建议改期或改到室内")
    return None


def rule_heat(m: dict, t: dict) -> Optional[tuple[int, str, str]]:
    """规则2 高温：时段最高气温命中阈值。"""
    hi = m["temp_max"]
    if hi >= t["temp_severe_c"]:
        return (3, f"时段最高气温 {hi:g}°C（极端高温阈值 {t['temp_severe_c']:g}°C）",
                "避免午后出行；若必须出行请防晒补水并缩短暴露时间")
    if hi >= t["temp_high_c"]:
        return (2, f"时段最高气温 {hi:g}°C（高温阈值 {t['temp_high_c']:g}°C）",
                "尽量避开高温时段，携带饮用水并做好防晒")
    return None


def rule_cold(m: dict, t: dict) -> Optional[tuple[int, str, str]]:
    """规则3 低温：时段最低气温命中阈值。"""
    lo = m["temp_min"]
    if lo <= t["temp_severe_low_c"]:
        return (2, f"时段最低气温 {lo:g}°C（极端低温阈值 {t['temp_severe_low_c']:g}°C）",
                "注意防寒保暖，减少户外停留时间")
    if lo <= t["temp_low_c"]:
        return (1, f"时段最低气温 {lo:g}°C（低温阈值 {t['temp_low_c']:g}°C）",
                "适当增加衣物，注意保暖")
    return None


def rule_wind(m: dict, t: dict) -> Optional[tuple[int, str, str]]:
    """规则4 大风：时段最大风速命中阈值。"""
    w = m["wind_max"]
    if w >= t["wind_high_kmh"]:
        return (3, f"时段最大风速 {w:g}km/h（大风阈值 {t['wind_high_kmh']:g}km/h）",
                "避免高空、临水与树木广告牌附近停留；骑行改为步行或公交")
    if w >= t["wind_medium_kmh"]:
        return (1, f"时段最大风速 {w:g}km/h（中风阈值 {t['wind_medium_kmh']:g}km/h）",
                "注意防风，帽子等轻便物品需固定")
    return None


def rule_duration(m: dict, t: dict) -> Optional[tuple[int, str, str]]:
    """规则5 路线耗时：所选方案 duration_s 命中阈值。"""
    d = m["duration_s"]
    if d >= t["duration_severe_s"]:
        return (3, f"选定路线耗时 {d:g}s（{d / 60:g} 分钟，过长阈值 {t['duration_severe_s']:g}s）",
                "耗时过长，建议更换更近目的地、改乘公交/骑行或提前出发")
    if d >= t["duration_long_s"]:
        return (2, f"选定路线耗时 {d:g}s（{d / 60:g} 分钟，较长阈值 {t['duration_long_s']:g}s）",
                "路线耗时较长，建议提前出发或改乘更快交通方式")
    return None


def rule_distance(m: dict, t: dict) -> Optional[tuple[int, str, str]]:
    """规则6 路线距离：所选方案 distance_m 命中阈值（步行强度提示）。"""
    d = m["distance_m"]
    if d >= t["distance_long_m"]:
        return (1, f"选定路线距离 {d:g}m（较长阈值 {t['distance_long_m']:g}m）",
                "步行距离较长，可考虑骑行或公交")
    return None


# (id, 类别, 指标来源, 规则函数)。类别 weather 受活动 risk_cap 约束；route 不受。
RULES = (
    ("rain", "weather", "weather", rule_rain),
    ("heat", "weather", "weather", rule_heat),
    ("cold", "weather", "weather", rule_cold),
    ("wind", "weather", "weather", rule_wind),
    ("duration", "route", "route", rule_duration),
    ("distance", "route", "route", rule_distance),
)


def _severity_to_level(max_severity: int) -> str:
    """项目自定义等级映射：0=good, 1=提示仍算 good, 2=fair, 3=poor。"""
    if max_severity >= 3:
        return "poor"
    if max_severity >= 2:
        return "fair"
    return "good"


LEVEL_SUGGESTION: dict[str, str] = {
    "good": "天气与路线条件良好，适合按计划出行。",
    "fair": "总体可以出行，但存在需要注意的风险，请按提示调整。",
    "poor": "当前天气或路线存在明显风险，建议改期、换方式或调整计划。",
    "unknown": "信息不足或上游数据不可用，无法判断是否适合出行，请补齐数据后重试。",
}


def _build_result(
    suitable: Optional[bool],
    level: str,
    suggestion: str,
    tips: list[str],
    reasons: list[str],
    selected_route_index: Optional[int],
    activity: str,
) -> dict:
    """组装最终返回 dict，并生成项目契约映射字段。"""
    return {
        "suitable": suitable,
        "level": level,
        "suggestion": suggestion,
        "tips": tips,
        "reasons": reasons,
        "project_contract": {
            "suitability": LEVEL_TO_SUITABILITY[level],
            "risks": list(reasons),
            "suggestions": [suggestion],
            "precautions": list(tips),
            "selected_route_index": selected_route_index,
            "activity_type": activity,
        },
    }


# =============================================================
# 5) 主函数
# =============================================================
def recommend_outing(weather: dict, route: dict, activity_type: str) -> dict:
    """根据天气、路线与活动类型生成出行建议（纯规则、零外部依赖）。

    参数：
        weather: 裸 WeatherResult dict，见模块顶部类型约定。
        route: 裸 RouteResult dict，见模块顶部类型约定。
        activity_type: 项目自定义活动类型字符串或中文别名。

    返回：
        dict，含 suitable / level / suggestion / tips / reasons / project_contract。

    信息不足判定：
        weather 或 route 任一为失败状态、缺失、关键字段无效，立即返回
        suitable=None、level='unknown'，并在 reasons 中写明具体缺口。
    """
    activity, recognized = _normalize_activity(activity_type)
    profile = ACTIVITY_PROFILE[activity]

    wm, werr = _extract_weather_metrics(weather)
    rm, rerr = _extract_route_metrics(route)

    # —— 信息不足 / 无法判断：短路返回 ——
    problems: list[str] = []
    if werr:
        problems.append("天气：" + werr)
    if rerr:
        problems.append("路线：" + rerr)
    if problems:
        reasons = ["信息不足，无法判断：" + "；".join(problems)]
        if not recognized:
            reasons.append(f"活动类型 {activity_type!r} 无法识别，已按 'other' 处理")
        tips = ["确认上游天气/路线模块返回成功状态（success=true、error=null）",
                "核对传入的是成功响应的 data 对象，且必需字段完整"]
        return _build_result(None, "unknown", LEVEL_SUGGESTION["unknown"], tips, reasons, None, activity)

    # —— 逐条规则评估 ——
    triggered: list[tuple[str, str, int, str, str]] = []  # (id, 类别, severity, reason, tip)
    for rule_id, category, source, fn in RULES:
        metrics = wm if source == "weather" else rm
        hit = fn(metrics, THRESHOLDS)
        if hit is None:
            continue
        severity, reason, tip = hit
        if category == "weather":
            cap = profile["weather_risk_cap"]
            if severity > cap:
                reason += f"（活动类型“{profile['label']}”将天气风险上限降为 {cap}）"
                severity = cap
        triggered.append((rule_id, category, severity, reason, tip))

    max_severity = max((x[2] for x in triggered), default=0)
    level = _severity_to_level(max_severity)
    suitable = None if level == "unknown" else (level != "poor")

    reasons = [x[3] for x in triggered]
    tips = [x[4] for x in triggered]
    if not reasons:
        reasons.append("各项指标均低于【项目自定义阈值】，未触发任何风险规则")
    if not tips:
        tips.append("保持原出行计划，出发前可再次确认天气")
    if not recognized:
        reasons.append(f"活动类型 {activity_type!r} 不在项目自定义取值内，已按 'other' 处理")

    return _build_result(
        suitable, level, LEVEL_SUGGESTION[level], tips, reasons,
        rm["selected_route_index"], activity,
    )


# =============================================================
# 6) 测试辅助：构造符合项目 schema 的样例数据
# =============================================================
def make_weather(
    temperature: float = 24.0,
    humidity: float = 60.0,
    precipitation: float = 0.0,
    precipitation_probability: float = 10.0,
    wind_speed: float = 9.0,
    complete: bool = True,
) -> dict:
    """构造单条记录的 WeatherResult 样例。"""
    return {
        "latitude": 22.532641,
        "longitude": 113.936577,
        "coordinate_system": "GCJ-02",
        "date": "2026-12-10",
        "timezone": "Asia/Shanghai",
        "weather": [{
            "time": "2026-12-10T15:00",
            "temperature": temperature,
            "humidity": humidity,
            "precipitation": precipitation,
            "precipitation_probability": precipitation_probability,
            "wind_speed": wind_speed,
        }],
        "summary": {"data_quality": {"complete": complete}},
    }


def make_route(duration_s: int = 900, distance_m: float = 1500.0, mode: str = "walking") -> dict:
    """构造单方案的 RouteResult 样例。"""
    return {
        "mode": mode,
        "routes": [{
            "distance_m": distance_m,
            "duration_s": duration_s,
            "steps": [{"instruction": "沿路直行", "distance_m": distance_m, "duration_s": duration_s}],
            "geometry": [
                {"latitude": 22.532641, "longitude": 113.936577, "coordinate_system": "GCJ-02"},
                {"latitude": 22.534641, "longitude": 113.938577, "coordinate_system": "GCJ-02"},
            ],
            "coordinate_system": "GCJ-02",
        }],
    }


# =============================================================
# 7) 标准库测试脚本（unittest），覆盖用户要求的六类情况
# =============================================================
class RecommendOutingTests(unittest.TestCase):
    """六类必测场景 + 关键边界。"""

    def setUp(self):
        self.weather = make_weather()
        self.route = make_route()

    # 1) 晴天
    def test_sunny_day(self):
        out = recommend_outing(self.weather, self.route, "outdoor")
        self.assertTrue(out["suitable"])
        self.assertEqual(out["level"], "good")
        self.assertEqual(out["project_contract"]["suitability"], "suitable")

    # 2) 降雨（65% -> 中风险 fair；80%+ -> 严重 poor）
    def test_rain(self):
        out = recommend_outing(make_weather(precipitation_probability=65), self.route, "outdoor")
        self.assertTrue(out["suitable"])
        self.assertEqual(out["level"], "fair")
        self.assertTrue(any("降雨" in r for r in out["reasons"]))
        self.assertTrue(any("雨具" in t for t in out["tips"]))

    # 3) 高温（36°C -> 中风险 fair；38°C+ -> 严重 poor）
    def test_high_temperature(self):
        out = recommend_outing(make_weather(temperature=36), self.route, "outdoor")
        self.assertTrue(out["suitable"])
        self.assertEqual(out["level"], "fair")
        self.assertTrue(any("气温" in r for r in out["reasons"]))

    # 4) 大风
    def test_strong_wind(self):
        out = recommend_outing(make_weather(wind_speed=40), self.route, "outdoor")
        self.assertFalse(out["suitable"])
        self.assertEqual(out["level"], "poor")
        self.assertTrue(any("风速" in r for r in out["reasons"]))

    # 5) 路线耗时较长
    def test_long_route_duration(self):
        out = recommend_outing(self.weather, make_route(duration_s=2400), "commute")
        self.assertEqual(out["level"], "fair")
        self.assertTrue(any("耗时" in r for r in out["reasons"]))
        self.assertTrue(out["suitable"])

    # 6) 数据缺失
    def test_missing_weather(self):
        out = recommend_outing(None, self.route, "commute")
        self.assertIsNone(out["suitable"])
        self.assertEqual(out["level"], "unknown")
        self.assertEqual(out["project_contract"]["suitability"], "unknown")
        self.assertTrue(any("信息不足" in r for r in out["reasons"]))

    def test_missing_route(self):
        out = recommend_outing(self.weather, None, "commute")
        self.assertIsNone(out["suitable"])
        self.assertEqual(out["level"], "unknown")

    # 关键边界补充
    def test_upstream_failure_signal(self):
        bad = make_weather()
        bad["success"] = False
        out = recommend_outing(bad, self.route, "outdoor")
        self.assertEqual(out["level"], "unknown")

    def test_data_quality_incomplete(self):
        out = recommend_outing(make_weather(complete=False), self.route, "outdoor")
        self.assertEqual(out["level"], "unknown")

    def test_indoor_activity_caps_weather_risk(self):
        """室内活动削弱天气类风险：大雨下 indoor 不劣于 poor。"""
        rainy = make_weather(precipitation_probability=85)
        outdoor = recommend_outing(rainy, self.route, "outdoor")
        indoor = recommend_outing(rainy, self.route, "indoor")
        self.assertEqual(outdoor["level"], "poor")
        self.assertNotEqual(indoor["level"], "poor")

    def test_shortest_route_selected(self):
        """多条路线取耗时最短者，selected_route_index 指向该方案。"""
        route = make_route()
        slow = make_route(duration_s=3000)
        route["routes"].append(slow["routes"][0])
        out = recommend_outing(self.weather, route, "commute")
        self.assertEqual(out["project_contract"]["selected_route_index"], 0)

    def test_unknown_activity_type_falls_back(self):
        out = recommend_outing(self.weather, self.route, "看电影")
        self.assertEqual(out["project_contract"]["activity_type"], "other")
        self.assertTrue(any("无法识别" in r or "不在项目自定义取值" in r for r in out["reasons"]))

    def test_severe_rain_overrides_to_avoid(self):
        out = recommend_outing(make_weather(precipitation_probability=90), self.route, "outdoor")
        self.assertEqual(out["project_contract"]["suitability"], "avoid")


if __name__ == "__main__":
    unittest.main(verbosity=2)


# =============================================================
# 8) 规则触发说明（每条规则如何触发）
# -------------------------------------------------------------
# 规则1 降雨 rule_rain：rain_prob_max >= 80% 或 precip_max >= 2.0mm -> severity 3(poor)；
#       >= 50% 或 >= 0.5mm -> severity 2(fair)。概率与降水量任一命中即触发。
# 规则2 高温 rule_heat：temp_max >= 38°C -> severity 3；>= 35°C -> severity 2。
# 规则3 低温 rule_cold：temp_min <= 0°C -> severity 2；<= 5°C -> severity 1(提示)。
# 规则4 大风 rule_wind：wind_max >= 35km/h -> severity 3；>= 20km/h -> severity 1。
# 规则5 耗时 rule_duration：duration_s >= 3600s -> severity 3；>= 1800s -> severity 2。
# 规则6 距离 rule_distance：distance_m >= 3000m -> severity 1。
# 天气类规则(1-4)受活动类型 weather_risk_cap 上限约束：indoor=1 / commute=2 /
#       outdoor,exercise=3；路线类规则(5-6)不受活动类型削弱。
# 汇总：max_severity 3 -> poor(suitable=False)；2 -> fair(suitable=True)；
#       1/0 -> good(suitable=True)。任一输入失败 -> unknown(suitable=None)。
# 所有上述数值均为【项目自定义阈值】，不代表专业气象或安全标准。
# =============================================================

# =============================================================
# 9) 模块 5（Agent / assess_risk）如何调用该函数
# -------------------------------------------------------------
# 上游 Agent 通过 web_app/agent/tool_schemas.py 的 AssessRiskTool 拿到的是
# RecommendationQuery：{purpose, weather:Evidence|None, route:Evidence|None}。
# Evidence 形如 {"source":"real"|"mock", "data": <WeatherResult/RouteResult>}。
# 本模块只消费裸 data，故调用侧需按以下方式解包并调用（适配器职责，不在本模块内）：
#
#   from recommend_outing import recommend_outing
#
#   def handle_assess_risk(query):  # query: RecommendationQuery
#       weather_data = query.weather.data if query.weather else None
#       route_data = query.route.data if query.route else None
#       result = recommend_outing(weather_data, route_data, query.purpose)
#       # result["project_contract"] 可直接构造 RecommendationResult：
#       #   suitability = result["project_contract"]["suitability"]
#       #   risks       = result["project_contract"]["risks"]
#       #   suggestions = result["project_contract"]["suggestions"]
#       #   precautions = result["project_contract"]["precautions"]
#       #   selected_route_index = result["project_contract"]["selected_route_index"]
#       # 最终经 Service.run 包成 Success[RecommendationResult]，meta.source 沿用
#       # Evidence.source（若任一证据为 mock 则整体标记 mock）。
#       return result
#
# 注意：本模块只做确定性决策，不查询上游、不联网；失败状态由上游在 Evidence.data
# 中以 success=false / error / meta.source=none 传入，本模块据此返回 unknown。
# =============================================================
