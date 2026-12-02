"""小红书收藏专辑采集器（只读登录态，抓专辑列表 + 专辑内笔记 + 正文/视频流）。

设计原则：
- 专辑名绝不写死；先 list_boards() 让调用方展示给用户勾选，再按 board_id 采集。
- 零点击：数据走真实页面导航 + 读页面 SSR `__INITIAL_STATE__`，与真人打开页面的
  请求模式一致；不监听接口、不逆向签名（2026-12 平台 SSR 化后接口监听路线已失效）。
- 分批限速 + 会话纪律：条间/批间随机延迟、当日会话账本、风控信号立即熔断，
  详见 docs/xhs-collection-redesign.md。
- 与抖音 collector 完全独立：独立 profile 目录、独立登录态。
"""
from __future__ import annotations

import asyncio
import os
import platform
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

NOTE_ID = re.compile(r"^[0-9a-f]{24}$")
XHS_ORIGIN = "https://www.xiaohongshu.com"
BOARD_API = "v1/board/user"
BOARD_NOTES_API = "v1/board/note"
USER_ME_API = "v2/user/me"
# _capture 用 /api/sns/ 之后的完整路径作 key，形如 web/v2/user/me
K_ME = f"web/{USER_ME_API}"
K_BOARDS = f"web/{BOARD_API}"
K_BOARD_NOTES = f"web/{BOARD_NOTES_API}"
PROFILE_ORIGIN = "xhs_favorites"

# 页面级风控拦截特征（2026-12 实战：HTTP 200 也可能已被跳转拦截页）。
# 命中任何一条即终止本轮采集——不退避、不重试。
RISK_PAGE_MARKERS = (
    "website-login/error",
    "安全限制",
    "账号异常，请稍后重试",
    "当前笔记暂时无法浏览",
    "error_code=300031",
    "error_code=300011",
)

# 节奏默认值：阶梯校准生产档（docs/xhs-collection-redesign.md「阶梯校准」节）。
# 条间 40-70s 随机、每 10 条批间长停 120-240s；min 硬下限 30s 由参数校验保证。
DEFAULT_BATCH_SIZE = 10
DEFAULT_BATCH_DELAY = (120.0, 240.0)
DEFAULT_NOTE_DELAY = (40.0, 70.0)
MIN_NOTE_DELAY = 30.0
MAX_BATCH_SIZE = 50
# 单会话条数上限（阶梯校准 Stage 3；再往上应拆会话，不扩单次量）
MAX_SESSION_ITEMS = 50

# 与抖音版隔离：独立目录名
PROFILE_DIR_NAME = "xhs-favorites-to-knowledge"


def default_xhs_profile_dir() -> Path:
    override = os.environ.get("XHS_FAVORITES_PROFILE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    system = platform.system()
    if system == "Darwin":
        root = Path.home() / "Library" / "Application Support"
    elif system == "Windows":
        root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return root / PROFILE_DIR_NAME / "browser-profile"


def _observed_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class XhsCollector:
    def __init__(self, profile_dir: Path | None = None, channel: str | None = None):
        self.profile_dir = (profile_dir or default_xhs_profile_dir()).expanduser().resolve()
        self.channel = channel
        self._playwright = None
        self._context = None
        self._page = None
        self._responses: dict[str, Any] = {}
        self._pending: set[str] = set()

    async def open(self, *, headless: bool) -> None:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise ValueError("browser support is not installed") from exc
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = await async_playwright().start()
        channels = [self.channel] if self.channel else ["chrome", "msedge", None]
        for channel in channels:
            kwargs: dict[str, Any] = {
                "user_data_dir": str(self.profile_dir),
                "headless": headless,
                "viewport": {"width": 1280, "height": 900},
                "locale": "zh-CN",
            }
            if channel:
                kwargs["channel"] = channel
            try:
                self._context = await self._playwright.chromium.launch_persistent_context(**kwargs)
                break
            except Exception:
                self._context = None
        if self._context is None:
            await self._playwright.stop()
            self._playwright = None
            raise ValueError("no supported browser is available; install Chrome or Edge")
        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
        self._page.on("response", lambda r: asyncio.create_task(self._capture(r)))

    async def _capture(self, resp) -> None:
        try:
            path = resp.url.split("?", 1)[0]
            if "/api/sns/" not in path:
                return
            if not any(k in path for k in (BOARD_API, BOARD_NOTES_API, USER_ME_API, "/board/", "/note/")):
                return
            body = await resp.json()
            # key 用 api/sns 之后的完整路径，避免 board/user 与 user/me 等同名末段互覆盖。
            key = path.split("/api/sns/", 1)[-1].strip("/")
            self._responses[key] = body
            self._pending.discard(key)
        except Exception:
            return

    async def close(self) -> None:
        if self._context is not None:
            await self._context.close()
        if self._playwright is not None:
            await self._playwright.stop()
        self._context = None
        self._playwright = None
        self._page = None

    async def _goto(self, url: str, wait_ms: int = 6000) -> None:
        if self._page is None:
            raise ValueError("browser is not open")
        await self._page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await self._page.wait_for_timeout(wait_ms)
        await self._check_risk_page()

    async def _check_risk_page(self) -> None:
        """页面级风控检测：每次导航后必调。命中拦截页立即终止（不退避不重试）。"""
        if self._page is None:
            return
        try:
            probe = await self._page.evaluate(
                """() => ({
                    url: location.href,
                    title: document.title || '',
                    body: (document.body && document.body.innerText || '').slice(0, 2000),
                })"""
            )
        except Exception:
            return
        if not isinstance(probe, dict):
            return
        hay = f"{probe.get('url', '')}\n{probe.get('title', '')}\n{probe.get('body', '')}"
        hit = next((m for m in RISK_PAGE_MARKERS if m in hay), None)
        if hit:
            raise ValueError(
                f"小红书风控拦截（命中特征：{hit}）——已立即终止本轮采集。"
                "当天请勿再跑自动化；可人工正常浏览页面。"
            )

    async def user_id(self) -> tuple[str, bool]:
        """返回 (user_id, is_guest)。登录后 guest 必须为 False。"""
        for attempt in range(2):
            self._responses.pop(K_ME, None)
            if attempt == 0:
                await self._goto(f"{XHS_ORIGIN}/explore", wait_ms=5000)
            else:
                await self._page.reload(wait_until="domcontentloaded", timeout=60000)
                await self._page.wait_for_timeout(5000)
            body = self._responses.get(K_ME) or {}
            data = body.get("data") or {}
            uid, guest = str(data.get("user_id") or ""), bool(data.get("guest", True))
            if uid and not guest:
                return uid, guest
        return uid, guest

    async def authenticated(self) -> bool:
        if self._context is None:
            return False
        cookies = await self._context.cookies(XHS_ORIGIN)
        if not any(c.get("name") == "web_session" and c.get("value") for c in cookies):
            return False
        uid, guest = await self.user_id()
        return bool(uid) and not guest

    async def list_boards(self) -> list[dict[str, Any]]:
        """扫描当前账号的全部收藏专辑，返回 id / name / note_count。不写死任何名字。"""
        uid, guest = await self.user_id()
        if not uid or guest:
            raise ValueError("小红书未登录或仍是游客态，请先运行 xhs-login")
        self._responses.pop(K_BOARDS, None)
        # 专辑入口文本带数字（如「专辑・1」），必须模糊匹配；先点「收藏」再点「专辑」。
        await self._goto(f"{XHS_ORIGIN}/user/profile/{uid}", wait_ms=5000)
        fav = self._page.get_by_text("收藏", exact=True)
        try:
            if await fav.count() > 0:
                await fav.first.click(timeout=5000)
                await self._page.wait_for_timeout(4000)
        except Exception:
            pass
        board = self._page.get_by_text("专辑", exact=False)
        try:
            if await board.count() > 0:
                await board.first.click(force=True, timeout=5000)
                await self._page.wait_for_timeout(5000)
        except Exception:
            pass
        if not self._responses.get(K_BOARDS):
            await self._goto(f"{XHS_ORIGIN}/user/profile/{uid}?tab=fav&subTab=board", wait_ms=6000)
        body = self._responses.get(K_BOARDS) or {}
        if not body:
            raise ValueError("未捕获到专辑列表接口；确认小红书页面可正常打开后重试")
        boards = ((body.get("data") or {}).get("boards") or [])
        return [
            {
                "board_id": str(b.get("id") or ""),
                "name": str(b.get("name") or ""),
                "note_count": int(b.get("total") or 0),
            }
            for b in boards
            if isinstance(b, dict) and b.get("id")
        ]

    async def board_notes(self, board_id: str) -> list[dict[str, Any]]:
        """列出某专辑内的笔记元数据（id / 标题 / xsec_token）。

        优先读页面 SSR `__INITIAL_STATE__.board.boardFeedsMap`（每条自带 noteId
        + xsecToken，滚动加载补全）；回退到专辑卡片 DOM 链接；最后回退到接口响应。
        专辑名不参与，只看 board_id。
        """
        if not re.fullmatch(r"[0-9a-f]{24}", board_id):
            raise ValueError(f"invalid board_id: {board_id!r}")
        self._responses.pop(K_BOARD_NOTES, None)
        await self._goto(f"{XHS_ORIGIN}/board/{board_id}?source=web_user_page", wait_ms=7000)
        # 路线 1：SSR state（滚动加载直到 has_more=False 或连续 3 次无新增）
        read_board = """(boardId) => {
            const m = globalThis.__INITIAL_STATE__?.board?.boardFeedsMap?._rawValue || null;
            if (!m || typeof m !== 'object') return null;
            const e = m[boardId] || m[String(boardId)] || null;
            if (!e || typeof e !== 'object') return null;
            const notes = Array.isArray(e.notes) ? e.notes : [];
            return { has_more: !!e.hasMore, notes: notes.map(n => ({
                note_id: n.noteId ?? null, title: n.displayTitle ?? null,
                xsec_token: n.xsecToken ?? null })) };
        }"""
        collected: dict[str, dict[str, Any]] = {}
        prev_size, stale = -1, 0
        for _ in range(60):  # 滚动上限，防异常页死循环
            entry = await self._page.evaluate(read_board, board_id)
            if not isinstance(entry, dict):
                break
            for n in entry.get("notes") or []:
                nid = str(n.get("note_id") or "")
                if NOTE_ID.fullmatch(nid):
                    prev = collected.get(nid)
                    if not prev or (n.get("xsec_token") and not prev.get("xsec_token")):
                        collected[nid] = {
                            "note_id": nid,
                            "title": str(n.get("title") or ""),
                            "xsec_token": str(n.get("xsec_token") or ""),
                        }
            if not entry.get("has_more"):
                break
            if len(collected) == prev_size:
                stale += 1
                if stale >= 3:
                    break
            else:
                stale = 0
            prev_size = len(collected)
            await self._page.mouse.wheel(0, 1400)
            await self._page.wait_for_timeout(2500)
        notes = list(collected.values())
        if notes:
            return notes
        # 路线 2：专辑卡片 DOM 链接（headless 下稳定）
        result = await self._page.evaluate(
            """() => {
                const found = new Map();
                // 专辑卡片链接形如 /board/<board_id>/<note_id>?xsec_token=...（带 token）；
                // 也可能有裸 /explore/<note_id>。带 token 的优先覆盖。
                for (const a of document.querySelectorAll('a')) {
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/\\/(?:explore|board\\/[0-9a-f]{24})\\/([0-9a-f]{24})/);
                    if (!m) continue;
                    let token = '';
                    const tm = href.match(/xsec_token=([^&]+)/);
                    if (tm) { try { token = decodeURIComponent(tm[1]); } catch(e) { token = tm[1]; } }
                    const prev = found.get(m[1]);
                    if (!prev || (token && !prev.xsec_token)) {
                        found.set(m[1], {note_id: m[1], title: (a.textContent||'').trim().slice(0,120), xsec_token: token});
                    }
                }
                return [...found.values()];
            }"""
        )
        notes: list[dict[str, Any]] = []
        for item in result or []:
            nid = str(item.get("note_id") or "")
            if NOTE_ID.fullmatch(nid):
                notes.append({
                    "note_id": nid,
                    "title": str(item.get("title") or ""),
                    "xsec_token": str(item.get("xsec_token") or ""),
                })
        if notes:
            return notes
        # 回退：接口响应
        body = self._responses.get(K_BOARD_NOTES) or {}
        raw_notes = ((body.get("data") or {}).get("notes") or [])
        for n in raw_notes:
            nid = str(n.get("note_id") or "")
            if NOTE_ID.fullmatch(nid):
                notes.append({
                    "note_id": nid,
                    "title": str(n.get("display_title") or ""),
                    "xsec_token": str(n.get("xsec_token") or ""),
                })
        return notes

    async def note_detail(self, note_id: str, xsec_token: str) -> dict[str, Any]:
        """打开笔记详情页，从 SSR `__INITIAL_STATE__` + DOM 抽正文标题与视频流。

        导航用实测验证的 discovery/item 带 xsec_token 直达（webshare 来源）；
        提取三路 fallback：noteData → noteDetailMap[noteId] → currentNoteId，
        再兜底 DOM 选择器。
        """
        if not NOTE_ID.fullmatch(note_id):
            raise ValueError(f"invalid note_id: {note_id!r}")
        url = (
            f"{XHS_ORIGIN}/discovery/item/{note_id}"
            f"?source=webshare&xhsshare=pc_web&xsec_token={xsec_token}&xsec_source=pc_share"
        )
        await self._goto(url, wait_ms=6000)
        result = await self._page.evaluate(
            """(noteId) => {
                const q = s => document.querySelector(s);
                const titleEl = q('#detail-title') || q('.note-title') || q('h1');
                const descEl = q('#detail-desc') || q('.desc') || q('.note-text');
                const authorEl = q('.author-wrapper .username') || q('.username') || q('.author-container .name');
                // SSR state 三路 fallback 找 note 对象
                const st = window.__INITIAL_STATE__ || {};
                let note = null;
                try {
                    const nd = st.noteData && st.noteData.data && st.noteData.data.noteData;
                    if (nd && (nd.id === noteId || !nd.id)) note = nd;
                } catch (e) {}
                if (!note) {
                    try {
                        const byId = ((st.note || {}).noteDetailMap || {})[noteId];
                        if (byId && byId.note) note = byId.note;
                    } catch (e) {}
                }
                if (!note) {
                    try {
                        const cur = (st.note || {}).currentNoteId;
                        const byCur = cur && ((st.note || {}).noteDetailMap || {})[cur];
                        if (byCur && byCur.note) note = byCur.note;
                    } catch (e) {}
                }
                let masterUrl = '';
                if (note) {
                    try {
                        const stream = (((note.video || {}).media || {}).stream) || {};
                        const pick = arr => Array.isArray(arr) ? arr.find(x => x && x.masterUrl) : null;
                        const chosen = pick(stream.EF4) || pick(stream.EF5) || pick(stream.EF0) || pick(stream.EF1);
                        if (chosen) masterUrl = chosen.masterUrl || '';
                    } catch (e) {}
                }
                if (!masterUrl) {
                    try {
                        const items = ((((st.feed || {}).undertakeNote || {})._rawValue || {}).items || []);
                        for (const it of items) {
                            const nc = it.noteCard || {};
                            if (nc.note_id !== noteId) continue;
                            const stream = ((((nc.video || {}).media || {}).stream) || {});
                            const pick = arr => Array.isArray(arr) ? arr.find(x => x && x.masterUrl) : null;
                            const chosen = pick(stream.EF4) || pick(stream.EF5);
                            if (chosen) { masterUrl = chosen.masterUrl || ''; break; }
                        }
                    } catch (e) {}
                }
                return {
                    title: note ? (note.title || note.displayTitle || '') : (titleEl ? (titleEl.textContent || '').trim() : ''),
                    desc: note ? (note.desc || '') : (descEl ? (descEl.innerText || '').trim() : ''),
                    author: note ? ((note.user || {}).nickname || '') : (authorEl ? (authorEl.innerText || authorEl.textContent || '').trim() : ''),
                    play_url: masterUrl,
                };
            }""",
            note_id,
        )
        if not isinstance(result, dict):
            raise ValueError("小红书详情页解析失败")
        return result


async def _login(headless: bool, timeout: int, channel: str | None) -> dict[str, Any]:
    collector = XhsCollector(channel=channel)
    await collector.open(headless=headless)
    try:
        await collector._goto(f"{XHS_ORIGIN}/explore", wait_ms=3000)
        deadline = time.time() + timeout
        while time.time() < deadline:
            uid, guest = await collector.user_id()
            if uid and not guest:
                return {"status": "authenticated", "user_id": uid}
            await asyncio.sleep(3)
        raise ValueError("小红书登录未在超时前完成")
    finally:
        await collector.close()


def xhs_login(timeout: int = 300, channel: str | None = None) -> dict[str, Any]:
    return asyncio.run(_login(headless=False, timeout=timeout, channel=channel))


async def _list(headless: bool, channel: str | None) -> list[dict[str, Any]]:
    collector = XhsCollector(channel=channel)
    await collector.open(headless=headless)
    try:
        return await collector.list_boards()
    finally:
        await collector.close()


def xhs_list_boards(headless: bool = False, channel: str | None = None) -> list[dict[str, Any]]:
    return asyncio.run(_list(headless=headless, channel=channel))


async def _collect(
    headless: bool,
    channel: str | None,
    board_ids: list[str],
    *,
    known_ids: set[str] | None = None,
    max_items: int = MAX_SESSION_ITEMS,
    batch_size: int = DEFAULT_BATCH_SIZE,
    batch_delay_min: float = DEFAULT_BATCH_DELAY[0],
    batch_delay_max: float = DEFAULT_BATCH_DELAY[1],
    note_delay_min: float = DEFAULT_NOTE_DELAY[0],
    note_delay_max: float = DEFAULT_NOTE_DELAY[1],
) -> list[dict[str, Any]]:
    collector = XhsCollector(channel=channel)
    await collector.open(headless=headless)
    skip = known_ids or set()
    try:
        uid, guest = await collector.user_id()
        if not uid or guest:
            raise ValueError("小红书未登录或仍是游客态，请先运行 xhs-login")
        observed = _observed_at()
        # 专辑名做可读来源（source 字段），不写死任何名字；拿不到时回退 board_id。
        try:
            boards = await collector.list_boards()
        except Exception:
            boards = []
        board_names = {str(b.get("board_id") or ""): str(b.get("name") or "") for b in boards}
        collected: dict[str, dict[str, Any]] = {}
        skipped_known = 0
        for board_id in board_ids:
            if len(collected) >= max_items:
                break
            notes = await collector.board_notes(board_id)
            if not notes:
                continue
            source_name = board_names.get(board_id) or board_id
            for note in notes:
                nid = note["note_id"]
                if nid in collected:
                    continue
                if nid in skip:
                    skipped_known += 1
                    continue
                if len(collected) >= max_items:
                    break
                # 批间长停 / 条间随机延迟（阶梯校准，杜绝等差节律）
                if collected:
                    if len(collected) % batch_size == 0:
                        delay = random.uniform(batch_delay_min, batch_delay_max)
                        print(f"[xhs] 批间长停 {delay:.0f}s（已采集 {len(collected)} 条）", file=sys.stderr, flush=True)
                    else:
                        delay = random.uniform(note_delay_min, note_delay_max)
                        print(f"[xhs] 条间冷却 {delay:.0f}s", file=sys.stderr, flush=True)
                    await asyncio.sleep(delay)
                detail = await collector.note_detail(nid, note.get("xsec_token") or "")
                title = detail.get("title") or note.get("title") or f"XHS note {nid}"
                desc = detail.get("desc") or ""
                item = {
                    "aweme_id": nid,
                    "title": title.splitlines()[0].strip() if title.strip() else desc.splitlines()[0].strip() if desc.strip() else f"XHS note {nid}",
                    "author": str(detail.get("author") or "").strip(),
                    "description": desc,
                    "transcript": "",
                    "transcript_source": "none",
                    "transcript_status": "not_requested",
                    "observed_at": observed,
                    "platform": "xhs",
                    "source": source_name,
                    "play_url": detail.get("play_url") or "",
                    "media_kind": note.get("media_kind") or "video",
                }
                collected[nid] = item
        if skipped_known:
            print(f"[xhs] 账本前置过滤：跳过已入库 {skipped_known} 条（--force-refresh 可强制全量复核）", file=sys.stderr, flush=True)
        return list(collected.values())
    finally:
        await collector.close()


def _validate_pacing(
    batch_size: int,
    batch_delay_min: float, batch_delay_max: float,
    note_delay_min: float, note_delay_max: float,
) -> None:
    """节奏参数校验：违规直接报错，不静默兜底。"""
    if not 1 <= int(batch_size) <= MAX_BATCH_SIZE:
        raise ValueError(f"batch-size 须在 1-{MAX_BATCH_SIZE} 之间：{batch_size}")
    for name, lo, hi in (
        ("batch-delay", batch_delay_min, batch_delay_max),
        ("note-delay", note_delay_min, note_delay_max),
    ):
        if lo < 0 or hi < lo:
            raise ValueError(f"{name} 须满足 0 <= min <= max：{lo}-{hi}")
    if note_delay_min < MIN_NOTE_DELAY:
        raise ValueError(
            f"note-delay-min 不得低于 {MIN_NOTE_DELAY:.0f}s（等差节律是风控特征，"
            "小样本调试也请保持；见 docs/xhs-collection-redesign.md）"
        )


def xhs_collect_boards(
    board_ids: list[str],
    *,
    headed: bool = False,
    channel: str | None = None,
    known_ids: set[str] | None = None,
    max_items: int = MAX_SESSION_ITEMS,
    batch_size: int = DEFAULT_BATCH_SIZE,
    batch_delay_min: float = DEFAULT_BATCH_DELAY[0],
    batch_delay_max: float = DEFAULT_BATCH_DELAY[1],
    note_delay_min: float = DEFAULT_NOTE_DELAY[0],
    note_delay_max: float = DEFAULT_NOTE_DELAY[1],
) -> list[dict[str, Any]]:
    ids = [str(b).strip() for b in board_ids if str(b).strip()]
    if not ids:
        raise ValueError("至少选择一个专辑")
    for board_id in ids:
        if not re.fullmatch(r"[0-9a-f]{24}", board_id):
            raise ValueError(f"invalid board_id: {board_id!r}")
    if max_items < 1:
        raise ValueError(f"max-items 须 >= 1：{max_items}")
    _validate_pacing(batch_size, batch_delay_min, batch_delay_max, note_delay_min, note_delay_max)
    try:
        return asyncio.run(_collect(
            headless=not headed, channel=channel, board_ids=ids,
            known_ids=known_ids, max_items=max_items,
            batch_size=batch_size,
            batch_delay_min=batch_delay_min, batch_delay_max=batch_delay_max,
            note_delay_min=note_delay_min, note_delay_max=note_delay_max,
        ))
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"小红书采集失败：{exc}") from exc
