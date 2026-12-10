import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient

load_dotenv()
Path("data").mkdir(exist_ok=True)

async def main():
    # Import late so that .env is loaded before settings are read.
    from mediahub.config import settings

    api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()

    if not api_id or not api_hash:
        raise RuntimeError("Проверь TELEGRAM_API_ID и TELEGRAM_API_HASH в .env")

    session_path = Path(settings.telegram_session_path)
    session_path.parent.mkdir(parents=True, exist_ok=True)

    client = TelegramClient(str(session_path), int(api_id), api_hash)

    await client.start()
    print("Telegram успешно подключён!")
    await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())
