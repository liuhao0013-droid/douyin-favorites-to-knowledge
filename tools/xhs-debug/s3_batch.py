"""S3 批量 v3: hc-tec 机制 + 阶梯校准限速 + 会话账本(跨天/熔断/额度)。

采集机制(12-02 实测 3/3): 专辑页读 boardFeedsMap 拿 noteId+xsecToken(滚动加载补全)
-> 直接 goto discovery/item(带 token) -> 读 noteDetailMap 提取。零点击。

节奏(设计文档: docs/xhs-collection-redesign.md「阶梯校准」节):
- 条间 40-70s 随机(min 硬下限 30s); 每 10 条 ok 批间长停 120-240s
- 单次量按阶梯校准: Stage1=20 / Stage2=40 / Stage3=50, 单次 >=40 条时
  跑完总时长必须 >=25/30 分钟(画像落在"人刷半小时以上"区间)
- 同日两次会话间隔 >=2h; 当日累计 <= 档位额度

账本 data-main/session_ledger.json:
- sessions: [{date, ts, stage, count, ok, duration_s}]
- abort: {date, reason, at}  命中风控信号自动写入, 当天再跑直接拒绝;
  人工解锁 = 手动删掉 abort 字段

用法:
  python s3_batch.py --board <board_id> --stage 1     # 首档, 上限 20
  python s3_batch.py --board <board_id> --stage 2     # 校准通过后升档, 上限 40
  python s3_batch.py --board <board_id> --limit 8 --force   # 小样本调试
断点续跑: 已抓条目记 s3_progress.json, 重跑零重复。
"""
import argparse
import json
import random
import sys
import time
from datetime import datetime
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, ".")
import xhs_debug_session as xds

xds.DEBUG_PORT = 9222
xds.DATA_DIR = Path(__file__).parent / "data-main"
xds.RAW_DIR = xds.DATA_DIR / "raw"
from xhs_debug_session import (connect, save_raw, write_step_result,
                               append_manifest, log, check_risk_page, utc_now)

# ---- 阶梯校准参数(改这里或用命令行覆盖) ----
STAGES = {1: 20, 2: 40, 3: 50}          # 档位 -> 单次上限
NOTE_DELAY = (40.0, 70.0)               # 条间随机延迟(秒)
BATCH_SIZE = 10                          # 每满 N 条 ok, 批间长停
BATCH_DELAY = (120.0, 240.0)             # 批间长停(秒)
MIN_SESSION_GAP_H = 2.0                  # 同日两次会话最小间隔(小时)
MIN_RUN_MINUTES = (25.0, 30.0)           # >=40 条 / >=50 条 的跑完时长下限(分钟)

LEDGER_PATH = xds.DATA_DIR / "session_ledger.json"


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def load_ledger() -> dict:
    if LEDGER_PATH.exists():
        return json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    return {"sessions": [], "abort": None}


def save_ledger(lg: dict) -> None:
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEDGER_PATH.write_text(json.dumps(lg, ensure_ascii=False, indent=2), encoding="utf-8")


def abort_day(lg: dict, reason: str) -> None:
    lg["abort"] = {"date": today_str(), "reason": reason, "at": utc_now()}
    save_ledger(lg)
    log(f"熔断落盘: {LEDGER_PATH} -> abort={lg['abort']}")


def min_run_minutes(n: int) -> float:
    if n >= 50:
        return MIN_RUN_MINUTES[1]
    if n >= 40:
        return MIN_RUN_MINUTES[0]
    return 0.0


def preflight(stage: int, limit: int, cap: int, force: bool):
    """当日熔断 / 会话间隔 / 当日额度 三道账本检查。返回 (lg, 本轮实际条数)。"""
    lg = load_ledger()
    if lg.get("abort") and lg["abort"].get("date") == today_str():
        log(f"!! 当日熔断生效({lg['abort'].get('reason')}) —— 拒绝启动。"
            f"人工解锁: 删除 {LEDGER_PATH} 里的 abort 字段")
        sys.exit(2)

    sessions = [s for s in lg.get("sessions", []) if s.get("date") == today_str()]
    used = sum(s.get("count", 0) for s in sessions)
    if used >= cap:
        log(f"!! 当日累计已 {used} 条 >= 档位额度 {cap} —— 拒绝启动(明天再跑, 或 --daily-cap 显式调档)")
        sys.exit(2)

    if sessions:
        last_ts = datetime.fromisoformat(sessions[-1]["ts"])
        gap_h = (datetime.now() - last_ts).total_seconds() / 3600
        if gap_h < MIN_SESSION_GAP_H and not force:
            log(f"!! 距上次会话仅 {gap_h:.1f}h (< {MIN_SESSION_GAP_H}h) —— 拒绝启动。"
                f"等冷却, 或明确知情后 --force(有风控风险, 不建议)")
            sys.exit(2)

    remaining = cap - used
    effective = min(limit, remaining)
    if effective < limit:
        log(f"本轮单次上限 {limit} 超出当日剩余额度 {remaining}, 按 {effective} 条跑")
    return lg, effective


def note_detail_url(nid: str, token: str) -> str:
    return (f"https://www.xiaohongshu.com/discovery/item/{nid}"
            f"?source=webshare&xhsshare=pc_web&xsec_token={token}&xsec_source=pc_share")


READ_BOARD = """(boardId) => {
    const m = globalThis.__INITIAL_STATE__?.board?.boardFeedsMap?._rawValue || null;
    if (!m || typeof m !== 'object') return { ok: false };
    const e = m[boardId] || m[String(boardId)] || null;
    if (!e || typeof e !== 'object') return { ok: false };
    const notes = Array.isArray(e.notes) ? e.notes : [];
    return { ok: true, has_more: !!e.hasMore,
        notes: notes.filter(n => n && typeof n === 'object').map(n => ({
            note_id: n.noteId ?? null, xsec_token: n.xsecToken ?? null,
            title: n.displayTitle ?? null, type: n.type ?? null })) };
}"""

READ_NOTE = """(noteId) => {
    const state = globalThis.__INITIAL_STATE__;
    const data = state?.noteData?.data?.noteData;
    if (data) return data;
    if (noteId) {
        const byId = state?.note?.noteDetailMap?.[noteId]?.note;
        if (byId) return byId;
    }
    const cur = state?.note?.currentNoteId;
    if (cur) {
        const byCur = state?.note?.noteDetailMap?.[cur]?.note;
        if (byCur) return byCur;
    }
    return null;
}"""


def main() -> None:
    ap = argparse.ArgumentParser(description="S3 批量 v3: 阶梯校准限速")
    ap.add_argument("--board", required=True, help="专辑 board_id(从专辑页 URL 获取)")
    ap.add_argument("--port", type=int, default=9222, help="CDP 调试端口(默认 9222)")
    ap.add_argument("--stage", type=int, choices=sorted(STAGES), default=1,
                    help="校准档位: 1=20 / 2=40 / 3=50")
    ap.add_argument("--limit", type=int, default=None, help="覆盖本档单次上限")
    ap.add_argument("--daily-cap", type=int, default=None, help="覆盖当日累计额度(默认=档位上限)")
    ap.add_argument("--note-delay-min", type=float, default=NOTE_DELAY[0])
    ap.add_argument("--note-delay-max", type=float, default=NOTE_DELAY[1])
    ap.add_argument("--force", action="store_true",
                    help="仅跳过会话间隔检查; 不跳过当日熔断与额度")
    args = ap.parse_args()
    xds.DEBUG_PORT = args.port

    dmin, dmax = args.note_delay_min, args.note_delay_max
    if dmin < 30 or dmax < dmin:
        log(f"!! 参数校验失败: 条间延迟须 min>=30s 且 min<=max (当前 {dmin}-{dmax})")
        sys.exit(1)

    stage_limit = args.limit or STAGES[args.stage]
    cap = args.daily_cap or STAGES[args.stage]
    lg, effective = preflight(args.stage, stage_limit, cap, args.force)

    # 时长画像保护: >=40 条时跑完时长必须达标, 不够就提延迟, 不静默放行
    req = min_run_minutes(effective)
    expected_min = effective * (dmin + dmax) / 2 / 60
    if req and expected_min < req:
        log(f"!! 时长画像不达标: {effective} 条预计 {expected_min:.0f} 分钟 < {req:.0f} 分钟下限。"
            f"请调大 --note-delay-min/--note-delay-max, 不要压节奏硬跑")
        sys.exit(1)

    board_id = args.board
    board_url = f"https://www.xiaohongshu.com/board/{board_id}?source=web_user_page"
    prog_p = xds.DATA_DIR / "s3_progress.json"
    done = set(json.loads(prog_p.read_text(encoding="utf-8"))["done"]) if prog_p.exists() else set()
    log(f"断点: 已抓 {len(done)} 条; 本次档位 Stage{args.stage} 上限 {effective} 条 "
        f"(延迟 {dmin:.0f}-{dmax:.0f}s, 预计 {expected_min:.0f} 分钟)")

    pw, b, ctx = connect()
    page = next((p for p in ctx.pages if "xiaohongshu" in p.url), None)

    # ---- Step A: 专辑页读 boardFeedsMap(滚动加载补全清单) ----
    if "/board/" not in page.url:
        page.goto(board_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(5000)
    check_risk_page(page)
    entry = page.evaluate(READ_BOARD, board_id)
    if not entry.get("ok"):
        log("!! boardFeedsMap 读取失败")
        write_step_result("abort", {"reason": "boardFeedsMap not found"})
        abort_day(lg, "boardFeedsMap 读取失败(页面结构可能改版)")
        sys.exit(1)
    stale, ids = 0, {n["note_id"] for n in entry.get("notes", []) if n.get("note_id")}
    while entry.get("has_more") and stale < 3 and len(ids) < 200:
        page.mouse.wheel(0, 1400)
        page.wait_for_timeout(2500)
        entry = page.evaluate(READ_BOARD, board_id)
        new_ids = {n["note_id"] for n in entry.get("notes", []) if n.get("note_id")}
        stale = stale + 1 if len(new_ids) == len(ids) else 0
        ids = new_ids
    entry["notes"] = [n for n in entry["notes"] if n.get("note_id") in ids]
    save_raw("s3v2_board_entry", entry)
    all_notes = {n["note_id"]: n for n in entry["notes"]}
    log(f"专辑内 {len(all_notes)} 条(含 xsec_token, has_more={entry.get('has_more')})")

    # ---- Step B: 逐条详情(直接导航, 零点击) ----
    results = {}
    targets = [n for nid, n in all_notes.items() if nid not in done][:effective]
    log(f"待抓 {len(targets)} 条")
    ok_count = fail_streak = 0
    t0 = time.time()
    try:
        for i, n in enumerate(targets):
            nid, token = n["note_id"], n["xsec_token"]
            if i > 0:
                if ok_count and ok_count % BATCH_SIZE == 0:
                    d = random.uniform(*BATCH_DELAY)
                    log(f"批间长停 {d:.0f}s (已 ok {ok_count} 条) ...")
                else:
                    d = random.uniform(dmin, dmax)
                    log(f"条间冷却 {d:.0f}s ...")
                time.sleep(d)
            if "/discovery/" not in page.url and "/explore/" not in page.url:
                page.goto(board_url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(4000)
            check_risk_page(page)

            url = note_detail_url(nid, token or "")
            append_manifest({"type": f"s3v3-goto-{i}", "nid": nid, "has_token": bool(token)})
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(5000)
            check_risk_page(page)

            note = page.evaluate(READ_NOTE, nid)
            ok = isinstance(note, dict) and str(note.get("id") or note.get("noteId") or "") == nid
            if ok:
                save_raw(f"s3_note_full_{nid}", note)
                title = note.get("title") or note.get("displayTitle")
                desc_len = len(str(note.get("desc") or ""))
                log(f"[{i+1}/{len(targets)}] {nid}: OK title={str(title)[:20]} desc_len={desc_len}")
                results[nid] = {"ok": True, "title": title, "desc_len": desc_len}
                ok_count += 1
                fail_streak = 0
                page.go_back(wait_until="domcontentloaded")
                page.wait_for_timeout(3000)
            else:
                log(f"[{i+1}/{len(targets)}] {nid}: 提取失败(note_id 不匹配), URL={page.url[:100]}")
                results[nid] = {"ok": False, "final_url": page.url[:150]}
                fail_streak += 1
                if fail_streak >= 3:
                    log("!! 连续 3 条提取失败 —— 停止本会话(疑似 token 失效/页面改版, 非风控熔断)")
                    break
                page.goto(board_url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(4000)
    except SystemExit:
        # check_risk_page / bail_on_risk_signal 命中风控 -> 账本记当天熔断再退出
        abort_day(lg, "风控信号(page-level 拦截或 HTTP 406/429), s3_batch 熔断")
        lg["sessions"].append({"date": today_str(), "ts": datetime.now().isoformat(timespec="seconds"),
                               "stage": args.stage, "count": len(results), "ok": ok_count,
                               "duration_s": int(time.time() - t0), "aborted": True})
        save_ledger(lg)
        raise

    # ---- Step C: 汇总 + 会话账本 ----
    new_done = done | {nid for nid, r in results.items() if r["ok"]}
    prog = {"done": sorted(new_done), "results": {**results}}
    if prog_p.exists():
        old = json.loads(prog_p.read_text(encoding="utf-8"))
        prog["results"] = {**old.get("results", {}), **results}
    prog_p.write_text(json.dumps(prog, ensure_ascii=False, indent=2), encoding="utf-8")

    duration_s = int(time.time() - t0)
    lg["sessions"].append({"date": today_str(), "ts": datetime.now().isoformat(timespec="seconds"),
                           "stage": args.stage, "count": len(results), "ok": ok_count,
                           "duration_s": duration_s})
    save_ledger(lg)
    log(f"会话落盘: {len(results)} 条尝试 / {ok_count} 条 ok / {duration_s//60} 分钟 "
        f"(账本: {LEDGER_PATH})")
    ok_all = len(new_done) == len(all_notes)
    log(f"S3 v3 结束: 累计 {len(new_done)}/{len(all_notes)}")
    if ok_all:
        write_step_result("s4_summary", {"total": len(all_notes),
            "files": [f"s3_note_full_{nid}.json" for nid in new_done]})
        log("S4: 全部完成, 汇总落盘")
    elif ok_count >= effective and args.stage < 3:
        log(f"提示: Stage{args.stage} 额度跑满且无风控信号, 下次可升 --stage {args.stage + 1}")
    pw.stop()


if __name__ == "__main__":
    main()
