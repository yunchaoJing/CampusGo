"""CampusGo 路线规划 MCP 服务。启动：python server.py"""
from typing import Optional

from mcp.server.fastmcp import FastMCP

from route_planner import SUPPORTED_MODES, RouteError, plan_route

mcp = FastMCP("CampusGo Route")


@mcp.tool()
def get_route(
    origin_latitude: float,
    origin_longitude: float,
    destination_latitude: float,
    destination_longitude: float,
    mode: str = "walking",
    city: Optional[str] = None,
    cityd: Optional[str] = None,
) -> dict:
    """查询两点间步行或公共交通路线。

    入参：起终点经纬度（十进制度）；mode 取 walking / transit；
    city 为起点城市（公交必填，城市名或citycode）；cityd 为终点城市（跨城公交必填）。
    出参：统一字典，success=True 时含 distance_m / duration_s / steps 或 segments；
    success=False 时含 error_code / error。距离单位米，耗时单位秒。
    """
    try:
        return plan_route(
            origin_latitude=origin_latitude,
            origin_longitude=origin_longitude,
            destination_latitude=destination_latitude,
            destination_longitude=destination_longitude,
            mode=mode,
            city=city,
            cityd=cityd,
        )
    except RouteError as exc:
        return exc.to_dict()                     # 可预期错误→稳定字典
    except Exception as exc:                     # 兜底，避免断连
        return {
            "success": False,
            "error_code": "INTERNAL_ERROR",
            "error": f"{type(exc).__name__}: {exc}",
        }


if __name__ == "__main__":
    mcp.run(transport="stdio")