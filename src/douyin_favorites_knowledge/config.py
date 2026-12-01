from __future__ import annotations

import json
import math
import os
import platform
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .security import assert_safe_value


@dataclass(frozen=True)
class StageConfig:
    name: str
    enabled: bool
    provider: str
    adapter: str
    model: str
    options: dict[str, Any]

    def context(self, mode: str) -> dict[str, Any]:
        return {
            "mode": mode,
            "stage": self.name,
            "provider": self.provider,
            "model": self.model,
            "options": dict(self.options),
        }


# ``manual`` keeps nickname-only drift from aborting sync and does not rewrite notes.
# ``auto_update_metadata`` rewrites those non-identity fields. Content conflicts stay protected.
DRIFT_POLICIES = frozenset({"manual", "auto_update_metadata"})
DEFAULT_DRIFT_POLICY = "manual"


@dataclass(frozen=True)
class Config:
    knowledge_dir: Path
    ledger_path: Path
    mode: str
    transcription: StageConfig
    analysis: StageConfig
    notification: StageConfig
    raw: dict[str, Any]
    drift_policy: str = DEFAULT_DRIFT_POLICY
    # Selected Douyin folders for first-login guided sync (folder_ids only;
    # names/folder_ids are personal data and never live in source code).
    sync_folders: tuple[str, ...] = ()
    # Human-readable folder names keyed by folder_id. Used as the note's
    # ``source`` field. Personal data, lives only in the local config.
    sync_folder_names: dict[str, str] | None = None
    # Free two-model consensus proofreading. ``None`` keeps the default
    # (enabled for full mode, forced off for light mode) without forcing
    # existing config files to gain a new section.
    proofreading: StageConfig | None = None

    def enrichment_stages(self) -> tuple[StageConfig, ...]:
        return tuple(stage for stage in (self.transcription, self.analysis) if stage.enabled)

    def proofreading_stage(self) -> StageConfig:
        if self.proofreading is not None:
            return self.proofreading
        enabled = self.mode != "light"
        return StageConfig(
            name="proofreading", enabled=enabled, provider="free_consensus",
            adapter="", model="", options={},
        )


STAGE_PROVIDERS = {
    "transcription": {"none", "siliconflow", "bailian", "local_whisper", "local", "adapter"},
    "analysis": {"none", "local", "minimax", "adapter"},
    "notification": {"none", "feishu", "adapter"},
    "proofreading": {"none", "free_consensus"},
}


def default_config_path() -> Path:
    override = os.environ.get("DOUYIN_FAVORITES_CONFIG")
    if override:
        return Path(override).expanduser().resolve()
    system = platform.system()
    if system == "Darwin":
        root = Path.home() / "Library" / "Application Support"
    elif system == "Windows":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "douyin-favorites-to-knowledge" / "config.json"


def default_xhs_config_path() -> Path:
    """小红书独立配置路径；与抖音配置/账本完全隔离。"""
    override = os.environ.get("XHS_FAVORITES_CONFIG")
    if override:
        return Path(override).expanduser().resolve()
    system = platform.system()
    if system == "Darwin":
        root = Path.home() / "Library" / "Application Support"
    elif system == "Windows":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "xhs-favorites-to-knowledge" / "config.json"


def _stage_config(raw: dict[str, Any], name: str) -> StageConfig:
    value = raw.get(name, {})
    if not isinstance(value, dict):
        raise ValueError(f"config {name} must be an object")
    if name in raw:
        missing = {"enabled", "provider"} - set(value)
        if missing:
            raise ValueError(f"missing config fields at {name}: {sorted(missing)}")
    allowed = {"enabled", "provider", "adapter", "model", "options"}
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"unknown config fields at {name}: {sorted(unknown)}")

    enabled = value.get("enabled", False)
    provider = value.get("provider", "none")
    adapter = value.get("adapter", "")
    model = value.get("model", "")
    options = value.get("options", {})
    if not isinstance(enabled, bool):
        raise ValueError(f"config {name}.enabled must be a boolean")
    if not isinstance(provider, str) or provider not in STAGE_PROVIDERS[name]:
        raise ValueError(f"unsupported {name} provider: {provider!r}")
    if not isinstance(adapter, str) or (adapter and ":" not in adapter):
        raise ValueError(f"config {name}.adapter must use module:function format")
    if not isinstance(model, str):
        raise ValueError(f"config {name}.model must be a string")
    if not isinstance(options, dict):
        raise ValueError(f"config {name}.options must be an object")
    for option_name in ("max_daily_audio_seconds", "max_daily_items", "max_media_bytes"):
        if option_name in options and (isinstance(options[option_name], bool) or not isinstance(options[option_name], (int, float)) or not math.isfinite(options[option_name]) or options[option_name] <= 0):
            raise ValueError(f"config {name}.options.{option_name} must be a positive number")
    if enabled and provider == "none":
        raise ValueError(f"config {name}.provider cannot be none when enabled")
    if enabled and provider not in {"siliconflow", "bailian", "local_whisper", "free_consensus"} and not adapter:
        raise ValueError(f"config {name}.adapter is required when enabled")
    if not enabled and (provider != "none" or adapter or model or options):
        raise ValueError(f"disabled config {name} must not define provider settings")
    if enabled and provider in {"local", "local_whisper", "minimax"} and not model.strip():
        raise ValueError(f"config {name}.model is required for provider {provider}")
    return StageConfig(
        name=name,
        enabled=enabled,
        provider=provider,
        adapter=adapter,
        model=model.strip(),
        options=dict(options),
    )


def load_config(path: Path) -> Config:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read config: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("config must be an object")
    version = raw.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int) or version not in {1, 2}:
        raise ValueError("config schema_version must be 1 or 2")
    assert_safe_value(raw, "config")
    allowed = {"schema_version", "knowledge_dir", "ledger_path", "drift_policy", "sync_folders", "sync_folder_names"}
    if version == 2:
        allowed.update({"mode", "transcription", "analysis", "notification", "proofreading"})
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"unknown config fields: {sorted(unknown)}")
    drift_policy = raw.get("drift_policy", DEFAULT_DRIFT_POLICY)
    if not isinstance(drift_policy, str) or drift_policy not in DRIFT_POLICIES:
        raise ValueError("config drift_policy must be manual or auto_update_metadata")
    for key in ("knowledge_dir", "ledger_path"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise ValueError(f"config {key} must be a non-empty string")

    base = path.resolve().parent

    def resolve(value: str) -> Path:
        candidate = Path(value).expanduser()
        return candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()

    knowledge_dir = resolve(raw["knowledge_dir"])
    ledger_path = resolve(raw["ledger_path"])
    if knowledge_dir == ledger_path:
        raise ValueError("knowledge_dir and ledger_path must be different")

    mode = "light" if version == 1 else raw.get("mode", "light")
    if not isinstance(mode, str) or mode not in {"light", "full"}:
        raise ValueError("config mode must be light or full")
    sync_folders_raw = raw.get("sync_folders", [])
    if not isinstance(sync_folders_raw, list) or not all(
        isinstance(fid, str) and fid.strip() for fid in sync_folders_raw
    ):
        raise ValueError("config sync_folders must be a list of folder_id strings")
    sync_folders = tuple(dict.fromkeys(fid.strip() for fid in sync_folders_raw))
    names_raw = raw.get("sync_folder_names", {})
    if not isinstance(names_raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in names_raw.items()
    ):
        raise ValueError("config sync_folder_names must be an object of string values")
    sync_folder_names = dict(names_raw)
    stages = {
        name: _stage_config(raw if version == 2 else {}, name)
        for name in STAGE_PROVIDERS
        if name != "proofreading"
    }
    # Free consensus proofreading is zero-cost and on by default for full
    # mode; an explicit "proofreading" section overrides the default.
    raw_proofreading = raw.get("proofreading") if version == 2 else None
    if isinstance(raw_proofreading, dict) and raw_proofreading:
        stages["proofreading"] = _stage_config(raw, "proofreading")
    else:
        stages["proofreading"] = StageConfig(
            name="proofreading",
            enabled=mode != "light",
            provider="free_consensus",
            adapter="",
            model="",
            options={},
        )
    if mode == "light" and any(
        stage.enabled for name, stage in stages.items() if name != "proofreading"
    ):
        raise ValueError("light mode cannot enable optional stages")
    return Config(
        knowledge_dir=knowledge_dir,
        ledger_path=ledger_path,
        mode=mode,
        transcription=stages["transcription"],
        analysis=stages["analysis"],
        notification=stages["notification"],
        raw=dict(raw),
        drift_policy=drift_policy,
        sync_folders=sync_folders,
        sync_folder_names=sync_folder_names,
        proofreading=stages["proofreading"],
    )
