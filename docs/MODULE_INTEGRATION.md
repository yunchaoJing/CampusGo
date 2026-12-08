# 组员代码接入

1. 在 `web_app/services/` 新建自己的实现文件，例如 `route_provider.py`。使用相应 `schemas/<模块>.py` 的 Query 类型接收参数，返回对应 Result 对象或结构匹配的字典。
2. 在 `web_app/services/registry.py` 导入实际实现。路线已注册为 `RouteService(AmapRouteProvider())`，适配器复用成员 2 的 `route_planner.plan_route`。Web、Trip Plan Engine 与 Agent 工具 `route_planning` 都经同一服务调用。演示实现可用 `source="mock"` 显式接入，前端必须保留演示标记。路线缺 `AMAP_KEY` 时能力为 `unavailable`，Web 查询返回 503。 [高德开放平台「我的应用」](https://console.amap.com/dev/key/app)
3. HTTP 路由已经注册。现有接口优先通过替换对应 Service 实例接入。新增接口时，在对应 `api/<模块>.py` 声明 Pydantic 请求、响应模型，然后确认其 Router 已由 `web_app/main.py` 注册。网页调用集中放在 `web_app/static/api-client.mjs`。
4. 请求上游设置超时，按业务状态判断成功，再将坐标、距离及耗时标准化。按模块契约处理空结果，周边搜索的有效空结果为 HTTP 200 和空列表。供应商错误、超时、配额或配置问题用 `ServiceError` 携带适当的 HTTP 状态。日志和错误详情应避免记录凭据或完整请求地址。
5. 通过 `GET /api/capabilities` 验证状态。状态从 Service 的实现和配置计算，添加实现后同步更新该模块的正向测试。配置就绪仅表示允许发起请求。
6. 测试先使用固定响应覆盖参数、单位、空结果、超时和协议错误，有可用凭据时再做一次真实服务验证。网页仍使用原地点、天气端点，可通过浏览器回归验证候选确认、登录与计划管理。

## WorkBuddy 与 MCP

原 `weather_mcp.py` 仍以 stdio 启动，原工具定义沿用。成员 5 可在自己的入口文件中使用同一个 `services.registry`。新模块可在集成验收通过后，通过 `FastMCP.tool()` 包装对应 Service 方法：注册明确的输入字段，使用 Pydantic 构建 Query 对象，调用适配器，并用 `model_dump(mode="json")` 序列化 Service 响应。保留 MCP 启动入口和 API 入口各自的运行方式。

在 WorkBuddy 能否接入的结论出来之前，可在 Web 中验证编排并在本地 MCP 客户端单独验证工具。成员 5 负责让确认时序、异常信息和来源随对话传递。成员 4 只使用传入的天气和路线证据，成员 5 在需要时负责调度查询。

## 成员 3 已接入

`POST /api/nearby` 解析 `NearbyQuery` 或兼容的扁平参数，通过 `registry.nearby.search_places(query)` 调用 `NearbyService`，由 `AmapNearbyProvider` 直接复用 `module3_places_mcp.search_places()`。Provider 封装坐标、分类、距离与错误码映射，高德 HTTP 请求只由原工具发送。

在启动 Uvicorn 的终端配置 `AMAP_KEY`。申请「Web 服务」类型 Key 的入口是[高德开放平台「我的应用」](https://console.amap.com/dev/key/app)。缺少 Key 时，`GET /api/capabilities` 的 `nearby` 为 `unavailable`。配置有效且工具已加载时为 `ready`，真实请求仍可能受配额影响。

## 验证命令

```powershell
.\.venv\Scripts\python.exe -m compileall -q web_app tests weather_mcp.py
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m unittest -v tests.test_nearby review_pr1_checks
node --check web_app/static/api-client.mjs
node --test tests/weather-summary.test.mjs
```

浏览器回归见根目录 README。请求、返回类型和单位见 [API_CONTRACTS.md](API_CONTRACTS.md)。
