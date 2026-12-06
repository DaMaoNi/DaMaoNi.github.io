#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取 B 站博主的视频，生成按博主分组、时间从新到旧的 HTML 页面。

用法：
    python fetch_bilibili_videos.py
    python fetch_bilibili_videos.py --max-per-up 50 --output my_videos.html

完全匿名运行：不需要登录、不需要 B 站账号、不需要手动填写 Cookie。
重试策略：空间投稿接口 5 次、搜索接口 4 次，退避间隔逐步加大到 60 秒；
全部失败时使用上一次成功抓取的本地缓存兜底，保证每位博主至少有一份数据。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import random
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

try:
    from curl_cffi import requests as http  # type: ignore
    HAS_CURL = True
except ImportError:  # pragma: no cover - 环境兜底
    import requests as http  # type: ignore

    HAS_CURL = False


# ---------------------------------------------------------------------------
# 配置：需要展示的 B 站博主
# ---------------------------------------------------------------------------
CREATORS = [
    {"name": "蜀犬吠日SCFR", "mid": 3546587185809557},
    {"name": "瓦努阿图josh", "mid": 1135339261},
    {"name": "Yooupi食途", "mid": 452412746},
    {"name": "OK哥环球探海记", "mid": 1497330079},
    {"name": "Linksphotograph", "mid": 3816626},
    {"name": "小Lin说", "mid": 520819684},
]

# 每位博主默认展示的视频数，其余通过“展开全部”按钮显示
PREVIEW_COUNT = 4

# B 站匿名接口风控较严：加大重试次数与退避间隔
SPACE_RETRIES = 5
SEARCH_RETRIES = 4
SPACE_BACKOFF = [5, 10, 20, 40, 60]
SEARCH_BACKOFF = [8, 16, 32, 60]

# 统一使用北京时间（UTC+8）：GitHub Actions 运行器默认是 UTC，本地机器可能是其他时区
CN_TZ = dt.timezone(dt.timedelta(hours=8))

API = "https://api.bilibili.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
MIXIN_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43,
    5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16,
    24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59,
    6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]
BAD_CHARS = "!'()*"


def log(msg: str) -> None:
    print(f"[视频抓取] {msg}", flush=True)


def new_session():
    """构造带浏览器指纹的匿名会话，只预热匿名设备标识，不涉及登录。"""
    if HAS_CURL:
        s = http.Session(impersonate="chrome")
    else:
        s = http.Session()
    s.headers.update(
        {
            "User-Agent": UA,
            "Referer": "https://www.bilibili.com/",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Origin": "https://www.bilibili.com",
        }
    )
    try:
        s.get("https://www.bilibili.com/", timeout=15)
    except Exception:
        pass
    return s


def get_wbi_keys(session) -> tuple[str, str]:
    """从 nav 接口获取动态密钥并计算 mixin key。"""
    r = session.get(f"{API}/x/web-interface/nav", timeout=15)
    r.raise_for_status()
    wbi = r.json()["data"]["wbi_img"]
    img_key = wbi["img_url"].rsplit("/", 1)[-1].split(".")[0]
    sub_key = wbi["sub_url"].rsplit("/", 1)[-1].split(".")[0]
    raw = img_key + sub_key
    return "".join(raw[i] for i in MIXIN_TAB)[:32], img_key, sub_key


def sign_wbi(params: dict[str, Any], mixin_key: str) -> dict[str, Any]:
    p = dict(params)
    p["wts"] = int(time.time())
    p = {
        k: "".join(ch for ch in str(v) if ch not in BAD_CHARS)
        for k, v in sorted(p.items())
    }
    query = urllib.parse.urlencode(p)
    p["w_rid"] = hashlib.md5((query + mixin_key).encode()).hexdigest()
    return p


def request_json(session, url: str, params: dict[str, Any] | None = None):
    r = session.get(url, params=params, timeout=20)
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    try:
        data = r.json()
    except Exception:
        return None, "非 JSON 响应"
    code = data.get("code")
    if code == 0:
        return data.get("data"), None
    return None, f"code {code}: {data.get('message', '')}"


def fetch_via_space(session, mid: int, max_count: int, mixin_key: str):
    """主路径：WBI 签名的空间投稿接口。"""
    videos = []
    page = 1
    while len(videos) < max_count:
        params = sign_wbi(
            {
                "mid": mid,
                "ps": min(50, max_count - len(videos) + 5),
                "pn": page,
                "index": 1,
                "order": "pubdate",
                "platform": "web",
                "web_location": 1550101,
            },
            mixin_key,
        )
        data, err = request_json(session, f"{API}/x/space/wbi/arc/search", params)
        if err:
            return videos, err
        vlist = (data.get("list") or {}).get("vlist") or []
        if not vlist:
            break
        for v in vlist:
            videos.append(
                {
                    "bvid": v.get("bvid"),
                    "title": v.get("title", ""),
                    "cover": normalize_url(v.get("pic")),
                    "created": int(v.get("created") or 0),
                    "duration": v.get("length", ""),
                    "play": int(v.get("play") or 0),
                    "description": v.get("description", ""),
                }
            )
        total = (data.get("page") or {}).get("count", 0)
        if len(videos) >= total:
            break
        page += 1
        time.sleep(random.uniform(1.0, 2.0))
    return videos, None


def strip_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "").replace("&amp;", "&")


def normalize_url(url: str | None) -> str:
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    return url


def fetch_via_search(session, name: str, max_count: int, max_pages: int):
    """降级路径：旧版视频搜索，按作者精确匹配（风控较宽松）。"""
    found: dict[str, dict[str, Any]] = {}
    for page in range(1, max_pages + 1):
        if len(found) >= max_count:
            break
        data, err = request_json(
            session,
            f"{API}/x/web-interface/search/type",
            {
                "search_type": "video",
                "keyword": name,
                "order": "pubdate",
                "page": page,
            },
        )
        if err:
            if page == 1:
                return [], err
            break
        results = (data or {}).get("result") or []
        for v in results:
            if strip_tags(v.get("author", "")) != name:
                continue
            bvid = v.get("bvid")
            if not bvid or bvid in found:
                continue
            found[bvid] = {
                "bvid": bvid,
                "title": strip_tags(v.get("title", "")),
                "cover": normalize_url(v.get("pic")),
                "created": int(v.get("pubdate") or 0),
                "duration": v.get("duration", ""),
                "play": int(v.get("play") or 0),
                "description": strip_tags(v.get("description", "")),
            }
        pages = (data or {}).get("numPages", 1)
        if page >= pages:
            break
        time.sleep(random.uniform(2.0, 3.5))
    return list(found.values()), None


def merge_videos(*groups: list[dict[str, Any]], max_count: int) -> list[dict[str, Any]]:
    """按 BV 号去重合并多来源视频，保留最新 max_count 条。"""
    merged: dict[str, dict[str, Any]] = {}
    for group in groups:
        for v in group or []:
            bvid = v.get("bvid")
            if bvid:
                merged[bvid] = v
    result = sorted(
        merged.values(),
        key=lambda v: (v.get("created") or 0, v.get("bvid") or ""),
        reverse=True,
    )
    return result[:max_count]


def collect_creator(
    session,
    creator: dict[str, Any],
    max_count: int,
    max_pages: int,
    cached_videos: list[dict[str, Any]] | None = None,
):
    """抓取单个博主；多来源合并去重，网络失败时用缓存兜底。"""
    name, mid = creator["name"], creator["mid"]
    log(f"正在获取 {name} 的视频 ...")

    space_videos: list[dict[str, Any]] = []

    # 主接口：多次重试，每次重建匿名会话（刷新 buvid）与 WBI 密钥。
    for attempt in range(1, SPACE_RETRIES + 1):
        try:
            mixin, _, _ = get_wbi_keys(session)
            videos, err = fetch_via_space(session, mid, max_count, mixin)
            if not err and videos:
                log(f"  {name}：空间接口成功，{len(videos)} 个视频")
                space_videos = videos
                break
            log(f"  {name}：第 {attempt}/{SPACE_RETRIES} 次空间接口受限（{err or '返回空列表'}）")
        except Exception as exc:
            log(f"  {name}：第 {attempt}/{SPACE_RETRIES} 次空间接口异常（{exc}）")
        session = new_session()
        if attempt < SPACE_RETRIES:
            wait = SPACE_BACKOFF[min(attempt - 1, len(SPACE_BACKOFF) - 1)]
            time.sleep(wait + random.uniform(0, 3))

    # 投稿接口已拿满则无需再查搜索；不足或被风控时用搜索补充。
    if len(space_videos) >= max_count:
        return merge_videos(space_videos, cached_videos or [], max_count=max_count), "空间投稿接口"

    search_videos: list[dict[str, Any]] = []
    for attempt in range(1, SEARCH_RETRIES + 1):
        try:
            videos, err = fetch_via_search(session, name, max_count, max_pages)
            if not err and videos:
                log(f"  {name}：搜索接口成功，{len(videos)} 个视频")
                search_videos = videos
                break
            log(f"  {name}：第 {attempt}/{SEARCH_RETRIES} 次搜索接口受限（{err or '返回空列表'}）")
        except Exception as exc:
            log(f"  {name}：第 {attempt}/{SEARCH_RETRIES} 次搜索接口异常（{exc}）")
        session = new_session()
        if attempt < SEARCH_RETRIES:
            wait = SEARCH_BACKOFF[min(attempt - 1, len(SEARCH_BACKOFF) - 1)]
            time.sleep(wait + random.uniform(0, 4))

    merged = merge_videos(
        space_videos, search_videos, cached_videos or [], max_count=max_count
    )
    if merged:
        if space_videos and search_videos:
            source = "空间投稿接口 + 搜索补充"
        elif space_videos:
            source = "空间投稿接口"
        elif search_videos:
            source = "视频搜索接口（降级）"
        else:
            source = "本地缓存兜底"
        log(f"  {name}：合并后 {len(merged)} 个视频（{source}）")
        return merged, source
    return [], "抓取失败"


def fmt_count(n: int) -> str:
    if n >= 10000:
        return f"{n / 10000:.1f}万"
    return str(n)


def fmt_date(ts: int) -> str:
    if not ts:
        return ""
    return dt.datetime.fromtimestamp(ts, CN_TZ).strftime("%Y-%m-%d")


def esc(text: str) -> str:
    return html.escape(str(text), quote=True)


CSS = """
:root{--bg:#f5f7fb;--card:#fff;--ink:#1c2434;--muted:#7b879c;--line:#e8edf5;
--accent:#fb7299;--accent2:#7c6cff;--shadow:0 8px 28px rgba(31,45,79,.08)}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.hero{background:linear-gradient(120deg,#1d2440 0%,#3b2b5e 55%,#7c3a63 100%);
color:#fff;padding:46px 24px 84px;position:relative;overflow:hidden}
.hero:after{content:"";position:absolute;width:420px;height:420px;border-radius:50%;
background:rgba(255,255,255,.07);right:-90px;top:-170px}
.hero-inner{max-width:1180px;margin:0 auto;position:relative;z-index:1}
.eyebrow{display:inline-block;font-size:11px;letter-spacing:2px;text-transform:uppercase;
opacity:.8;margin-bottom:14px;padding:5px 11px;border:1px solid rgba(255,255,255,.32);border-radius:20px}
h1{margin:0 0 12px;font-size:34px;letter-spacing:1px}
.lead{max-width:720px;opacity:.86;font-size:14px;line-height:1.8;margin:0}
.stats{display:flex;gap:12px;flex-wrap:wrap;margin-top:22px}
.stat{background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.18);
border-radius:12px;padding:10px 16px;font-size:13px}
.stat b{font-size:19px;margin-right:5px}
.wrap{max-width:1180px;margin:-52px auto 60px;padding:0 24px;position:relative;z-index:2}
.nav{display:flex;gap:8px;flex-wrap:wrap;background:var(--card);border-radius:16px;
padding:12px;box-shadow:var(--shadow);margin-bottom:26px}
.nav a{text-decoration:none;color:var(--ink);font-size:13px;padding:8px 14px;
border-radius:9px;background:#f5f7fb;transition:.2s}
.nav a:hover{background:var(--accent);color:#fff}
.nav-label{font-size:12px;color:var(--muted);padding:0 8px 0 4px;align-self:center;white-space:nowrap}
.section{background:var(--card);border-radius:18px;box-shadow:var(--shadow);
padding:24px;margin-bottom:22px}
.sec-head{display:flex;align-items:center;gap:14px;flex-wrap:wrap;
padding-bottom:18px;border-bottom:1px solid var(--line);margin-bottom:20px}
.avatar{width:50px;height:50px;border-radius:15px;display:grid;place-items:center;
color:#fff;font-size:19px;font-weight:700;flex:none}
.sec-title{font-size:20px;margin:0;font-weight:700}
.sec-meta{color:var(--muted);font-size:12px;margin-top:4px}
.home-link{margin-left:auto;text-decoration:none;font-size:12px;color:var(--accent);
background:#fff0f5;padding:7px 12px;border-radius:9px;white-space:nowrap;transition:.2s}
.home-link:hover{background:var(--accent);color:#fff}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(238px,1fr));gap:18px}
.grid.collapsed .card.extra{display:none}
.expand-wrap{text-align:center;margin-top:18px}
.expand-btn{cursor:pointer;border:1px solid var(--line);background:#fff;color:var(--ink);
font-size:13px;padding:9px 20px;border-radius:20px;transition:.2s}
.expand-btn:hover{background:var(--accent);border-color:var(--accent);color:#fff}
.card{border:1px solid var(--line);border-radius:13px;overflow:hidden;background:#fff;
transition:transform .22s,box-shadow .22s;text-decoration:none;color:inherit;display:block}
.card:hover{transform:translateY(-4px);box-shadow:0 12px 26px rgba(31,45,79,.14)}
.cover{position:relative;aspect-ratio:16/9;background:#e9edf5;overflow:hidden}
.cover img{width:100%;height:100%;object-fit:cover;display:block}
.duration{position:absolute;right:8px;bottom:8px;background:rgba(0,0,0,.72);
color:#fff;font-size:11px;padding:3px 6px;border-radius:5px}
.body{padding:12px 13px 14px}
.title{font-size:14px;line-height:1.5;font-weight:600;height:42px;overflow:hidden;
display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.meta{display:flex;justify-content:space-between;color:var(--muted);font-size:12px;margin-top:10px}
.empty{color:var(--muted);font-size:14px;padding:20px 0}
.foot{text-align:center;color:var(--muted);font-size:12px;padding:10px 0 34px}
.top{position:fixed;right:22px;bottom:22px;width:42px;height:42px;border-radius:50%;
background:var(--accent);color:#fff;display:grid;place-items:center;text-decoration:none;
box-shadow:0 6px 18px rgba(251,114,153,.4);font-size:19px}
@media(max-width:640px){.hero{padding:32px 18px 78px}h1{font-size:23px}
.wrap{padding:0 14px}.section{padding:16px}.grid{grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:12px}}
"""

JS = """
document.querySelectorAll('.expand-btn').forEach(function (btn) {
  btn.addEventListener('click', function () {
    var grid = document.getElementById(btn.dataset.target);
    var collapsed = grid.classList.toggle('collapsed');
    btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    btn.querySelector('.label').textContent = collapsed
      ? ('展开全部 ' + btn.dataset.count + ' 个视频 ↓')
      : '收起 ↑';
  });
});
"""


def render_html(sections: list[dict[str, Any]], total: int, generated: str) -> str:
    # 按各博主最新一条视频的发布时间倒序展示，最近有更新的排在前面
    ordered = sorted(
        sections,
        key=lambda s: max((int(v.get("created") or 0) for v in s["videos"]), default=0),
        reverse=True,
    )
    nav = "".join(
        f'<a href="#up-{i}">{esc(s["name"])} · {len(s["videos"])}</a>'
        for i, s in enumerate(ordered, 1)
    )
    stamps = [
        int(v.get("created") or 0)
        for s in sections
        for v in s["videos"]
        if int(v.get("created") or 0) > 0
    ]
    span = (
        f"{fmt_date(min(stamps))} — {fmt_date(max(stamps))}" if stamps else "暂无数据"
    )
    parts = []
    for i, s in enumerate(ordered, 1):
        videos = sorted(
            s["videos"], key=lambda v: (v.get("created") or 0, v.get("bvid") or ""), reverse=True
        )
        latest = max((int(v.get("created") or 0) for v in videos), default=0)
        cards = []
        for idx, v in enumerate(videos):
            cover = esc(v.get("cover") or "")
            cover_html = (
                f'<img src="{cover}" alt="" loading="lazy" referrerpolicy="no-referrer">'
                if cover
                else ""
            )
            card_class = "card extra" if idx >= PREVIEW_COUNT else "card"
            cards.append(
                f'<a class="{card_class}" href="https://www.bilibili.com/video/'
                f'{esc(v["bvid"])}" target="_blank" rel="noopener">'
                f'<div class="cover">{cover_html}<span class="duration">{esc(v.get("duration") or "")}</span></div>'
                f'<div class="body"><div class="title">{esc(v.get("title") or "")}</div>'
                f'<div class="meta"><span>{esc(fmt_date(v.get("created") or 0))}</span>'
                f'<span>▶ {esc(fmt_count(v.get("play") or 0))}</span></div></div></a>'
            )
        hidden = max(0, len(videos) - PREVIEW_COUNT)
        if cards:
            grid = f'<div class="grid collapsed" id="grid-{i}">' + "".join(cards) + "</div>"
            if hidden:
                grid += (
                    f'<div class="expand-wrap"><button class="expand-btn" type="button" '
                    f'data-target="grid-{i}" data-count="{hidden}" aria-expanded="false" '
                    f'aria-controls="grid-{i}"><span class="label">展开全部 {hidden} 个视频 ↓</span></button></div>'
                )
        else:
            grid = '<div class="empty">暂无可展示的投稿</div>'
        hue = (i * 67) % 360
        parts.append(
            f'<section class="section" id="up-{i}">'
            f'<div class="sec-head"><div class="avatar" style="background:linear-gradient(135deg,hsl({hue} 75% 58%),hsl({(hue + 42) % 360} 72% 46%))">'
            f'{esc(s["name"][0].upper())}</div><div><h2 class="sec-title">{esc(s["name"])}</h2>'
            f'<div class="sec-meta">共 {len(videos)} 条投稿 · 默认展示 {min(PREVIEW_COUNT, len(videos))} 条 · 最新发布于 {esc(fmt_date(latest))} · 由新到旧</div></div>'
            f'<a class="home-link" href="https://space.bilibili.com/{esc(s["mid"])}" target="_blank" rel="noopener">访问主页 ↗</a></div>{grid}</section>'
        )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>创作者视频精选 · 博主最新投稿</title>
<style>{CSS}</style>
</head>
<body>
<header class="hero"><div class="hero-inner">
<div class="eyebrow">BILIBILI · VIDEO DIGEST</div>
<h1>创作者视频精选</h1>
<p class="lead">有人走向极地与深海，有人守着人间烟火；也有人把时代的风浪，讲成一段清醒的旁白。<br>这里收着多位创作者的近期投稿——愿每一次点开，都是一段新的远行。</p>
<div class="stats"><div class="stat"><b>{total}</b>条视频</div>
<div class="stat"><b>{len(sections)}</b>位创作者</div>
<div class="stat">覆盖 {esc(span)}</div>
<div class="stat">更新于 {esc(generated)}（北京时间）</div></div>
</div></header>
<main class="wrap"><nav class="nav"><span class="nav-label">快速跳转</span>{nav}</nav>{''.join(parts)}</main>
<div class="foot">数据来源：哔哩哔哩公开页面 · 视频版权归原作者所有</div>
<a class="top" href="#" title="返回顶部">↑</a>
<script>{JS}</script>
</body>
</html>"""


def main() -> int:
    ap = argparse.ArgumentParser(description="抓取B站博主的视频并生成HTML")
    ap.add_argument("--output", default="bilibili_videos.html", help="输出 HTML 路径")
    ap.add_argument("--max-per-up", type=int, default=30, help="每位博主最多展示的视频数（默认30）")
    ap.add_argument("--search-pages", type=int, default=8, help="降级搜索时最多查询页数（默认8）")
    ap.add_argument("--cache", default="", help="抓取数据缓存 JSON 路径（默认输出 HTML 同目录的 videos_data.json）")
    ap.add_argument("--from-cache", action="store_true", help="不联网，直接用缓存 JSON 重新渲染 HTML")
    ap.add_argument("--trigger-file", default="", help="可选：触发标记文件，存在则执行一次并删除标记")
    args = ap.parse_args()

    if args.trigger_file:
        trigger = Path(args.trigger_file).expanduser().resolve()
        if trigger.exists():
            log(f"检测到触发条件：{trigger}，执行一次更新")
            try:
                trigger.unlink()
            except OSError as exc:
                log(f"触发标记删除失败：{exc}")

    output = Path(args.output).expanduser().resolve()
    cache_path = (
        Path(args.cache).expanduser().resolve()
        if args.cache
        else output.parent / "videos_data.json"
    )

    if args.from_cache and cache_path.exists():
        sections = json.loads(cache_path.read_text(encoding="utf-8"))
        log(f"已从缓存读取 {len(sections)} 位博主的数据：{cache_path}")
    else:
        cached_map: dict[int, list[dict[str, Any]]] = {}
        if cache_path.exists():
            try:
                cached_map = {
                    int(s["mid"]): s.get("videos", [])
                    for s in json.loads(cache_path.read_text(encoding="utf-8"))
                }
            except Exception as exc:
                log(f"读取旧缓存失败，将不使用兜底：{exc}")

        session = new_session()
        sections = []
        for creator in CREATORS:
            videos, source = collect_creator(
                session,
                creator,
                args.max_per_up,
                args.search_pages,
                cached_map.get(int(creator["mid"])),
            )
            videos = videos[: args.max_per_up]
            videos.sort(key=lambda v: (v.get("created") or 0, v.get("bvid") or ""), reverse=True)
            sections.append({**creator, "videos": videos, "source": source})
            time.sleep(random.uniform(1.5, 2.5))
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(sections, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        log(f"抓取数据已缓存：{cache_path}")

    total = sum(len(s["videos"]) for s in sections)
    generated = dt.datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_html(sections, total, generated), encoding="utf-8")
    log(f"完成：{total} 个视频，HTML 已生成 -> {output}")
    if total == 0:
        log("提示：B站可能临时风控。请稍等几分钟后重新运行，脚本仍会匿名重试。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
