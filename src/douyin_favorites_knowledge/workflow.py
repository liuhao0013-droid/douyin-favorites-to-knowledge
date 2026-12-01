from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import DEFAULT_DRIFT_POLICY, DRIFT_POLICIES, Config
from .core_bridge import (
    atomic_write_json,
    atomic_write_text,
    canonical_json,
    file_sha256,
    sha256_bytes,
)
from .security import assert_safe_value


SCHEMA_VERSION = 1
# 账本 hash 的特殊值：标记该行已在 platform/source schema 迁移时校验过，
# 内容是同一条笔记，无需再比对 hash（旧笔记无法完整重建采集期字段集）。
MIGRATED_HASH = "SCHEMA_MIGRATED_V2"
# 抖音 aweme_id 为 6-30 位纯数字；小红书 note_id 为 24 位十六进制串。
# 两者共用 aweme_id 字段，靠 platform 区分（douyin/xhs），ledger key = platform:aweme_id。
AWEME_ID = re.compile(r"^(?:[0-9]{6,30}|[0-9a-f]{24})$")
PLATFORMS = frozenset({"douyin", "xhs"})
# 旧版把平台/采集模式混在 source 字段里（collection/like/xhs/import）。
# 仅用于识别 legacy 账本 key 和迁移，新数据一律用 platform + 可读来源名。
LEGACY_SOURCES = frozenset({"collection", "like", "xhs", "import"})
# Non-identity metadata. Nickname changes must not abort sync or overwrite the note body.
# Identity is the ledger key (source + aweme_id). Title, description and transcript
# stay content-critical. The old ``tags`` field was removed; legacy ledgers are
# migrated on first sync by _hash_matches_legacy_tags.
METADATA_FIELDS = ("author",)
METADATA_DRIFT_HINT = (
    "作者昵称等元数据有变化，本次没有改写笔记。"
    "运行 sync --list-drift 查看全部漂移；"
    "确认后可在 config.json 将 drift_policy 设为 auto_update_metadata。"
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _text(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"item {key} must be a string")
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def _content_hash_payload(item: dict[str, Any], *, observed_at: str | None) -> dict[str, Any]:
    """Hash identity. ``observed_at`` is display metadata, not content.

    ``proofread_review`` is excluded on purpose: it is display-only advice
    (single-model suggestions) rendered below the transcript. Promoted items
    re-read from the note never carry it, so including it would fake drift.
    """
    payload = {
        key: value
        for key, value in item.items()
        if key not in {"content_sha256", "note", "observed_at", "proofread_review"}
    }
    if observed_at is not None:
        payload["observed_at"] = observed_at
    return payload


def _content_hash(item: dict[str, Any]) -> str:
    return sha256_bytes(canonical_json(_content_hash_payload(item, observed_at=None)))


def _legacy_content_hash(item: dict[str, Any], observed_at: str) -> str:
    return sha256_bytes(canonical_json(_content_hash_payload(item, observed_at=observed_at)))


def _ledger_key(item: dict[str, Any]) -> str:
    """Stable identity key: platform:aweme_id (never the mutable folder name)."""
    platform = item.get("platform") or ("xhs" if item.get("source") == "xhs" else "douyin")
    return f"{platform}:{item['aweme_id']}"


def _frontmatter_tags(path: Path) -> list[str] | None:
    """Read a legacy ``tags`` list from an already promoted note."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    for line in text[4:end].splitlines():
        if not line.startswith("tags:"):
            continue
        try:
            value = json.loads(line.split(":", 1)[1].strip())
        except json.JSONDecodeError:
            return None
        if isinstance(value, list) and all(isinstance(tag, str) for tag in value):
            return value
        return None
    return None


def _hash_matches_legacy_schema(item: dict[str, Any], note_path: Path, known_hash: str) -> bool:
    """Match a ledger hash written before ``platform`` was introduced.

    Old notes have no ``platform`` frontmatter line and used ``source`` as the
    platform/type token (collection/like/xhs). Restoring those values from the
    note reproduces the original field set and hash.
    """
    stored_platform = _frontmatter_string(note_path, "platform")
    if stored_platform is not None:
        return False
    stored_source = _frontmatter_string(note_path, "source")
    if stored_source is None:
        return False
    restored = dict(item)
    restored.pop("platform", None)
    restored["source"] = stored_source
    tags = _frontmatter_tags(note_path)
    if tags is not None:
        restored["tags"] = sorted(set(tag.strip() for tag in tags if tag.strip()))
    observed_at = _observed_at_from_note(note_path)
    candidates = {_content_hash(restored)}
    if observed_at is not None:
        candidates.add(_legacy_content_hash(restored, observed_at))
    return known_hash in candidates


def _hash_matches_legacy_tags(item: dict[str, Any], note_path: Path, known_hash: str) -> bool:
    """Match a ledger hash written before ``tags`` was removed from the schema.

    Old notes still carry a ``tags`` line in frontmatter. Restoring that field
    reproduces the original hash, so first sync after the upgrade recognizes
    the item as already promoted and migrates the ledger to the new hash.
    Returns False when the note has no legacy tags field (a genuinely new note).
    """
    tags = _frontmatter_tags(note_path)
    if tags is None:
        return False
    restored = dict(item)
    restored["tags"] = sorted(set(tag.strip() for tag in tags if tag.strip()))
    observed_at = _observed_at_from_note(note_path)
    candidates = {_content_hash(restored)}
    if observed_at is not None:
        candidates.add(_legacy_content_hash(restored, observed_at))
    return known_hash in candidates


_FILENAME_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_FILENAME_SPACES = re.compile(r"\s+")


def _clean_filename_part(value: str, limit: int) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = text.split("\n")[0]
    text = _FILENAME_BAD_CHARS.sub(" ", text)
    text = _FILENAME_SPACES.sub(" ", text).strip().strip(". ")
    if len(text) > limit:
        text = text[:limit].rstrip()
    return text


def note_filename(item: dict[str, Any]) -> str:
    """Human-readable note stem: YYYY-MM-DD[_author]_title. No aweme_id.

    The ledger stores the allocated name, so later title changes never rename a
    promoted note. ``resolve_note_path`` handles the mapping back to the file.
    """
    observed = str(item.get("observed_at") or "")
    date_part = observed[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", observed) else "0000-00-00"
    author = _clean_filename_part(item.get("author") or "", 20)
    title = _clean_filename_part(item.get("title") or "", 60) or "Douyin favorite"
    parts = [date_part]
    if author:
        parts.append(author)
    parts.append(title)
    return "_".join(parts)


def load_ledger_notes(config: Config) -> dict[str, str]:
    """Return ``source:aweme_id -> note_name`` from the promotions ledger."""
    if not config.ledger_path.exists():
        return {}
    with sqlite3.connect(config.ledger_path) as connection:
        exists = connection.execute(
            "select 1 from sqlite_master where type='table' and name='promotions'"
        ).fetchone()
        if not exists:
            return {}
        return dict(connection.execute("select aweme_id, note_name from promotions"))


def scan_note_index(config: Config) -> dict[str, Path]:
    """Fallback index built from note frontmatter when the ledger is unavailable.

    Indexes both the new ``platform:aweme_id`` key and the legacy
    ``source:aweme_id`` key so pre-migration notes remain discoverable.
    """
    index: dict[str, Path] = {}
    if not config.knowledge_dir.exists():
        return index
    for path in sorted(config.knowledge_dir.glob("*.md")):
        aweme_id = _frontmatter_string(path, "aweme_id")
        source = _frontmatter_string(path, "source")
        if not aweme_id:
            continue
        platform = _frontmatter_string(path, "platform")
        if platform and platform in PLATFORMS:
            index[f"{platform}:{aweme_id}"] = path
        if source:
            index.setdefault(f"{source}:{aweme_id}", path)
    return index


def resolve_note_path(
    config: Config,
    item: dict[str, Any],
    ledger_notes: dict[str, str] | None = None,
    note_index: dict[str, Path] | None = None,
) -> Path:
    """Resolve a note path by ledger name, then frontmatter scan, then legacy name."""
    key = _ledger_key(item)
    notes = ledger_notes if ledger_notes is not None else load_ledger_notes(config)
    name = notes.get(key)
    if not name and item.get("source") and item["source"] != key.split(":", 1)[0]:
        name = notes.get(f"{item['source']}:{item['aweme_id']}")
    if name:
        return config.knowledge_dir / name
    index = note_index if note_index is not None else scan_note_index(config)
    path = index.get(key) or index.get(f"{item.get('source')}:{item['aweme_id']}")
    if path is not None:
        return path
    return config.knowledge_dir / (note_filename(item) + ".md")


def _note_path(config: Config, item: dict[str, Any]) -> Path:
    return resolve_note_path(config, item)


def allocate_note_names(
    config: Config,
    items: Iterable[dict[str, Any]],
    ledger_notes: dict[str, str] | None = None,
) -> dict[str, str]:
    """Map aweme_id -> note file name for items about to be promoted.

    Uses the ledger name when present (idempotent), otherwise the readable
    name, appending -2, -3 ... on collision with an existing or allocated name.
    """
    notes = ledger_notes if ledger_notes is not None else load_ledger_notes(config)
    used = set(notes.values())
    if config.knowledge_dir.exists():
        used.update(path.name for path in config.knowledge_dir.glob("*.md"))
    allocated: dict[str, str] = {}
    for item in items:
        key = _ledger_key(item)
        preferred = notes.get(key) or notes.get(f"{item.get('source')}:{item['aweme_id']}") or (note_filename(item) + ".md")
        path = config.knowledge_dir / preferred
        if preferred in used:
            same = (
                _frontmatter_string(path, "aweme_id") == item["aweme_id"]
                and _frontmatter_string(path, "platform") == item.get("platform")
            )
            if not same:
                stem = preferred[:-3]
                index = 2
                candidate = f"{stem}-{index}.md"
                while candidate in used:
                    index += 1
                    candidate = f"{stem}-{index}.md"
                preferred = candidate
        used.add(preferred)
        allocated[item["aweme_id"]] = preferred
    return allocated


def _frontmatter_string(path: Path, key: str) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    prefix = f"{key}:"
    for line in text[4:end].splitlines():
        if not line.startswith(prefix):
            continue
        raw = line.split(":", 1)[1].strip()
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return value if isinstance(value, str) else None
    return None


def _observed_at_from_note(path: Path) -> str | None:
    return _frontmatter_string(path, "observed_at")


def _replace_frontmatter_string(text: str, key: str, value: str) -> str:
    if not text.startswith("---\n"):
        raise ValueError("promoted note is missing frontmatter")
    end = text.find("\n---", 4)
    if end < 0:
        raise ValueError("promoted note frontmatter is incomplete")
    prefix = f"{key}:"
    replaced = False
    updated_lines: list[str] = []
    for line in text[4:end].splitlines():
        if line.startswith(prefix) and not replaced:
            updated_lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
            replaced = True
        else:
            updated_lines.append(line)
    if not replaced:
        raise ValueError(f"promoted note frontmatter has no {key}")
    return "---\n" + "\n".join(updated_lines) + text[end:]


def _restored_hash_matches(item: dict[str, Any], known_hash: str, note_path: Path) -> bool:
    if _content_hash(item) == known_hash:
        return True
    observed_at = _observed_at_from_note(note_path)
    if observed_at is not None and _legacy_content_hash(item, observed_at) == known_hash:
        return True
    if _hash_matches_legacy_tags(item, note_path, known_hash):
        return True
    return _hash_matches_legacy_schema(item, note_path, known_hash)


def _metadata_drift(config: Config, item: dict[str, Any], known_hash: str) -> dict[str, Any] | None:
    """Return a metadata drift when restoring those fields reproduces the ledger hash.

    Anything else, including a missing note, is not metadata-only and stays protected.
    """
    note_path = _note_path(config, item)
    restored = dict(item)
    changes: dict[str, dict[str, str]] = {}
    for field in METADATA_FIELDS:
        stored = _frontmatter_string(note_path, field)
        if stored is None:
            return None
        restored[field] = stored
        if stored != item[field]:
            changes[field] = {"stored": stored, "incoming": item[field]}
    if not changes or not _restored_hash_matches(restored, known_hash, note_path):
        return None
    return {
        "aweme_id": item["aweme_id"],
        "platform": item.get("platform") or ("xhs" if item["source"] == "xhs" else "douyin"),
        "source": item["source"],
        "kind": "metadata",
        "fields": [field for field in METADATA_FIELDS if field in changes],
        "changes": changes,
        "_content_sha256": item["content_sha256"],
    }


def _public_drift(drift: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in drift.items() if not key.startswith("_")}


def _apply_metadata_update(config: Config, drift: dict[str, Any]) -> None:
    path = _note_path(config, drift)
    try:
        original = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot update metadata for {drift['aweme_id']}: {exc}") from exc
    updated = original
    for field, change in drift["changes"].items():
        updated = _replace_frontmatter_string(updated, field, change["incoming"])
    assert_safe_value(updated, f"note:{drift['aweme_id']}")
    atomic_write_text(path, updated)
    try:
        _rewrite_content_hash(
            config,
            {
                "content_sha256": drift["_content_sha256"],
                "platform": drift.get("platform") or ("xhs" if drift["source"] == "xhs" else "douyin"),
                "source": drift["source"],
                "aweme_id": drift["aweme_id"],
            },
        )
    except Exception:
        try:
            atomic_write_text(path, original)
        except OSError:
            pass
        raise


def _rewrite_content_hash(
    config: Config,
    item: dict[str, Any],
    connection: sqlite3.Connection | None = None,
) -> None:
    if not config.ledger_path.exists() and connection is None:
        return
    new_key = _ledger_key(item)
    legacy_key = f"{item['source']}:{item['aweme_id']}"
    statement = "update promotions set content_sha256 = ? where aweme_id = ?"
    h = item["content_sha256"]

    def apply(conn):
        cur = conn.execute(statement, (h, new_key))
        if cur.rowcount == 0 and legacy_key != new_key:
            # 迁移：把旧 source:aweme_id 行改名为 platform:aweme_id，并更新 hash。
            row = conn.execute(
                "select note_name, review_sha256, promoted_at from promotions where aweme_id = ?",
                (legacy_key,),
            ).fetchone()
            if row is not None:
                conn.execute("delete from promotions where aweme_id = ?", (legacy_key,))
                conn.execute(
                    "insert into promotions values (?, ?, ?, ?, ?)",
                    (new_key, h, row[0], row[1], row[2]),
                )
        elif legacy_key != new_key:
            conn.execute(statement, (h, legacy_key))

    if connection is not None:
        apply(connection)
        return
    with sqlite3.connect(config.ledger_path) as owned:
        apply(owned)


def _hash_matches_ledger(
    config: Config,
    item: dict[str, Any],
    known_hash: str,
    *,
    persist: bool = True,
    connection: sqlite3.Connection | None = None,
) -> bool:
    if known_hash == MIGRATED_HASH:
        return True
    if known_hash == item["content_sha256"]:
        return True
    note_path = _note_path(config, item)
    observed_at = _observed_at_from_note(note_path)
    legacy_match = observed_at is not None and _legacy_content_hash(item, observed_at) == known_hash
    if not legacy_match and _hash_matches_legacy_tags(item, note_path, known_hash):
        legacy_match = True
    if not legacy_match and _hash_matches_legacy_schema(item, note_path, known_hash):
        legacy_match = True
    if not legacy_match:
        return False
    if persist:
        _rewrite_content_hash(config, item, connection)
    return True


def normalize_item(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("each source item must be an object")
    assert_safe_value(raw, "source_item")
    aweme_id = str(raw.get("aweme_id", "")).strip()
    if not AWEME_ID.fullmatch(aweme_id):
        raise ValueError(f"invalid aweme_id: {aweme_id!r}")
    title = _text(raw, "title") or _text(raw, "description")
    if not title:
        raise ValueError(f"item {aweme_id} has no title or description")
    transcript = _text(raw, "transcript")
    source = _text(raw, "source") or "import"
    # source 现在是「收藏夹/专辑的可读名称」，不再是固定枚举；安全校验由 assert_safe_value 负责。
    # platform 才是平台身份（douyin/xhs）。旧数据在采集层会把 source 映射为平台。
    platform = _text(raw, "platform")
    if not platform:
        platform = "xhs" if source == "xhs" else "douyin"
    if platform not in PLATFORMS:
        raise ValueError(f"unsupported item platform: {platform!r}")
    item = {
        "aweme_id": aweme_id,
        "title": title,
        "author": _text(raw, "author"),
        "description": _text(raw, "description"),
        "transcript": transcript,
        "transcript_source": _text(raw, "transcript_source") or ("provided" if transcript else "none"),
        "transcript_status": _text(raw, "transcript_status") or ("success" if transcript else "not_requested"),
        "observed_at": _text(raw, "observed_at"),
        "source_url": (
            f"https://www.xiaohongshu.com/explore/{aweme_id}"
            if platform == "xhs"
            else f"https://www.douyin.com/video/{aweme_id}"
        ),
        "platform": platform,
        "source": source,
    }
    item["content_sha256"] = _content_hash(item)
    item["note"] = render_note(item)
    return item


def render_note(item: dict[str, Any]) -> str:
    quote = lambda value: json.dumps(value, ensure_ascii=False)
    lines = [
        "---",
        f"aweme_id: {quote(item['aweme_id'])}",
        f"title: {quote(item['title'])}",
        f"author: {quote(item['author'])}",
        f"source_url: {quote(item['source_url'])}",
        f"observed_at: {quote(item['observed_at'])}",
        f"platform: {quote(item.get('platform') or ('xhs' if item.get('source') == 'xhs' else 'douyin'))}",
        f"source: {quote(item['source'])}",
        f"transcript_source: {quote(item['transcript_source'])}",
        f"transcript_status: {quote(item['transcript_status'])}",
    ]
    if item["transcript_status"] == "screen_text" and item["transcript"]:
        lines.append(f"screen_transcript: {quote(item['transcript'])}")
    lines.extend([
        "---",
        "",
        f"# {item['title']}",
        "",
    ])
    if item["description"] or item["transcript"] or item["transcript_status"] != "not_requested":
        lines.extend(["## 原始材料", ""])
        if item["description"]:
            lines.extend(["### 原始描述", "", item["description"], ""])
        if item["transcript"] and item["transcript_status"] == "screen_text":
            lines.extend([
                "### 画面上的字",
                "",
                item["transcript"],
                "",
                "这不是口播。语音没有可用正文，这里只保留画面上识别出的字。",
                "",
            ])
        elif item["transcript"]:
            lines.extend(["### 转录", "", item["transcript"], ""])
        elif item["transcript_status"] == "skipped_image":
            lines.extend([
                "### 转录",
                "",
                "这是图文，没有做语音转写，避免把背景音乐歌词当成正文。画面上的字如果没写进描述，这里不会自动识别。",
                "",
            ])
        elif item["transcript_status"] != "not_requested":
            lines.extend(["### 转录", "", "未获得语音转录；上方原始描述不是逐字稿。", ""])

    review = item.get("proofread_review")
    if review:
        lines.extend(["### 校对建议", ""])
        lines.append("以下改动来自免费模型清单校对，未达到双模型共识，仅供人工确认后手动修改：")
        lines.append("")
        for entry in review:
            flag = "" if entry.get("canonical") else " ⚠️ 词典外写法"
            lines.append(
                f"- 「{entry.get('wrong')}」→「{entry.get('right')}」"
                f"（来源: {entry.get('model', '?')}{flag}；理由: {entry.get('reason') or '未提供'}）"
            )
        lines.append("")

    lines.extend(["## Source", "", item["source_url"], ""])
    note = "\n".join(lines)
    assert_safe_value(note, f"note:{item['aweme_id']}")
    return note


# --- Agent analysis: display-only summary ---------------------------------
# The summary is plain prose ("what this video is about") written by an agent
# that reads the transcript. It lives BELOW frontmatter, directly under the H1.
# It never enters frontmatter, the content hash, review.json or the adapter
# framework, so B-plan backfill and drift detection keep working unchanged.

SUMMARY_HEADING = "## 摘要"
# Display-only section rendered between the transcript and Source. Never part
# of the content hash; transcript readers must stop before it.
REVIEW_SECTION_HEADING = "### 校对建议"


def _note_frontmatter(text: str) -> str:
    if not text.startswith("---\n"):
        raise ValueError("note is missing frontmatter")
    end = text.find("\n---", 4)
    if end < 0:
        raise ValueError("note frontmatter is incomplete")
    return text[: end + 4]


def _note_body(text: str) -> str:
    if not text.startswith("---\n"):
        return text
    end = text.find("\n---", 4)
    if end < 0:
        return text
    return text[end + 4 :]


def note_has_summary(text: str) -> bool:
    """True when the note body already carries a ``## 摘要`` section."""
    return re.search(r"(?m)^## 摘要[ \t]*$", _note_body(text)) is not None


def note_transcript(text: str) -> str:
    """Return the stored transcript body, without modifying the note."""
    for marker in ("### 转录\n\n", "### 画面上的字\n\n"):
        if marker in text:
            rest = text.split(marker, 1)[1]
            body = rest.split("\n## ", 1)[0]
            # The display-only review section sits between the transcript and
            # Source; it is not part of the transcript and must not leak into
            # hash-relevant reads.
            if REVIEW_SECTION_HEADING in body:
                body = body.split(REVIEW_SECTION_HEADING, 1)[0]
            return body.strip()
    return ""


def apply_summary(text: str, summary: str) -> str:
    """Insert or replace the ``## 摘要`` section directly under the H1.

    Idempotent: applying the same summary twice yields identical text. Only the
    body below frontmatter changes; frontmatter, transcript and raw material
    stay byte-for-byte, so the ledger hash and B-plan backfill are untouched.
    """
    assert_safe_value(summary, "summary")
    cleaned = summary.strip()
    if not cleaned:
        raise ValueError("summary must not be empty")
    frontmatter = _note_frontmatter(text)
    body = _note_body(text)
    # Strip any existing 摘要 section (from its heading up to the next H2 or EOF),
    # then rebuild it under the H1 with normalized spacing so re-apply is a no-op.
    body_without = re.sub(r"(?ms)^## 摘要[ \t]*\n.*?(?=^## |\Z)", "", body, count=1)
    h1 = re.search(r"(?m)^# [^\n]*$", body_without)
    if not h1:
        raise ValueError("note is missing an H1 heading")
    tail = body_without[h1.end() :].lstrip("\n")
    new_body = body_without[: h1.end()] + f"\n\n## 摘要\n\n{cleaned}\n\n" + tail
    return frontmatter + new_body


def analyze_pending(config: Config, *, include_summarized: bool = False) -> list[dict[str, Any]]:
    """List notes in knowledge_dir that an agent still needs to summarize."""
    pending: list[dict[str, Any]] = []
    if not config.knowledge_dir.exists():
        return pending
    for path in sorted(config.knowledge_dir.glob("*.md")):
        aweme_id = _frontmatter_string(path, "aweme_id")
        if not aweme_id:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        has_summary = note_has_summary(text)
        if has_summary and not include_summarized:
            continue
        pending.append(
            {
                "aweme_id": aweme_id,
                "title": _frontmatter_string(path, "title") or "",
                "note_path": str(path),
                "has_summary": has_summary,
                "transcript": note_transcript(text),
            }
        )
    return pending


def find_note_by_aweme_id(config: Config, aweme_id: str) -> Path | None:
    """Resolve a promoted note by its frontmatter aweme_id."""
    if not config.knowledge_dir.exists():
        return None
    for path in sorted(config.knowledge_dir.glob("*.md")):
        if _frontmatter_string(path, "aweme_id") == aweme_id:
            return path
    return None


def read_input(path: Path) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read source input: {exc}") from exc
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ValueError("source input must be a list or an object containing items")
    return items


def load_ledger(config: Config) -> dict[str, str]:
    if not config.ledger_path.exists():
        return {}
    with sqlite3.connect(config.ledger_path) as connection:
        exists = connection.execute(
            "select 1 from sqlite_master where type='table' and name='promotions'"
        ).fetchone()
        if not exists:
            return {}
        return dict(connection.execute("select aweme_id, content_sha256 from promotions"))


def _known_hash(known: dict[str, str], item: dict[str, Any]) -> str | None:
    """Look up by stable platform key, with fallbacks for pre-migration ledgers.

    Older ledgers used ``source:aweme_id`` (collection/like/xhs) and the very
    first version used a bare aweme_id. Both are recognized so existing notes
    are not re-promoted after the platform/source schema change.
    """
    for key in (_ledger_key(item), f"{item['source']}:{item['aweme_id']}"):
        keyed = known.get(key)
        if keyed:
            return keyed
    if item["source"] in LEGACY_SOURCES and item["aweme_id"] in known:
        return "legacy"
    return None


def build_review(
    config: Config,
    raw_items: Iterable[dict[str, Any]],
    source_label: str,
    *,
    persist_migration: bool = True,
    apply_metadata_updates: bool = False,
    list_drift: bool = False,
) -> dict[str, Any]:
    assert_safe_value(source_label, "source_label")
    policy = getattr(config, "drift_policy", DEFAULT_DRIFT_POLICY)
    if policy not in DRIFT_POLICIES:
        raise ValueError("config drift_policy must be manual or auto_update_metadata")
    if list_drift:
        persist_migration = False
        apply_metadata_updates = False
    elif policy != "auto_update_metadata":
        apply_metadata_updates = False
    known = load_ledger(config)
    normalized: dict[str, dict[str, Any]] = {}
    input_count = 0
    already_promoted = 0
    metadata_drifts: list[dict[str, Any]] = []
    content_drifts: list[dict[str, Any]] = []
    seen_drift_ids: set[str] = set()
    for raw in raw_items:
        input_count += 1
        item = normalize_item(raw)
        previous = normalized.get(item["aweme_id"])
        if previous:
            if previous["content_sha256"] != item["content_sha256"]:
                raise ValueError(f"conflicting duplicate aweme_id: {item['aweme_id']}")
            continue
        known_hash = _known_hash(known, item)
        if known_hash:
            if known_hash == "legacy" or _hash_matches_ledger(
                config, item, known_hash, persist=persist_migration
            ):
                already_promoted += 1
                continue
            drift = _metadata_drift(config, item, known_hash)
            if drift and item["aweme_id"] not in seen_drift_ids:
                metadata_drifts.append(drift)
                seen_drift_ids.add(item["aweme_id"])
                continue
            if drift:
                continue
            if item["aweme_id"] not in seen_drift_ids:
                content_drifts.append(
                    {
                        "aweme_id": item["aweme_id"],
                        "source": item["source"],
                        "kind": "content",
                        "fields": ["content"],
                    }
                )
                seen_drift_ids.add(item["aweme_id"])
            continue
        normalized[item["aweme_id"]] = item
    if content_drifts and not list_drift:
        ids = ", ".join(drift["aweme_id"] for drift in content_drifts)
        raise ValueError(f"promoted item changed: {ids}; manual migration required")

    updated = 0
    if apply_metadata_updates:
        for drift in metadata_drifts:
            _apply_metadata_update(config, drift)
            updated += 1

    items = [normalized[key] for key in sorted(normalized)]
    summary: dict[str, Any] = {
        "input_count": input_count,
        "candidate_count": len(items),
        "already_promoted_count": already_promoted,
    }
    if updated:
        summary["metadata_updated_count"] = updated
    elif metadata_drifts:
        summary["metadata_drift_count"] = len(metadata_drifts)
        summary["metadata_drift_hint"] = METADATA_DRIFT_HINT
    if list_drift:
        summary["metadata_drift_count"] = len(metadata_drifts)
        summary["content_drift_count"] = len(content_drifts)
    drifts = [_public_drift(drift) for drift in metadata_drifts]
    drifts.extend(content_drifts)
    result = {
        "schema_version": SCHEMA_VERSION,
        "created_at": utc_now(),
        "source_label": source_label,
        "summary": summary,
        "items": items,
    }
    if list_drift or drifts:
        result["drifts"] = drifts
    return result


def validate_review(review: dict[str, Any]) -> list[dict[str, Any]]:
    assert_safe_value(review, "review")
    if not isinstance(review, dict) or review.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("review schema_version must be 1")
    items = review.get("items")
    if not isinstance(items, list):
        raise ValueError("review items must be a list")
    seen: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"review item {index} must be an object")
        required = {
            "aweme_id",
            "title",
            "author",
            "description",
            "transcript",
            "transcript_source",
            "transcript_status",
            "observed_at",
            "source_url",
            "platform",
            "source",
            "content_sha256",
            "note",
        }
        if set(item) != required:
            raise ValueError(f"review item {index} fields do not match schema")
        aweme_id = item["aweme_id"]
        if aweme_id in seen:
            raise ValueError(f"duplicate aweme_id in review: {aweme_id}")
        seen.add(aweme_id)
        base = {key: item[key] for key in required - {"content_sha256", "note", "observed_at"}}
        expected_hash = sha256_bytes(canonical_json(base))
        legacy_hash = sha256_bytes(canonical_json({**base, "observed_at": item["observed_at"]}))
        if item["content_sha256"] not in {expected_hash, legacy_hash}:
            raise ValueError(f"content hash mismatch for {aweme_id}")
        if item["note"] != render_note(item):
            raise ValueError(f"rendered note mismatch for {aweme_id}")
    return items


def read_review(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read review: {exc}") from exc
    validate_review(payload)
    return payload


def build_approval(review_path: Path, approved_ids: list[str]) -> dict[str, Any]:
    review = read_review(review_path)
    available = {item["aweme_id"] for item in review["items"]}
    approved = sorted(set(approved_ids))
    if not approved:
        raise ValueError("approval must contain at least one aweme_id")
    unknown = set(approved) - available
    if unknown:
        raise ValueError(f"approval references unknown IDs: {sorted(unknown)}")
    return {
        "schema_version": SCHEMA_VERSION,
        "review_sha256": file_sha256(review_path),
        "approved_at": utc_now(),
        "approved_ids": approved,
    }


def read_approval(path: Path, review_path: Path) -> dict[str, Any]:
    try:
        approval = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read approval: {exc}") from exc
    assert_safe_value(approval, "approval")
    required = {"schema_version", "review_sha256", "approved_at", "approved_ids"}
    if not isinstance(approval, dict) or set(approval) != required:
        raise ValueError("approval fields do not match schema")
    if approval["schema_version"] != SCHEMA_VERSION:
        raise ValueError("approval schema_version must be 1")
    if approval["review_sha256"] != file_sha256(review_path):
        raise ValueError("review changed after approval")
    if not isinstance(approval["approved_ids"], list) or not approval["approved_ids"]:
        raise ValueError("approval approved_ids must be a non-empty list")
    return approval


def _promotion_plan(
    config: Config,
    selected: list[dict[str, Any]],
    known: dict[str, str],
    *,
    persist_migration: bool = True,
    connection: sqlite3.Connection | None = None,
) -> tuple[list[dict[str, Any]], int]:
    pending: list[dict[str, Any]] = []
    skipped = 0
    for item in selected:
        aweme_id = item["aweme_id"]
        known_hash = _known_hash(known, item)
        if known_hash:
            if known_hash == "legacy" or _hash_matches_ledger(
                config,
                item,
                known_hash,
                persist=persist_migration,
                connection=connection,
            ):
                skipped += 1
                continue
            raise ValueError(f"ledger content conflict for {aweme_id}")
        final_path = resolve_note_path(config, item)
        if final_path.exists() and final_path.read_text(encoding="utf-8") != item["note"]:
            raise ValueError(f"untracked note conflict for {aweme_id}")
        pending.append(item)
    return pending, skipped


def promote(
    config: Config,
    review_path: Path,
    approval_path: Path,
    dry_run: bool = False,
) -> dict[str, Any]:
    review = read_review(review_path)
    approval = read_approval(approval_path, review_path)
    by_id = {item["aweme_id"]: item for item in review["items"]}
    unknown = set(approval["approved_ids"]) - set(by_id)
    if unknown:
        raise ValueError(f"approval references unknown IDs: {sorted(unknown)}")
    selected = [by_id[aweme_id] for aweme_id in approval["approved_ids"]]

    if dry_run:
        pending, skipped = _promotion_plan(
            config, selected, load_ledger(config), persist_migration=False
        )
        return {
            "promoted_count": len(pending),
            "skipped_count": skipped,
            "ids": [item["aweme_id"] for item in pending],
        }

    config.knowledge_dir.mkdir(parents=True, exist_ok=True)
    config.ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(config.ledger_path, timeout=30) as connection:
        connection.execute("pragma busy_timeout=30000")
        connection.execute(
            """
            create table if not exists promotions (
                aweme_id text primary key,
                content_sha256 text not null,
                note_name text not null,
                review_sha256 text not null,
                promoted_at text not null
            )
            """
        )
        connection.commit()
        connection.execute("begin immediate")
        known = dict(connection.execute("select aweme_id, content_sha256 from promotions"))
        pending, skipped = _promotion_plan(
            config,
            selected,
            known,
            connection=connection,
        )
        result = {
            "promoted_count": len(pending),
            "skipped_count": skipped,
            "ids": [item["aweme_id"] for item in pending],
        }
        if not pending:
            connection.commit()
            return result

        staged_names = allocate_note_names(config, pending, load_ledger_notes(config))
        staging = Path(tempfile.mkdtemp(prefix=".promote-", dir=config.knowledge_dir))
        try:
            for item in pending:
                staged = staging / staged_names[item["aweme_id"]]
                staged.write_text(item["note"], encoding="utf-8")
                with staged.open("r+b") as handle:
                    os.fsync(handle.fileno())
            for item in pending:
                os.replace(
                    staging / staged_names[item["aweme_id"]],
                    config.knowledge_dir / staged_names[item["aweme_id"]],
                )

            now = utc_now()
            review_hash = file_sha256(review_path)
            connection.executemany(
                "insert into promotions values (?, ?, ?, ?, ?)",
                [
                    (
                        _ledger_key(item),
                        _content_hash(item),
                        staged_names[item["aweme_id"]],
                        review_hash,
                        now,
                    )
                    for item in pending
                ],
            )
            connection.commit()
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return result
