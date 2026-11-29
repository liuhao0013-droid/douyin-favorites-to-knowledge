# -*- coding: utf-8 -*-
"""Optional LLM-backed summary generation for promoted notes.

This is entry ① of the agent-analysis design: an OpenAI-compatible chat
completion (SiliconFlow by default) turns a stored transcript into the short
display-only ``## 摘要`` text. It deliberately does NOT touch frontmatter,
content hash, ledger or analysis fields — ``workflow.apply_summary`` owns the
write, so the dedup chain stays byte-identical.

Entry ② (``analyze-pending`` / ``analyze-apply``, zero API key) stays intact:
any agent can still read the transcript and write its own summary.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Callable

from .security import assert_safe_value, safe_error_message

KEY_NAME = "SILICONFLOW_API_KEY"
DEFAULT_ENDPOINT = "https://api.siliconflow.cn/v1/chat/completions"
DEFAULT_MODEL = "Qwen/Qwen3-8B"  # free tier per L's AI_API配置文档.md (2026-11-28)
DEFAULT_MAX_CHARS = 16000
DEFAULT_MAX_TOKENS = 400

SYSTEM_PROMPT = (
    "你在整理一条收藏的视频笔记。请读转录，用2到3句中文客观概括这条视频讲了什么。"
    "只陈述内容本身：主题、提到的具体产品或人物、作者的主要说法。"
    "不要评价好坏，不要给建议，不要写行动启示，不要列表或标题，不要加开场白。"
)

_THINK_BLOCK = re.compile(r"(?s)<think>.*?</think>")
_POST = Callable[[str, str, dict[str, Any]], str]


def check_environment() -> dict[str, Any]:
    """Check credentials only; never call the API during health checks."""
    missing: list[str] = []
    if not os.environ.get(KEY_NAME, "").strip():
        missing.append(KEY_NAME)
    return {"ready": not missing, **({"missing": missing} if missing else {})}


def truncate_transcript(text: str, max_chars: int) -> tuple[str, bool]:
    """Return (text_to_send, truncated). Keeps the head, which carries the topic."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    cleaned = (text or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned, False
    return cleaned[:max_chars].rstrip() + "\n（转录已截断）", True


def clean_model_output(raw: str) -> str:
    """Strip thinking blocks and wrappers before the text reaches the note."""
    if not isinstance(raw, str):
        raise ValueError("summary response is not text")
    cleaned = _THINK_BLOCK.sub("", raw).strip()
    if "<think" in cleaned.lower():
        raise ValueError("summary response still contains a thinking tag")
    if cleaned.startswith("```") and cleaned.endswith("```"):
        cleaned = cleaned[3:-3].strip()
    if not cleaned:
        raise ValueError("summary response is empty after cleanup")
    return cleaned


def _post_chat_completion(endpoint: str, api_key: str, payload: dict[str, Any]) -> str:
    """POST to an OpenAI-compatible chat endpoint; return message content.

    Credentials are sent as a header and never echoed into errors or stdout.
    """
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"summary API http error {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"summary API unavailable: {safe_error_message(exc)}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"summary API returned invalid JSON: {safe_error_message(exc)}") from exc
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("summary API returned no message content") from exc
    if not isinstance(content, str):
        raise RuntimeError("summary API returned non-text content")
    return content


def generate_summary(
    title: str,
    transcript: str,
    *,
    model: str = DEFAULT_MODEL,
    endpoint: str = DEFAULT_ENDPOINT,
    api_key: str | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    post: _POST | None = None,
) -> dict[str, Any]:
    """Generate one display-only summary. Pure w.r.t. the filesystem.

    ``post`` is injectable for tests; production uses ``_post_chat_completion``.
    """
    key = api_key if api_key is not None else os.environ.get(KEY_NAME, "")
    if not key.strip():
        raise ValueError(f"missing {KEY_NAME}; set it in the environment first")
    if not (transcript or "").strip():
        raise ValueError("note has no transcript to summarize")
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    if max_tokens <= 0:
        raise ValueError("max_tokens must be positive")

    body, truncated = truncate_transcript(transcript, max_chars)
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"标题：{(title or '').strip()}\n\n转录：\n{body}"},
        ],
        "temperature": 0.2,
        "max_tokens": max_tokens,
        "enable_thinking": False,
    }
    caller: _POST = post or _post_chat_completion
    raw = caller(endpoint, key, payload)
    summary = clean_model_output(raw)
    assert_safe_value(summary, "summary")
    return {
        "summary": summary,
        "model": model,
        "chars_used": len(body),
        "truncated": truncated,
    }
