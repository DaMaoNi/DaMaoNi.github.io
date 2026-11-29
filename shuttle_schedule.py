#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
华为班线：调用公开查询接口，生成按终点步行距离升序的 HTML 表格。

- 数据源：https://wx.dudubashi.com/index.php/huawei/line/search_line_by_location
- 表格按「终点步行距离」从低到高排序
- 当天（默认今天，可用 --date 指定）所在列高亮；当天实际运营的班次整行高亮
- 输出固定为脚本目录下的 output/bus.html，覆盖更新；供调度系统每天无参数调用

用法：
    python3 shuttle_schedule.py                              # 每天调度用这条
    python3 shuttle_schedule.py --date 2026-11-30 --days 7   # 调试指定日期，输出仍是 bus.html
"""

import argparse
import datetime as dt
from zoneinfo import ZoneInfo
import html
import json
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://wx.dudubashi.com/index.php/huawei/line/search_line_by_location"

# 查询条件（来自截图：华为武汉研究所 ⇄ 健龙·尚谷杰座，企业 ID 43 = 华为）
BASE_PARAMS = {
    "enterprise_id": "43",
    "city_name": "武汉",
    "from_address": "华为武汉研究所",
    "to_address": "健龙·尚谷杰座",
    "startlocation": "",
    "endlocation": "",
    "startlocation_type": "",
    "endlocation_type": "",
    "page_size": "100",
    "sort_type": "1",
    "nav_type": "",
}

HEADERS = {
    "Origin": "https://wx.dudubashi.com",
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
}

KEEP_FIELDS = (
    "line_id", "line_code", "shift_name", "shuttle_type", "start_time",
    "start_site_time", "end_site_time", "end_station", "start_distance",
    "end_distance", "line_price", "run_date",
)


def fetch(day: dt.date, station_range: str, page: int) -> dict:
    params = dict(BASE_PARAMS)
    params.update({
        "date": day.isoformat(),
        "station_range": station_range,
        "page": str(page),
    })
    req = urllib.request.Request(
        API,
        data=urllib.parse.urlencode(params).encode("utf-8"),
        headers=HEADERS,
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def display_key(item: dict) -> tuple:
    """按用户实际看到的字段生成去重键。

    同一车次可能对应多条 line_id（站点 ID 不同但站名/距离完全一致），
    此时应视为同一个班次；到站时间不同的才是真实的不同班次。
    """
    return (
        str(item.get("line_code") or ""),
        str(item.get("start_time") or ""),
        str(item.get("end_site_time") or ""),
        str(item.get("end_station") or ""),
        str(item.get("end_distance") or ""),
        str(item.get("line_price") or ""),
    )


def collect(today: dt.date, days: int) -> tuple[list[dict], list[dt.date]]:
    """抓取未来 days 天的班次，按展示内容去重，并合并每天的运营状态。"""
    dates = [today + dt.timedelta(days=i) for i in range(days)]
    lines: dict[tuple, dict] = {}

    for day in dates:
        date_str = day.isoformat()
        for station_range in ("range1", "range2"):
            page = 1
            while True:
                res = fetch(day, station_range, page)
                if res.get("result") != "0000":
                    break
                data = res.get("data") or {}
                items = data.get("list") or []
                for item in items:
                    key = display_key(item)
                    if not key[0]:  # 无车次号，跳过
                        continue
                    if key not in lines:
                        lines[key] = {k: item.get(k, "") for k in KEEP_FIELDS}
                        lines[key]["flags"] = {}
                    # 多条同展示班次：任一条当天运营即视为运营（取并集）
                    flag = item.get("operate_flag", "")
                    if flag == "Y" or lines[key]["flags"].get(date_str) == "Y":
                        lines[key]["flags"][date_str] = "Y"
                    else:
                        lines[key]["flags"][date_str] = flag
                total_page = int(data.get("total_page") or 1)
                if page >= total_page or not items:
                    break
                page += 1

    result = list(lines.values())
    result.sort(key=lambda r: float(r.get("end_distance") or 0))
    return result, dates


def esc(value) -> str:
    return html.escape(str(value if value is not None else ""))


def distance(value) -> str:
    try:
        metres = float(value) * 1000
    except (TypeError, ValueError):
        return "-"
    return f"{metres:.0f}m" if metres < 1000 else f"{metres / 1000:.2f}km"


def distance_class(value) -> str:
    try:
        metres = float(value) * 1000
    except (TypeError, ValueError):
        return "far"
    if metres < 700:
        return "near"
    if metres < 1500:
        return "mid"
    return "far"


def price(value) -> str:
    try:
        return "免费" if float(value) == 0 else f"¥{float(value):.2f}"
    except (TypeError, ValueError):
        return esc(value)


WEEKDAY = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def render_html(lines: list[dict], dates: list[dt.date], today: dt.date, output: Path) -> None:
    today_str = today.isoformat()

    # 表头只保留必要字段:车次 / 发车 / 到站 / 下车站 / 终点步行 / 票价 / 一周日期
    head_cells = [f"<th>{x}</th>" for x in
                  ("车次", "发车", "到站", "下车站", "终点步行", "票价")]
    for day in dates:
        cls = ' class="today-col"' if day == today else ""
        label = "今天" if day == today else f"{day.month}/{day.day}"
        head_cells.append(
            f'<th{cls}>{label}<br><small>{WEEKDAY[day.weekday()]}</small></th>'
        )

    body_rows = []
    for row in lines:
        is_today_on = row["flags"].get(today_str) == "Y"
        row_cls = ' class="hit"' if is_today_on else ""
        status = ('<span class="st-on">运营</span>' if is_today_on
                  else '<span class="st-off">未运营</span>')
        cells = [
            f'<td class="code">{esc(row["line_code"])}（{status}）</td>',
            f"<td>{esc(row['start_time'])}</td>",
            f"<td>{esc(row['end_site_time'])}</td>",
            f"<td>{esc(row['end_station'])}</td>",
            f'<td class="dist {distance_class(row["end_distance"])}">{distance(row["end_distance"])}</td>',
            f"<td>{price(row['line_price'])}</td>",
        ]
        for day in dates:
            is_on = row["flags"].get(day.isoformat(), "") == "Y"
            if day == today:
                cls = "today-on" if is_on else "today-off"
            else:
                cls = "on" if is_on else "off"
            cells.append(f'<td class="{cls}">{"运营" if is_on else "—"}</td>')
        body_rows.append(f"<tr{row_cls}>{''.join(cells)}</tr>")

    # 页面只有一个表格,不输出标题/说明/图例
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>班次表</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;background:#fff;color:#1f2937;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;font-size:13px}}
.scroll{{overflow-x:auto;-webkit-overflow-scrolling:touch;border:1px solid #e5e7eb}}
table{{border-collapse:separate;border-spacing:0;width:max-content;min-width:100%}}
th,td{{border-right:1px solid #e5e7eb;border-bottom:1px solid #e5e7eb;padding:7px 9px;text-align:left;white-space:nowrap;background:#fff}}
th{{background:#f3f4f6;position:sticky;top:0;z-index:3}}
th small{{color:#9ca3af;font-weight:400}}
/* 车次列固定,横向滑动时仍能看到是哪趟车 */
th:first-child,td:first-child{{position:sticky;left:0;z-index:2}}
th:first-child{{z-index:4}}
td.code{{font-weight:700;color:#2563eb}}
td.dist{{font-weight:700;text-align:center}}
td.near{{color:#0b7a43;background:#e7f6ed}}
td.mid{{color:#a16207;background:#fef9c3}}
td.far{{color:#b91c1c;background:#fee2e2}}
td.on{{color:#0b7a43;text-align:center}}
td.off{{color:#c0c5ce;text-align:center}}
th.today-col{{background:#e8f0fe;color:#1a56db;box-shadow:inset 0 -2px 0 #1a56db}}
td.today-on{{background:#e8f0fe;color:#1a56db;font-weight:700;text-align:center}}
td.today-off{{background:#f8fafc;color:#94a3b8;text-align:center}}
tr.hit td{{background:#dbeafe}}
tr.hit td:first-child{{background:#dbeafe;color:#1a56db;font-weight:700}}
.st-on{{color:#0b7a43;font-weight:600}}
.st-off{{color:#9ca3af;font-weight:400}}
@media(max-width:600px){{
  body{{font-size:12px}}
  .scroll{{border:0}}
  th,td{{padding:6px 7px}}
}}
</style></head><body>
<div class="scroll">
<table>
<thead><tr>{''.join(head_cells)}</tr></thead>
<tbody>{''.join(body_rows)}</tbody>
</table>
</div>
</body></html>"""
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(doc, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="生成按终点步行距离排序的华为班线表格")
    # Actions 容器运行在 UTC，凌晨 1 点(北京)时 UTC 仍是前一天，必须显式按北京时间取当天
    beijing_today = dt.datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    parser.add_argument("--date", default=beijing_today,
                        help="视为“今天”的日期，格式 YYYY-MM-DD（默认北京时间当天）")
    parser.add_argument("--days", type=int, default=7, help="查询天数（默认 7）")
    parser.add_argument("-o", "--output", default="output/bus.html",
                        help="输出 HTML 路径")
    args = parser.parse_args()

    today = dt.date.fromisoformat(args.date)
    lines, dates = collect(today, args.days)
    output = Path(args.output)
    if not output.is_absolute():
        output = Path(__file__).resolve().parent / output
    render_html(lines, dates, today, output)
    print(f"已抓取 {len(lines)} 个班次，生成：{output}")


if __name__ == "__main__":
    main()
