# CampusGo V3 基线

面向深圳大学学生的校园智能出行 Web MVP。项目保留原有 WorkBuddy/MCP 入口，并新增独立 Web API 与网页入口；两者复用同一套地点搜索和天气查询工具。

## 已实现与边界

| 能力 | 状态 | 数据来源 |
| --- | --- | --- |
| 地点搜索、候选确认 | 已实现 | 高德 Web 服务（需要 `AMAP_KEY`） |
| 逐小时天气、缓存与限流处理 | 已实现 | Open-Meteo |
| 目的地确认、出行天气概览 | 已实现 | FastAPI 调用原 MCP 工具 |
| 语音转文字 | 已实现（浏览器支持时） | Web Speech API |
| 注册、登录、单目的地计划保存与删除 | 网页已实现 | SQLite |
| 目的地周边搜索 | 已接入 | 成员 3 的高德周边 MCP 工具（需要 `AMAP_KEY`） |
| 多地点行程草案、确认保存、手动修改和历史恢复 | V3 API 已实现 | SQLite；修改或恢复经确认后生成新版本 |
| Agent 工具注册与执行 | Python 调用已实现 | 复用地点、天气、周边和步行、公交路线服务 |
| 路线规划与多地点行程预览 | 网页及 API 已接入 | 高德步行、公交（需要 `AMAP_KEY`），驾车暂不可用 |
| 风险评估与 Agent 对话 | 接口预留 | 风险评估尚未实现，GLM 对话尚未集成 |
| 地图可视化、自动天气监控、自动行程调整与主动提醒 | 待实现 | 尚未开放 |
| WorkBuddy 专家 | 原有入口保留 | 运行 `weather_mcp.py` |

## 项目结构

```text
weather_mcp.py       # 原有 FastMCP 工具：search_location / get_weather
module3_places_mcp.py # 成员 3 的高德周边搜索工具
web_app/
  main.py            # FastAPI 路由与 Web API
  storage.py         # SQLite 用户、会话、计划持久化
  api/               # 六个模块的 HTTP 路由
  services/          # MCP 适配、Service 注册与接入状态
  schemas/           # Pydantic 请求、结果与统一响应
  static/            # 响应式网页、语音输入与展示逻辑
.env.example         # 环境变量模板
```

## 本地运行

需要 Python 3.12。在启动服务的 PowerShell 窗口中设置真实高德 Key。环境变量名可参考 `.env.example`，真实 Key 仅在本机配置。

地点搜索使用「Web 服务」类型的 Key，申请入口为[高德开放平台「我的应用」](https://console.amap.com/dev/key/app)。

```powershell
$env:AMAP_KEY="你的高德 Web 服务 Key"
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn web_app.main:app --reload --port 8000
```

打开 <http://127.0.0.1:8000>。SQLite 数据库会在本地创建为 `campusgo.db`，已被 Git 忽略。

### 网页使用

1. 搜索地点并点选候选项。页面收起候选，显示已选目的地和地址。需要重新选择时点击「更换目的地」。
2. 选择日期及小时范围，点击「查询天气」。概览根据该地点和时段的真实预报显示温度范围和出行建议。修改地点或时间后，页面会清空旧结果并等待重新查询。
3. 确认目的地后，在「目的地周边」填写关键词或选一个分类，再选择搜索范围。咖啡店、便利店可使用快捷关键词。游客也可搜索。
4. 天气查询成功后可保存当前计划。登录后可在「我的计划」查看和删除计划，相同计划重复提交时会沿用已有记录。

降雨提醒使用所选时段的逐小时预报。单个小时的降水概率达到 50% 或预报降水量达到 0.5 mm 时会标记为有降雨信号。相邻的高风险时刻合并显示，缺失时刻保留间隔。高温和大风的提示阈值分别为 35 °C 和 35 km/h。可在 `web_app/static/weather-summary.mjs` 集中调整。

### 网页路线规划

从顶部「路线规划」进入。在深圳搜索并确认起点、终点，可添加途经点，以及为每段选择步行或公交。查询结果按路段显示距离和预计耗时，并可展开步行步骤或公交详情。公交站点、票价等字段随高德实际返回展示。

登录后点击「预览行程草案」。后端根据当前站点和交通方式生成正式预览，页面逐段展示路线和数据缺口。点击「确认并保存行程」后，可在「我的计划」的「多地点行程」中展开各路段。路线几何通过 API 提供，网页目前展示文字路线。

### WorkBuddy / MCP

```powershell
.\.venv\Scripts\python.exe weather_mcp.py
```

该命令使用 stdio transport，启动后会等待 MCP 客户端调用；它不是网页服务。

## API 摘要

- `GET /api/health`
- `GET /api/capabilities`：按实际 Service 配置返回六个模块的状态。
- `POST /api/location/search`
- `POST /api/weather`
- `POST /api/nearby`：由原 MCP 工具查询高德周边 POI，正常无结果返回空列表。
- `POST /api/auth/register` / `POST /api/auth/login`
- `POST /api/auth/logout` 撤销本次使用的服务端会话，支持 Cookie 和 Bearer。
- `GET|POST /api/plans`
- `DELETE /api/plans/{plan_id}`：仅允许删除自己的计划。未登录返回 401，删除他人的计划返回 403，记录不存在返回 404。

网页的「我的计划」继续使用单目的地计划接口。多地点计划通过 `/api/v3/trips` 和 `/api/v3/plan-proposals` 操作，请求与响应示例见 [V3 行程引擎](docs/CAMPUSGO_V3_PHASE1.md)。

天气查询仅在用户确认候选后发起；高德 10045 等业务失败会如实返回，不会被包装成“无地点结果”。

统一接口与原始地点/天气接口并行。新接口及调用示例见 [API 契约](docs/API_CONTRACTS.md)，实现接入见 [模块集成](docs/MODULE_INTEGRATION.md)，六位成员的文件和验收要求见 [团队交付清单](docs/TEAM_DELIVERABLES.md)。

## 测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m unittest -v tests.test_nearby review_pr1_checks
node --test tests/weather-summary.test.mjs
```

可选的浏览器流程测试需要 Microsoft Edge 和 Python Playwright。测试使用临时 SQLite 和模拟上游，周边搜索经过实际 Web API、Service 与工具适配链。

```powershell
.\.venv\Scripts\python.exe -m pip install playwright
.\.venv\Scripts\python.exe -m tests.browser_trip_flow
```

## 部署说明

当前版本适合本地演示。部署公网前应设置服务器环境变量、持久化数据库并配置 HTTPS。未来若加入高德 JS 地图，可单独配置其凭据。真实 Key 仅在服务运行环境中设置。
