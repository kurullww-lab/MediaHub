import asyncio
import logging
import sys

from mediahub.bot import run_bot
from mediahub.config import settings
from mediahub.db import init_db

logger = logging.getLogger(__name__)


def _validate_startup_config() -> None:
    missing = []

    if not settings.bot_token:
        missing.append("BOT_TOKEN (или TELEGRAM_BOT_TOKEN)")

    if not settings.admin_user_id:
        missing.append("ADMIN_USER_ID")

    if missing:
        raise RuntimeError(
            "Не заданы обязательные переменные окружения: " + ", ".join(missing)
        )

    if not settings.news_channel_id:
        logger.warning(
            "NEWS_CHANNEL_ID не задан — публикация в канал работать не будет"
        )


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    _validate_startup_config()
    init_db()
    await run_bot()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Остановка MediaHub по сигналу пользователя.")
    except Exception:
        logger.exception("Критическая ошибка запуска MediaHub")
        sys.exit(1)
