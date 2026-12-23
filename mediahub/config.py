import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value is not None:
        return value.strip()
    return default


def _env_first(*names: str, default: str = "") -> str:
    for name in names:
        value = os.getenv(name)
        if value is not None and value.strip():
            return value.strip()
    return default


def resolve_project_path(raw_path: str, default_relative: str) -> Path:
    value = (raw_path or "").strip() or default_relative
    path = Path(value)
    if path.is_absolute():
        return path
    return PROJECT_ROOT / path


def _parse_int(value: str, default: int = 0) -> int:
    value = (value or "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        return default


@dataclass
class Settings:
    bot_token: str = field(
        default_factory=lambda: _env_first("BOT_TOKEN", "TELEGRAM_BOT_TOKEN")
    )
    admin_user_id: int = field(
        default_factory=lambda: _parse_int(
            _env_first("ADMIN_USER_ID", "TELEGRAM_ADMIN_USER_ID"), 0
        )
    )
    news_channel_id: str = field(
        default_factory=lambda: _env_first("NEWS_CHANNEL_ID")
    )
    sports_channel_id: str = field(
        default_factory=lambda: _env_first("SPORTS_CHANNEL_ID")
    )
    database_path: str = field(
        default_factory=lambda: str(
            resolve_project_path(_env("DATABASE_PATH"), "data/mediahub.sqlite3")
        )
    )
    rss_sources_path: str = field(
        default_factory=lambda: str(
            resolve_project_path(_env("RSS_SOURCES_PATH"), "data/rss_sources.json")
        )
    )
    telegram_session_path: str = field(
        default_factory=lambda: str(
            resolve_project_path(
                _env("TELEGRAM_SESSION_PATH"), "data/telegram_reader"
            )
        )
    )
    matches_csv_path: str = field(
        default_factory=lambda: str(
            resolve_project_path(_env("MATCHES_CSV_PATH"), "data/matches_example.csv")
        )
    )


settings = Settings()
