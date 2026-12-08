"""直接打真实高德接口验证。用法：
    python test_route.py                # 步行 + 公交 + 异常用例
    python test_route.py --city 上海      # 显式传城市，公交更稳
"""
import argparse, json, sys
from route_planner import RouteError, plan_route

# 上海人民广场 -> 外滩（约1km，步行与公交都应有结果）
O_LAT, O_LON = 22.532742, 113.936696
D_LAT, D_LON = 22.50409, 113.95311


def show(title, fn):
    print("\n" + "=" * 58)
    print(title)
    try:
        r = fn()
    except RouteError as e:
        print(f"[RouteError] code={e.code} | {e.message}")
        if e.detail:
            print("  detail:", e.detail)
        return
    print(json.dumps(r, ensure_ascii=False, indent=2)[:1800])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", default=None, help="公交起点城市，如 上海 或 021")
    ap.add_argument("--cityd", default=None, help="跨城公交终点城市")
    a = ap.parse_args()

    print("Python", sys.version.split()[0])
    show("① 步行（正常）",
         lambda: plan_route(O_LAT, O_LON, D_LAT, D_LON, mode="walking"))
    show("② 公交（正常）",
         lambda: plan_route(O_LAT, O_LON, D_LAT, D_LON, mode="transit", city=a.city))
    show("③ 坐标非法：纬度200",
         lambda: plan_route(200, O_LON, D_LAT, D_LON, mode="walking"))
    show("④ 出行方式不支持：cycling",
         lambda: plan_route(O_LAT, O_LON, D_LAT, D_LON, mode="cycling"))
    show("⑤ 无路线：起终点在海上(0,0)",
         lambda: plan_route(0.0, 0.0, 0.01, 0.01, mode="walking"))


if __name__ == "__main__":
    main()