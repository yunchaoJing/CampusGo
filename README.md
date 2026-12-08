# CampusGo V2

面向深圳大学学生的校园智能出行 Web MVP。项目保留原有 WorkBuddy/MCP 入口，并新增独立 Web API 与网页入口；两者复用同一套地点搜索和天气查询工具。

## 已实现与边界

| 能力 | 状态 | 数据来源 |
| --- | --- | --- |
| 地点搜索、候选确认 | 已实现 | 高德 Web 服务（需要 `AMAP_KEY`） |
| 逐小时天气、缓存与限流处理 | 已实现 | Open-Meteo |
| Web 文字交互、地点/天气展示 | 已实现 | FastAPI 调用原 MCP 工具 |
| 语音转文字 | 已实现（浏览器支持时） | Web Speech API |
| 注册、登录、计划保存 | 已实现（本地开发） | SQLite |
| 地图、路线、周边搜索 | 待接入 | 不会伪造路线或地图数据 |
| WorkBuddy 专家 | 原有入口保留 | 运行 `weather_mcp.py` |

## 项目结构

```text
weather_mcp.py       # 原有 FastMCP 工具：search_location / get_weather
web_app/
  main.py            # FastAPI 路由与 Web API
  storage.py         # SQLite 用户、会话、计划持久化
  static/            # 响应式网页、语音输入与展示逻辑
.env.example         # 环境变量模板
```

## 本地运行

需要 Python 3.12。复制 `.env.example` 为 `.env`，并在终端设置真实高德 Key（不要提交 Key）：

```powershell
$env:AMAP_KEY="你的高德 Web 服务 Key"
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn web_app.main:app --reload --port 8000
```

打开 <http://127.0.0.1:8000>。SQLite 数据库会在本地创建为 `campusgo.db`，已被 Git 忽略。

### WorkBuddy / MCP

```powershell
.\.venv\Scripts\python.exe weather_mcp.py
```

该命令使用 stdio transport，启动后会等待 MCP 客户端调用；它不是网页服务。

## API 摘要

- `GET /api/health`
- `POST /api/location/search`
- `POST /api/weather`
- `POST /api/auth/register` / `POST /api/auth/login`
- `GET|POST /api/plans`

天气查询仅在用户确认候选后发起；高德 10045 等业务失败会如实返回，不会被包装成“无地点结果”。

## 测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## 部署说明

当前版本适合本地演示。部署公网前需要：设置服务器环境变量、使用持久化数据库、配置 HTTPS、提供独立的前端高德 JS Key，并接入真实路线/周边工具。切勿把密钥置于前端或 GitHub。

## 独立路线 MCP

以 `python server.py` 启动。支持步行和公交的两点查询，坐标输入使用高德 GCJ-02，公交另需提供起点城市。当前未接入 CampusGo Web。运行时通过环境变量 `AMAP_KEY` 配置 Web 服务 Key。 [高德开放平台「我的应用」](https://console.amap.com/dev/key/app)

用 `python -m unittest discover -s tests -p test_route_mcp.py` 执行模拟上游测试。根目录的 `test_route.py` 是手动联调脚本，会请求实际高德服务。
