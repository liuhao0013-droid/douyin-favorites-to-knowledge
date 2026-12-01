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
from pathlib import Path
from typing import Any, Callable

from .security import assert_safe_value, safe_error_message

KEY_NAME = "SILICONFLOW_API_KEY"
DEFAULT_ENDPOINT = "https://api.siliconflow.cn/v1/chat/completions"
DEFAULT_MODEL = "Qwen/Qwen3-8B"  # free tier per L's AI_API配置文档.md (2026-11-28)
DEFAULT_MAX_CHARS = 16000
DEFAULT_MAX_TOKENS = 400

PROOFREAD_MODEL_ENV = "SILICONFLOW_PROOFREAD_MODEL"
PROOFREAD_DEFAULT_MODEL = "Qwen/Qwen3-14B"
# Corrected text must stay close to the original length; a runaway rewrite
# (dropping or inventing paragraphs) is discarded in favor of the raw ASR text.
PROOFREAD_MIN_RATIO = 0.8
PROOFREAD_MAX_RATIO = 1.2
# Short transcripts tolerate small absolute drift (a few fixed proper nouns).
PROOFREAD_ABS_ALLOWANCE = 40

SYSTEM_PROMPT = (
    "你在整理一条收藏的视频笔记。请读转录，用2到3句中文客观概括这条视频讲了什么。"
    "只陈述内容本身：主题、提到的具体产品或人物、作者的主要说法。"
    "不要评价好坏，不要给建议，不要写行动启示，不要列表或标题，不要加开场白。"
)

PROOFREAD_SYSTEM_PROMPT = (
    "你是语音识别(ASR)转录校对员。ASR输出常有同音字错误和专有名词识别错误，你要果断修正："
    "1) 同音/近音字错误必须修（例如「大师/大叔」「登/用」「采访/3100」这类听错字）；"
    "2) 英文产品名、人名、行话尽力还原为正确拼写（如 Mc→MCP、英飞尔→infra）；"
    "3) 语义明显不通的片段结合上下文推断说话人本意后修正；"
    "4) 正确的句子、语气词、口头禅、分段、表情符号一律原样保留，不改写不润色不增删。"
    "直接输出修正后的全文，不要任何解释、前言、标记，也不要回显提示词。"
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


def _proofread_max_tokens(transcript: str) -> int:
    """Give the model room for a full-length rewrite (CJK ≈ 1-2 tokens/char)."""
    return min(8192, max(1024, int(len(transcript) * 2) + 256))


def correct_transcript(
    transcript: str,
    *,
    title: str = "",
    model: str | None = None,
    endpoint: str = DEFAULT_ENDPOINT,
    api_key: str | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    post: _POST | None = None,
) -> dict[str, Any]:
    """Fix obvious ASR typos in one transcript. Pure w.r.t. the filesystem.

    Returns ``{"corrected", "applied", "model", "reason"}``. ``applied`` is
    False when the model output fails the length guard, in which case the
    caller keeps the raw transcript unchanged.
    """
    key = api_key if api_key is not None else os.environ.get(KEY_NAME, "")
    if not key.strip():
        raise ValueError(f"missing {KEY_NAME}; set it in the environment first")
    if not (transcript or "").strip():
        raise ValueError("nothing to proofread: transcript is empty")
    chosen = (model or os.environ.get(PROOFREAD_MODEL_ENV, "") or PROOFREAD_DEFAULT_MODEL).strip()
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")

    body, truncated = truncate_transcript(transcript, max_chars)
    payload: dict[str, Any] = {
        "model": chosen,
        "messages": [
            {"role": "system", "content": PROOFREAD_SYSTEM_PROMPT},
            {"role": "user", "content": (f"标题：{title.strip()}\n\n" if title.strip() else "") + f"转录：\n{body}"},
        ],
        "temperature": 0.1,
        "max_tokens": _proofread_max_tokens(body),
        "enable_thinking": False,
    }
    caller: _POST = post or _post_chat_completion
    try:
        raw = caller(endpoint, key, payload)
        corrected = clean_model_output(raw)
        assert_safe_value(corrected, "corrected transcript")
    except (RuntimeError, ValueError) as exc:
        return {"corrected": transcript, "applied": False, "model": chosen, "reason": str(exc)}

    # Drop a stray prompt echo ("标题：…\n\n转录：" or bare "转录：") if the
    # model prepended it before the actual transcript body.
    echo_at = corrected.find("转录：")
    if 0 <= echo_at <= 60:
        corrected = corrected[echo_at + len("转录："):].strip()
    elif corrected.startswith("转录："):
        corrected = corrected[len("转录："):].strip()
    original = body.rstrip("\n（转录已截断）")
    drift = abs(len(corrected) - len(original))
    ratio = len(corrected) / max(1, len(original))
    if not (PROOFREAD_MIN_RATIO <= ratio <= PROOFREAD_MAX_RATIO) and drift > PROOFREAD_ABS_ALLOWANCE:
        return {
            "corrected": transcript,
            "applied": False,
            "model": chosen,
            "reason": f"length guard rejected: ratio={ratio:.2f} drift={drift}",
        }
    return {"corrected": corrected, "applied": True, "model": chosen, "reason": "ok"}


# ---------------------------------------------------------------------------
# Free-tier list-mode proofreading (two-model consensus).
#
# Rationale (validated 2026-11-30/12-01 on real transcripts): full-rewrite
# proofreading by free small models produces hallucinated proper nouns
# (infra→a company name, a person→a different person) and dropped fillers. Asking the same free
# models for a JSON list of suspected typos keeps them honest; applying only
# fixes BOTH models report removes the hallucinations entirely. Single-model
# findings are written to the note as a review section, never auto-applied.
# ---------------------------------------------------------------------------

FREE_MODELS_ENV = "SILICONFLOW_FREE_PROOFREAD_MODELS"
FREE_CONSENSUS_MODELS = (
    "deepseek-ai/DeepSeek-R1-0528-Qwen3-8B",  # long-term free per pricing page
    "XingChenAGI/Xing4.0-29B",  # officially ¥0; re-check pricing if errors appear
)
# Verified canonical spellings. A suggestion whose corrected text only uses
# terms from this set is trustworthy; invented names are flagged for review.
CANONICAL_TERMS = frozenset({
    "agi", "agent", "agents.md", "ai", "anthropic", "api", "asr", "chatgpt",
    "claude", "cloud", "coze", "crystal", "cursor", "database", "deepseek",
    "dify", "douyin", "doubao", "gemini", "github", "gpt", "gpu", "harness",
    "hardware", "infra", "ios", "kimi", "llm", "mcp", "n8n", "nebius",
    "notion", "obsidian", "openai", "phd", "prompt", "rag", "sglang",
    "siliconflow", "sensevoice", "switch", "context", "trae", "vllm",
    "wechat", "weixin", "windows", "macos", "android", "coreweave",
})

LIST_SYSTEM_PROMPT = (
    "你是语音识别(ASR)转录校对员。找出转录中「听错的同音字/专有名词」错误，输出JSON数组，每项："
    '{"wrong": "原文错误片段（含前后各2-4个字以便定位，必须与原文逐字一致）", '
    '"right": "修正后的片段", "reason": "一句话理由"}\n'
    "规则：\n"
    "1) 只报确定的听错字：同音错字、被听错的英文术语（如 context switch、agent、AGI、infra、MCP、Claude、Gemini）。\n"
    "2) 不确定的专有名词、公司名一律不报。宁可漏报，不可错报。\n"
    "3) 口头禅、语气词、分段、标点不是错误，不报。\n"
    "4) 没有错误输出 []。\n"
    "只输出JSON数组，禁止任何其他文字。"
)

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.M)
_LIST_BODY = re.compile(r"\[.*\]", re.S)
_TRAILING_COMMA = re.compile(r",\s*([}\]])")


# User-confirmed terms are learned from review suggestions the user applied by
# hand. Kept in a local JSON file next to the ledger, never in source code.
_USER_TERMS_PATH: Path | None = None
_USER_TERMS: frozenset[str] = frozenset()


def set_user_terms_path(path: Path) -> None:
    """Load (or reset) the per-installation user term dictionary."""
    global _USER_TERMS_PATH, _USER_TERMS
    _USER_TERMS_PATH = Path(path)
    _USER_TERMS = frozenset()
    if not _USER_TERMS_PATH.exists():
        return
    try:
        data = json.loads(_USER_TERMS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if isinstance(data, list):
        _USER_TERMS = frozenset(str(t).lower().rstrip(".") for t in data if str(t).strip())


def add_user_terms(terms: list[str]) -> list[str]:
    """Persist newly confirmed terms; return the ones actually added."""
    global _USER_TERMS
    cleaned = {str(t).lower().rstrip(".") for t in terms if str(t).strip()}
    fresh = cleaned - _USER_TERMS - {t.lower() for t in CANONICAL_TERMS}
    if not fresh:
        return []
    _USER_TERMS = frozenset(_USER_TERMS | fresh)
    if _USER_TERMS_PATH is not None:
        _USER_TERMS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _USER_TERMS_PATH.write_text(
            json.dumps(sorted(_USER_TERMS), ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return sorted(fresh)


def _canonical_check(right: str) -> tuple[bool, list[str]]:
    """Return (all_terms_known, unknown_terms) for a corrected fragment."""
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9.\-]*", right or "")
    unknown = sorted({t.lower().rstrip(".") for t in tokens} - CANONICAL_TERMS - _USER_TERMS)
    return not unknown, unknown


def _find_unique(text: str, fragment: str) -> int:
    """Index of ``fragment`` in ``text`` when it occurs exactly once, else -1."""
    needle = (fragment or "").strip()
    if not needle:
        return -1
    if text.count(needle) == 1:
        return text.index(needle)
    return -1


def fetch_suggestion_list(
    model: str,
    transcript: str,
    *,
    title: str = "",
    endpoint: str = DEFAULT_ENDPOINT,
    api_key: str | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    """Ask one model for a JSON list of suspected ASR typos.

    Returns ``{"items": [...], "model": ..., "error": None}``; on any failure
    ``items`` is empty and ``error`` carries a safe message.
    """
    key = api_key if api_key is not None else os.environ.get(KEY_NAME, "")
    if not key.strip():
        raise ValueError(f"missing {KEY_NAME}; set it in the environment first")
    if not (transcript or "").strip():
        return {"items": [], "model": model, "error": None}
    body, _ = truncate_transcript(transcript, DEFAULT_MAX_CHARS)
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": LIST_SYSTEM_PROMPT},
            {"role": "user", "content": (f"标题：{title.strip()}\n\n" if title.strip() else "") + f"转录：\n{body}"},
        ],
        "temperature": 0.1,
        "max_tokens": 8192,
        "enable_thinking": False,
    }
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            resp_body = json.loads(response.read().decode("utf-8"))
        raw = resp_body["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as exc:
        return {"items": [], "model": model, "error": f"http error {exc.code}"}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"items": [], "model": model, "error": f"unavailable: {safe_error_message(exc)}"}
    except (json.JSONDecodeError, UnicodeDecodeError, KeyError, IndexError, TypeError) as exc:
        return {"items": [], "model": model, "error": f"bad response: {safe_error_message(exc)}"}
    raw = _THINK_BLOCK.sub("", str(raw)).strip()
    raw = _FENCE.sub("", raw).strip()
    match = _LIST_BODY.search(raw)
    if not match:
        return {"items": [], "model": model, "error": "no JSON array in response"}
    try:
        items = json.loads(match.group(0))
    except json.JSONDecodeError:
        try:
            items = json.loads(_TRAILING_COMMA.sub(r"\1", match.group(0)))
        except json.JSONDecodeError as exc:
            return {"items": [], "model": model, "error": f"invalid JSON: {safe_error_message(exc)}"}
    if not isinstance(items, list):
        return {"items": [], "model": model, "error": "JSON is not an array"}
    cleaned = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        wrong, right = entry.get("wrong"), entry.get("right")
        if isinstance(wrong, str) and isinstance(right, str) and wrong.strip() and right.strip():
            cleaned.append({"wrong": wrong, "right": right, "reason": str(entry.get("reason") or "")})
    return {"items": cleaned, "model": model, "error": None}


def _norm_fragment(value: str) -> str:
    return re.sub(r"\s+", "", value or "").lower()


def _fragments_overlap(a: str, b: str) -> bool:
    """True when two reported fragments refer to (part of) the same span."""
    na, nb = _norm_fragment(a), _norm_fragment(b)
    return bool(na) and bool(nb) and (na in nb or nb in na)


def _agreed_anchor(vote: dict[str, Any], partner: dict[str, Any], transcript: str) -> tuple[str, str] | None:
    """Return (unique anchor, correction) when two votes agree, else None.

    Models often report different granularities (R1: 「用calude写稿」→
    「用Claude写稿」; Xing: 「claude」→「Claude」). The pair agrees when
    splicing the shorter correction into the longer fragment's context
    reproduces the longer correction text — then either fragment works as
    the replacement anchor.
    """
    w1, w2 = vote["wrong"].strip(), partner["wrong"].strip()
    if w1 == w2:
        # Equal fragments must keep BOTH corrections: an earlier version
        # assigned both slots from `vote`, silently turning a disagreement
        # into an auto-applied "consensus".
        short_w = long_w = w1
        short_r, long_r = vote["right"].strip(), partner["right"].strip()
    else:
        short_w, long_w = (w1, w2) if len(w1) <= len(w2) else (w2, w1)
        short_r = vote["right"].strip() if w1 == short_w else partner["right"].strip()
        long_r = vote["right"].strip() if w1 == long_w else partner["right"].strip()
    idx = long_w.find(short_w)
    if idx < 0:
        return None
    if _norm_fragment(long_r) != _norm_fragment(long_w[:idx] + short_r + long_w[idx + len(short_w):]):
        return None
    if _find_unique(transcript, short_w) >= 0:
        return short_w, short_r
    if _find_unique(transcript, long_w) >= 0:
        return long_w, long_r
    return None


def classify_consensus(
    suggestion_lists: list[dict[str, Any]],
    transcript: str,
) -> dict[str, Any]:
    """Split suggestions into auto-appliable consensus fixes and review items.

    A fix lands in ``auto`` only when TWO DIFFERENT models flagged overlapping
    fragments with the same correction, the anchor is unique in the transcript,
    and the corrected text introduces no off-dictionary term. Two overlapping
    reports from one model are duplicates, not consensus — never auto-applied.
    Everything else goes to ``review`` with canonical-term annotations.
    """
    votes: list[dict[str, Any]] = []
    for entry in suggestion_lists:
        model = entry.get("model") or ""
        for item in entry.get("items") or []:
            votes.append({**item, "model": model})
    auto: list[dict[str, Any]] = []
    consumed: set[int] = set()       # votes applied or silently deduped
    disagreements: dict[int, str] = {}  # vote index -> reason it stayed in review
    disagree_models: dict[int, list[str]] = {}

    def note_disagree(i: int, j: int) -> None:
        for idx, peer in ((i, j), (j, i)):
            text = f"models disagree on correction: 「{votes[peer]['right']}」"
            current = disagreements.get(idx, "")
            if text not in current:
                disagreements[idx] = current + ("；" if current else "") + text
            models = disagree_models.setdefault(idx, [])
            peer_model = votes[peer]["model"]
            if peer_model not in models:
                models.append(peer_model)

    for i, vote in enumerate(votes):
        if i in consumed:
            continue
        if _norm_fragment(vote["wrong"]) == _norm_fragment(vote["right"]):
            continue  # noise: model "corrected" a fragment to itself
        # Same-model overlapping reports are echoes: dedupe, never consensus.
        for j, other in enumerate(votes):
            if (j != i and j not in consumed and other["model"] == vote["model"]
                    and _fragments_overlap(vote["wrong"], other["wrong"])):
                consumed.add(j)
        allies = [
            j for j, other in enumerate(votes)
            if j != i and j not in consumed and other["model"] != vote["model"]
            and _fragments_overlap(vote["wrong"], other["wrong"])
        ]
        if not allies:
            continue
        agreed = None
        for j in allies:
            anchor = _agreed_anchor(vote, votes[j], transcript)
            if anchor is None:
                if _norm_fragment(vote["right"]) == _norm_fragment(votes[j]["right"]):
                    # Same correction, but the fragment occurs more than once:
                    # this is an anchor problem, not a model disagreement.
                    disagreements.setdefault(i, "fragment not unique in transcript")
                    disagreements.setdefault(j, "fragment not unique in transcript")
                    models = disagree_models.setdefault(i, [])
                    if votes[j]["model"] not in models:
                        models.append(votes[j]["model"])
                else:
                    note_disagree(i, j)
            elif agreed is None:
                # Dictionary gate: an invented term must never be auto-applied
                # even if both models independently guessed the same wrong name.
                known, unknown = _canonical_check(anchor[1])
                if known:
                    agreed = (j, anchor)
                else:
                    disagreements[i] = f"off-dictionary correction: {', '.join(unknown)}"
                    disagree_models.setdefault(i, [])
                    note_disagree(i, j)
        if agreed is not None:
            j, (anchor, right) = agreed
            auto.append({
                "wrong": anchor,
                "right": right,
                "reason": vote.get("reason") or votes[j].get("reason") or "",
                "models": [vote["model"], votes[j]["model"]],
            })
            consumed.add(i)
            consumed.add(j)
            disagreements.pop(i, None)
            disagree_models.pop(i, None)

    review: list[dict[str, Any]] = []
    for i, vote in enumerate(votes):
        if i in consumed:
            continue
        if _norm_fragment(vote["wrong"]) == _norm_fragment(vote["right"]):
            continue  # noise filter applies to auto and review alike
        known, unknown = _canonical_check(vote["right"])
        entry: dict[str, Any] = {**vote, "canonical": known, "unknown_terms": unknown}
        if i in disagreements:
            entry["note"] = disagreements[i]
            models = list(dict.fromkeys([vote["model"], *disagree_models.get(i, [])]))
            entry["models"] = models
        review.append(entry)
    return {"auto": auto, "review": review}


def apply_consensus_fixes(transcript: str, fixes: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply fixes on the ORIGINAL text, back-to-front, without chaining.

    All anchors are resolved once against the original transcript and
    overlapping spans are skipped, so a fix can never match text introduced
    by an earlier fix.
    """
    plan: list[tuple[int, int, dict[str, Any]]] = []
    for fix in fixes:
        needle = (fix["wrong"] or "").strip()
        replacement = (fix["right"] or "").strip()
        if not needle or not replacement:
            continue
        pos = _find_unique(transcript, needle)
        if pos < 0:
            continue
        start, end = pos, pos + len(needle)
        if any(start < existing_end and end > existing_start
               for existing_start, existing_end, _ in plan):
            continue
        plan.append((start, end, fix))
    updated = transcript
    for start, end, fix in sorted(plan, key=lambda span: span[0], reverse=True):
        updated = updated[:start] + fix["right"].strip() + updated[end:]
    return {"transcript": updated, "applied": [fix for _, _, fix in plan]}


def proofread_free(
    transcript: str,
    *,
    title: str = "",
    models: list[str] | None = None,
    endpoint: str = DEFAULT_ENDPOINT,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Full free-tier proofread: per-model JSON lists → consensus → apply.

    Never raises for model failures; every failure lands in ``errors`` and
    the original transcript is kept for the auto fixes that did apply.
    """
    chosen = list(models or [])
    if not chosen:
        env = os.environ.get(FREE_MODELS_ENV, "").strip()
        chosen = [m.strip() for m in env.split(",") if m.strip()] or list(FREE_CONSENSUS_MODELS)
    if len(chosen) < 2:
        return {
            "transcript": transcript, "auto_fixes": [], "review": [],
            "errors": ["free consensus needs at least 2 models; set "
                       f"{FREE_MODELS_ENV} with two comma-separated ids"],
            "models": chosen,
        }
    lists = [
        fetch_suggestion_list(model, transcript, title=title, endpoint=endpoint, api_key=api_key)
        for model in chosen
    ]
    plan = classify_consensus(lists, transcript)
    result = apply_consensus_fixes(transcript, plan["auto"])
    return {
        "transcript": result["transcript"],
        "auto_fixes": result["applied"],
        "review": plan["review"],
        "errors": [f"{entry['model']}: {entry['error']}" for entry in lists if entry.get("error")],
        "models": chosen,
    }
