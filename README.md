\# CampusGo 路线规划模块



基于高德地图 Web 服务 API 封装的 MCP 工具，为 CampusGo 提供步行与公交路线规划能力。



\## 功能



| 出行方式 | 高德接口 | 说明 |

|---|---|---|

| `walking` | `/v3/direction/walking` | 步行路线，返回距离、耗时、分步导航 |

| `transit` | `/v3/direction/transit/integrated` | 公交/地铁方案，必填 `city`，跨城需加 `cityd` |



坐标格式统一为 \*\*「经度,纬度」\*\*，各保留 6 位小数。顺序写反是最常见的调用错误。



\## 环境要求



\- Windows 10/11 + PowerShell 5.1 及以上（macOS / Linux 亦可，命令见文末对照表）

\- Python 3.10+

\- 高德开放平台账号（已完成实名认证）



\## 安装



```powershell

cd C:\\Users\\10763\\campusgo\_route

python -m venv .venv

.\\.venv\\Scripts\\Activate.ps1

python -m pip install -r requirements.txt

```



`requirements.txt`：



```

mcp<2

requests

```



必须用 `python -m pip`，不要直接用 `pip`：虚拟环境里的 `pip.exe` 硬编码了创建时的绝对路径，项目路径含中文时会报 `Fatal error in launcher`。



激活脚本被拦截时（报 `PSSecurityException`），当前窗口执行一次：



```powershell

Set-ExecutionPolicy -ExecutionPolicy Bypass -Scope Process

```



\## 配置



\### 申请 Key



1\. 登录 https://lbs.amap.com/ 完成实名认证

2\. 控制台 → 应用管理 → 我的应用 → 创建新应用

3\. 该应用下 → 添加 Key → \*\*服务平台必须选「Web服务」\*\*



选错平台（如选成 Web端 JS API）会持续报 `infocode=10001`，改代码无法解决。



\### 注入环境变量



```powershell

$env:AMAP\_KEY="你的真实高德Web服务Key"

python -c "import os; print('KEY set:', bool(os.environ.get('AMAP\_KEY')))"

```



输出 `KEY set: True` 才继续。`$env:` 仅对当前窗口有效，新开终端需重设。



\## 启动



\### 独立测试



```powershell

python test\_route.py --city 深圳

```



脚本内置 5 组用例，后 3 组\*\*预期抛异常\*\*，是容错逻辑生效的证明，不是故障：



| 用例 | 预期结果 |

|---|---|

| 步行正常 | `success: true`，含 `distance\_m` / `duration\_s` / `steps` |

| 公交正常 | `success: true`，`distance\_m` 为 `null`（高德公交不返回总距离） |

| 纬度传 200 | `INVALID\_COORDINATE` |

| mode 传 cycling | `UNSUPPORTED\_MODE` |

| 坐标 (0,0) | `NO\_ROUTE` |



\### 作为 MCP 工具启动



```powershell

python server.py

```



本模块通过 \*\*stdio\*\* 与客户端通信，不监听端口，由 MCP 客户端拉起进程。手动执行会停在等待 stdin 的状态，属正常现象，不要据此判断启动失败。



客户端配置：



```json

{

&#x20; "mcpServers": {

&#x20;   "campusgo-route": {

&#x20;     "command": "C:\\\\Users\\\\10763\\\\campusgo\_route\\\\.venv\\\\Scripts\\\\python.exe",

&#x20;     "args": \["C:\\\\Users\\\\10763\\\\campusgo\_route\\\\server.py"],

&#x20;     "env": { "AMAP\_KEY": "你的真实高德Web服务Key" }

&#x20;   }

&#x20; }

}

```



`command` 必须指向虚拟环境内的 `python.exe`，全局解释器看不到 `mcp` 和 `requests`。JSON 中反斜杠需双写。



\## 工具接口



\### `get\_route`



\*\*入参\*\*



| 参数 | 类型 | 必填 | 说明 |

|---|---|---|---|

| `origin\_lng` | float | 是 | 起点经度，-180\~180 |

| `origin\_lat` | float | 是 | 起点纬度，-90\~90 |

| `dest\_lng` | float | 是 | 终点经度 |

| `dest\_lat` | float | 是 | 终点纬度 |

| `mode` | str | 是 | `walking` 或 `transit` |

| `city` | str | 公交必填 | 城市名，如 `深圳` |

| `cityd` | str | 跨城时填 | 目的城市名 |



\*\*返回示例（示例数据，非真实输出）\*\*



```json

{

&#x20; "success": true,

&#x20; "mode": "walking",

&#x20; "origin": "113.936696,22.532742",

&#x20; "destination": "113.953110,22.504090",

&#x20; "distance\_m": 2193,

&#x20; "duration\_s": 1754,

&#x20; "steps": \[

&#x20;   { "instruction": "向南步行16米左转", "distance\_m": 16, "duration\_s": 12 }

&#x20; ],

&#x20; "step\_count": 8,

&#x20; "raw\_route\_count": 1

}

```



公交返回结构不同：含 `segments`，每段为 `walking` 或 `buslines`，`distance\_m` 固定为 `null`。



\*\*错误码\*\*



| code | 含义 |

|---|---|

| `INVALID\_COORDINATE` | 经纬度越界或非数值 |

| `UNSUPPORTED\_MODE` | mode 不在白名单 |

| `MISSING\_API\_KEY` | 未配置 `AMAP\_KEY` |

| `NO\_ROUTE` | 高德返回 `infocode` 20800\~20803 |

| `AMAP\_API\_ERROR` | 其他业务失败，附带 `infocode` |

| `HTTP\_CONNECTION\_ERROR` | 网络不通 |

| `JSON\_PARSE\_ERROR` | 返回非 JSON，多为代理拦截 |



> 注意：高德业务失败也在 HTTP 200 内返回，必须解析 `status` / `infocode`，不能只看状态码。



\## 目录结构



```

campusgo\_route/

├── route\_planner.py    # 纯函数 plan\_route，不依赖 MCP

├── server.py           # MCP 工具 get\_route 注册与 stdio 启动

├── test\_route.py       # 独立测试脚本

├── requirements.txt

└── README.md

```



\## 常见问题



| 现象 | 原因 | 处理 |

|---|---|---|

| `INVALID\_USER\_KEY` (10001) | Key 无效或平台类型错 | 确认 Key 启用、平台为「Web服务」 |

| `infocode=20001` | 缺必填参数 | 公交补 `city` |

| `ModuleNotFoundError: mcp` | 依赖装到全局而非虚拟环境 | 激活后重跑 `python -m pip install` |

| `Fatal error in launcher` | 路径含中文 | 改用 `python -m pip`，或将项目移至纯英文路径 |

| `PSSecurityException` | 执行策略拦截 | `Set-ExecutionPolicy Bypass -Scope Process` |



\## 交接说明



\- 本模块已完成真实路线测试与异常校验测试，API 鉴权正常

\- 下游模块可直接调用 `route\_planner.plan\_route` 纯函数，无需经过 MCP 层

\- 环境变量 `AMAP\_KEY` 由部署方自行注入，\*\*不随代码提交\*\*

\- 公交方案无可靠总距离，`distance\_m` 返回 `null`，请勿依赖该字段做距离判断



\## 跨平台命令对照



| 步骤 | PowerShell | bash |

|---|---|---|

| 激活虚拟环境 | `.\\.venv\\Scripts\\Activate.ps1` | `source .venv/bin/activate` |

| 设环境变量 | `$env:AMAP\_KEY="..."` | `export AMAP\_KEY=...` |

| 校验变量 | `$env:AMAP\_KEY` | `echo $AMAP\_KEY` |

