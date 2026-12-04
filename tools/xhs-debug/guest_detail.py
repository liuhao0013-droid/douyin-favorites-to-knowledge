"""游客态笔记详情抓取（两段式第二段，零账号）。

背景(2026-12-03 主号被风控处罚后的架构改造, docs/xhs-collection-redesign.md 第十四节):
- 第一段(收藏/专辑列表 -> noteId+xsec_token): 登录态, 每会话仅 1-3 请求, 走 s3_batch.py
- 第二段(笔记详情): 本脚本, 独立游客 profile, 零账号零登录

实测验证(12-04, 3/3 通过):
- xsec_token 不绑登录会话: 一天前的 token 在全新无登录 profile 有效
- 三种 URL 形态(search_result/explore/discovery/item)均 302 收敛到 explore/{nid}
- 游客态可读完整 SSR(~750KB), 数据在 __INITIAL_STATE__.note.noteDetailMap.{nid}.note
- 陷阱: 游客态也会收到匿名 httpOnly web_session, 不能当登录标志
- 预热: 游客首访首页滚动几次即可获得完整 SSR(裸 curl 只有 36KB 剥离页)

用法:
  python guest_detail.py --pool pool.json --limit 3          # 从候选池抓 3 条
  python guest_detail.py --url "https://www.xiaohongshu.com/explore/{nid}?xsec_token=..." 
  python guest_detail.py --pool pool.json --profile ./guest-profile --out result.json

候选池格式(pool.json): JSON 数组, 每条 {id, url, title}, url 须带 xsec_token。
搜索结果 url 自带 token(红狐/okdata 返回的 url 字段), 因此竞品线可完全零账号。

节奏: 条间默认 20-40s 随机(uniform 均匀间隔本身是风控信号); 命中风控信号立即
中止并不重试。profile 目录持久化复用(预热过的游客身份, 省预热)。
"""
import argparse
import json
import random
import sys
import time
from datetime import datetime
from pathlib import Path

HOME_URL = "https://www.xiaohongshu.com/explore"

RISK_TEXT_MARKERS = ["当前环境异常", "验证码", "完成验证", "访问过于频繁"]
RISK_URL_MARKERS = ["verify", "captcha", "login"]

EXTRACT_JS = """
(nid) => {
    const state = window.__INITIAL_STATE__;
    if (!state || !state.note || !state.note.noteDetailMap) return {miss: 'no_state'};
    const entry = state.note.noteDetailMap[nid];
    if (!entry || !entry.note) return {miss: 'no_note'};
    const n = entry.note;
    const interact = n.interactInfo || {};
    let playUrl = null;
    try {
        const streams = n.video.media.stream || [];
        for (const s of streams) {
            if (s.masterUrl) { playUrl = s.masterUrl; break; }
        }
    } catch (e) {}
    return {
        title: n.title || '',
        desc: n.desc || '',
        type: n.type || '',
        author: (n.user && n.user.nickname) || null,   // SSR 字段全小写, API 才是 nickName
        user_id: (n.user && n.user.userId) || null,
        likes: interact.likedCount || null,
        collects: interact.collectedCount || null,
        comments: interact.commentCount || null,
        share_count: interact.shareCount || null,
        time: n.time || null,
        images: (n.imageList || []).length,
        tags: (n.tagList || []).map(t => t.name).filter(Boolean),
        play_url: playUrl,
        ip_location: n.ipLocation || null,
    };
}
"""


def detect_risk(url: str, html: str) -> list:
    signals = []
    low = (url or "").lower()
    for m in RISK_URL_MARKERS:
        if m in low:
            signals.append(f"url:{m}")
    for m in RISK_TEXT_MARKERS:
        if m in (html or "")[:5000]:
            signals.append(f"text:{m}")
    return signals


def collect(page, nid: str, url: str, video_urls: dict) -> dict:
    # 视频流不在 SSR(播放器懒加载直连 CDN mp4, 游客态无鉴权), 靠网络监听捕获
    video_urls[nid] = None
    handler = lambda resp: _on_video_resp(resp, nid, video_urls)
    page.on("response", handler)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(4000)
        html = page.content()
        risk = detect_risk(page.url, html)
        if risk:
            return {"nid": nid, "risk": risk, "final_url": page.url, "html_len": len(html)}
        data = page.evaluate(EXTRACT_JS, nid)
        if data.get("miss"):
            return {"nid": nid, "risk": [], "miss": data["miss"],
                    "final_url": page.url, "html_len": len(html)}
        # 等播放器发起 CDN 请求(视频流懒加载); 最长约 15s
        for _ in range(10):
            if video_urls.get(nid):
                break
            page.mouse.wheel(0, 300)
            page.wait_for_timeout(1500)
        data.update({"nid": nid, "risk": [], "final_url": page.url,
                     "html_len": len(html), "fetched_at": datetime.now().isoformat(timespec="seconds")})
        return data
    finally:
        page.remove_listener("response", handler)


def _on_video_resp(resp, nid: str, video_urls: dict) -> None:
    try:
        u = resp.url
    except Exception:
        return
    if "sns-video" in u and ".mp4" in u and not video_urls.get(nid):
        video_urls[nid] = u


def main() -> int:
    ap = argparse.ArgumentParser(description="游客态小红书笔记详情抓取(零账号)")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--pool", help="候选池 JSON: 数组, 每条 {id, url, title}")
    src.add_argument("--url", help="单条笔记完整链接(须带 xsec_token)")
    ap.add_argument("--note-id", help="配合 --url 时显式给 noteId(默认从 url 解析)")
    ap.add_argument("--limit", type=int, default=0, help="最多抓几条, 0=全部")
    ap.add_argument("--profile", default="./guest-profile", help="游客 profile 目录(持久复用)")
    ap.add_argument("--out", default="guest_detail_result.json", help="结果落盘路径")
    ap.add_argument("--delay-min", type=float, default=20.0, help="条间最小秒数")
    ap.add_argument("--delay-max", type=float, default=40.0, help="条间最大秒数")
    ap.add_argument("--warmup-scroll", type=int, default=2, help="首页预热滚动次数")
    args = ap.parse_args()

    if args.delay_min < 3 or args.delay_max < args.delay_min:
        print("[err] delay-min >= 3 且 delay-max >= delay-min", file=sys.stderr)
        return 2

    if args.pool:
        pool = json.loads(Path(args.pool).read_text(encoding="utf-8"))
        if not isinstance(pool, list):
            print("[err] pool 必须是 JSON 数组", file=sys.stderr)
            return 2
        items = [{"nid": it["id"], "url": it["url"], "title": it.get("title", "")} for it in pool]
    else:
        nid = args.note_id or args.url.rstrip("/").split("/")[-1].split("?")[0]
        items = [{"nid": nid, "url": args.url, "title": ""}]
    if args.limit > 0:
        items = items[: args.limit]

    from playwright.sync_api import sync_playwright

    profile_dir = Path(args.profile).resolve()
    results, video_urls, aborted = [], {}, False
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(profile_dir), channel="chrome", headless=False,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"])
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # 游客预热: 首访首页滚动(已预热 profile 亦无害, 幂等)
        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)
        for _ in range(max(0, args.warmup_scroll)):
            page.mouse.wheel(0, 1200)
            page.wait_for_timeout(1500)

        for i, it in enumerate(items):
            if i > 0:
                time.sleep(random.uniform(args.delay_min, args.delay_max))
            r = collect(page, it["nid"], it["url"], video_urls)
            r["pool_title"] = it["title"]
            r["play_url"] = r.get("play_url") or video_urls.get(it["nid"])
            results.append(r)
            status = r.get("miss") or (f"risk={r['risk']}" if r.get("risk")
                                       else f"ok author={r.get('author')}")
            print(f"[{i+1}/{len(items)}] {it['nid']} {status}")
            if r.get("risk"):
                print("[abort] 命中风控信号, 立即中止(不退避不重试), 余量未抓", file=sys.stderr)
                aborted = True
                break
        ctx.close()

    out = Path(args.out)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in results if not r.get("risk") and not r.get("miss"))
    print(f"done: {ok}/{len(results)} ok, aborted={aborted}, result -> {out}")
    return 1 if aborted or ok == 0 else 0


if __name__ == "__main__":
    sys.exit(main())
