import asyncio
import logging

from mediahub.bot import run_bot
from mediahub.config import settings
from mediahub.db import init_db


def _validate_startup_config():
    if not settings.bot_token:
        raise RuntimeError("Не задан BOT_TOKEN в файле .env")
    if not settings.admin_user_id:
        raise RuntimeError("Не задан ADMIN_USER_ID в файле .env")


async def main():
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