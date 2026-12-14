from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables / .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    data_dir: Path = Path("data")
    rules_path: Path = Path("config/rules.yaml")
    credentials_path: Path = Path("data/credentials.json")
    token_path: Path = Path("data/token.json")
    db_path: Path = Path("data/mail_cleaner.db")

    web_host: str = "0.0.0.0"
    web_port: int = 8090
    oauth_redirect_uri: str = "http://localhost:8090/auth/callback"

    auto_sync_cron: str = "0 */6 * * *"
    auto_clean_enabled: bool = False
    dry_run_by_default: bool = True

    ai_provider: str = "none"  # none | gemini | openai | ollama
    ai_model: str = ""
    ai_batch_size: int = 10
    ai_max_messages_per_run: int = 10000
    ai_concurrency: int = 4  # parallel AI requests (vLLM runs with --max-num-seqs 4)
    ai_sender_cache: bool = False  # reuse one AI verdict for ALL mail of a sender (ignores subject)

    gemini_api_key: str = ""
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    ollama_base_url: str = "http://host.docker.internal:11434"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.rules_path.parent.mkdir(parents=True, exist_ok=True)


class SafetyConfig(BaseModel):
    protect_starred: bool = True
    protect_important_label: bool = True
    protect_sent_by_me: bool = True
    protected_domains: list[str] = Field(default_factory=list)
    protected_emails: list[str] = Field(default_factory=list)


class CategoryConfig(BaseModel):
    gmail_label: str
    action: str = "label_and_archive"  # protect | label_and_archive | trash | trash_if_old
    trash_after_days: int | None = None
    description: str = ""


class RuleMatchConfig(BaseModel):
    match_mode: str = "any"  # any | all
    sender_domains: list[str] = Field(default_factory=list)
    sender_emails: list[str] = Field(default_factory=list)
    subject_keywords: list[str] = Field(default_factory=list)
    snippet_keywords: list[str] = Field(default_factory=list)
    any_gmail_labels: list[str] = Field(default_factory=list)
    has_unsubscribe: bool | None = None
    is_unread: bool | None = None
    min_age_days: int | None = None
    max_age_days: int | None = None


class RuleConfig(BaseModel):
    name: str
    category: str
    action: str
    trash_after_days: int | None = None
    enabled: bool = True
    match: RuleMatchConfig = Field(default_factory=RuleMatchConfig)


class RulesDocument(BaseModel):
    version: int = 1
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    categories: dict[str, CategoryConfig] = Field(default_factory=dict)
    rules: list[RuleConfig] = Field(default_factory=list)


def load_rules(path: Path) -> RulesDocument:
    if not path.exists():
        return RulesDocument()
    with path.open("r", encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f) or {}
    return RulesDocument.model_validate(raw)


def save_rules(path: Path, doc: RulesDocument) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = doc.model_dump(exclude_none=True)
    with path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False, default_flow_style=False)


RUNTIME_OVERRIDE_FIELDS = (
    "ai_provider",
    "ai_model",
    "gemini_api_key",
    "openai_api_key",
    "openai_base_url",
    "ollama_base_url",
    "auto_sync_cron",
    "auto_clean_enabled",
)


def runtime_config_path(settings: Settings) -> Path:
    return settings.data_dir / "runtime_config.json"


def apply_runtime_overrides(settings: Settings) -> Settings:
    """Apply persisted UI runtime overrides (data/runtime_config.json) onto Settings."""
    path = runtime_config_path(settings)
    if not path.exists():
        return settings
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key in RUNTIME_OVERRIDE_FIELDS:
                if key in data and data[key] is not None:
                    setattr(settings, key, data[key])
    except Exception:
        pass
    return settings


def save_runtime_overrides(settings: Settings, updates: dict[str, Any]) -> Settings:
    """Persist runtime overrides to data/runtime_config.json and apply to Settings."""
    path = runtime_config_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    current: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                current = loaded
        except Exception:
            current = {}

    for key in RUNTIME_OVERRIDE_FIELDS:
        if key in updates:
            current[key] = updates[key]
            setattr(settings, key, updates[key])

    path.write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
    return settings


def get_settings() -> Settings:
    # Support overriding env_file via ENV_FILE if needed
    env_file = os.environ.get("ENV_FILE", ".env")
    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    settings.ensure_dirs()
    return apply_runtime_overrides(settings)
