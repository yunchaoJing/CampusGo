# CampusGo V2.4 接口契约

在本地启动后，可到 [Swagger UI](http://127.0.0.1:8000/docs) 查看模块接口的请求与响应定义。V3 行程接口的运行时响应和调用示例见 [V3 行程引擎](CAMPUSGO_V3_PHASE1.md)。下列 JSON 是模块接口调用示例。日期替换为实际出行日期。坐标统一使用 `latitude`、`longitude`（十进制度）及 `coordinate_system`（`GCJ-02` 或 `WGS84`）。距离字段以 `_m` 结尾，耗时字段以 `_s` 结尾。

## 公共响应

成功返回 HTTP 200，含 `success: true`、`data` 对象、`error: null` 和 `meta` 对象。后者包含 `module` 和 `source`。真实调用使用 `real`；演示数据使用 `mock`。依赖演示证据的建议或 Agent 输出也标记为 `mock`。

错误包含 `success: false`、`data: null`、`error.code`、`error.message`、可空的 `error.details` 及 `meta.source: "none"`。未接入的模块在请求校验通过后返回 HTTP 501，例如：

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "SERVICE_UNAVAILABLE",
    "message": "服务暂未接入",
    "details": {"status": "not_implemented"}
  },
  "meta": {"source": "none", "module": "recommendation"}
}
```

校验失败返回 422。地点文本搜索无结果返回 404 `NO_RESULTS`，有效周边搜索无结果返回 HTTP 200 和空数组。上游业务错误通常返回 502；未配置高德 Web 服务 Key 返回 503；超时可返回 504；限流或高德 10045 返回 429。高德 HTTP 200 配合业务 `status=0`、`infocode=10045` 仍是额度或服务错误。

两个地点搜索接口的错误文案由服务端定义，返回已验证的错误码及适用的 `retry_after_seconds`。旧 `POST /api/location/search` 维持 HTTP 200 和工具格式的业务错误；新 `POST /api/location` 将上游错误码与等待秒数放入 `error.details`。`POST /api/weather` 继续返回原始工具结构。

`POST /api/auth/logout` 撤销本次请求使用的 SQLite 会话。提供 Authorization 时使用 Bearer，否则使用 Cookie。重复退出仍返回 HTTP 200。V3 行程接口的 OpenAPI 错误响应与实际返回都包含 `success`、`data`、`error` 和 `meta`。

`GET /api/capabilities` 返回模块名到状态的直接映射。`ready` 表示真实实现已配置，`mock` 表示已接入演示实现，`unavailable` 表示实现存在但缺少当前配置，`not_implemented` 表示尚无执行实现。状态是配置快照，真实请求仍可能遇到配额、网络或上游故障。

## 地点搜索 `search_location`

`POST /api/location`。`keyword` 为 1–100 字符的非空文本，`city` 为最长 40 字符的非空文本，默认深圳。

```json
{"keyword":"深圳大学粤海校区","city":"深圳"}
```

`data.exact_match` 和 `data.fuzzy_match` 为候选数组，`requires_confirmation` 为工具返回的布尔提示。候选包含 `name`、`address`、`type`、坐标三字段，以及可选的 `wgs84_latitude`、`wgs84_longitude`；原工具附加字段保留。界面或 Agent 仍须等用户确认选中的候选，再调度对应坐标。

## 天气查询 `get_weather`

`POST /api/weather/forecast`。需要坐标三字段和 `date`（`YYYY-MM-DD`）。`start_hour`、`end_hour` 是 0–23 的本地整点，默认 8 和 20，结束可等于开始，两端均包含。日期按深圳时区理解，预报窗口由现有 MCP 决定。

```json
{"latitude":22.532641,"longitude":113.936577,"coordinate_system":"GCJ-02","date":"2026-12-08","start_hour":8,"end_hour":12}
```

`data` 含输入坐标、`date`、`timezone`、`weather` 数组与 `summary`。逐小时字段为 `time`（该时区的 ISO 时间）、`temperature`（°C）、`humidity`（%）、`precipitation`（mm）、`precipitation_probability`（%）、`wind_speed`（km/h）。`summary.data_quality.complete` 为布尔值，现有统计、单位、坐标转换与来源信息保留。

## 路线规划 `get_route`

`POST /api/routes`。`origin`、`destination` 是带坐标系的坐标对象。高德 provider 目前提供 `walking` 和 `transit`，默认步行；公交城市 `city` 默认深圳。请求 `driving` 时返回 501 `UNSUPPORTED_TRANSPORT_MODE`。WGS84 输入会在调用高德前转换一次；返回轨迹为 GCJ-02。

```json
{"origin":{"latitude":22.532641,"longitude":113.936577,"coordinate_system":"GCJ-02"},"destination":{"latitude":22.5141,"longitude":113.9425,"coordinate_system":"GCJ-02"},"mode":"transit","city":"深圳"}
```

`data.mode` 对应出行方式，`routes` 是至少一个方案。每个方案含 `distance_m`（数值）、`duration_s`（整数）、`steps`（包含 `instruction` 字符串及各步骤距离、耗时）、`geometry`（至少两个坐标点，按行进顺序）和 `coordinate_system`。几何点与方案坐标系必须一致。

上游提供站点信息时，乘车步骤的可空 `transit` 对象包含 `line_type`、`departure_stop` 和 `arrival_stop`。每个字段随上游数据可为空。

步行使用高德首选方案。公交按上游顺序选取首条分段受支持且轨迹、步骤和指标完整的方案，距离为公交或地铁与换乘步行的实际距离之和，`cost_cny` 为可空的人民币票价。没有候选时返回 404 `NO_ROUTE`，候选均不可用时返回 502 `INVALID_PROVIDER_RESPONSE`。缺 Key 返回 503 `MISSING_AMAP_KEY`，超时返回 504 `AMAP_TIMEOUT`，HTTP 或业务限流返回 429 `RATE_LIMITED`。 [高德路径规划文档](https://lbs.amap.com/api/webservice/guide/api/direction)

V3 行程可为每站设置 `outbound_mode`，用于从该站到下一站。未指定时，只有 `preferences.allowed_modes` 恰好有一项才使用该方式。每段记录 `requested_mode` 和 `route_status`。查不到路线的路段保留起终点与失败码 `route_error_code`，仍可确认保存整份计划。

## 周边地点 `search_places`

`POST /api/nearby` 支持游客。可顶层传 `latitude`、`longitude`、`coordinate_system`，或按 V2.3 的方式放进 `center` 对象。默认 GCJ-02；显式传 WGS84 时，输入中心点转换一次，返回地点始终标记 GCJ-02。

`keyword` 最长 100 字符。`category` 支持 `dining`（餐饮）、`park`（公园）、`attraction`（景点）、`mall`（商场），也可传对应中文名称。关键词和分类至少填一项。咖啡店、便利店可按关键词搜索。`radius_m` 为 1–5000 的整数，默认 2000；`limit` 为 1–25 的整数，默认 10。超出范围返回 422。

```json
{"latitude":22.532641,"longitude":113.936577,"coordinate_system":"GCJ-02","keyword":"咖啡店","radius_m":1000,"limit":5}
```

`data.places` 每项含名称、地址、坐标三字段、`type`、`typecode`、`category` 和 `distance_m`。距离由高德提供，缺失为 `null`，0 米会保留。分类由 POI 类型码映射，未能分类时为 `null`；缺失的地址或类型同样为 `null`。真实查询成功时 `meta.source` 为 `real`。

缺少 `AMAP_KEY` 返回 503 `MISSING_AMAP_KEY`，限流返回 429 `RATE_LIMITED`，超时返回 504 `AMAP_TIMEOUT`，其他上游错误返回 502。`error.details` 可含高德错误码 `infocode` 和建议等待秒数 `retry_after_seconds`。Web 响应使用本地错误文案。

## 出行建议 `recommend_outing`

该模块为预留契约。有效请求当前返回 HTTP 501 `SERVICE_UNAVAILABLE`。

`POST /api/recommendations`。`purpose` 为最长 200 字符的非空文本，`weather` 与 `route` 至少提供其一。每份证据为 `{"source":"real|mock","data":{...}}`，其中 `data` 来自相应成功响应，`source` 沿用它的 `meta.source`。此模块消费已有数据。

```json
{
  "purpose":"下午步行去图书馆",
  "weather":{
    "source":"mock",
    "data":{
      "latitude":22.532641,"longitude":113.936577,"coordinate_system":"GCJ-02",
      "date":"2026-12-08","timezone":"Asia/Shanghai",
      "weather":[{"time":"2026-12-08T15:00","temperature":24,"humidity":60,"precipitation":0,"precipitation_probability":10,"wind_speed":9}],
      "summary":{"data_quality":{"complete":true}}
    }
  }
}
```

上述天气是标记为 `mock` 的协议测试样例。`data.suitability` 为 `suitable`、`caution`、`avoid` 或 `unknown`。另有 `risks`、`suggestions`、`precautions` 三个字符串数组，及可空的 `selected_route_index`（从 0 开始）。

## Agent `process_user_request`

该模块为预留契约。有效请求当前返回 HTTP 501 `SERVICE_UNAVAILABLE`。V3 已提供 Python 工具注册与执行能力，GLM 对话尚未集成。

`POST /api/agent`。`message` 为最长 2000 字符的非空文本；`history` 最多 20 项，以 `{"role":"user|assistant","content":"..."}` 表示。`confirmed_origin` 和 `confirmed_destination` 可选，格式为包含 `source` 与候选 `data` 的证据对象，仅在用户已明确确认时发送。

```json
{"message":"明天下午去深圳大学粤海校区，帮我安排步行出行","history":[]}
```

`data.status` 为 `needs_input`、`needs_confirmation` 或 `completed`，`message` 为用户可读文本。`missing_fields` 是缺少的字段名，`candidates` 是带来源的候选列表，`tool_modules` 记录已调用模块。天气、路线、周边、建议结果可选，并分别保留来源。客户端保存本轮对话上下文，下轮带回历史与确认项。
