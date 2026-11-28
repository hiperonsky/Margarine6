import asyncio
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from telebot.asyncio_helper import ApiTelegramException


DB_PATH = Path(os.getenv("STATE_DIRECTORY", ".")) / "users.sqlite3"
SEND_INTERVAL = 0.08


def _init_users(connection):
    connection.execute("CREATE TABLE IF NOT EXISTS users (chat_id INTEGER PRIMARY KEY)")


def remember_users(chat_ids):
    with closing(sqlite3.connect(DB_PATH)) as connection, connection:
        _init_users(connection)
        connection.executemany(
            "INSERT OR IGNORE INTO users (chat_id) VALUES (?)",
            ((chat_id,) for chat_id in chat_ids),
        )


def get_users():
    with closing(sqlite3.connect(DB_PATH)) as connection:
        _init_users(connection)
        return [row[0] for row in connection.execute("SELECT chat_id FROM users ORDER BY chat_id")]


async def send_to_users(bot, chat_ids, text):
    sent = 0
    for chat_id in chat_ids:
        for attempt in range(2):
            try:
                await bot.send_message(chat_id, text)
            except ApiTelegramException as error:
                if error.error_code == 429 and attempt == 0:
                    delay = error.result_json.get("parameters", {}).get("retry_after", 1)
                    await asyncio.sleep(max(1, delay))
                    continue
                if error.error_code == 429:
                    delay = error.result_json.get("parameters", {}).get("retry_after", 1)
                    await asyncio.sleep(max(1, delay))
            except Exception as error:
                print(f"[BOT] Ошибка рассылки: {type(error).__name__}", flush=True)
            else:
                sent += 1
            break
        await asyncio.sleep(SEND_INTERVAL)
    return sent, len(chat_ids) - sent
