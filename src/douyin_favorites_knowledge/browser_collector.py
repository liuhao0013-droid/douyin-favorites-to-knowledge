from __future__ import annotations

import asyncio
import os
import platform
import random
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cdn_auth import remember_cdn_cookies
from .core_bridge import ProfileRegistry, profile_lock
from .media_kind import is_image_post


COLLECTION_PAGE_URL = "https://www.douyin.com/user/self?showTab=favorite_collection"
COLLECTION_API_URL = "https://www.douyin.com/aweme/v1/web/aweme/listcollection/"
# 按收藏夹（folder）同步：先列收藏夹拿 folder_id，再按 folder_id 拉条目。
COLLECTS_LIST_API_URL = "https://www.douyin.com/aweme/v1/web/collects/list/"
COLLECTS_VIDEO_API_URL = "https://www.douyin.com/aweme/v1/web/collects/video/list/"
LIKES_PAGE_URL = "https://www.douyin.com/user/self?showTab=like"
LIKES_API_URL = "https://www.douyin.com/aweme/v1/web/aweme/favorite/"
SOURCES = frozenset({"collection", "like"})
SESSION_COOKIE_NAMES = frozenset({"sessionid", "sessionid_ss", "sid_guard"})
AWEME_ID = re.compile(r"^[0-9]{6,30}$")
PROFILE_ORIGIN = "favorites"

# ---- 风控检测（对照 MediaCrawler issue #966 与抖音滑块/验证页特征）----
# 命中即终止会话：等差重试/硬冲只会加重画像。诊断表见调研文档 3.5 节。
DOUYIN_RISK_TEXT = (
    "拖动下方滑块",
    "滑块完成拼图",
    "安全验证",
    "请完成验证",
    "访问过于频繁",
    "操作过于频繁",
    "当前环境异常",
)
DOUYIN_RISK_SELECTORS = (
    ".captcha_verify_container",
    ".captcha-verify-container",
    ".secsdk-captcha-drag-icon",
    "#captcha_container",
)
# 节奏硬下限：等差节律本身是风控特征（社区验证值：分页 2s 起步）。
PAGE_DELAY_FLOOR = 1.0
ITEM_DELAY_FLOOR = 0.5


def _risk_page_signals(url: str, body_text: str) -> list[str]:
    """纯函数：判断 URL + 页面文本是否含风控特征，返回命中的信号名列表。

    selector 命中由调用方（check_risk_page）合并进来。
    """
    signals: list[str] = []
    text = body_text or ""
    if "captcha" in (url or "").lower():
        signals.append("url")
    for needle in DOUYIN_RISK_TEXT:
        if needle in text:
            signals.append("text")
            break
    return signals


def default_profile_dir() -> Path:
    override = os.environ.get("DOUYIN_FAVORITES_PROFILE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    system = platform.system()
    if system == "Darwin":
        root = Path.home() / "Library" / "Application Support"
    elif system == "Windows":
        root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return root / "douyin-favorites-to-knowledge" / "browser-profile"


def register_browser_profile(profile_dir: Path) -> Any:
    """Register the local auth profile by path only; never copy Cookie data."""
    profile_dir = Path(profile_dir).expanduser().resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    return ProfileRegistry().register_existing_profile(
        profile_dir,
        platform_name="douyin",
        origin=PROFILE_ORIGIN,
    )


def _source_item(
    raw: dict[str, Any],
    observed_at: str,
    source: str = "collection",
    source_name: str = "",
) -> dict[str, Any] | None:
    aweme_id = str(raw.get("aweme_id") or "").strip()
    if not AWEME_ID.fullmatch(aweme_id):
        return None
    description = str(raw.get("description") or raw.get("desc") or "").strip()
    title = description.splitlines()[0].strip() if description else ""
    if not title:
        title = f"Douyin favorite {aweme_id}"
    # source 字段存可读来源（收藏夹名 / \"喜欢\"），platform 才是平台身份。
    # source_name 为空时回退到采集模式 token（老行为），保证独立调用不破坏。
    readable_source = source_name.strip() or ("喜欢" if source == "like" else "收藏")
    item = {
        "aweme_id": aweme_id,
        "title": title,
        "author": str(raw.get("author") or "").strip(),
        "description": description,
        "transcript": "",
        "transcript_source": "none",
        "transcript_status": "not_requested",
        "observed_at": observed_at,
        "platform": "douyin",
        "source": readable_source,
        "play_url": str(raw.get("play_url") or "").strip(),
        "image_urls": [str(url).strip() for url in (raw.get("image_urls") or []) if str(url).strip()][:3],
        "cover_url": str(raw.get("cover_url") or "").strip(),
    }
    try:
        duration = float(raw.get("duration_seconds") or 0)
    except (TypeError, ValueError):
        duration = 0
    if duration > 0:
        item["duration_seconds"] = duration
    if is_image_post(raw):
        item["media_kind"] = "image"
    play_urls = []
    seen_urls = set()
    for url in [item["play_url"], *(raw.get("play_urls") or [])]:
        text = str(url or "").strip()
        if text and text not in seen_urls:
            seen_urls.add(text)
            play_urls.append(text)
    if len(play_urls) > 1:
        item["play_urls"] = play_urls[:4]
    return item


class BrowserCollector:
    def __init__(self, profile_dir: Path | None = None, channel: str | None = None, source: str = "collection", folder_id: str | None = None):
        if source not in SOURCES:
            raise ValueError("source must be collection or like")
        if folder_id is not None and (not isinstance(folder_id, str) or not folder_id.strip()):
            raise ValueError("folder_id must be a non-empty string when provided")
        self.profile_dir = (profile_dir or default_profile_dir()).expanduser().resolve()
        self.channel = channel
        self.source = source
        self.folder_id = folder_id.strip() if folder_id else None
        self._playwright = None
        self._context = None
        self._page = None
        self._profile_lock_cm = None
        self.profile_record = None

    async def _open_context(self, *, channel: str | None, headless: bool) -> bool:
        """E-2：按通道顺序尝试启动持久化上下文；成功返回 True。

        单独抽出来是为了可测：launch args 必须带 AutomationControlled 压制。
        """
        kwargs: dict[str, Any] = {
            "user_data_dir": str(self.profile_dir),
            "headless": headless,
            "viewport": {"width": 1280, "height": 800},
            "locale": "zh-CN",
            # E-2 webdriver 特征压制：用启动参数而非 JS 注入——
            # AutomationControlled 关掉后 navigator.webdriver 自然归 false，
            # 无 JS 修补痕迹（修补失败的痕迹比不修补更可疑）。
            "args": ["--disable-blink-features=AutomationControlled"],
            "ignore_default_args": ["--enable-automation"],
        }
        if channel:
            kwargs["channel"] = channel
        try:
            self._context = await self._playwright.chromium.launch_persistent_context(**kwargs)
            return True
        except Exception:
            self._context = None
            return False

    async def open(self, *, headless: bool) -> None:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise ValueError(
                "browser support is not installed; install the package with its browser dependencies"
            ) from exc

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        # Cross-product mutual exclusion + neutral registry (path only, no Cookie copy).
        self._profile_lock_cm = profile_lock(self.profile_dir, blocking=True, timeout=60.0)
        self._profile_lock_cm.__enter__()
        try:
            self.profile_record = register_browser_profile(self.profile_dir)
            self._playwright = await async_playwright().start()
            channels = [self.channel] if self.channel else ["chrome", "msedge", None]
            for channel in channels:
                if await self._open_context(channel=channel, headless=headless):
                    break
            if self._context is None:
                await self._playwright.stop()
                self._playwright = None
                raise ValueError(
                    "no supported browser is available; install Chrome, Edge, or Playwright Chromium"
                )
            self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        if self._context is not None:
            await self._context.close()
        if self._playwright is not None:
            await self._playwright.stop()
        self._context = None
        self._playwright = None
        self._page = None
        if self._profile_lock_cm is not None:
            self._profile_lock_cm.__exit__(None, None, None)
            self._profile_lock_cm = None

    async def navigate(self) -> None:
        if self._page is None:
            raise ValueError("browser is not open")
        target = COLLECTION_PAGE_URL if self.source == "collection" else LIKES_PAGE_URL
        await self._page.goto(target, wait_until="domcontentloaded", timeout=45_000)

    async def check_risk_page(self) -> list[str]:
        """E-1 页面级风控检测：URL/页面文本/验证组件任一命中即返回信号列表。

        HTTP 200 也可能被拦（验证页通常是 200），所以每次导航后必调。
        """
        if self._page is None:
            return []
        url = str(self._page.url or "")
        try:
            state = await self._page.evaluate(
                r"""(selectors) => ({
                    text: (document.body && document.body.innerText || ''),
                    matched: selectors.filter(s => document.querySelector(s)),
                })""",
                list(DOUYIN_RISK_SELECTORS),
            )
        except Exception:
            state = {}
        text = str((state or {}).get("text") or "")
        signals = _risk_page_signals(url, text)
        for selector in (state or {}).get("matched") or []:
            if selector not in signals:
                signals.append(str(selector))
        return signals

    async def authenticated(self) -> bool:
        if self._context is None:
            return False
        cookies = await self._context.cookies("https://www.douyin.com")
        return any(cookie.get("name") in SESSION_COOKIE_NAMES and cookie.get("value") for cookie in cookies)

    async def clear_session(self) -> None:
        if self._context is None:
            raise ValueError("browser is not open")
        await self._context.clear_cookies()
        for page in self._context.pages:
            try:
                await page.evaluate("localStorage.clear(); sessionStorage.clear()")
            except Exception:
                continue

    async def fetch_page(self, *, cursor: int, count: int) -> dict[str, Any]:
        if self._page is None:
            raise ValueError("browser is not open")
        result = await self._page.evaluate(
            r"""async ({apiUrl, cursor, count, source, folderId, collectsVideoApiUrl}) => {
                const params = new URLSearchParams({
                    device_platform: 'webapp',
                    aid: '6383',
                    channel: 'channel_pc_web',
                    cookie_enabled: String(navigator.cookieEnabled),
                    browser_language: navigator.language || 'zh-CN',
                    browser_platform: navigator.platform || '',
                    browser_name: 'Chrome',
                });
                let response;
                if (source === 'collection') {
                    let target = apiUrl;
                    if (folderId) {
                        // 指定收藏夹：2026-11-27 真机实测，端点是 collects/video/list/，
                        // 参数名 collects_id，且必须用 GET（POST 会被 ArgusSecurity 403）。
                        target = collectsVideoApiUrl;
                        params.set('collects_id', folderId);
                        params.set('count', String(count));
                        params.set('cursor', String(cursor));
                        response = await fetch(target + '?' + params.toString(), {credentials: 'include'});
                    } else {
                        // 默认全量收藏：保持上游原行为（POST + count/cursor）不动。
                        const body = new URLSearchParams({count: String(count), cursor: String(cursor)});
                        response = await fetch(target + '?' + params.toString(), {
                            method: 'POST', credentials: 'include',
                            headers: {'Content-Type': 'application/x-www-form-urlencoded'}, body: body.toString(),
                        });
                    }
                } else {
                    const scripts = [...document.scripts].map(node => node.textContent || '').join('\n');
                    const match = scripts.match(/"sec_user_id"\s*:\s*"([^"]+)"/) || scripts.match(/sec_user_id=([^&"\s]+)/);
                    if (!match) return {ok: false, error: 'sec_user_id_missing'};
                    params.set('sec_user_id', match[1]);
                    params.set('max_cursor', String(cursor));
                    params.set('count', String(count));
                    response = await fetch(apiUrl + '?' + params.toString(), {credentials: 'include'});
                }
                if (!response.ok) {
                    return {ok: false, http_status: response.status};
                }
                const data = await response.json();
                return {
                    ok: data.status_code === 0,
                    status_code: data.status_code,
                    cursor: Number(source === 'collection' ? (data.cursor || data.max_cursor || 0) : data.max_cursor || 0),
                    has_more: Boolean(data.has_more),
                    items: (data.aweme_list || data.collects || data.collection_list || data.list || []).map(item => ({
                        aweme_id: String(item.aweme_id || ''),
                        description: item.desc || '',
                        author: item.author ? item.author.nickname || '' : '',
                        play_url: item.video && item.video.play_addr && item.video.play_addr.url_list ? item.video.play_addr.url_list[0] || '' : '',
                        play_urls: (function () {
                          const lists = [];
                          const play = item.video && item.video.play_addr && item.video.play_addr.url_list;
                          const download = item.video && item.video.download_addr && item.video.download_addr.url_list;
                          if (Array.isArray(play)) lists.push(...play);
                          if (Array.isArray(download)) lists.push(...download);
                          return lists.filter(Boolean).slice(0, 4);
                        })(),
                        // Prefer original-sound style audio only. Commercial BGM music.play_url is often not speech.
                        audio_url: (function () {
                          const music = item.music || {};
                          const original = Boolean(music.is_original_sound || music.is_original || music.owner_handle || music.owner_nickname);
                          const list = (music.play_url && music.play_url.url_list) || (item.video && item.video.audio && item.video.audio.url_list) || [];
                          if (!original && !(item.video && item.video.audio && item.video.audio.url_list)) return '';
                          return list[0] || '';
                        })(),
                        duration_seconds: Number(item.video && item.video.duration || 0) / 1000,
                        aweme_type: Number(item.aweme_type || 0),
                        image_count: Array.isArray(item.images) ? item.images.length : 0,
                        image_urls: (Array.isArray(item.images) ? item.images : []).slice(0, 3).map(img => {
                          const list = (img && (img.url_list || img.download_url_list)) || [];
                          return list[0] || '';
                        }).filter(Boolean),
                        cover_url: (item.video && item.video.cover && item.video.cover.url_list && item.video.cover.url_list[0]) || '',
                    })),
                };
            }""",
            {
                "apiUrl": self.source == "collection" and COLLECTION_API_URL or LIKES_API_URL,
                "cursor": cursor,
                "count": count,
                "source": self.source,
                "folderId": self.folder_id if self.source == "collection" else None,
                "collectsVideoApiUrl": COLLECTS_VIDEO_API_URL,
            },
        )
        if not isinstance(result, dict):
            raise ValueError("Douyin returned an invalid collection response")
        return result

    async def list_folders(self) -> list[dict[str, str]]:
        """列出当前账号的收藏夹（folder_id + 名称），不输出 Cookie 或凭据。"""
        if self._page is None:
            raise ValueError("browser is not open")
        # 2026-11-27 真机实测：navigate 后需等页面脚本建立 uifid/签名上下文，
        # 立即请求会被 ArgusSecurity 403。等 3 秒再请求。
        await self._page.wait_for_timeout(3000)
        result = await self._page.evaluate(
            r"""async ({apiUrl}) => {
                const params = new URLSearchParams({
                    device_platform: 'webapp',
                    aid: '6383',
                    channel: 'channel_pc_web',
                    cookie_enabled: String(navigator.cookieEnabled),
                    browser_language: navigator.language || 'zh-CN',
                    browser_platform: navigator.platform || '',
                    browser_name: 'Chrome',
                    count: '100',
                    cursor: '0',
                });
                const response = await fetch(apiUrl + '?' + params.toString(), {credentials: 'include'});
                if (!response.ok) return {ok: false, http_status: response.status};
                const data = await response.json();
                // 2026-11-27 真机实测：真实字段是 collects_list，ID 用 collects_id_str
                // （collects_id 是大整数，JS 会丢精度，必须用字符串版）。
                const raw = data.collects_list || data.folders || data.collects || data.collection_list || data.list || [];
                return {
                    ok: data.status_code === 0,
                    status_code: data.status_code,
                    folders: raw.map(f => ({
                        folder_id: String(f.collects_id_str || f.id || f.folder_id || f.collection_id || f.cid || ''),
                        name: String(f.collects_name || f.name || f.title || ''),
                        // 2026-11-27 实测：total_number 是该收藏夹内的视频数
                        video_count: Number(f.total_number || 0),
                    })).filter(f => f.folder_id),
                };
            }""",
            {"apiUrl": COLLECTS_LIST_API_URL},
        )
        if not isinstance(result, dict) or not result.get("ok"):
            raise ValueError("Douyin folder list access failed; login again and retry")
        return [
            {
                "folder_id": str(f["folder_id"]),
                "name": str(f.get("name") or ""),
                "video_count": int(f.get("video_count") or 0),
            }
            for f in (result.get("folders") or [])
            if isinstance(f, dict) and f.get("folder_id")
        ]

    async def refresh_play_urls(self, aweme_id: str) -> list[str]:
        """Ask the logged-in page for a fresh play URL before the window closes."""
        if self._page is None or not AWEME_ID.fullmatch(aweme_id):
            return []
        result = await self._page.evaluate(
            """async ({awemeId}) => {
                const params = new URLSearchParams({
                    aweme_id: awemeId,
                    aid: '6383',
                    channel: 'channel_pc_web',
                });
                const response = await fetch(
                    'https://www.douyin.com/aweme/v1/web/aweme/detail/?' + params.toString(),
                    {credentials: 'include'}
                );
                if (!response.ok) return [];
                const data = await response.json();
                const video = data.aweme_detail && data.aweme_detail.video;
                if (!video) return [];
                const lists = [];
                const play = video.play_addr && video.play_addr.url_list;
                const download = video.download_addr && video.download_addr.url_list;
                if (Array.isArray(play)) lists.push(...play);
                if (Array.isArray(download)) lists.push(...download);
                return lists.filter(Boolean).slice(0, 4);
            }""",
            {"awemeId": aweme_id},
        )
        if not isinstance(result, list):
            return []
        return [str(url).strip() for url in result if str(url).strip()][:4]


def raise_if_risk(signals: list[str]) -> None:
    """命中风控信号即终止会话：不重试、不退避（重试只会加重画像）。"""
    if signals:
        names = ", ".join(signals)
        raise ValueError(
            f"Douyin risk-control page detected ({names}); "
            "stop this session, retry later or complete verification manually"
        )


async def _login(*, timeout_seconds: int, channel: str | None, source: str = "collection") -> dict[str, Any]:
    collector = BrowserCollector(channel=channel, source=source)
    await collector.open(headless=False)
    try:
        await collector.navigate()
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            if await collector.authenticated():
                result = await collector.fetch_page(cursor=0, count=1)
                if result.get("ok"):
                    return {"status": "authenticated"}
            await asyncio.sleep(2)
        raise ValueError("login was not completed before the timeout")
    finally:
        await collector.close()


def login_browser(*, timeout_seconds: int = 300, channel: str | None = None, source: str = "collection") -> dict[str, Any]:
    if timeout_seconds < 10:
        raise ValueError("login timeout must be at least 10 seconds")
    try:
        return asyncio.run(_login(timeout_seconds=timeout_seconds, channel=channel, source=source))
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("browser login failed; close the login window and retry") from exc


async def _status(*, channel: str | None) -> dict[str, Any]:
    collector = BrowserCollector(channel=channel)
    await collector.open(headless=True)
    try:
        await collector.navigate()
        if not await collector.authenticated():
            return {"status": "login_required"}
        result = await collector.fetch_page(cursor=0, count=1)
        return {"status": "authenticated" if result.get("ok") else "login_required"}
    finally:
        await collector.close()


def browser_status(*, channel: str | None = None) -> dict[str, Any]:
    try:
        return asyncio.run(_status(channel=channel))
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("browser status check failed; close other sync processes and retry") from exc


async def _logout(*, channel: str | None) -> dict[str, Any]:
    collector = BrowserCollector(channel=channel)
    await collector.open(headless=True)
    try:
        await collector.clear_session()
        return {"status": "logged_out"}
    finally:
        await collector.close()


def logout_browser(*, channel: str | None = None) -> dict[str, Any]:
    try:
        return asyncio.run(_logout(channel=channel))
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("browser logout failed; close other sync processes and retry") from exc


async def _refresh_video_urls(
    collector: BrowserCollector,
    items: list[dict[str, Any]],
    *,
    skip_ids: set[str] | None = None,
    item_delay: tuple[float, float] = (1.0, 3.0),
) -> int:
    """Refresh play URLs; skip ids already in the ledger (D-1 pre-filter).

    Returns the number of items skipped without the detail request.
    """
    refresh = getattr(collector, "refresh_play_urls", None)
    if refresh is None:
        return 0
    skip = skip_ids or set()
    skipped = 0
    for item in items:
        if item.get("media_kind") == "image":
            continue
        aweme_id = str(item.get("aweme_id") or "")
        if aweme_id in skip:
            # 已入库条目跳过 detail 请求（省请求即省画像暴露）。
            skipped += 1
            continue
        try:
            fresh = await refresh(aweme_id)
        except Exception:
            continue
        if not isinstance(fresh, list) or not fresh:
            continue
        item["play_url"] = fresh[0]
        if len(fresh) > 1:
            item["play_urls"] = fresh[:4]
        # 条间随机延迟（E-3）：固定短间隔的等差节律是风控特征。
        await asyncio.sleep(random.uniform(*item_delay))
    return skipped


async def _remember_cdn_cookies(collector: BrowserCollector) -> None:
    """Copy CDN cookies into this process. They are not written to notes or logs."""
    context = getattr(collector, "_context", None)
    if context is None:
        return
    try:
        cookies = await context.cookies()
    except Exception:
        return
    if isinstance(cookies, list):
        remember_cdn_cookies(cookies)


async def _collect(
    *,
    max_items: int,
    interactive_login: bool,
    headed: bool,
    channel: str | None,
    source: str = "collection",
    folder_id: str | None = None,
    folder_names: dict[str, str] | None = None,
    known_ids: set[str] | None = None,
    force_refresh: bool = False,
    page_delay: tuple[float, float] = (2.0, 6.0),
    item_delay: tuple[float, float] = (1.0, 3.0),
) -> list[dict[str, Any]]:
    collector = BrowserCollector(channel=channel, source=source, folder_id=folder_id)
    await collector.open(headless=not headed)
    try:
        await collector.navigate()
        raise_if_risk(await collector.check_risk_page())
        if not await collector.authenticated():
            await collector.close()
            if not interactive_login:
                raise ValueError("Douyin login is required; run the login command first")
            await _login(timeout_seconds=300, channel=channel, source=source)
            collector = BrowserCollector(channel=channel, source=source, folder_id=folder_id)
            await collector.open(headless=not headed)
            await collector.navigate()
            raise_if_risk(await collector.check_risk_page())

        # 2026-11-27 真机实测：navigate 后立即 fetch 会被 ArgusSecurity 403，
        # 需等页面脚本建立 uifid/签名上下文（与 list_folders 同一问题）。
        await collector._page.wait_for_timeout(3000)

        observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        collected: dict[str, dict[str, Any]] = {}
        cursor = 0
        seen_cursors: set[int] = set()
        while len(collected) < max_items:
            page_size = min(20, max_items - len(collected))
            result = await collector.fetch_page(cursor=cursor, count=page_size)
            if not result.get("ok"):
                # 先查是不是被拦（HTTP 200 也可能被拦，见 check_risk_page）。
                raise_if_risk(await collector.check_risk_page())
                raise ValueError("Douyin collection access failed; login again and retry")
            items = result.get("items")
            if not isinstance(items, list):
                raise ValueError("Douyin returned an invalid collection item list")
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                readable = (folder_names or {}).get(str(folder_id or ""), "") if source == "collection" else ""
                item = _source_item(raw, observed_at, source, source_name=readable)
                if item is not None:
                    collected[item["aweme_id"]] = item
                    if len(collected) >= max_items:
                        break
            if not result.get("has_more") or not items:
                break
            next_cursor = int(result.get("cursor") or 0)
            if next_cursor in seen_cursors or next_cursor == cursor:
                raise ValueError("Douyin collection pagination stopped advancing")
            seen_cursors.add(cursor)
            cursor = next_cursor
            # 分页间随机延迟（D-2/E-3）：固定 0.5s 等差节律是风控特征。
            await asyncio.sleep(random.uniform(*page_delay))
        items = list(collected.values())
        await _refresh_video_urls(
            collector,
            items,
            skip_ids=None if force_refresh else (known_ids or set()),
            item_delay=item_delay,
        )
        await _remember_cdn_cookies(collector)
        return items
    finally:
        await collector.close()


def collect_browser_favorites(
    *,
    max_items: int = 200,
    interactive_login: bool = True,
    headed: bool = False,
    channel: str | None = None,
    source: str = "collection",
    folder_id: str | None = None,
    folder_ids: list[str] | None = None,
    folder_names: dict[str, str] | None = None,
    known_ids: set[str] | None = None,
    force_refresh: bool = False,
    page_delay: tuple[float, float] = (2.0, 6.0),
    item_delay: tuple[float, float] = (1.0, 3.0),
) -> list[dict[str, Any]]:
    if max_items < 1 or max_items > 10_000:
        raise ValueError("max_items must be between 1 and 10000")
    if source not in SOURCES:
        raise ValueError("source must be collection or like")
    # 节奏校验：等差节律是风控特征，硬下限不许压（对照调研文档 3.5 节）。
    for name, bounds, floor in (
        ("page-delay", page_delay, PAGE_DELAY_FLOOR),
        ("item-delay", item_delay, ITEM_DELAY_FLOOR),
    ):
        if bounds[0] < floor:
            raise ValueError(
                f"{name}-min must be at least {floor:g} seconds; "
                "uniform fast intervals are a risk-control signal"
            )
        if bounds[0] > bounds[1]:
            raise ValueError(f"{name}-min must not exceed {name}-max")
    # Normalize single folder_id and multiple folder_ids into one list.
    selected = list(folder_ids or [])
    if folder_id:
        selected.append(folder_id)
    selected = [str(fid).strip() for fid in selected if str(fid).strip()]
    if selected and source != "collection":
        raise ValueError("--folder-id only applies to source=collection")
    targets: list[str | None] = selected or [None]
    try:
        merged: dict[str, dict[str, Any]] = {}
        for fid in targets:
            for item in asyncio.run(
                _collect(
                    max_items=max_items,
                    interactive_login=interactive_login,
                    headed=headed,
                    channel=channel,
                    source=source,
                    folder_id=fid,
                    folder_names=folder_names,
                    known_ids=known_ids,
                    force_refresh=force_refresh,
                    page_delay=page_delay,
                    item_delay=item_delay,
                )
            ):
                merged[item["aweme_id"]] = item
        items = list(merged.values())
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("browser collection failed; close other sync processes and retry") from exc
    if headed:
        print("名单已抓完，浏览器窗口已关闭。接下来做转写。窗口关掉不是闪退。", file=sys.stderr)
    return items


def list_douyin_folders(*, headed: bool = False, channel: str | None = None) -> list[dict[str, str]]:
    """列出当前登录账号的抖音收藏夹，返回 folder_id 和名称，不含任何凭据。"""
    async def _run() -> list[dict[str, str]]:
        collector = BrowserCollector(channel=channel, source="collection")
        await collector.open(headless=not headed)
        try:
            await collector.navigate()
            if not await collector.authenticated():
                raise ValueError("Douyin login is required; run the login command first")
            return await collector.list_folders()
        finally:
            await collector.close()

    try:
        return asyncio.run(_run())
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("browser folder listing failed; close other sync processes and retry") from exc
