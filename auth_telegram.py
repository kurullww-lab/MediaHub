import asyncio
import os
from pathlib import Path
from dotenv import load_dotenv
from telethon import TelegramClient

load_dotenv()
Path("data").mkdir(exist_ok=True)

async def main():
    api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()

    if not api_id or not api_hash:
        raise RuntimeError("Проверь TELEGRAM_API_ID и TELEGRAM_API_HASH в .env")

    client = TelegramClient("data/telegram_reader", int(api_id), api_hash)

    await client.start()
    print("Telegram успешно подключён!")
    await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())
