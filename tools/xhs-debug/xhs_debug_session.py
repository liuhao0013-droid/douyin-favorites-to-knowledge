"""小红书调试会话脚本（分步 S0-S4，CDP attach 模式）。

浏览器由外部启动（独立 profile + 调试端口 9222），本脚本只 attach，
退出不关浏览器。每步产物落盘 + progress.json 断点续跑，重跑零重复请求。

用法:
  uv run --with playwright python xhs_debug_session.py --step s0

协议: 分步 S0-S4 执行协议见 docs/xhs-collection-redesign.md; 红线: 406/429/验证页 -> 立即退出; 不重试; 凭证字段一律 [REDACTED]。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

DEBUG_PORT = 9222          # 由 main() --port 覆盖
TARGET_BOARD_NAME = None   # S1 目标专辑名, 由 main() --board-name 覆盖
DATA_DIR = Path(os.environ.get("TEMP", str(Path.home() / "AppData/Local/Temp"))) / "xhs-debug" / "data"
RAW_DIR = DATA_DIR / "raw"  # 原始接口响应完整落盘（脱敏）

# 凭证字段脱敏（出现在任何层级都替换）
REDACT_KEYS = {"xsec_token", "x-s", "x-t", "x-s-common", "x-s-common-web", "cookie", "cookies", "authorization"}
REDACTED = "[REDACTED]"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def redact(obj):
    if isinstance(obj, dict):
        return {k: (REDACTED if k.lower() in REDACT_KEYS else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


def log(msg: str) -> None:
    print(f"[{utc_now()}] {msg}", flush=True)


def bail_on_risk_signal(resp) -> None:
    """风控熔断：406/429/验证页 -> 立即终止进程，当天不再启动（由 L 手动解锁）。"""
    if resp.status in (406, 429):
        log(f"!! RISK SIGNAL: HTTP {resp.status} on {resp.url} -> 熔断退出")
        write_step_result("abort", {"reason": f"HTTP {resp.status}", "url": resp.url})
        sys.exit(2)


# 页面级拦截特征（2026-12-02 实战: 新号程序化首次跳转 profile/boards -> 300011「安全限制」页）
RISK_PAGE_MARKERS = ("website-login/error", "安全限制", "账号异常，请稍后重试", "当前笔记暂时无法浏览", "error_code=300031", "error_code=300011")


def check_risk_page(page) -> None:
    """页面级风控检测：每次导航后必须调用。命中拦截页 -> 熔断 exit 2。"""
    url = page.url
    title = ""
    try:
        title = page.title() or ""
    except Exception:
        pass
    hit = next((m for m in RISK_PAGE_MARKERS if m in url or m in title), None)
    if hit:
        log(f"!! RISK SIGNAL: 页面级拦截 (命中特征: {hit}) url={url[:120]} -> 熔断退出")
        write_step_result("abort", {
            "reason": f"page-level interstitial: {hit}",
            "url": url[:300],
            "title": title,
            "note": "命中即停，当天不再自动化；人工可继续浏览（不违反熔断）",
        })
        append_manifest({"type": "RISK-ABORT", "marker": hit, "url": url[:200]})
        sys.exit(2)


def check_warmup_gate() -> None:
    """新号门禁：S0 之后必须有人工浏览暖号记录（warmup.json）才允许进入 S1+。

    依据 2026-12-02 实战: 新号画像空白时，第一次程序化页面跳转即触发 300011；
    人工浏览同路径可通过且能暖画像。暖号是降低风控概率的前置动作，不可跳过。
    """
    p = DATA_DIR / "warmup.json"
    if not p.exists():
        log("!! WARMUP GATE: 未找到 warmup.json —— 新号/画像空白账号禁止直接自动化。")
        log("操作：人工在该浏览器正常浏览 ≥3 分钟（主页/专辑/任意页面），")
        log(f"然后创建 {p}，内容示例: {{\"by\": \"human\", \"minutes\": 3, \"note\": \"浏览了主页和专辑tab\"}}")
        sys.exit(3)
    w = json.loads(p.read_text(encoding="utf-8"))
    if w.get("by") != "human":
        log("!! WARMUP GATE: warmup.json 的 by 字段必须为 \"human\"（人工浏览确认）")
        sys.exit(3)
    log(f"暖号门禁通过: {w.get('minutes')} 分钟人工浏览（{w.get('note', '')}）")


def read_progress() -> dict:
    p = DATA_DIR / "progress.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {}


def write_step_result(step: str, payload: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out = {"step": step, "at": utc_now(), **payload}
    (DATA_DIR / f"{step}_result.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    prog = read_progress()
    prog[step] = {"done": payload.get("status") != "timeout", "at": utc_now()}
    (DATA_DIR / "progress.json").write_text(json.dumps(prog, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"落盘: {DATA_DIR / f'{step}_result.json'}")


def save_raw(name: str, body) -> None:
    """原始接口响应完整落盘（脱敏）——'不空跑'核心：每一步返回的内容都可复查。"""
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    (RAW_DIR / f"{name}.json").write_text(
        json.dumps(redact(body), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log(f"原始响应落盘: raw/{name}.json ({len(json.dumps(body))} bytes)")


def append_manifest(entry: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with (DATA_DIR / "manifest.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": utc_now(), **entry}, ensure_ascii=False) + "\n")


def connect():
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    browser = None
    for attempt in range(5):
        try:
            browser = pw.chromium.connect_over_cdp(f"http://localhost:{DEBUG_PORT}")
            break
        except Exception as e:
            log(f"attach 失败({attempt + 1}/5): {e}")
            time.sleep(2)
    if browser is None:
        log("无法 attach 到浏览器，请确认 Chrome 已用调试端口启动")
        sys.exit(1)
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    return pw, browser, ctx


def find_or_open_page(ctx, url: str):
    for page in ctx.pages:
        if "xiaohongshu.com" in page.url:
            return page, False
    page = ctx.new_page()
    return page, True


# ---------------------------------------------------------------- S0: 登录检测（页面状态版，零请求）
def step_s0() -> None:
    pw, browser, ctx = connect()

    page, opened = find_or_open_page(ctx, "https://www.xiaohongshu.com/explore")
    log(f"{'新开' if opened else '复用'}页面: {page.url}")

    state = page.evaluate("""() => {
        const rv = (x) => (x && x.__v_isRef) ? x._value : x;
        const out = {loggedIn: null, nickName: null, redId: null, userId: null, myProfileIds: []};
        try {
            const u = window.__INITIAL_STATE__ && window.__INITIAL_STATE__.user;
            if (u) {
                out.loggedIn = rv(u.loggedIn);
                const info = rv(u.userInfo);
                if (info && typeof info === 'object') {
                    out.nickName = (typeof info.nickName === 'string') ? info.nickName : null;
                    out.redId = (typeof info.redId === 'string') ? info.redId : null;
                    out.userId = (typeof info.userId === 'string') ? info.userId : null;
                }
            }
        } catch(e) { out.err = String(e); }
        const seen = new Set();
        document.querySelectorAll('a[href*="/user/profile/"]').forEach(a => {
            const m = a.href.match(/\\/user\\/profile\\/([0-9a-f]{24})(\\?|$)/);
            if (m && !a.href.includes('xsec_token')) seen.add(m[1]);
        });
        out.myProfileIds = [...seen];
        return out;
    }""") or {}

    my_ids = state.get("myProfileIds", [])
    logged_in = state.get("loggedIn")

    if logged_in is True and (my_ids or state.get("userId")):
        uid = state.get("userId") or (my_ids[0] if my_ids else None)
        result = {
            "status": "logged_in",
            "judge": "page-state: __INITIAL_STATE__.user.loggedIn + own profile link (no xsec_token)",
            "user_id": uid,
            "nickname": state.get("nickName"),
            "red_id": state.get("redId"),
            "state_user_ids": my_ids,
        }
        write_step_result("s0", result)
        append_manifest({"type": "s0-login-confirmed", "user_id": uid, "method": "page-state-zero-request"})
        log(f"S0 完成: 已登录 nickname={result['nickname']} user_id={uid}")
        log("浏览器保持打开，脚本退出")
        pw.stop()
        return

    result = {
        "status": "timeout",
        "note": "页面状态未确认登录",
        "loggedIn": logged_in,
        "own_profile_ids": my_ids,
        "hint": "请在浏览器确认已完成登录；确认后重跑 --step s0",
    }
    write_step_result("s0", result)
    log(f"S0 未确认登录: loggedIn={logged_in}, own_ids={my_ids}（浏览器保持打开）")
    pw.stop()


# ---------------------------------------------------------------- S1: 列专辑
def step_s1() -> None:
    prog = read_progress()
    if not prog.get("s0", {}).get("done"):
        log("S0 未完成，先跑 --step s0")
        sys.exit(1)
    check_warmup_gate()  # 新号门禁：无人工浏览记录不允许自动化

    s0 = json.loads((DATA_DIR / "s0_result.json").read_text(encoding="utf-8"))
    user_id = s0["user_id"]
    pw, browser, ctx = connect()

    page, opened = find_or_open_page(ctx, "https://www.xiaohongshu.com/explore")
    log(f"{'新开' if opened else '复用'}页面: {page.url}")

    boards_captured: dict = {}
    risk_hit: list = []

    def on_response(resp):
        try:
            bail_on_risk_signal(resp)
        except SystemExit:
            risk_hit.append(resp.status)
            return
        if "/api/sns/" not in resp.url or resp.status != 200:
            return
        key = resp.url.split("?", 1)[0]
        if "/board/user" in key or "/user/boards" in key:
            try:
                body = resp.json()
                boards_captured[key] = body
                save_raw(f"s1_{key.rstrip('/').split('/')[-1]}", body)
                log(f"捕获专辑列表接口: {key.split('/api/sns/', 1)[-1]}")
            except Exception as e:
                log(f"board 响应解析失败: {e}")

    page.on("response", on_response)

    target = f"https://www.xiaohongshu.com/user/profile/{user_id}/boards"
    append_manifest({"type": "s1-navigate", "url_path": f"/user/profile/{user_id}/boards"})
    log(f"导航到专辑页: {target}")
    page.goto(target, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(4000)
    check_risk_page(page)  # 页面级风控检测（300011 拦截页）

    # 兜底: 从页面 DOM 读专辑卡片
    dom_boards = page.evaluate("""() => {
        const out = [];
        // 专辑卡片常见结构: a[href*='/board/'] 或含专辑名的 section
        document.querySelectorAll("a[href*='board']").forEach(a => {
            const m = a.href.match(/\\/board\\/([0-9a-f]{24})/);
            const name = (a.innerText || "").trim().split("\\n").filter(Boolean)[0] || "";
            if (m) out.push({board_id: m[1], name: name});
        });
        return out;
    }""") or []

    if risk_hit:
        log(f"风控信号，已熔断（浏览器保持打开）")
        pw.stop()
        sys.exit(2)

    # 合并接口与 DOM 数据
    api_boards = []
    for body in boards_captured.values():
        data = body.get("data", {})
        items = data.get("boards") or data.get("list") or []
        for b in items:
            api_boards.append({
                "board_id": b.get("id") or b.get("board_id"),
                "name": b.get("name") or b.get("title"),
                "note_count": b.get("note_count") or b.get("notes_count"),
            })

    all_boards = {b["board_id"]: b for b in api_boards if b["board_id"]}
    for b in dom_boards:
        all_boards.setdefault(b["board_id"], b)
    board_list = list(all_boards.values())

    target_board = next((b for b in board_list if (b.get("name") or "").strip().lower() == TARGET_BOARD_NAME.lower()), None) if TARGET_BOARD_NAME else None

    result = {
        "status": "ok" if target_board else "target_board_not_found",
        "user_id": user_id,
        "boards_found": len(board_list),
        "boards": board_list,
        "capture_source": ("api" if boards_captured else ("dom" if dom_boards else "none")),
        "target": target_board,
    }
    write_step_result("s1", result)
    if target_board:
        append_manifest({"type": "s1-board-located", "board_id": target_board["board_id"], "name": target_board.get("name"),
                         "note_count": target_board.get("note_count"), "source": result["capture_source"]})
        log(f"S1 完成: 定位到专辑 {target_board.get('name')} board_id={target_board['board_id']} 共 {len(board_list)} 个专辑")
    else:
        log(f"S1: 未找到目标专辑（找到 {len(board_list)} 个专辑），浏览器保持打开。可人工确认后重跑")
        log(f"专辑列表: {[(b.get('name'), b.get('board_id')) for b in board_list]}")
    pw.stop()


# ---------------------------------------------------------------- dispatch
STEPS = {"s0": step_s0, "s1": step_s1}


def main() -> None:
    global DEBUG_PORT, DATA_DIR, RAW_DIR, TARGET_BOARD_NAME
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--step", required=True, choices=sorted(STEPS))
    ap.add_argument("--port", type=int, default=9222, help="CDP 调试端口")
    ap.add_argument("--data-dir", default=None, help="数据落盘目录(默认会话目录)")
    ap.add_argument("--board-name", default=None, help="S1 目标专辑名(不传则只列专辑不定位)")
    args = ap.parse_args()
    DEBUG_PORT = args.port
    TARGET_BOARD_NAME = args.board_name
    if args.data_dir:
        DATA_DIR = Path(args.data_dir)
        RAW_DIR = DATA_DIR / "raw"
    STEPS[args.step]()


if __name__ == "__main__":
    main()
