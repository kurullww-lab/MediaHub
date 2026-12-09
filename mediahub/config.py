import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def resolve_project_path(raw_path: str, default_relative: str) -> Path:
    value = (raw_path or "").strip() or default_relative
    path = Path(value)
    if path.is_absolute():
        return path
    return PROJECT_ROOT / path


@dataclass
class Settings:
    bot_token: str = os.getenv("BOT_TOKEN", "").strip()
    admin_user_id: int = int(os.getenv("ADMIN_USER_ID", "0") or 0)
    news_channel_id: str = os.getenv("NEWS_CHANNEL_ID", "").strip()
    sports_channel_id: str = os.getenv("SPORTS_CHANNEL_ID", "").strip()
    database_path: str = str(
        resolve_project_path(os.getenv("DATABASE_PATH", ""), "data/mediahub.sqlite3")
    )
    rss_sources_path: str = str(
        resolve_project_path(os.getenv("RSS_SOURCES_PATH", ""), "data/rss_sources.json")
    )
    telegram_session_path: str = str(
        resolve_project_path(os.getenv("TELEGRAM_SESSION_PATH", ""), "data/telegram_reader")
    )
    matches_csv_path: str = str(
        resolve_project_path(os.getenv("MATCHES_CSV_PATH", ""), "data/matches_example.csv")
    )


settings = Settings()