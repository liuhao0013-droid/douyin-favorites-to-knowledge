from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

from .adapters import load_adapter
from .bailian import check_environment as check_bailian_environment
from .bailian import transcribe as transcribe_with_bailian
from .browser_collector import browser_status, collect_browser_favorites, list_douyin_folders, login_browser, logout_browser
from .xhs_collector import xhs_collect_boards, xhs_list_boards, xhs_login
from .config import Config, StageConfig, default_config_path, default_xhs_config_path, load_config
from .local_whisper import check_environment as check_local_whisper_environment
from .knowledge_setup import initialize_obsidian, write_feishu_fields_template
from .local_whisper import transcribe as transcribe_with_local_whisper
from .provider_discovery import discover as discover_providers
from .siliconflow import check_environment as check_siliconflow_environment
from .siliconflow import transcribe as transcribe_with_siliconflow
from .security import safe_error_message
from .summary_provider import (
    DEFAULT_ENDPOINT,
    DEFAULT_MAX_CHARS,
    DEFAULT_MODEL,
    add_user_terms,
    check_environment,
    generate_summary,
    proofread_free,
    set_user_terms_path,
)
from .siliconflow_vision import read_screen
from .vision_policy import vision_enabled
from .workflow import (
    _content_hash,
    _frontmatter_string,
    _hash_matches_ledger,
    _ledger_key,
    _replace_frontmatter_string,
    _rewrite_content_hash,
    analyze_pending,
    apply_summary,
    atomic_write_json,
    atomic_write_text,
    build_approval,
    build_review,
    find_note_by_aweme_id,
    LEGACY_SOURCES,
    load_ledger,
    normalize_item,
    note_transcript,
    promote,
    read_input,
    read_review,
    resolve_note_path,
    scan_note_index,
)

DEFAULT_MAX_DAILY_AUDIO_SECONDS = 3600
DEFAULT_MAX_DAILY_ITEMS = 100


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="将已授权的抖音收藏静默同步到本地知识库")
    root.add_argument("--config", type=Path, help="可选配置路径；setup 后通常不需要填写")
    commands = root.add_subparsers(dest="command", required=True)

    setup = commands.add_parser("setup", help="完成首次配置并登录抖音")
    setup.add_argument("--knowledge-dir", type=Path, help="Markdown 或 Obsidian 知识库目录")
    setup.add_argument("--skip-login", action="store_true", help="只创建配置，暂不打开登录页")
    setup.add_argument("--force", action="store_true", help="覆盖已有配置并重新选择知识库")
    setup.add_argument("--timeout", type=int, default=300, help="等待登录的秒数")
    setup.add_argument("--browser-channel", help="Playwright 浏览器通道，如 chrome 或 msedge")
    transcription = setup.add_mutually_exclusive_group()
    transcription.add_argument(
        "--transcription",
        choices=("siliconflow", "cloud", "bailian", "local", "none"),
        help=(
            "非交互时明确选择：siliconflow（推荐，抖音 CDN 主路径）、"
            "bailian（URL-ASR，对 douyinvod 常失败）、local（本地 Whisper）或 none；"
            "cloud 现为 siliconflow 别名（旧文档里 cloud=百炼已废弃）"
        ),
    )

    login = commands.add_parser("login", help="打开本地浏览器并保存授权登录状态")
    login.add_argument("--timeout", type=int, default=300, help="等待登录的秒数")
    login.add_argument("--browser-channel", help="Playwright 浏览器通道，如 chrome 或 msedge")
    login.add_argument("--source", choices=("collection", "like"), default="collection")

    status = commands.add_parser("status", help="检查已保存的浏览器登录状态，不输出会话内容")
    status.add_argument("--browser-channel", help="Playwright 浏览器通道，如 chrome 或 msedge")

    logout = commands.add_parser("logout", help="清除本地保存的抖音浏览器会话")
    logout.add_argument("--browser-channel", help="Playwright 浏览器通道，如 chrome 或 msedge")

    list_folders_cmd = commands.add_parser("list-folders", help="列出当前账号的抖音收藏夹、视频数与 folder_id")
    list_folders_cmd.add_argument("--headed", action="store_true", help="列出时保持浏览器可见")
    list_folders_cmd.add_argument("--browser-channel", help="Playwright 浏览器通道，如 chrome 或 msedge")

    setup_folders = commands.add_parser("setup-folders", help="首次登录后选择要同步的收藏夹，写入本机配置")
    setup_folders.add_argument("--select", help="要同步的 folder_id，逗号分隔；不传则交互式选择")
    setup_folders.add_argument("--headed", action="store_true", help="列出时保持浏览器可见")
    setup_folders.add_argument("--browser-channel", help="Playwright 浏览器通道，如 chrome 或 msedge")

    commands.add_parser("check-config", help="检查配置并显示已启用模式，不输出敏感信息")

    obsidian = commands.add_parser("configure-obsidian", help="初始化 Obsidian 默认模板并切换知识库目录")
    obsidian.add_argument("--vault", type=Path, required=True, help="用户选择的 Obsidian Vault 目录")
    obsidian.add_argument("--subdir", default="抖音知识库", help="Vault 内知识库子目录")

    feishu = commands.add_parser("configure-feishu", help="配置可选飞书通知或生成多维表字段模板")
    feishu.add_argument("--mode", choices=("webhook", "bitable-existing", "bitable-new"), required=True)

    sync = commands.add_parser("sync", help="扫描新增收藏并静默写入知识库")
    _add_sync_arguments(sync)
    _add_douyin_pacing_arguments(sync)
    sync.add_argument("--yes", action="store_true", help="兼容旧版本；同步默认已静默写入")
    sync.add_argument(
        "--list-drift",
        action="store_true",
        help="一次列出已入库条目的全部漂移，不写入知识库，也不在第一条冲突处停下",
    )

    daily = commands.add_parser("daily", help="同步并生成当天 Markdown 日报")
    _add_sync_arguments(daily)
    _add_douyin_pacing_arguments(daily)
    daily.add_argument("--date", type=date.fromisoformat, help="日报日期（YYYY-MM-DD，默认今天）")

    scan = commands.add_parser("scan", help="生成待审核清单，不修改知识库")
    source = scan.add_mutually_exclusive_group()
    source.add_argument("--input", type=Path, help="包含收藏条目的 JSON 列表或对象")
    source.add_argument("--collector", help="module:function 格式的 collector adapter")
    source.add_argument("--browser", action="store_true", help="使用内置授权浏览器 collector")
    scan.add_argument("--enricher", help="可选的单条内容增强 adapter，格式为 module:function")
    scan.add_argument("--source-label", help="写入审核清单的非敏感来源标签")
    scan.add_argument("--review", type=Path, required=True, help="待审核清单输出路径")
    scan.add_argument("--max-items", type=int, default=200, help="浏览器单次最多采集条数")
    scan.add_argument("--headed", action="store_true", help="采集时保持浏览器可见")
    scan.add_argument("--no-login-prompt", action="store_true", help="登录失效时直接失败，不打开登录页")
    scan.add_argument("--browser-channel", help="Playwright 浏览器通道，如 chrome 或 msedge")
    scan.add_argument("--dry-run", action="store_true", help="只校验和汇总，不写入文件")
    scan.add_argument("--source", choices=("collection", "like"), default="collection", help="内置浏览器采集的来源")
    scan.add_argument("--folder-id", help="只采集指定抖音收藏夹；先用 list-folders 查看 folder_id")

    review = commands.add_parser("review", help="校验待审核清单，并按明确选择生成批准文件")
    review.add_argument("--review", type=Path, required=True)
    review.add_argument("--approval", type=Path)
    selection = review.add_mutually_exclusive_group()
    selection.add_argument("--approve-all", action="store_true")
    selection.add_argument("--approve", action="append", default=[], metavar="AWEME_ID")
    review.add_argument("--dry-run", action="store_true", help="只校验批准选择，不写入批准文件")

    promote_cmd = commands.add_parser("promote", help="原子写入已批准笔记和防重账本")
    promote_cmd.add_argument("--review", type=Path, required=True)
    promote_cmd.add_argument("--approval", type=Path, required=True)
    promote_cmd.add_argument("--notifier", help="提交后可选通知 adapter，格式为 module:function")
    promote_cmd.add_argument("--dry-run", action="store_true", help="只校验事务，不写入知识库")

    analyze_pending = commands.add_parser(
        "analyze-pending",
        help="列出待 agent 分析的笔记（含转录），无需任何 API key",
    )
    analyze_pending.add_argument(
        "--include-summarized", action="store_true", help="连已带摘要的笔记一起列出"
    )

    analyze_apply = commands.add_parser(
        "analyze-apply",
        help="把 agent 生成的摘要幂等写入笔记 H1 下方，不碰 frontmatter 与防重账本",
    )
    analyze_target = analyze_apply.add_mutually_exclusive_group(required=True)
    analyze_target.add_argument("--aweme-id", help="按 aweme_id 定位笔记")
    analyze_target.add_argument("--note", type=Path, help="按笔记文件路径直接定位")
    analyze_summary = analyze_apply.add_mutually_exclusive_group(required=True)
    analyze_summary.add_argument("--summary", help="摘要正文（Markdown 纯文本）")
    analyze_summary.add_argument("--summary-file", type=Path, help="从文件读取摘要正文")
    analyze_apply.add_argument("--dry-run", action="store_true", help="只预览写入结果，不落盘")

    analyze_auto = commands.add_parser(
        "analyze-auto",
        help="用 OpenAI 兼容接口自动生成摘要并写入（默认硅基流动；需环境变量 API key）",
    )
    analyze_auto.add_argument(
        "--aweme-id", help="只处理指定条目；不填则处理全部待摘要笔记"
    )
    analyze_auto.add_argument(
        "--model", default=DEFAULT_MODEL, help=f"聊天模型名（默认 {DEFAULT_MODEL}）"
    )
    analyze_auto.add_argument(
        "--endpoint", default=DEFAULT_ENDPOINT, help="OpenAI 兼容 chat/completions 地址"
    )
    analyze_auto.add_argument(
        "--max-chars", type=int, default=DEFAULT_MAX_CHARS, help="送模型的转录最大字符数"
    )
    analyze_auto.add_argument(
        "--force", action="store_true", help="连已有摘要的笔记也重新生成"
    )
    analyze_auto.add_argument("--dry-run", action="store_true", help="只生成预览，不写笔记")

    # ---- 手动改过笔记后把账本 hash 对齐 ----
    rehash_cmd = commands.add_parser(
        "rehash",
        help="手动改过笔记转录/正文后，把笔记当前版本的 hash 写回账本（默认只预览）",
    )
    rehash_cmd.add_argument("--config", type=Path, help="可选配置路径")
    rehash_cmd.add_argument("--aweme-id", help="只处理指定条目；不填则检查全部笔记")
    rehash_cmd.add_argument(
        "--apply", action="store_true",
        help="真正写回账本；不加只打印漂移清单（推荐先预览）",
    )

    # ---- 免费双模型共识校对：刷存量转录错别字 ----
    proofread_cmd = commands.add_parser(
        "proofread",
        help="对已入库笔记的转录跑免费双模型共识校对（R1-0528 + Xing4.0-29B）",
    )
    proofread_cmd.add_argument("--config", type=Path, help="可选配置路径")
    proofread_cmd.add_argument(
        "--aweme-id", help="只处理指定条目；不填则处理知识库目录下全部带转录笔记"
    )
    proofread_cmd.add_argument(
        "--skip-done", action="store_true",
        help="跳过带 +free_consensus 标记的笔记（不推荐：模型输出有随机性，重跑可补漏）",
    )
    proofread_cmd.add_argument(
        "--force", action="store_true",
        help="兼容旧用法；现在默认就会重跑已校对笔记，此参数无需再传",
    )
    proofread_cmd.add_argument("--dry-run", action="store_true", help="只打印计划，不写笔记与账本")

    # ---- 小红书收藏专辑同步（独立配置/账本/登录态；专辑名绝不写死）----
    xhs_setup_cmd0 = commands.add_parser("xhs-setup", help="初始化小红书独立配置（目录+账本+转录）")
    xhs_setup_cmd0.add_argument("--knowledge-dir", type=Path, help="小红书笔记目录；不传则交互提示你指定")
    xhs_setup_cmd0.add_argument("--transcription", choices=("siliconflow", "none"), default="siliconflow")
    xhs_setup_cmd0.add_argument("--force", action="store_true", help="覆盖已有小红书配置")

    xhs_login_cmd = commands.add_parser("xhs-login", help="扫码登录小红书并保存独立会话")
    xhs_login_cmd.add_argument("--timeout", type=int, default=300, help="等待登录的秒数")
    xhs_login_cmd.add_argument("--browser-channel", help="Playwright 浏览器通道")

    xhs_boards_cmd = commands.add_parser("xhs-list-boards", help="扫描当前账号全部收藏专辑（名字+条数+id）")
    xhs_boards_cmd.add_argument("--headed", action="store_true", help="列出时保持浏览器可见")
    xhs_boards_cmd.add_argument("--browser-channel", help="Playwright 浏览器通道")

    xhs_setup_cmd = commands.add_parser("xhs-setup-boards", help="选择要同步的专辑并写入独立配置")
    xhs_setup_cmd.add_argument("--select", help="要同步的 board_id，逗号分隔；不传则交互式选择")
    xhs_setup_cmd.add_argument("--headed", action="store_true", help="列出时保持浏览器可见")
    xhs_setup_cmd.add_argument("--browser-channel", help="Playwright 浏览器通道")

    xhs_sync = commands.add_parser("xhs-sync", help="同步已勾选的小红书专辑到独立知识库目录")
    _add_sync_arguments(xhs_sync)
    # 小红书路径的节奏参数（阶梯校准生产档，见 docs/xhs-collection-redesign.md）
    xhs_sync.set_defaults(max_items=50)
    xhs_sync.add_argument(
        "--batch-size", type=int, default=10,
        help="每批采集条数，批满后批间长停（默认 10）",
    )
    xhs_sync.add_argument(
        "--batch-delay-min", type=float, default=120.0, help="批间随机延迟下界秒数")
    xhs_sync.add_argument(
        "--batch-delay-max", type=float, default=240.0, help="批间随机延迟上界秒数")
    xhs_sync.add_argument(
        "--note-delay-min", type=float, default=40.0,
        help="条间随机延迟下界秒数（硬下限 30，等差节律是风控特征）")
    xhs_sync.add_argument(
        "--note-delay-max", type=float, default=70.0, help="条间随机延迟上界秒数")
    xhs_sync.add_argument(
        "--force-refresh", action="store_true",
        help="忽略账本强制重抓全部笔记详情页（内容漂移全量复核用；仍受分批限速约束）",
    )
    xhs_sync.add_argument(
        "--list-drift", action="store_true",
        help="列出已入库条目的漂移，不写入知识库",
    )
    return root


def _add_sync_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("--max-items", type=int, default=200, help="浏览器单次最多采集条数")
    command.add_argument("--headed", action="store_true", help="采集时保持浏览器可见")
    command.add_argument("--no-login-prompt", action="store_true", help="登录失效时直接失败，不打开登录页")
    command.add_argument("--browser-channel", help="Playwright 浏览器通道，如 chrome 或 msedge")
    command.add_argument("--dry-run", action="store_true", help="只显示新增候选，不写入知识库")
    command.add_argument("--source", choices=("collection", "like"), default="collection", help="默认收藏；喜欢需明确选择")
    command.add_argument("--folder-id", help="只同步指定抖音收藏夹的 folder_id；用 list-folders 查看")
    command.add_argument(
        "--no-summary", action="store_true",
        help="入库后跳过自动生成摘要（默认生成；需 SILICONFLOW_API_KEY）",
    )


def _add_douyin_pacing_arguments(command: argparse.ArgumentParser) -> None:
    """抖音浏览器路线的节奏参数（D-2/E-3，对照调研文档 3.5 节）。

    等差节律是风控特征：条间/分页间随机延迟带硬下限，由采集器再校验一次。
    """
    command.add_argument(
        "--force-refresh", action="store_true",
        help="忽略账本强制刷新全部 play_url（内容漂移全量复核用；仍受分页限速约束）",
    )
    command.add_argument(
        "--page-delay-min", type=float, default=2.0,
        help="分页请求间随机延迟下界秒数（硬下限 1）")
    command.add_argument(
        "--page-delay-max", type=float, default=6.0,
        help="分页请求间随机延迟上界秒数")
    command.add_argument(
        "--item-delay-min", type=float, default=1.0,
        help="条间 play_url 刷新随机延迟下界秒数（硬下限 0.5）")
    command.add_argument(
        "--item-delay-max", type=float, default=3.0,
        help="条间 play_url 刷新随机延迟上界秒数")


def _print(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _config_summary(config: Config) -> dict:
    stages = {}
    for stage in (config.transcription, config.analysis, config.notification):
        status = {"enabled": stage.enabled, "provider": stage.provider}
        if stage.model:
            status["model"] = stage.model
        stages[stage.name] = status
    readiness = None
    pricing = None
    if config.transcription.enabled and config.transcription.provider == "siliconflow":
        readiness = check_siliconflow_environment()
        pricing = {
            "currency": "CNY",
            "model": "FunAudioLLM/SenseVoiceSmall",
            "provider": "siliconflow",
            "list_price_label": "免费",
            "list_price_as_of": "2026-08-05",
            "official_pricing": "https://siliconflow.cn/pricing",
            "official_console": "https://cloud.siliconflow.cn/account/ak",
            "referral_signup": "https://cloud.siliconflow.cn/i/1srulim9",
            "note": (
                "抖音 CDN 推荐主路径：本机带 Referer 下载后上传。"
                "截至 2026-08-05 官方价格页标注 SenseVoiceSmall 为免费；价格会变，"
                "以 https://siliconflow.cn/pricing 与控制台账单为准，不承诺永久免费。注册推荐链接：https://cloud.siliconflow.cn/i/1srulim9。"
            ),
        }
    if config.transcription.enabled and config.transcription.provider == "bailian":
        readiness = check_bailian_environment()
        pricing = {
            "currency": "CNY",
            "model": "qwen3-asr-flash",
            "unit_rmb_per_second": 0.00022,
            "estimated_rmb_per_minute": 0.0132,
            "estimated_audio_minutes_per_10_rmb": 757.6,
            "estimated_audio_hours_per_10_rmb": 12.63,
            "north_china_2_free_seconds": 36000,
            "official_pricing": "https://help.aliyun.com/zh/model-studio/model-pricing",
            "note": "URL-ASR；抖音 douyinvod CDN 服务端常拉不到。价格页以控制台账单为准。",
        }
    if config.transcription.enabled and config.transcription.provider == "local_whisper":
        readiness = check_local_whisper_environment()
    return {
        "status": "valid" if readiness is None else ("ready" if readiness["ready"] else "action_required"),
        "schema_version": config.raw["schema_version"],
        "mode": config.mode,
        "drift_policy": config.drift_policy,
        "stages": stages,
        **({"transcription_readiness": readiness} if readiness is not None else {}),
        **({"cloud_transcription_pricing": pricing} if pricing is not None else {}),
        "provider_discovery": discover_providers(),
    }


def _transcription_next_step(transcription: str) -> str | None:
    if transcription == "siliconflow":
        readiness = check_siliconflow_environment()
        if not readiness["ready"]:
            return (
                "SiliconFlow 转录尚未就绪：① 打开推荐注册页 https://cloud.siliconflow.cn/i/1srulim9 "
                "② 控制台创建 Key https://cloud.siliconflow.cn/account/ak "
                "③ export SILICONFLOW_API_KEY='…'（或写入 ~/.hermes/.env）后执行 check-config。"
            )
    if transcription == "bailian":
        readiness = check_bailian_environment()
        if not readiness["ready"]:
            return "百炼转录尚未就绪：设置 DASHSCOPE_API_KEY，并运行 python -m pip install '.[bailian-asr]'，然后执行 check-config。注意：抖音 CDN 上百炼 URL-ASR 常失败，优先 SiliconFlow（注册：https://cloud.siliconflow.cn/i/1srulim9）。"
    if transcription == "local":
        readiness = check_local_whisper_environment()
        if not readiness["ready"]:
            return "本地转录尚未就绪：安装 ffmpeg 与 python -m pip install '.[local-asr]'；首次同步会下载模型。"
    return None


def _config_payload(config_path: Path, knowledge_dir: Path, transcription: str) -> dict:
    # cloud 历史别名曾指向 bailian；2.2+ 改为 siliconflow（抖音真实可用主路径）
    transcription = "siliconflow" if transcription == "cloud" else transcription
    provider = {
        "siliconflow": "siliconflow",
        "bailian": "bailian",
        "local": "local_whisper",
        "none": "none",
    }[transcription]
    model = {
        "siliconflow": "FunAudioLLM/SenseVoiceSmall",
        "bailian": "qwen3-asr-flash",
        "local": "small",
        "none": "",
    }[transcription]
    if provider == "bailian":
        options = {
            "max_daily_audio_seconds": DEFAULT_MAX_DAILY_AUDIO_SECONDS,
            "max_daily_items": DEFAULT_MAX_DAILY_ITEMS,
        }
    elif provider in {"siliconflow", "local_whisper"}:
        options: dict[str, Any] = {"max_media_bytes": 512 * 1024 * 1024}
        if provider == "siliconflow":
            options["vision"] = {
                "enabled": False,
                "ocr_model": "PaddlePaddle/PaddleOCR-VL-1.5",
                "scene_model": "Qwen/Qwen3-VL-32B-Instruct",
                "max_daily_items": 20,
                "max_output_length": 400,
            }
    else:
        options = {}
    return {
        "schema_version": 2,
        "mode": "full" if transcription != "none" else "light",
        "knowledge_dir": str(knowledge_dir.expanduser().resolve()),
        "ledger_path": str((config_path.parent / "state" / "ledger.sqlite3").resolve()),
        "transcription": (
            {
                "enabled": True,
                "provider": provider,
                "model": model,
                "options": options,
            }
            if transcription != "none"
            else {"enabled": False, "provider": "none"}
        ),
        "analysis": {"enabled": False, "provider": "none"},
        "notification": {"enabled": False, "provider": "none"},
    }


def _choose_transcription(args: argparse.Namespace) -> str:
    if args.transcription:
        return "siliconflow" if args.transcription == "cloud" else args.transcription
    discovery = discover_providers()
    label = {
        "siliconflow": "SiliconFlow（抖音 CDN 推荐）",
        "bailian": "百炼 URL-ASR（抖音 CDN 常失败）",
        "local": "本地 Whisper",
    }.get(discovery["recommended"], "SiliconFlow（抖音 CDN 推荐）")
    prompt = (
        f"本机检测（不会读取密钥、下载模型或产生费用）：推荐 {label}。\n"
        "选择转录方案：\n"
        "  1. SiliconFlow 云端（推荐，需 SILICONFLOW_API_KEY；本机 Referer 下载后上传 SenseVoice）\n"
        "  2. 百炼 URL-ASR（可选，需 DASHSCOPE_API_KEY；抖音 douyinvod 服务端常拉不到）\n"
        "  3. 本地 Whisper（无 API 费用；首次约下载 500 MB 模型，需要 ffmpeg）\n"
        "  4. 暂不转录（只保存标题、描述与链接）\n"
        "选择 [1/2/3/4，默认 1]: "
    )
    try:
        answer = input(prompt).strip().lower()
    except EOFError as exc:
        raise ValueError(
            "非交互安装请明确使用 setup --transcription siliconflow|bailian|local|none"
        ) from exc
    choices = {
        "": "siliconflow",
        "1": "siliconflow",
        "siliconflow": "siliconflow",
        "cloud": "siliconflow",
        "2": "bailian",
        "bailian": "bailian",
        "3": "local",
        "local": "local",
        "4": "none",
        "none": "none",
    }
    if answer not in choices:
        raise ValueError("转录方案只能选择 1/2/3/4 或 siliconflow|bailian|local|none")
    return choices[answer]


def _setup(args: argparse.Namespace) -> int:
    config_path = (args.config or default_config_path()).expanduser().resolve()
    if config_path.exists() and not args.force:
        if args.knowledge_dir is not None:
            raise ValueError("配置已存在；更换知识库目录请使用 setup --force")
        config = load_config(config_path)
    else:
        default_knowledge = Path.home() / "Douyin Knowledge"
        knowledge_dir = args.knowledge_dir
        if knowledge_dir is None:
            try:
                answer = input(f"知识库目录 [{default_knowledge}]: ").strip()
            except EOFError as exc:
                raise ValueError("非交互安装请使用 setup --knowledge-dir 指定知识库目录") from exc
            knowledge_dir = Path(answer).expanduser() if answer else default_knowledge
        transcription = _choose_transcription(args)
        atomic_write_json(config_path, _config_payload(config_path, knowledge_dir, transcription))
        config = load_config(config_path)

    transcription = {
        "bailian": "bailian",
        "local_whisper": "local",
        "none": "none",
    }.get(config.transcription.provider, config.transcription.provider)

    login_status = "skipped"
    if not args.skip_login:
        login_status = login_browser(
            timeout_seconds=args.timeout,
            channel=args.browser_channel,
        )["status"]
    next_step = _transcription_next_step(transcription)
    payload = {
        "status": "ready",
        "login": login_status,
        "transcription": transcription,
        "provider_discovery": discover_providers(),
        **({"next_step": next_step} if next_step else {}),
    }
    if transcription == "siliconflow" and next_step:
        payload["siliconflow_referral_url"] = "https://cloud.siliconflow.cn/i/1srulim9"
        payload["siliconflow_console_url"] = "https://cloud.siliconflow.cn/account/ak"
        if sys.stdin.isatty():
            print("—— SiliconFlow 配置（抖音推荐）——", file=sys.stderr)
            print("  ① 推荐注册/登录：https://cloud.siliconflow.cn/i/1srulim9", file=sys.stderr)
            print("  ② 控制台建 Key：https://cloud.siliconflow.cn/account/ak", file=sys.stderr)
            print("  ③ export SILICONFLOW_API_KEY='…' 或写入 ~/.hermes/.env 后重启", file=sys.stderr)
            try:
                ans = input("是否打开推荐注册页？[Y/n] ").strip().lower()
            except EOFError:
                ans = "n"
            if ans not in {"n", "no"}:
                try:
                    import webbrowser

                    webbrowser.open("https://cloud.siliconflow.cn/i/1srulim9")
                    print("已尝试打开浏览器。", file=sys.stderr)
                except Exception:
                    print("无法自动打开，请手动访问推荐注册页。", file=sys.stderr)
    _print(payload)
    return 0


def _save_config(path: Path, raw: dict) -> Config:
    atomic_write_json(path, raw)
    return load_config(path)


def _setup_folders(args: argparse.Namespace) -> int:
    """First-login guided flow: list folders with video counts, let the user choose."""
    config_path = (args.config or default_config_path()).expanduser().resolve()
    if not config_path.exists():
        raise ValueError("尚未完成配置，请先运行 douyin-favorites-knowledge setup")
    folders = list_douyin_folders(headed=args.headed, channel=args.browser_channel)
    if not folders:
        raise ValueError("没有找到任何收藏夹；确认已登录抖音并有收藏夹")
    by_id = {f["folder_id"]: f for f in folders}

    if args.select:
        chosen = [fid.strip() for fid in args.select.split(",") if fid.strip()]
        invalid = [fid for fid in chosen if fid not in by_id]
        if invalid:
            raise ValueError(f"unknown folder_id: {invalid}")
    else:
        _print({"status": "folders", "folders": folders})
        print("输入要同步的收藏夹序号，逗号分隔（如 1,3）；输入 all 全选：", file=sys.stderr)
        answer = input().strip()
        if answer.lower() == "all":
            chosen = [f["folder_id"] for f in folders]
        else:
            try:
                indexes = [int(x.strip()) for x in answer.split(",") if x.strip()]
                chosen = [folders[i - 1]["folder_id"] for i in indexes if 1 <= i <= len(folders)]
            except ValueError as exc:
                raise ValueError("无效的选择，请输入序号或 all") from exc
    if not chosen:
        raise ValueError("没有选择任何收藏夹")

    config = load_config(config_path)
    raw = dict(config.raw)
    raw["sync_folders"] = list(dict.fromkeys(chosen))
    raw["sync_folder_names"] = {fid: by_id[fid]["name"] for fid in chosen if fid in by_id}
    _save_config(config_path, raw)
    selected = [
        {"folder_id": fid, "name": by_id[fid]["name"], "video_count": by_id[fid]["video_count"]}
        for fid in chosen
        if fid in by_id
    ]
    _print({"status": "ok", "selected_count": len(selected), "folders": selected})
    return 0


# ---- 小红书收藏专辑同步 ---------------------------------------------------
def _xhs_config_path(args: argparse.Namespace) -> Path:
    return (args.config or default_xhs_config_path()).expanduser().resolve()


def _xhs_login(args: argparse.Namespace) -> int:
    _print(xhs_login(timeout=args.timeout, channel=args.browser_channel))
    return 0


def _xhs_list_boards(args: argparse.Namespace) -> int:
    boards = xhs_list_boards(headless=not args.headed, channel=args.browser_channel)
    _print({"status": "ok", "count": len(boards), "boards": boards})
    return 0


def _xhs_setup_boards(args: argparse.Namespace) -> int:
    config_path = _xhs_config_path(args)
    boards = xhs_list_boards(headless=not args.headed, channel=args.browser_channel)
    if not boards:
        raise ValueError("没有找到任何收藏专辑；确认已登录小红书并建了专辑")
    by_id = {b["board_id"]: b for b in boards}
    if args.select:
        chosen = [x.strip() for x in args.select.split(",") if x.strip()]
        invalid = [x for x in chosen if x not in by_id]
        if invalid:
            raise ValueError(f"unknown board_id: {invalid}")
    else:
        _print({"status": "boards", "boards": boards})
        print("输入要同步的专辑序号，逗号分隔（如 1,3）；输入 all 全选：", file=sys.stderr)
        answer = input().strip()
        if answer.lower() == "all":
            chosen = [b["board_id"] for b in boards]
        else:
            try:
                indexes = [int(x.strip()) for x in answer.split(",") if x.strip()]
                chosen = [boards[i - 1]["board_id"] for i in indexes if 1 <= i <= len(boards)]
            except ValueError as exc:
                raise ValueError("无效的选择，请输入序号或 all") from exc
    if not chosen:
        raise ValueError("没有选择任何专辑")

    if not config_path.exists():
        raise ValueError(
            "尚未完成小红书初始化，请先运行 xhs-setup --knowledge-dir <目录>"
        )
    config = load_config(config_path)
    raw = dict(config.raw)
    raw["sync_folders"] = list(dict.fromkeys(chosen))
    raw["sync_folder_names"] = {bid: by_id[bid]["name"] for bid in chosen if bid in by_id}
    _save_config(config_path, raw)
    selected = [
        {"board_id": bid, "name": by_id[bid]["name"], "note_count": by_id[bid]["note_count"]}
        for bid in chosen
        if bid in by_id
    ]
    _print({"status": "ok", "selected_count": len(selected), "boards": selected})
    return 0


def _xhs_setup(args: argparse.Namespace) -> int:
    """Create the isolated xhs config (dir + ledger + transcription)."""
    config_path = _xhs_config_path(args)
    if config_path.exists() and not args.force:
        config = load_config(config_path)
        _print({"status": "ready", "config": str(config_path), "knowledge_dir": str(config.knowledge_dir)})
        return 0
    default_knowledge = Path.home() / "XHS Knowledge"
    knowledge_dir = args.knowledge_dir
    if knowledge_dir is None:
        try:
            answer = input(f"小红书笔记目录 [{default_knowledge}]: ").strip()
        except EOFError as exc:
            raise ValueError("非交互安装请使用 xhs-setup --knowledge-dir 指定笔记目录") from exc
        knowledge_dir = Path(answer).expanduser() if answer else default_knowledge
    transcription = getattr(args, "transcription", None) or "siliconflow"
    atomic_write_json(config_path, _config_payload(config_path, knowledge_dir, transcription))
    config = load_config(config_path)
    _print({
        "status": "ready",
        "config": str(config_path),
        "knowledge_dir": str(config.knowledge_dir),
        "ledger_path": str(config.ledger_path),
        "transcription": config.transcription.provider,
    })
    return 0


def _xhs_sync(args: argparse.Namespace, config: Config) -> int:
    board_ids = list(config.sync_folders)
    if not board_ids:
        raise ValueError("尚未选择要同步的专辑，请先运行 xhs-setup-boards")
    # 前置账本过滤（治本：已入库笔记不再访问详情页，省掉绝大部分请求）。
    # key 规则复用 workflow 的兼容口径：xhs:<note_id> 主键 + 旧版裸 note_id 兜底；
    # --force-refresh 时传空集，由人主动发起全量复核。
    known_ids: set[str] = set()
    if not getattr(args, "force_refresh", False):
        for key in load_ledger(config):
            if key.startswith("xhs:"):
                known_ids.add(key[len("xhs:"):])
            elif re.fullmatch(r"[0-9a-f]{24}", key):
                known_ids.add(key)
    raw_items = xhs_collect_boards(
        board_ids, headed=args.headed, channel=args.browser_channel,
        known_ids=known_ids or None,
        max_items=args.max_items,
        batch_size=args.batch_size,
        batch_delay_min=args.batch_delay_min, batch_delay_max=args.batch_delay_max,
        note_delay_min=args.note_delay_min, note_delay_max=args.note_delay_max,
    )
    raw_items = _apply_stages_skipping_promoted(list(raw_items), config)
    report = _retryable_report(raw_items)
    retryable_count = report["retryable_count"]
    if config.transcription.enabled:
        raw_items = [
            item for item in raw_items
            if item.get("transcript_status") not in
            {"failed", "unavailable", "too_large", "budget_exceeded"}
        ]
    list_drift = bool(getattr(args, "list_drift", False))
    manifest = build_review(
        config, raw_items, "authorized_browser:xhs",
        persist_migration=not args.dry_run and not list_drift,
        apply_metadata_updates=(
            not args.dry_run and not list_drift and config.drift_policy == "auto_update_metadata"
        ),
        list_drift=list_drift,
    )
    if list_drift:
        _print({"status": "listed", "drift_count": len(manifest.get("drifts") or [])})
        return 0
    candidates = manifest["items"]
    if not candidates:
        _print({"status": "no_changes", **manifest["summary"]})
        return 0
    if args.dry_run:
        preview = [
            {"aweme_id": item["aweme_id"], "title": item["title"][:120]}
            for item in candidates[:20]
        ]
        _print({"status": "dry_run", **manifest["summary"], "preview": preview})
        return 0
    runtime_dir = config.ledger_path.parent / "sync"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    review_path = runtime_dir / "review.json"
    approval_path = runtime_dir / "approval.json"
    atomic_write_json(review_path, manifest)
    approval = build_approval(review_path, [item["aweme_id"] for item in candidates])
    atomic_write_json(approval_path, approval)
    result = promote(config, review_path, approval_path)
    result["status"] = "committed"
    if not args.no_summary:
        result.update(_summarize_promoted(config, result["ids"]))
    summary = {
        "status": result["status"],
        "promoted_count": result["promoted_count"],
        "skipped_count": result["skipped_count"],
        **{key: value for key, value in result.items() if key.startswith("summary_")},
    }
    if retryable_count:
        summary["retryable_count"] = retryable_count
    _print(summary)
    return 0


def _configure_obsidian(args: argparse.Namespace) -> int:
    config_path = (args.config or default_config_path()).expanduser().resolve()
    config = load_config(config_path)
    knowledge_dir = initialize_obsidian(args.vault, args.subdir)
    raw = dict(config.raw)
    raw["knowledge_dir"] = str(knowledge_dir)
    _save_config(config_path, raw)
    _print({"status": "ready", "output": "obsidian", "templates": "created", "write_check": "passed"})
    return 0


def _configure_feishu(args: argparse.Namespace) -> int:
    config_path = (args.config or default_config_path()).expanduser().resolve()
    config = load_config(config_path)
    if args.mode != "webhook":
        write_feishu_fields_template(config.knowledge_dir)
        _print({"status": "needs_authorization", "output": "feishu_bitable", "fields_template": "created"})
        return 0
    raw = dict(config.raw)
    if raw["schema_version"] == 1:
        raw.update(
            {
                "schema_version": 2,
                "transcription": {"enabled": False, "provider": "none"},
                "analysis": {"enabled": False, "provider": "none"},
            }
        )
    raw["mode"] = "full"
    raw["notification"] = {
        "enabled": True,
        "provider": "feishu",
        "adapter": "douyin_favorites_knowledge.feishu:notify_webhook",
    }
    _save_config(config_path, raw)
    _print({"status": "ready", "output": "feishu_webhook", "credential_source": "FEISHU_WEBHOOK_URL"})
    return 0


def _apply_enricher(raw_items: list[dict], spec: str, context: dict, built_in=None) -> list[dict]:
    enricher = built_in or load_adapter(spec)
    enriched = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            raise ValueError("each source item must be an object before enrichment")
        update = enricher(dict(raw), dict(context))
        if not isinstance(update, dict):
            raise ValueError("enricher must return an object")
        if "aweme_id" in update and str(update["aweme_id"]) != str(raw.get("aweme_id", "")):
            raise ValueError("enricher cannot change aweme_id")
        update.pop("source_url", None)
        enriched.append({**raw, **update})
    return enriched


def _reserve_bailian_budget(config: Config, item: dict, duration: float) -> int | None:
    """Atomically reserve today's configured ASR allowance before an API call."""
    options = config.transcription.options
    max_seconds = options.get("max_daily_audio_seconds", DEFAULT_MAX_DAILY_AUDIO_SECONDS)
    max_items = options.get("max_daily_items", DEFAULT_MAX_DAILY_ITEMS)
    config.ledger_path.parent.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    with sqlite3.connect(config.ledger_path, timeout=30) as connection:
        connection.execute("pragma busy_timeout=30000")
        connection.execute(
            "create table if not exists transcription_usage (id integer primary key, usage_date text not null, duration_seconds real not null, status text not null, reserved_at integer not null)"
        )
        connection.execute("begin immediate")
        connection.execute(
            "delete from transcription_usage where status = 'reserved' and reserved_at < ?",
            (int(time.time()) - 15 * 60,),
        )
        used_seconds, used_items = connection.execute(
            "select coalesce(sum(duration_seconds), 0), count(*) from transcription_usage where usage_date = ? and status in ('reserved', 'success')",
            (today,),
        ).fetchone()
        if (max_seconds is not None and used_seconds + duration > float(max_seconds)) or (
            max_items is not None and used_items >= int(max_items)
        ):
            connection.commit()
            return None
        cursor = connection.execute(
            "insert into transcription_usage (usage_date, duration_seconds, status, reserved_at) values (?, ?, 'reserved', ?)",
            (today, duration, int(time.time())),
        )
        connection.commit()
        return int(cursor.lastrowid)


def _finish_bailian_budget(config: Config, reservation_id: int, success: bool) -> None:
    if not reservation_id:
        return
    with sqlite3.connect(config.ledger_path, timeout=30) as connection:
        if success:
            connection.execute("update transcription_usage set status = 'success' where id = ?", (reservation_id,))
        else:
            connection.execute("delete from transcription_usage where id = ?", (reservation_id,))
        connection.commit()


def _apply_configured_stages(raw_items: list[dict], config: Config) -> list[dict]:
    for stage in config.enrichment_stages():
        if stage.name == "transcription" and stage.provider == "siliconflow":
            readiness = check_siliconflow_environment()
            if not readiness["ready"]:
                raise ValueError(
                    f"SiliconFlow transcription is not ready: {', '.join(readiness['missing'])}"
                )
            raw_items = _apply_enricher(
                raw_items, "", stage.context(config.mode), transcribe_with_siliconflow
            )
        elif stage.name == "transcription" and stage.provider == "bailian":
            readiness = check_bailian_environment()
            if not readiness["ready"]:
                raise ValueError(f"Bailian transcription is not ready: {', '.join(readiness['missing'])}")
            enriched = []
            for raw in raw_items:
                duration = raw.get("duration_seconds", 0)
                try:
                    duration = max(0.0, float(duration or 0))
                except (TypeError, ValueError):
                    duration = 0.0
                reservation_id = _reserve_bailian_budget(config, raw, duration)
                if reservation_id is None:
                    enriched.append({
                        **raw,
                        "transcript": "",
                        "transcript_source": "bailian_qwen3_asr_flash",
                        "transcript_status": "budget_exceeded",
                    })
                    continue
                try:
                    item = _apply_enricher([raw], "", stage.context(config.mode), transcribe_with_bailian)[0]
                except Exception:
                    _finish_bailian_budget(config, reservation_id, False)
                    raise
                enriched.append(item)
                _finish_bailian_budget(config, reservation_id, item.get("transcript_status") == "success")
            raw_items = enriched
        elif stage.name == "transcription" and stage.provider == "local_whisper":
            readiness = check_local_whisper_environment()
            if not readiness["ready"]:
                raise ValueError(f"local Whisper transcription is not ready: {', '.join(readiness['missing'])}")
            raw_items = _apply_enricher(raw_items, "", stage.context(config.mode), transcribe_with_local_whisper)
        else:
            raw_items = _apply_enricher(raw_items, stage.adapter, stage.context(config.mode))
    raw_items = _apply_free_proofread(raw_items, config)
    return raw_items


PROOFREAD_SOURCE_SUFFIX = "+free_consensus"
_REVIEW_HEADING = "### 校对建议"


def _apply_free_proofread(raw_items: list[dict], config: Config) -> list[dict]:
    """Run two-model consensus proofreading on freshly transcribed items.

    Only items with a brand-new voice transcript are touched: promoted items
    reuse their stored transcript verbatim (hash idempotency), so their text
    is never re-proofread here. Use the ``proofread`` command for those.
    Failures never abort the sync — the raw transcript is kept as-is.
    """
    stage = config.proofreading_stage()
    if not stage.enabled or stage.provider != "free_consensus":
        return raw_items
    changed = 0
    reviewed = 0
    pending: list[dict[str, Any]] = []
    set_user_terms_path(config.ledger_path.parent / "canonical_terms.json")
    for item in raw_items:
        transcript = str(item.get("transcript") or "").strip()
        if not transcript or item.get("transcript_status") != "success":
            continue
        if str(item.get("transcript_source") or "").endswith(PROOFREAD_SOURCE_SUFFIX):
            continue
        try:
            result = proofread_free(transcript, title=str(item.get("title") or ""))
        except Exception as exc:  # noqa: BLE001
            item.setdefault("proofread_errors", []).append(safe_error_message(exc))
            continue
        if result["errors"]:
            item.setdefault("proofread_errors", []).extend(result["errors"])
            pending.append({
                "aweme_id": str(item.get("aweme_id") or "?"),
                "errors": result["errors"],
            })
        if result["auto_fixes"]:
            item["transcript"] = result["transcript"]
            item["transcript_source"] = str(item.get("transcript_source") or "none") + PROOFREAD_SOURCE_SUFFIX
            changed += 1
        if result["review"]:
            item["proofread_review"] = result["review"]
            reviewed += 1
    if changed or reviewed or pending:
        report: dict[str, Any] = {
            "status": "proofread", "consensus_applied": changed, "review_flagged": reviewed,
        }
        if pending:
            # A failed fresh proofread is otherwise permanent: promoted notes
            # reuse their transcript and never re-enter this stage.
            report["pending"] = pending
            report["hint"] = "校对失败的条目不会自动重试；跑 proofread 可补漏"
        _print(report)
    return raw_items


def _same_text(left: str, right: str) -> bool:
    def norm(value: str) -> str:
        return value.replace("\r\n", "\n").replace("\r", "\n").strip()

    return norm(left) == norm(right)


def _saved_screen_fields(note: str, description: str) -> dict[str, str] | None:
    """Recover a promoted screen transcript so the next sync hashes the same."""
    if 'transcript_status: "screen_text"' not in note:
        return None
    marker = "### 原始描述\n\n"
    if marker in note:
        rest = note.split(marker, 1)[1]
        saved_description = re.split(r"\n\n(?=### |## )", rest, maxsplit=1)[0]
        if not _same_text(saved_description, description):
            return None
    quoted = re.search(r'^screen_transcript: ("(?:\\.|[^"])*")$', note, re.M)
    if quoted:
        transcript = str(json.loads(quoted.group(1))).strip()
    else:
        screen = "### 画面上的字\n\n"
        if screen not in note:
            return None
        transcript = note.split(screen, 1)[1].split("\n\n这不是口播。", 1)[0].strip()
    if not transcript:
        return None
    source_match = re.search(r'^transcript_source: ("(?:\\.|[^"])*")$', note, re.M)
    source = json.loads(source_match.group(1)) if source_match else "siliconflow_paddleocr"
    return {
        "transcript": transcript,
        "transcript_source": source,
        "transcript_status": "screen_text",
    }


def _saved_voice_transcript_fields(note: str, description: str) -> dict[str, str] | None:
    """Recover a promoted voice transcript so the next sync hashes the same.

    Counterpart of ``_saved_screen_fields`` for voice notes. ASR is not
    deterministic: transcribing the same audio twice yields slightly different
    text, which changes the content hash and reports a false drift on every
    sync. Reuse the transcript already stored in the note for ledger items.
    A changed description is not restored, so real content changes stay visible.
    """
    status_match = re.search(r'^transcript_status: ("(?:\\.|[^"])*")$', note, re.M)
    if not status_match:
        return None
    status = str(json.loads(status_match.group(1)))
    if status != "success":
        return None
    marker = "### 原始描述\n\n"
    if marker in note:
        rest = note.split(marker, 1)[1]
        saved_description = re.split(r"\n\n(?=### |## )", rest, maxsplit=1)[0]
        if not _same_text(saved_description, description):
            return None
    section = "### 转录\n\n"
    if section not in note:
        return None
    transcript = note.split(section, 1)[1].split("\n## ", 1)[0]
    if _REVIEW_HEADING in transcript:
        transcript = transcript.split(_REVIEW_HEADING, 1)[0]
    transcript = transcript.strip()
    if not transcript:
        return None
    source_match = re.search(r'^transcript_source: ("(?:\\.|[^"])*")$', note, re.M)
    source = str(json.loads(source_match.group(1))) if source_match else ""
    return {
        "transcript": transcript,
        "transcript_source": source,
        "transcript_status": status,
    }


def _apply_stages_skipping_promoted(raw_items: list[dict], config: Config) -> list[dict]:
    """Transcribe only new items; reuse stored transcripts for promoted ones.

    Only the transcript fields are restored. Title, description and author
    are left as collected, so genuine content changes are still detected
    by ``build_review``. Items without a note fall back to normal transcription.
    """
    known = load_ledger(config)
    fresh: list[dict] = []
    reused: list[dict] = []
    for item in raw_items:
        aweme_id = str(item.get("aweme_id") or "")
        source = str(item.get("source") or "collection")
        # 新采集器显式带 platform；旧格式（无 platform，如手工 import/fixture）
        # 只用 legacy source key 判定，避免平台 fallback 误命中导致转录被回填。
        if item.get("platform"):
            platform = str(item["platform"])
            already = f"{platform}:{aweme_id}" in known or f"{source}:{aweme_id}" in known
        else:
            already = f"{source}:{aweme_id}" in known or (
                source in LEGACY_SOURCES and aweme_id in known
            )
        if not already:
            fresh.append(item)
            continue
        note_path = resolve_note_path(config, item)
        try:
            note = note_path.read_text(encoding="utf-8")
        except OSError:
            reused.append(dict(item))
            continue
        fields = _saved_voice_transcript_fields(note, str(item.get("description") or ""))
        reused.append({**item, **fields} if fields else dict(item))
    fresh = _apply_configured_stages(fresh, config)
    return reused + fresh


def _restore_saved_screen_text(raw_items: list[dict], config: Config) -> list[dict]:
    """Fill saved screen text even if vision is later turned off.

    Skipping this when the switch is off makes the next sync hash an empty
    transcript against a note that already has screen text, and the daily job stops.
    """
    known = _known_aweme_ids(config)
    restored = []
    for item in raw_items:
        aweme_id = str(item.get("aweme_id") or "")
        if aweme_id not in known:
            restored.append(item)
            continue
        path = resolve_note_path(config, item)
        try:
            note = path.read_text(encoding="utf-8")
        except OSError:
            restored.append(item)
            continue
        fields = _saved_screen_fields(note, str(item.get("description") or ""))
        restored.append({**item, **fields} if fields else item)
    return restored


def _known_aweme_ids(config: Config) -> set[str]:
    known: set[str] = set()
    for key in load_ledger(config):
        known.add(key.split(":")[-1])
    return known


def _vision_paid_today(config: Config) -> int:
    path = config.ledger_path
    if not path.exists():
        return 0
    today = date.today().isoformat()
    with sqlite3.connect(path, timeout=30) as connection:
        connection.execute(
            "create table if not exists vision_usage (usage_date text primary key, paid_items integer not null)"
        )
        row = connection.execute(
            "select paid_items from vision_usage where usage_date = ?",
            (today,),
        ).fetchone()
    return int(row[0]) if row else 0


def _add_vision_paid(config: Config, count: int) -> None:
    if count <= 0:
        return
    path = config.ledger_path
    path.parent.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    with sqlite3.connect(path, timeout=30) as connection:
        connection.execute(
            "create table if not exists vision_usage (usage_date text primary key, paid_items integer not null)"
        )
        connection.execute(
            "insert into vision_usage (usage_date, paid_items) values (?, ?) "
            "on conflict(usage_date) do update set paid_items = paid_items + excluded.paid_items",
            (today, count),
        )


def _apply_screen_read(raw_items: list[dict], config: Config) -> list[dict]:
    """Read picture posts with the free SiliconFlow OCR model.

    The paid scene model stays off unless vision.enabled is true, so an
    upgrade does not start a bill. Already saved items are not rewritten.
    """
    if config.transcription.provider != "siliconflow":
        return raw_items
    allow_paid = vision_enabled(config.transcription.options)
    known = _known_aweme_ids(config)
    used = _vision_paid_today(config)
    started = used
    enriched = []
    for item in raw_items:
        aweme_id = str(item.get("aweme_id") or "")
        if aweme_id in known:
            enriched.append(item)
            continue
        updated = read_screen(
            item,
            config.transcription.options,
            daily_used=used,
            allow_paid=allow_paid,
        )
        paid = updated.pop("_vision_paid", None)
        if paid:
            used += 1
        enriched.append(updated)
    _add_vision_paid(config, used - started)
    return enriched


def _configured_notifier(config: Config) -> tuple[str, dict] | None:
    stage: StageConfig = config.notification
    if not stage.enabled:
        return None
    return stage.adapter, stage.context(config.mode)


def _notify_if_configured(config: Config, result: dict) -> None:
    configured = _configured_notifier(config)
    if not configured or not result["promoted_count"]:
        return
    notifier = load_adapter(configured[0])
    try:
        notifier(dict(result), configured[1])
    except Exception:
        result["notification"] = "not_sent"
        return
    result["notification"] = "sent"


def _write_daily_report(config: Config, source: str, report_date: date, items: list[dict]) -> None:
    source_name = "收藏" if source == "collection" else "喜欢"
    lines = [
        "---",
        f"date: {json.dumps(report_date.isoformat())}",
        f"source: {json.dumps(source)}",
        f"new_count: {len(items)}",
        "---",
        "",
        f"# {report_date.isoformat()} 抖音{source_name}日报",
        "",
        f"今日新增 {len(items)} 条。",
        "",
    ]
    if items:
        lines.extend(["## 新增笔记", ""])
        for item in items:
            note_name = resolve_note_path(config, item).stem
            author = f" - {item['author']}" if item["author"] else ""
            lines.append(f"- [[{note_name}|{item['title']}]]{author} ([原链接]({item['source_url']}))")
    else:
        lines.append("今日没有新增条目。")
    lines.append("")
    suffix = "收藏" if source == "collection" else "喜欢"
    atomic_write_text(config.knowledge_dir / "日报" / f"{report_date.isoformat()}-{suffix}日报.md", "\n".join(lines))


def _retryable_report(items: list[dict]) -> dict:
    retryable_statuses = {"failed", "unavailable", "too_large", "budget_exceeded"}
    reasons: dict[str, int] = {}
    count = 0
    for item in items:
        status = item.get("transcript_status")
        if status not in retryable_statuses:
            continue
        count += 1
        reason = str(item.get("transcript_error") or status)
        reasons[reason] = reasons.get(reason, 0) + 1
    report: dict = {"retryable_count": count}
    if reasons:
        report["retryable_reasons"] = reasons
        report["retryable_hint"] = "转写失败，这些条目本次没有入库。原因：" + ", ".join(
            f"{reason}×{times}" for reason, times in sorted(reasons.items())
        )
    return report


def _sync(args: argparse.Namespace, config: Config, report_date: date | None = None) -> int:
    from .cdn_auth import clear_cdn_cookies

    try:
        return _sync_collected(args, config, report_date)
    finally:
        clear_cdn_cookies()


def _drift_report(manifest: dict) -> dict:
    summary = manifest.get("summary") or {}
    report = {}
    for key in ("metadata_drift_count", "metadata_drift_hint", "metadata_updated_count"):
        if summary.get(key):
            report[key] = summary[key]
    return report


def _selected_folder_ids(args: argparse.Namespace, config: Config) -> list[str]:
    """CLI --folder-id wins; otherwise use folders chosen in setup-folders."""
    explicit = getattr(args, "folder_id", None)
    if explicit:
        return [explicit]
    return list(config.sync_folders)


def _summarize_promoted(config: Config, ids: list[str]) -> dict[str, Any]:
    """Generate display-only summaries for notes just promoted in this run.

    Runs after promote, so review/hash/ledger are never touched. Failures stay
    per-note: a broken API must not roll back an already committed sync.
    """
    stats: dict[str, Any] = {"summary_attempted": len(ids), "summary_written": 0, "summary_errors": 0}
    if not ids:
        return stats
    env = check_environment()
    if not env["ready"]:
        stats["summary_errors"] = len(ids)
        stats["summary_skip_reason"] = "missing " + ", ".join(env["missing"])
        return stats
    for aweme_id in ids:
        note_path = find_note_by_aweme_id(config, aweme_id)
        if note_path is None:
            stats["summary_errors"] += 1
            continue
        try:
            original = note_path.read_text(encoding="utf-8")
            transcript = note_transcript(original)
            if not transcript:
                raise ValueError("promoted note has no transcript")
            generated = generate_summary(
                _frontmatter_string(note_path, "title") or "", transcript
            )
            updated = apply_summary(original, generated["summary"])
            if updated != original:
                atomic_write_text(note_path, updated)
            stats["summary_written"] += 1
        except (ValueError, RuntimeError, OSError) as exc:
            stats["summary_errors"] += 1
            stats.setdefault("summary_error_details", []).append(
                {"aweme_id": aweme_id, "error": safe_error_message(exc)}
            )
    return stats


def _sync_collected(args: argparse.Namespace, config: Config, report_date: date | None = None) -> int:
    collect_kwargs = {
        "max_items": args.max_items,
        "interactive_login": not args.no_login_prompt,
        "headed": args.headed,
        "channel": args.browser_channel,
        "source": args.source,
    }
    folder_ids = _selected_folder_ids(args, config)
    if folder_ids:
        collect_kwargs["folder_ids"] = folder_ids
    if config.sync_folder_names:
        collect_kwargs["folder_names"] = config.sync_folder_names
    if args.source != "xhs" and hasattr(args, "force_refresh"):
        # 抖音浏览器路线：前置账本过滤（D-1）+ 节奏参数（D-2/E-3）。
        # 已入库条目仍参与清单采集（保持 build_review 漂移检测完整），
        # 但跳过逐条 play_url 刷新的 detail 请求，省请求即省画像暴露。
        collect_kwargs["known_ids"] = _known_aweme_ids(config)
        collect_kwargs["force_refresh"] = bool(args.force_refresh)
        collect_kwargs["page_delay"] = (args.page_delay_min, args.page_delay_max)
        collect_kwargs["item_delay"] = (args.item_delay_min, args.item_delay_max)
    raw_items = collect_browser_favorites(**collect_kwargs)
    # 采集器如今用 platform 标记平台；source 是可读收藏夹名，不再等于采集模式 token。
    mismatched = [
        item for item in raw_items
        if item.get("platform") and item["platform"] != ("xhs" if args.source == "xhs" else "douyin")
    ]
    if mismatched:
        raise ValueError(f"collector returned items outside requested platform: {args.source}")
    raw_items = _apply_stages_skipping_promoted(list(raw_items), config)
    raw_items = _apply_screen_read(raw_items, config)
    raw_items = _restore_saved_screen_text(raw_items, config)
    report = _retryable_report(raw_items)
    retryable_count = report["retryable_count"]
    if config.transcription.enabled:
        raw_items = [item for item in raw_items if item.get("transcript_status") not in {"failed", "unavailable", "too_large", "budget_exceeded"}]
    list_drift = bool(getattr(args, "list_drift", False))
    manifest = build_review(
        config,
        raw_items,
        f"authorized_browser:{args.source}",
        persist_migration=not args.dry_run and not list_drift,
        apply_metadata_updates=(
            not args.dry_run
            and not list_drift
            and config.drift_policy == "auto_update_metadata"
        ),
        list_drift=list_drift,
    )
    if list_drift:
        drifts = list(manifest.get("drifts") or [])
        _print(
            {
                "status": "listed",
                "drift_count": len(drifts),
                "metadata_drift_count": sum(1 for drift in drifts if drift.get("kind") == "metadata"),
                "content_drift_count": sum(1 for drift in drifts if drift.get("kind") == "content"),
                "drifts": drifts,
                "input_count": manifest["summary"]["input_count"],
                "candidate_count": manifest["summary"]["candidate_count"],
                "already_promoted_count": manifest["summary"]["already_promoted_count"],
            }
        )
        return 0
    candidates = manifest["items"]
    drift_report = _drift_report(manifest)
    if not candidates:
        status = "metadata_updated" if drift_report.get("metadata_updated_count") else "no_changes"
        retryable = (
            {key: report[key] for key in ("retryable_count", "retryable_reasons", "retryable_hint") if key in report}
            if retryable_count
            else {}
        )
        summary = {"status": status, **retryable, **drift_report}
        if report_date:
            _write_daily_report(config, args.source, report_date, [])
            summary["daily_report"] = "written"
        _print(summary)
        return 0

    if args.dry_run:
        preview = [
            {"aweme_id": item["aweme_id"], "title": item["title"][:120]}
            for item in candidates[:20]
        ]
        _print({"status": "dry_run", **manifest["summary"], "preview": preview})
        return 0

    runtime_dir = config.ledger_path.parent / "sync"
    review_path = runtime_dir / "review.json"
    approval_path = runtime_dir / "approval.json"
    atomic_write_json(review_path, manifest)
    approval = build_approval(review_path, [item["aweme_id"] for item in candidates])
    atomic_write_json(approval_path, approval)
    result = promote(config, review_path, approval_path)
    result["status"] = "committed"
    if not args.no_summary:
        result.update(_summarize_promoted(config, result["ids"]))
    _notify_if_configured(config, result)
    summary = {
        "status": result["status"],
        "promoted_count": result["promoted_count"],
        "skipped_count": result["skipped_count"],
        **{key: value for key, value in result.items() if key.startswith("summary_")},
        **drift_report,
    }
    if retryable_count:
        summary["retryable_count"] = retryable_count
        if "retryable_reasons" in report:
            summary["retryable_reasons"] = report["retryable_reasons"]
        if "retryable_hint" in report:
            summary["retryable_hint"] = report["retryable_hint"]
    if "notification" in result:
        summary["notification"] = result["notification"]
    if report_date:
        promoted_ids = set(result["ids"])
        _write_daily_report(
            config,
            args.source,
            report_date,
            [item for item in candidates if item["aweme_id"] in promoted_ids],
        )
        summary["daily_report"] = "written"
    _print(summary)
    return 0


def _transcript_section_span(text: str) -> tuple[int, int] | None:
    """[start, end) of the voice transcript body inside "### 转录"."""
    section = "### 转录\n\n"
    start = text.find(section)
    if start < 0:
        return None
    start += len(section)
    stop = re.compile(r"^## |^### ", re.M).search(text, start)
    end = stop.start() if stop else len(text)
    return start, end


def _replace_review_section(text: str, review: list[dict[str, Any]]) -> str:
    """Replace (or insert before Source) the display-only 校对建议 section."""
    marker = "### 校对建议"
    start = text.find(marker)
    if start >= 0:
        stop = re.compile(r"^## ", re.M).search(text, start + len(marker))
        end = stop.start() if stop else len(text)
        text = text[:start] + text[end:]
    if not review:
        return text
    lines = [
        "### 校对建议",
        "",
        "以下改动来自免费模型清单校对，未达到双模型共识，仅供人工确认后手动修改：",
        "",
    ]
    for entry in review:
        flag = "" if entry.get("canonical") else " ⚠️ 词典外写法"
        lines.append(
            f"- 「{entry.get('wrong')}」→「{entry.get('right')}」"
            f"（来源: {entry.get('model', '?')}{flag}；理由: {entry.get('reason') or '未提供'}）"
        )
    source_at = text.rindex("## Source")
    return text[:source_at] + "\n".join(lines) + "\n" + text[source_at:]


_REVIEW_SUGGESTION = re.compile(r"^- 「(.+?)」→「(.+?)」（来源:", re.M)


def _accepted_review_terms(note_text: str, transcript: str) -> list[str]:
    """English terms from review suggestions the user applied by hand.

    A suggestion counts as accepted when its wrong fragment is gone from the
    transcript and its corrected fragment is now present. Heuristic on purpose:
    no extra marker in the note, and stale suggestions are cleared by the
    normal review-section reconcile right after this.
    """
    start = note_text.find(_REVIEW_HEADING)
    if start < 0:
        return []
    stop = re.compile(r"^## ", re.M).search(note_text, start + len(_REVIEW_HEADING))
    block = note_text[start: stop.start() if stop else len(note_text)]
    terms: list[str] = []
    for match in _REVIEW_SUGGESTION.finditer(block):
        wrong, right = match.group(1).strip(), match.group(2).strip()
        if not wrong or not right or wrong in transcript or right not in transcript:
            continue
        terms.extend(re.findall(r"[A-Za-z][A-Za-z0-9.\-]*", right))
    return terms


def _item_from_note(note_path: Path) -> tuple[str, dict[str, Any]] | None:
    """Rebuild the hash-relevant item from a promoted note (voice notes only)."""
    text = note_path.read_text(encoding="utf-8")
    if 'transcript_status: "success"' not in text:
        return None
    aweme_id = _frontmatter_string(note_path, "aweme_id")
    title = _frontmatter_string(note_path, "title")
    if not aweme_id or not title:
        return None
    transcript = note_transcript(text)
    if not transcript:
        return None
    description = ""
    marker = "### 原始描述\n\n"
    if marker in text:
        rest = text.split(marker, 1)[1]
        description = re.split(r"\n\n(?=### |## )", rest, maxsplit=1)[0].strip()
    raw = {
        "aweme_id": aweme_id,
        "title": title,
        "author": _frontmatter_string(note_path, "author") or "",
        "description": description,
        "transcript": transcript,
        "transcript_source": _frontmatter_string(note_path, "transcript_source") or "provided",
        "transcript_status": "success",
        "observed_at": _frontmatter_string(note_path, "observed_at") or "",
        "platform": _frontmatter_string(note_path, "platform") or "",
        "source": _frontmatter_string(note_path, "source") or "",
    }
    # normalize_item computes content_sha256 from the rebuilt fields; its
    # rendered note is discarded because stored notes carry display-only
    # sections (摘要) the rebuild must not wipe.
    item = normalize_item(raw)
    return text, item


def _rehash_stored(args: argparse.Namespace, config: Config) -> int:
    """Align ledger hashes with the CURRENT note text after manual edits.

    Editing a transcript by hand (e.g. accepting a review suggestion) changes
    its content hash, so every later sync reports content drift and stops.
    Preview by default; ``--apply`` writes the note's current hash back.
    """
    index = scan_note_index(config)
    seen_paths: dict[Path, str] = {}
    for key, path in index.items():
        seen_paths.setdefault(path, key)
    ledger: dict[str, str] = {}
    if config.ledger_path.exists():
        with sqlite3.connect(config.ledger_path) as conn:
            ledger = dict(conn.execute("select aweme_id, content_sha256 from promotions"))
    stats: dict[str, Any] = {
        "status": "applied" if args.apply else "preview",
        "scanned": 0, "matching": 0, "drift": 0, "updated": 0, "items": [],
    }
    for path in sorted(seen_paths):
        aweme_id = _frontmatter_string(path, "aweme_id") or "?"
        if getattr(args, "aweme_id", None) and args.aweme_id != aweme_id:
            continue
        rebuilt = _item_from_note(path)
        if rebuilt is None:
            continue
        _, item = rebuilt
        stats["scanned"] += 1
        key = _ledger_key(item)
        known = ledger.get(key) or ledger.get(f"{item.get('source')}:{aweme_id}")
        current = item["content_sha256"]
        # Reuse the same legacy-schema / migration-marker compatibility as sync;
        # a raw string compare would wrongly flag SCHEMA_MIGRATED_V2 as drift.
        if known is not None and _hash_matches_ledger(config, item, known, persist=False):
            stats["matching"] += 1
            continue
        stats["drift"] += 1
        entry: dict[str, Any] = {
            "aweme_id": aweme_id,
            "note": path.name,
            "ledger_hash": (known or "")[:12],
            "note_hash": current[:12],
        }
        if args.apply:
            _rewrite_content_hash(config, item)
            stats["updated"] += 1
            entry["updated"] = True
        stats["items"].append(entry)
    if stats["drift"] and not args.apply:
        stats["hint"] = "确认无误后加 --apply 写回账本；只想处理一条就加 --aweme-id <ID>"
    _print(stats)
    return 0


def _proofread_stored(args: argparse.Namespace, config: Config) -> int:
    """Free two-model consensus proofreading for already-promoted notes.

    Consensus fixes rewrite the transcript section; single-model suggestions
    land in a display-only 校对建议 section. The ledger hash is rewritten to
    match the corrected transcript so the next sync reports no drift.
    """
    stage = config.proofreading_stage()
    if not stage.enabled or stage.provider != "free_consensus":
        _print({"status": "skipped", "reason": "proofreading disabled in config"})
        return 0
    set_user_terms_path(config.ledger_path.parent / "canonical_terms.json")
    index = scan_note_index(config)
    seen_paths: dict[Path, str] = {}
    for key, path in index.items():
        seen_paths.setdefault(path, key)
    stats: dict[str, Any] = {
        "status": "done", "attempted": 0, "consensus_applied": 0,
        "review_flagged": 0, "skipped_already": 0, "errors": 0, "changes": [],
    }
    for path in sorted(seen_paths):
        aweme_id = _frontmatter_string(path, "aweme_id") or "?"
        if getattr(args, "aweme_id", None) and args.aweme_id != aweme_id:
            continue
        stats["attempted"] += 1
        try:
            rebuilt = _item_from_note(path)
            if rebuilt is None:
                stats["skipped_already"] += 1
                continue
            original_text, item = rebuilt
            if not args.dry_run:
                learned = add_user_terms(_accepted_review_terms(original_text, item["transcript"]))
                if learned:
                    stats.setdefault("learned_terms", []).extend(learned)
            source = str(item["transcript_source"])
            if source.endswith(PROOFREAD_SOURCE_SUFFIX) and getattr(args, "skip_done", False):
                stats["skipped_already"] += 1
                continue
            result = proofread_free(item["transcript"], title=str(item["title"]))
            stats["errors"] += len(result["errors"])
            if result["errors"]:
                stats.setdefault("error_details", []).append({"aweme_id": aweme_id, "errors": result["errors"]})
            if args.dry_run:
                stats["changes"].append({
                    "aweme_id": aweme_id,
                    "consensus": [f"「{f['wrong']}」→「{f['right']}」" for f in result["auto_fixes"]],
                    "review_count": len(result["review"]),
                })
                continue
            updated = original_text
            changed_hash = False
            if result["auto_fixes"]:
                span = _transcript_section_span(updated)
                if span is None:
                    stats["errors"] += 1
                    continue
                start, end = span
                updated = updated[:start] + result["transcript"].strip() + "\n\n" + updated[end:]
                new_source = source if source.endswith(PROOFREAD_SOURCE_SUFFIX) else source + PROOFREAD_SOURCE_SUFFIX
                updated = _replace_frontmatter_string(updated, "transcript_source", new_source)
                item["transcript"] = result["transcript"].strip()
                item["transcript_source"] = new_source
                item["content_sha256"] = _content_hash(item)
                _rewrite_content_hash(config, item)
                changed_hash = True
                stats["consensus_applied"] += 1
            # Always reconcile: an empty result must remove stale suggestions
            # left by an earlier run (otherwise the note keeps misleading advice).
            updated = _replace_review_section(updated, result["review"])
            if result["review"]:
                stats["review_flagged"] += 1
            if updated != original_text:
                atomic_write_text(path, updated)
            stats["changes"].append({
                "aweme_id": aweme_id,
                "hash_rewritten": changed_hash,
                "consensus": [f"「{f['wrong']}」→「{f['right']}」" for f in result["auto_fixes"]],
                "review_count": len(result["review"]),
            })
        except (ValueError, RuntimeError, OSError) as exc:
            stats["errors"] += 1
            stats.setdefault("error_details", []).append(
                {"aweme_id": aweme_id, "error": safe_error_message(exc)}
            )
    if args.dry_run:
        stats["status"] = "dry_run"
    if stats["skipped_already"]:
        stats["hint"] = "用不带 --skip-done 的命令重跑可补漏（已应用的修复因锚不再唯一会自动跳过）"
    _print(stats)
    return 0


def _analyze_pending(args: argparse.Namespace, config: Config) -> int:
    notes = analyze_pending(config, include_summarized=args.include_summarized)
    _print(
        {
            "status": "ok",
            "count": len(notes),
            "pending_count": sum(1 for note in notes if not note["has_summary"]),
            "notes": notes,
        }
    )
    return 0


def _analyze_apply(args: argparse.Namespace, config: Config) -> int:
    if args.note:
        note_path = args.note
    else:
        note_path = find_note_by_aweme_id(config, args.aweme_id)
        if note_path is None:
            raise ValueError(f"no promoted note found for aweme_id {args.aweme_id}")
    if args.summary_file:
        summary = args.summary_file.read_text(encoding="utf-8")
    else:
        summary = args.summary

    original = note_path.read_text(encoding="utf-8")
    updated = apply_summary(original, summary)
    changed = updated != original
    result = {
        "status": "dry_run" if args.dry_run else ("written" if changed else "unchanged"),
        "note_path": str(note_path),
        "aweme_id": _frontmatter_string(note_path, "aweme_id"),
        "summary_preview": summary.strip()[:120],
        "changed": changed,
    }
    if changed and not args.dry_run:
        atomic_write_text(note_path, updated)
    _print(result)
    return 0


def _analyze_auto(args: argparse.Namespace, config: Config) -> int:
    env = check_environment()
    if not env["ready"]:
        raise ValueError("summary API 未就绪，缺少环境变量：" + ", ".join(env["missing"]))

    notes = analyze_pending(config, include_summarized=args.force)
    if args.aweme_id:
        notes = [note for note in notes if note["aweme_id"] == args.aweme_id]
        if not notes:
            raise ValueError(f"no promoted note found for aweme_id {args.aweme_id}")

    results: list[dict[str, Any]] = []
    for note in notes:
        result: dict[str, Any] = {
            "aweme_id": note["aweme_id"],
            "title": note["title"],
            "note_path": note["note_path"],
        }
        try:
            generated = generate_summary(
                note["title"],
                note["transcript"],
                model=args.model,
                endpoint=args.endpoint,
                max_chars=args.max_chars,
            )
            summary = generated["summary"]
            original = Path(note["note_path"]).read_text(encoding="utf-8")
            updated = apply_summary(original, summary)
            changed = updated != original
            if changed and not args.dry_run:
                atomic_write_text(Path(note["note_path"]), updated)
            result.update(
                {
                    "status": "dry_run" if args.dry_run else ("written" if changed else "unchanged"),
                    "changed": changed,
                    "summary": summary,
                    "model": generated["model"],
                    "chars_used": generated["chars_used"],
                    "truncated": generated["truncated"],
                }
            )
        except (ValueError, RuntimeError) as exc:
            result.update({"status": "error", "error": safe_error_message(exc)})
        results.append(result)

    _print(
        {
            "status": "ok",
            "processed": len(results),
            "written": sum(1 for item in results if item.get("status") == "written"),
            "errors": sum(1 for item in results if item.get("status") == "error"),
            "results": results,
        }
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "setup":
            return _setup(args)

        if args.command == "configure-obsidian":
            return _configure_obsidian(args)

        if args.command == "configure-feishu":
            return _configure_feishu(args)

        if args.command == "login":
            _print(login_browser(timeout_seconds=args.timeout, channel=args.browser_channel, source=args.source))
            return 0

        if args.command == "status":
            result = browser_status(channel=args.browser_channel)
            _print(result)
            return 0 if result["status"] == "authenticated" else 1

        if args.command == "logout":
            _print(logout_browser(channel=args.browser_channel))
            return 0

        if args.command == "list-folders":
            folders = list_douyin_folders(headed=args.headed, channel=args.browser_channel)
            _print({"status": "ok", "count": len(folders), "folders": folders})
            return 0

        # 小红书命令使用独立配置，先于抖音 config 检查分派。
        if args.command == "xhs-setup":
            return _xhs_setup(args)
        if args.command == "xhs-login":
            return _xhs_login(args)
        if args.command == "xhs-list-boards":
            return _xhs_list_boards(args)
        if args.command == "xhs-setup-boards":
            return _xhs_setup_boards(args)
        if args.command == "xhs-sync":
            xhs_cfg = _xhs_config_path(args)
            if not xhs_cfg.exists():
                raise ValueError("尚未完成小红书初始化，请先运行 xhs-setup")
            return _xhs_sync(args, load_config(xhs_cfg))

        config_path = (args.config or default_config_path()).expanduser().resolve()
        if not config_path.exists():
            raise ValueError("尚未完成配置，请先运行 douyin-favorites-knowledge setup")
        if args.command == "setup-folders":
            return _setup_folders(args)
        config = load_config(config_path)
        if args.command == "check-config":
            summary = _config_summary(config)
            _print(summary)
            return 0 if summary["status"] in {"valid", "ready"} else 1
        if args.command == "analyze-pending":
            return _analyze_pending(args, config)
        if args.command == "analyze-apply":
            return _analyze_apply(args, config)
        if args.command == "analyze-auto":
            return _analyze_auto(args, config)
        if args.command == "proofread":
            return _proofread_stored(args, config)
        if args.command == "rehash":
            return _rehash_stored(args, config)
        if args.command == "sync":
            return _sync(args, config)
        if args.command == "daily":
            return _sync(args, config, args.date or date.today())
        if args.command == "scan":
            if args.input:
                raw_items = read_input(args.input)
                default_source_label = "authorized_export"
            elif args.collector:
                collector = load_adapter(args.collector)
                raw_items = list(collector(dict(config.raw)))
                default_source_label = "external_adapter"
            else:
                collect_kwargs = {
                    "max_items": args.max_items,
                    "interactive_login": not args.no_login_prompt,
                    "headed": args.headed,
                    "channel": args.browser_channel,
                    "source": args.source,
                }
                scan_folder_ids = _selected_folder_ids(args, config)
                if scan_folder_ids:
                    collect_kwargs["folder_ids"] = scan_folder_ids
                # 扫描预览同样跳过已入库条目的 play_url 刷新（省请求即省画像暴露）。
                collect_kwargs["known_ids"] = _known_aweme_ids(config)
                raw_items = collect_browser_favorites(**collect_kwargs)
                default_source_label = f"authorized_browser:{args.source}"
            raw_items = _apply_stages_skipping_promoted(list(raw_items), config)
            raw_items = _apply_screen_read(raw_items, config)
            raw_items = _restore_saved_screen_text(raw_items, config)
            if args.enricher:
                raw_items = _apply_enricher(raw_items, args.enricher, dict(config.raw))
            manifest = build_review(
                config,
                raw_items,
                args.source_label or default_source_label,
                persist_migration=not args.dry_run,
            )
            result = {"status": "valid", **manifest["summary"], "review": str(args.review)}
            if not args.dry_run:
                atomic_write_json(args.review, manifest)
                result["status"] = "written"
            _print(result)
            return 0

        if args.command == "review":
            manifest = read_review(args.review)
            available = [item["aweme_id"] for item in manifest["items"]]
            selection = available if args.approve_all else args.approve
            if args.approval:
                if not args.approve_all and not args.approve:
                    raise ValueError("--approval requires --approve-all or at least one --approve")
                approval = build_approval(args.review, selection)
                result = {
                    "status": "valid" if args.dry_run else "approved",
                    "approved_count": len(approval["approved_ids"]),
                    "approval": str(args.approval),
                }
                if not args.dry_run:
                    atomic_write_json(args.approval, approval)
            else:
                if args.approve_all or args.approve:
                    raise ValueError("approval selection requires --approval")
                result = {"status": "valid", "candidate_count": len(available)}
            _print(result)
            return 0

        result = promote(config, args.review, args.approval, dry_run=args.dry_run)
        result["status"] = "valid" if args.dry_run else "committed"
        configured = _configured_notifier(config)
        notifier_spec = args.notifier or (configured[0] if configured else "")
        notifier_context = dict(config.raw) if args.notifier else (configured[1] if configured else {})
        if notifier_spec and not args.dry_run and result["promoted_count"]:
            notifier = load_adapter(notifier_spec)
            notifier(dict(result), notifier_context)
            result["notification"] = "sent"
        _print(result)
        return 0
    except Exception as exc:
        print(f"ERROR: {safe_error_message(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
