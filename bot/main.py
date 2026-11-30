import os
import json
import telebot
from yt_dlp import YoutubeDL
import subprocess
import sys
import shutil
import tempfile
from contextlib import ExitStack
from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit
import re
import time
import asyncio  # ← ДОБАВИТЬ

from telebot.async_telebot import AsyncTeleBot  # ← ДОБАВИТЬ

from bot import config
from bot import broadcasts, downloads_manager, error_reports, instagram_session, youtube_session
from bot.video_sender import send_video_to_user

from yt_dlp.utils import DownloadError

# БЫЛО:
# bot = telebot.TeleBot(config.TELEGRAM_BOT_TOKEN)
# СТАЛО:
bot = AsyncTeleBot(config.TELEGRAM_BOT_TOKEN)
broadcast_task = None


if not os.path.exists(config.DOWNLOAD_DIR):
    os.makedirs(config.DOWNLOAD_DIR)


INSTAGRAM_COOKIES_FILE = "/etc/margarine6-instagram.cookies"
instagram_alert_lock = asyncio.Lock()


PROGRESS_UPDATE_INTERVAL = 5
PROGRESS_BARS = [
    "[░░░░░░░░░░]",
    "[▓░░░░░░░░░]",
    "[▓▓░░░░░░░░]",
    "[▓▓▓░░░░░░░]",
    "[▓▓▓▓░░░░░░]",
    "[▓▓▓▓▓░░░░░]",
    "[▓▓▓▓▓▓░░░░]",
    "[▓▓▓▓▓▓▓░░░]",
    "[▓▓▓▓▓▓▓▓░░]",
    "[▓▓▓▓▓▓▓▓▓░]",
    "[▓▓▓▓▓▓▓▓▓▓]",
]

# test comment 08/10/2025
def sanitize_filename(filename):
    """
    Удаляет из имени файла символы, которые могут вызывать конфликты.
    """
    return re.sub(r'[:"*?<>|/\\]', '', filename).strip()


def sanitize_filepath(filepath):
    """
    Применяет sanitize_filename ко всей части пути.
    """
    directory, filename = os.path.split(filepath)
    sanitized_filename = sanitize_filename(filename)
    return os.path.join(directory, sanitized_filename)


async def notify_admin(user_id, username, message_text):
    await bot.send_message(
        config.ADMIN_ID,
        f"🔔 Новый пользователь:\n"
        f"ID: {user_id}\n"
        f"Имя: {username}\n"
        f"Сообщение: {message_text}"
    )



async def is_subscribed(user_id):
    """
    Проверяет, подписан ли пользователь на канал.
    """
    chat_member = await bot.get_chat_member(config.CHANNEL_USERNAME, user_id)
    return chat_member.status in ['member', 'administrator', 'creator']



def process_video(video_path, report_progress=None):
    try:
        # Убедимся, что путь безопасен
        video_path = sanitize_filepath(video_path)
        fixed_video_path = sanitize_filepath(
            os.path.splitext(video_path)[0] + "_fixed.mp4"
        )

        # Перекодируем в совместимый формат: H.264 + AAC
        ffmpeg_command = [
            "ffmpeg", "-xerror", "-i", video_path,
            "-c:v", "libx264",             # Видео кодек
            "-preset", "fast",             # Скорость кодирования
            "-crf", "23",                  # Качество (меньше = лучше)
            "-c:a", "aac",                 # Аудио кодек
            "-b:a", "128k",                # Битрейт аудио
            "-movflags", "faststart",      # Для Telegram и веб
            fixed_video_path
        ]
        if report_progress is None:
            subprocess.run(ffmpeg_command, check=True)
        else:
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", video_path],
                capture_output=True, text=True,
            )
            try:
                duration = float(probe.stdout.strip()) if probe.returncode == 0 else 0
            except ValueError:
                duration = 0
            ffmpeg_command[1:1] = ["-progress", "pipe:1", "-nostats"]
            with tempfile.TemporaryFile(mode="w+t") as diagnostics, subprocess.Popen(
                ffmpeg_command, stdout=subprocess.PIPE, stderr=diagnostics, text=True,
            ) as encoder:
                for line in encoder.stdout:
                    key, _, value = line.strip().partition("=")
                    if duration > 0 and key == "out_time_us" and value.isdecimal():
                        report_progress(min(99, int(value) / (duration * 10_000)))
                if encoder.wait():
                    diagnostics.seek(0)
                    detail = diagnostics.read().strip()
                    raise RuntimeError(f"FFmpeg завершился с кодом {encoder.returncode}: {detail}")

        dimensions = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "V:0",
             "-show_entries", "stream=width,height", "-of", "json", fixed_video_path],
            capture_output=True, text=True,
        )
        if dimensions.returncode:
            raise RuntimeError(
                "FFprobe не смог прочитать перекодированный файл: "
                + dimensions.stderr.strip()
            )
        streams = json.loads(dimensions.stdout)["streams"]
        if not streams or not streams[0].get("width") or not streams[0].get("height"):
            raise ValueError("В перекодированном файле нет видеодорожки с размерами.")
        width, height = streams[0]["width"], streams[0]["height"]

        # Удаление оригинала
        if os.path.exists(video_path):
            os.remove(video_path)
            print(f"Оригинальное видео {video_path} удалено.")
        else:
            print(f"Оригинальное видео {video_path} не найдено для удаления.")

        return fixed_video_path, width, height

    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Ошибка при обработке видео через FFmpeg: {e}")


@bot.message_handler(commands=['youtube_blocked_test'])
def youtube_blocked_test(message):
    if message.from_user.id != config.ADMIN_ID:
        bot.reply_to(message, "Эта команда доступна только администратору.")
        return

    try:
        # Подготовка
        download_dir = os.path.join(os.path.dirname(__file__), 'downloads')
        os.makedirs(download_dir, exist_ok=True)
        output_template = os.path.join(download_dir, '%(title)s.%(ext)s')

        ytdlp_command = [
            sys.executable, "-m", "yt_dlp",
            "--proxy", "socks5://127.0.0.1:9050",
            "--cookies", "web_auth_storage.txt",
            "-f", "(bv*+ba/b)[height<=720]",
            "-o", output_template,
            "https://www.youtube.com/watch?v=QnaS8T4MdrI"
        ]

        # Первичное сообщение
        status_message = bot.send_message(message.chat.id, "🔄 Загрузка видео...")

        # Запуск yt-dlp
        process = subprocess.Popen(
            ytdlp_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1
        )

        last_edit_time = 0
        for line in process.stdout:
            if not line.strip():
                continue

            print(f"[yt-dlp] {line.strip()}")  # лог в stdout → journalctl

            # Попытка найти прогресс
            progress_match = re.search(r'(\d{1,3}\.\d+)%', line)
            if progress_match:
                percent = float(progress_match.group(1))
                blocks = int(percent / 10)
                bar = "▓" * blocks + "░" * (10 - blocks)
                now = time.time()
                if now - last_edit_time > 1:  # не обновлять чаще 1 раза в секунду
                    bot.edit_message_text(
                        f"📥 Прогресс: `{bar} {percent:.1f}%`",
                        chat_id=message.chat.id,
                        message_id=status_message.message_id,
                        parse_mode="Markdown"
                    )
                    last_edit_time = now

        process.wait()

        if process.returncode != 0:
            bot.edit_message_text("❌ Загрузка завершилась с ошибкой.", chat_id=message.chat.id, message_id=status_message.message_id)
            return

        # Поиск и обработка видео
        downloaded_files = [f for f in os.listdir(download_dir) if f.endswith(('.mp4', '.mkv'))]
        if not downloaded_files:
            bot.edit_message_text("⚠️ Не удалось найти загруженное видео.", chat_id=message.chat.id, message_id=status_message.message_id)
            return

        video_path = os.path.join(download_dir, downloaded_files[0])
        fixed_video_path, width, height = process_video(video_path)

        # Отправка видео
        send_video_to_user(
            bot=bot,
            chat_id=message.chat.id,
            video_path=fixed_video_path,
            width=width,
            height=height,
        )

        # Удаление
        if os.path.exists(fixed_video_path):
            os.remove(fixed_video_path)

    except Exception as e:
        bot.send_message(message.chat.id, f"🚫 Ошибка: {e}")


@bot.message_handler(commands=['instagram_test'])
def instagram_test(message):
    if message.from_user.id != config.ADMIN_ID:
        bot.reply_to(message, "Эта команда доступна только администратору.")
        return

    try:
        # Подготовка путей и команды
        download_dir = os.path.join(os.path.dirname(__file__), 'downloads')
        os.makedirs(download_dir, exist_ok=True)
        output_template = os.path.join(download_dir, '%(title)s.%(ext)s')

        ytdlp_command = [
            sys.executable, "-m", "yt_dlp",
            "--proxy", "socks5://127.0.0.1:9050",
            "--cookies", "web_auth_storage.txt",
            "-f", "mp4",
            "-o", output_template,
            "https://www.instagram.com/reel/DFk0NvTuX4S/?igsh=MWZ1MTFhOWExMGV5bQ=="
        ]

        # Первичное сообщение
        status_message = bot.send_message(message.chat.id, "🔄 Загрузка Instagram-видео...")

        # Запуск yt-dlp с выводом прогресса
        process = subprocess.Popen(
            ytdlp_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1
        )

        last_edit_time = 0
        for line in process.stdout:
            if not line.strip():
                continue

            # Отображение прогресса
            progress_match = re.search(r'(\d{1,3}\.\d+)%', line)
            if progress_match:
                percent = float(progress_match.group(1))
                blocks = int(percent / 10)
                bar = "▓" * blocks + "░" * (10 - blocks)
                now = time.time()
                if now - last_edit_time > 1:
                    bot.edit_message_text(
                        f"📥 Прогресс: `{bar} {percent:.1f}%`",
                        chat_id=message.chat.id,
                        message_id=status_message.message_id,
                        parse_mode="Markdown"
                    )
                    last_edit_time = now

        process.wait()

        if process.returncode != 0:
            bot.edit_message_text("❌ Ошибка при загрузке видео.", chat_id=message.chat.id, message_id=status_message.message_id)
            return

        # Поиск загруженного файла
        downloaded_files = [f for f in os.listdir(download_dir) if f.endswith(('.mp4', '.mkv'))]
        if not downloaded_files:
            bot.edit_message_text("⚠️ Не удалось найти загруженное видео.", chat_id=message.chat.id, message_id=status_message.message_id)
            return

        video_path = os.path.join(download_dir, downloaded_files[0])

        # Обработка видео
        fixed_video_path, width, height = process_video(video_path)

        # Отправка пользователю
        send_video_to_user(
            bot=bot,
            chat_id=message.chat.id,
            video_path=fixed_video_path,
            width=width,
            height=height,
        )

        # Удаление обработанного файла
        if os.path.exists(fixed_video_path):
            os.remove(fixed_video_path)

    except Exception as e:
        bot.send_message(message.chat.id, f"🚫 Ошибка: {e}")


async def remember_private_chat(message):
    if message.chat.type == "private":
        try:
            await asyncio.to_thread(broadcasts.remember_users, [message.chat.id])
        except Exception as error:
            log(f"[BOT] Не удалось записать получателя рассылки: {type(error).__name__}")


async def run_broadcast(chat_id, recipients, text):
    sent, failed = await broadcasts.send_to_users(bot, recipients, text)
    try:
        await bot.send_message(chat_id, f"Рассылка завершена. Отправлено: {sent}. Не доставлено: {failed}.")
    except Exception as error:
        log(f"[BOT] Не удалось сообщить итог рассылки: {type(error).__name__}")


@bot.message_handler(commands=["broadcast"])
async def broadcast_message(message):
    global broadcast_task
    if message.from_user.id != config.ADMIN_ID or message.chat.type != "private":
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) == 1:
        await bot.reply_to(message, "Напишите /broadcast и текст объявления.")
        return
    if broadcast_task is not None and not broadcast_task.done():
        await bot.reply_to(message, "Предыдущая рассылка ещё выполняется.")
        return

    try:
        recipients = await asyncio.to_thread(broadcasts.get_users)
    except Exception as error:
        log(f"[BOT] Не удалось прочитать список рассылки: {type(error).__name__}")
        await bot.reply_to(message, "Не удалось прочитать список рассылки. Попробуйте позже.")
        return
    if not recipients:
        await bot.reply_to(message, "В списке рассылки пока нет пользователей.")
        return
    if broadcast_task is not None and not broadcast_task.done():
        await bot.reply_to(message, "Предыдущая рассылка ещё выполняется.")
        return

    broadcast_task = asyncio.create_task(run_broadcast(message.chat.id, recipients, parts[1]))
    await bot.reply_to(message, f"Начинаю рассылку. Получателей: {len(recipients)}.")



@bot.message_handler(commands=["download_stats"])
async def show_download_stats(message):
    if message.from_user.id != config.ADMIN_ID or message.chat.type != "private":
        return

    try:
        domains = await asyncio.to_thread(error_reports.download_stats_by_domain)
        failed, handled, recent_failed = await asyncio.to_thread(error_reports.recent_failure_stats)
        recent_success, full_day = await asyncio.to_thread(error_reports.recent_success_stats)
        open_reports = await asyncio.to_thread(error_reports.list_failures, 0, 3, False)
        handled_reports = await asyncio.to_thread(error_reports.list_failures, 0, 3, True)
    except Exception as error:
        log(f"[BOT] Не удалось прочитать статистику загрузок: {type(error).__name__}")
        await bot.reply_to(message, "Не удалось прочитать статистику. Попробуйте позже.")
        return

    successful = sum(row[1] for row in domains)
    header = (
        f"Последние 24 часа: {recent_success} доставлено, {recent_failed} с ошибкой\n"
        f"За всё время: {successful} доставлено, {failed} с ошибкой\n"
        f"Ошибки: {failed - handled} открыто, {handled} обработано"
    )
    if not full_day:
        header += "\nУчёт времени доставок только запущен. За первые 24 часа число доставок может быть неполным."
    header += "\nОтчёты и их ID: /error_reports"
    rows = [f"{domain} — {success_count} доставлено, {failure_count} с ошибкой"
            for domain, success_count, failure_count in domains]
    sections = []
    for title, reports in (("Последние открытые ошибки", open_reports),
                           ("Последние обработанные ошибки", handled_reports)):
        entries = []
        for report_id, _, url, stage, reason, _, _ in reports:
            try:
                host = urlsplit(url).hostname or "Неизвестный источник"
            except ValueError:
                host = "Неизвестный источник"
            summary = " ".join(reason.split())
            if len(summary) > 160:
                summary = summary[:157] + "…"
            entries.append(f"{host} · {stage}\n{summary}\nID: {report_id}")
        sections.append(title + "\n" + ("\n\n".join(entries) if entries else "Нет."))
    if rows:
        sections.append("По источникам за всё время:\n" + "\n".join(rows))
    text = "\n\n".join([header, *sections])
    if len(text.encode("utf-16-le")) // 2 <= 4096:
        await bot.reply_to(message, text, disable_web_page_preview=True)
    else:
        document = telebot.types.InputFile(
            BytesIO(text.encode("utf-8")), file_name="download-stats.txt",
        )
        await bot.send_document(message.chat.id, document, caption=header)


@bot.message_handler(commands=["resolve_error"])
async def resolve_error(message):
    if message.from_user.id != config.ADMIN_ID or message.chat.type != "private":
        return
    parts = message.text.split(maxsplit=1)
    report_id = parts[1].strip().lower() if len(parts) == 2 else ""
    if not re.fullmatch(r"[a-f0-9]{32}", report_id):
        await bot.reply_to(message, "Укажите ID из /error_reports: /resolve_error ID")
        return
    try:
        handled = await asyncio.to_thread(error_reports.mark_handled, report_id)
    except Exception as error:
        log(f"[BOT] Не удалось отметить отчёт: {type(error).__name__}")
        await bot.reply_to(message, "Не удалось обновить отчёт. Попробуйте позже.")
        return
    await bot.reply_to(message, "Ошибка отмечена как обработанная." if handled else "Отчёт с таким ID не найден.")


@bot.message_handler(commands=["error_reports"])
async def show_error_reports(message):
    if message.from_user.id != config.ADMIN_ID or message.chat.type != "private":
        return

    parts = message.text.split(maxsplit=1)
    argument = parts[1].strip() if len(parts) == 2 else "1"
    if not re.fullmatch(r"[0-9]{1,9}", argument) or int(argument) == 0:
        await bot.reply_to(message, "Укажите номер страницы, например /error_reports 2.")
        return
    page = int(argument)
    page_size = 5
    try:
        reports = await asyncio.to_thread(
            error_reports.list_failures, (page - 1) * page_size, page_size + 1,
        )
    except Exception as error:
        log(f"[BOT] Не удалось прочитать отчёты: {type(error).__name__}")
        await bot.reply_to(message, "Не удалось прочитать отчёты. Попробуйте позже.")
        return

    if not reports:
        await bot.reply_to(message, "На этой странице нет отчётов.")
        return

    header = f"Отчёты об ошибках · страница {page}"
    if len(reports) > page_size:
        header += f"\nСледующая страница: /error_reports {page + 1}"
    entries = []
    for report_id, failed_at, url, stage, reason, submitted_at, handled_at in reports[:page_size]:
        submitted = f"{submitted_at} UTC" if submitted_at else "кнопку не нажимали"
        state = "Обработана" if handled_at else "Открыта"
        entries.append(
            f"{failed_at} UTC · {stage} · {state}\nID: {report_id}\nСсылка: {url}\nПричина: {reason}\n"
            f"Отметка пользователя: {submitted}"
        )

    text = "\n\n".join([header, *entries])
    if len(text.encode("utf-16-le")) // 2 <= 4096:
        await bot.reply_to(message, text, disable_web_page_preview=True)
    else:
        document = telebot.types.InputFile(
            BytesIO(text.encode("utf-8")), file_name=f"error-reports-{page}.txt",
        )
        await bot.send_document(message.chat.id, document, caption=header)


@bot.message_handler(commands=['start', 'help'])
async def send_welcome(message):
    await remember_private_chat(message)
    await notify_admin(
        message.from_user.id,
        message.from_user.username,
        message.text
    )

    await bot.reply_to(
        message,
        "Привет! Отправь мне ссылку на видео, и я скачаю его для тебя"
    )

    try:
        with open("margarine_intro.mp4", "rb") as video:
            await bot.send_video(
                message.chat.id,
                video,
                caption=(
                    "Посмотрите видеоинструкцию, чтобы узнать, "
                    "как пользоваться ботом."
                )
            )
    except Exception as e:
        await bot.send_message(
            config.ADMIN_ID,
            f"⚠️ Ошибка при отправке видеоинструкции:\n\n"
            f"Пользователь: @{message.from_user.username} "
            f"(ID: {message.from_user.id})\n"
            f"Ошибка: {e}"
        )



@bot.message_handler(commands=['show_downloads'])
async def show_downloads(message):
    if message.from_user.id == config.ADMIN_ID:
        try:
            # downloads_manager.list_downloads синхронный → в поток
            files = await asyncio.to_thread(
                downloads_manager.list_downloads,
                config.DOWNLOAD_DIR
            )
            if files:
                await bot.send_message(
                    message.chat.id,
                    "Содержимое папки downloads:\n" + "\n".join(files)
                )
            else:
                await bot.send_message(message.chat.id, "Папка downloads пуста.")
        except Exception as e:
            await bot.send_message(
                message.chat.id,
                f"Ошибка при получении содержимого папки: {e}"
            )
    else:
        await bot.reply_to(message, "Эта команда доступна только администратору.")



@bot.message_handler(commands=['clean_downloads'])
async def clean_downloads(message):
    if message.from_user.id == config.ADMIN_ID:
        try:
            # синхронная очистка → в поток
            await asyncio.to_thread(
                downloads_manager.clean_downloads,
                config.DOWNLOAD_DIR
            )
            await bot.send_message(message.chat.id, "Папка downloads очищена.")
        except Exception as e:
            await bot.send_message(message.chat.id, f"Ошибка при очистке папки: {e}")
    else:
        await bot.reply_to(message, "Эта команда доступна только администратору.")



def get_format_str(url):
    if 'instagram.com' in url or 'vimeo.com' in url:
        return 'b'
    elif 'youtube.com/shorts/' in url:
        # Shorts — только fallback без ограничений
        return 'bv*+ba/b/best'
    else:
        return (
            "bestvideo[height=480]+bestaudio/best[height=480]/"
            "bestvideo[height=720]+bestaudio/best[height=720]/"
            "bestvideo[height=360]+bestaudio/best[height=360]/"
            "bv*+ba/b/best"
        )


#def download_with_options(url, use_tor=False):
def download_with_options(url):
    ydl_opts = {
        'format': get_format_str(url),
        'outtmpl': f'{config.DOWNLOAD_DIR}/%(title)s.%(ext)s',
        'quiet': True,
        'no_warnings': True,
        'merge_output_format': 'mp4',
        'force_keyframes_at_cuts': True,
        'overwrites': True,
        'noplaylist': True,
        'no_sabr': True,
        'restrictfilenames': True,
        'geo_bypass': True,
        'retries': 5,
        'fragment_retries': 5,
        'continuedl': True,
    }

#    if use_tor:
#        ydl_opts['proxy'] = 'socks5://127.0.0.1:9050'
#        ydl_opts['cookiefile'] = '/root/Margarine6_bot/web_auth_storage.txt'

    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        video_path = sanitize_filepath(ydl.prepare_filename(info))
        return process_video(video_path)


#def download_video_file(url):
#    try:
#        return download_with_options(url)
#    except Exception as e:
#        print(f"[BOT] Ошибка при первой попытке скачивания: {e}")
#        try:
#            return download_with_options(url, use_tor=True)
#        except Exception as e2:
#            raise RuntimeError(f"[BOT] Ошибка даже через Tor: {e2}")
        
def download_video_file(url):
    try:
        return download_with_options(url)
    except Exception as e:
        raise RuntimeError(f"[BOT] Ошибка при скачивании видео: {e}")
    
def log(msg: str):
    print(msg, flush=True)



def run_ytdlp(command, hostname, report_progress):
    log(f"[BOT] starting yt-dlp for {hostname}")
    error = ""
    timeout_error = ""
    needs_login = False
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    ) as process:
        for line in process.stdout:
            line = line.strip()
            if not line:
                continue
            if report_progress is not None:
                match = re.match(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
                if match:
                    report_progress(float(match[1]))
            if line.startswith("ERROR:") and line != "ERROR:":
                error = line
            lower = line.lower()
            if ("timed out" in lower and "connect" in lower) or "connect timeout" in lower:
                timeout_error = line
            if "redirected to the login page" in lower or "login required" in lower:
                needs_login = True
        return_code = process.wait()
    log(f"[BOT] yt-dlp returncode={return_code}")
    return return_code, error or timeout_error, bool(timeout_error), needs_login


def download_with_progress(url, download_dir, report_progress=None, instagram_cookies=None, *, youtube_cookies=None):
    os.makedirs(download_dir, exist_ok=True)
    output_template = os.path.join(download_dir, '%(title)s.%(ext)s')
    format_str = get_format_str(url)

    hostname = urlsplit(url).hostname or ""
    is_instagram = hostname == "instagram.com" or hostname.endswith(".instagram.com")
    is_youtube = hostname in ("youtube.com", "youtu.be") or hostname.endswith(".youtube.com")
    is_vk = any(hostname == domain or hostname.endswith(f".{domain}")
                for domain in ("vk.com", "vkvideo.ru"))

    ytdlp_command = [
        sys.executable, "-m", "yt_dlp",
        "-f", format_str,
        "-o", output_template,
        "--merge-output-format", "mp4",
        "--force-keyframes-at-cuts",
        "--no-playlist",
        "--restrict-filenames",
        "--geo-bypass",
        "--concurrent-fragments", "4",
        "--retries", "1" if is_vk else "5",
        "--fragment-retries", "5",
        "--continue",
    ]

    if report_progress is not None:
        ytdlp_command.extend(["--newline", "--progress-delta", "1"])

    routes = [[]]
    if is_vk:
        routes = [
            ["--socket-timeout", "8"],
            ["--socket-timeout", "15", "--proxy", "socks5://127.0.0.1:9050"],
        ]

    with ExitStack() as resources:
        if is_instagram:
            cookie_files = [
                path for path in (INSTAGRAM_COOKIES_FILE, instagram_session.CACHED_COOKIES)
                if os.path.isfile(path)
            ]
            if instagram_cookies is not None or cookie_files:
                directory = resources.enter_context(tempfile.TemporaryDirectory())
                cookie_copy = os.path.join(directory, "cookies.txt")
                if instagram_cookies is None:
                    shutil.copyfile(max(cookie_files, key=os.path.getmtime), cookie_copy)
                else:
                    with open(cookie_copy, "wb") as output:
                        output.write(instagram_cookies)
                ytdlp_command.extend(["--cookies", cookie_copy])

        if is_youtube and youtube_cookies is not None:
            directory = resources.enter_context(tempfile.TemporaryDirectory())
            cookie_copy = os.path.join(directory, "youtube.cookies")
            with open(cookie_copy, "wb") as output:
                output.write(youtube_cookies)
            ytdlp_command.extend([
                "--cookies", cookie_copy,
                "--js-runtimes", "deno:/usr/local/lib/margarine6/deno",
            ])

        for index, route in enumerate(routes):
            if index:
                log("[BOT] Повторяю загрузку VK через Tor после сетевого тайм-аута")
                if report_progress is not None:
                    report_progress(None)

            return_code, error, timeout, needs_login = run_ytdlp(
                ytdlp_command + route + ["--", url], hostname, report_progress,
            )
            if return_code == 0 or not timeout:
                break

    if return_code != 0:
        if is_youtube and re.search(r"sign in to confirm.*not a bot", error, re.IGNORECASE):
            raise youtube_session.YouTubeLoginRequired(error)
        if is_instagram and (needs_login or "HTTP Error 401: Unauthorized" in error):
            raise instagram_session.InstagramLoginRequired(f"Instagram требует входа. {error}".strip())
        raise RuntimeError(error or "Загрузка завершилась с ошибкой (yt-dlp)")

    downloaded_files = [
        f for f in os.listdir(download_dir)
        if f.endswith(('.mp4', '.mkv'))
    ]
    if not downloaded_files:
        raise RuntimeError("Не удалось найти загруженное видео после скачивания")

    return os.path.join(download_dir, downloaded_files[0])



async def notify_instagram_login_required():
    async with instagram_alert_lock:
        try:
            if config.ADMIN_ID and not instagram_session.LOGIN_ALERT.exists():
                await bot.send_message(
                    config.ADMIN_ID,
                    "Instagram требует повторного входа. Откройте Instagram в серверном Chromium "
                    "и войдите снова. Следующая загрузка попробует обновить сессию.",
                )
                instagram_session.LOGIN_ALERT.touch()
        except Exception as error:
            log(f"[BOT] Не удалось сохранить или отправить уведомление Instagram: {type(error).__name__}")


async def download_requested_video(url, domain, directory, report_progress):
    try:
        path = await asyncio.to_thread(download_with_progress, url, directory, report_progress)
    except youtube_session.YouTubeLoginRequired:
        try:
            cookies = await asyncio.to_thread(youtube_session.read_youtube_session)
        except (OSError, RuntimeError) as error:
            log(f"[BOT] Не удалось прочитать сессию YouTube: {type(error).__name__}")
            cookies = None
        if cookies is None:
            raise
        if report_progress is not None:
            report_progress(None)
        log("[BOT] Повторяю загрузку YouTube с сессией Chromium")
        path = await asyncio.to_thread(
            download_with_progress, url, directory, report_progress, youtube_cookies=cookies,
        )
    except instagram_session.InstagramLoginRequired:
        try:
            cookies = await asyncio.to_thread(instagram_session.read_browser_session)
        except (OSError, RuntimeError) as error:
            log(f"[BOT] Не удалось обновить сессию Instagram: {type(error).__name__}")
            cookies = None
        if cookies is None:
            await notify_instagram_login_required()
            raise
        try:
            path = await asyncio.to_thread(download_with_progress, url, directory, report_progress, cookies)
        except instagram_session.InstagramLoginRequired:
            await notify_instagram_login_required()
            raise
        try:
            await asyncio.to_thread(instagram_session.cache_cookies, cookies)
        except OSError as error:
            log(f"[BOT] Не удалось сохранить обновлённую сессию Instagram: {type(error).__name__}")

    if domain == "instagram.com" or domain.endswith(".instagram.com"):
        async with instagram_alert_lock:
            try:
                instagram_session.LOGIN_ALERT.unlink(missing_ok=True)
            except OSError as error:
                log(f"[BOT] Не удалось сбросить отметку уведомления Instagram: {type(error).__name__}")
    return path


@bot.message_handler(content_types=['text'])
async def handle_download_request(message):
    await remember_private_chat(message)

    url = message.text.strip()
    try:
        parsed_url = urlsplit(url)
        domain = parsed_url.hostname if parsed_url.scheme in ("http", "https") else None
    except ValueError:
        domain = None
    if not domain:
        await bot.reply_to(message, "Пришлите ссылку на видео, начиная с http:// или https://.")
        return

    if domain == "oniseptv.onisep.fr" or domain.endswith(".oniseptv.onisep.fr"):
        await bot.reply_to(message, "Onisep TV не поддерживается. Пришлите прямую ссылку на видео с другого сайта.")
        return

    day = datetime.now(ZoneInfo("Asia/Yekaterinburg")).date().isoformat()
    status_message = None
    stage = "проверка подписки"
    percent = None
    stop_progress = asyncio.Event()
    progress_task = None
    loop = asyncio.get_running_loop()

    def set_percent(expected_stage, value):
        nonlocal percent
        if stage == expected_stage:
            percent = value

    async def show_progress():
        started_at = loop.time()
        labels = {
            "скачивание": "⬇️ Скачиваю видео",
            "обработка": "🎞 Перекодирую видео",
            "отправка": "📤 Отправляю видео в Telegram",
        }
        while not stop_progress.is_set():
            elapsed = int(loop.time() - started_at)
            minutes, seconds = divmod(elapsed, 60)
            text = f"{labels[stage]}\nПрошло: {minutes}:{seconds:02d}"
            if percent is not None:
                value = max(0, min(100, int(percent)))
                unit = " текущего файла" if stage == "скачивание" else ""
                text += f"\n{PROGRESS_BARS[value // 10]} {value}%{unit}"
            try:
                await asyncio.wait_for(bot.edit_message_text(
                    text, chat_id=message.chat.id, message_id=status_message.message_id,
                ), timeout=6)
            except Exception as error:
                log(f"[BOT] Не удалось обновить прогресс: {type(error).__name__}")
            try:
                await asyncio.wait_for(stop_progress.wait(), timeout=PROGRESS_UPDATE_INTERVAL)
            except asyncio.TimeoutError:
                pass

    async def finish_progress():
        stop_progress.set()
        if progress_task is not None:
            await progress_task

    try:
        if not await is_subscribed(message.from_user.id):
            await bot.reply_to(
                message,
                "Бот бесплатный, но работает только для подписчиков "
                "моего телеграм канала: "
                "[Передатчик Вована](https://t.me/+AM5qac1gwTUwMGNi)",
                parse_mode='Markdown',
            )
            return

        stage = "скачивание"
        status_message = await bot.reply_to(message, "🔄 Начинаю загрузку видео...")
        progress_task = asyncio.create_task(show_progress())
        with tempfile.TemporaryDirectory(prefix="request-", dir=config.DOWNLOAD_DIR) as directory:
            video_path = await download_requested_video(
                url, domain, directory,
                lambda value: loop.call_soon_threadsafe(set_percent, "скачивание", value),
            )

            stage, percent = "обработка", None
            fixed_video_path, width, height = await asyncio.to_thread(
                process_video, video_path,
                lambda value: loop.call_soon_threadsafe(set_percent, "обработка", value),
            )

            stage, percent = "отправка", None
            await send_video_to_user(bot, message.chat.id, fixed_video_path, width, height)
    except asyncio.CancelledError:
        if progress_task is not None:
            progress_task.cancel()
        raise
    except Exception as error:
        markup = None
        try:
            report_id = await asyncio.to_thread(
                error_reports.record_failure, message.from_user.id, url, stage, error, day,
            )
            markup = telebot.types.InlineKeyboardMarkup()
            markup.add(telebot.types.InlineKeyboardButton(
                "Отправить отчёт об ошибке", callback_data=f"error_report:{report_id}",
            ))
        except Exception as storage_error:
            log(f"[BOT] Не удалось подготовить отчёт: {type(storage_error).__name__}")

        await finish_progress()
        detail = (
            " Instagram требует входа. Сообщите администратору бота."
            if isinstance(error, instagram_session.InstagramLoginRequired) else ""
        )
        if isinstance(error, youtube_session.YouTubeLoginRequired):
            detail = " YouTube запросил подтверждение входа. Попробуйте позже."
        if stage == "скачивание" and re.search(
            r"^ERROR: \[youtube\] [\w-]+: (?:This )?video is unavailable\b",
            str(error), re.IGNORECASE,
        ):
            detail = " Это видео недоступно на YouTube. Попробуйте открыть его там или пришлите другую ссылку."
        if stage == "скачивание" and "Unsupported URL:" in str(error):
            detail = " Эта ссылка не поддерживается. Попробуйте прямую ссылку на видео."
        text = f"🚫 Не удалось доставить видео. Этап: {stage}.{detail}"
        try:
            await bot.send_message(message.chat.id, text, reply_markup=markup)
        except Exception:
            if status_message is None:
                raise
            await bot.edit_message_text(
                text, chat_id=message.chat.id, message_id=status_message.message_id,
                reply_markup=markup,
            )
            return
        if status_message is not None:
            try:
                await bot.edit_message_text(
                    "🚫 Не удалось доставить видео.",
                    chat_id=message.chat.id, message_id=status_message.message_id,
                )
            except Exception as status_error:
                log(f"[BOT] Не удалось обновить статус ошибки: {type(status_error).__name__}")
        return

    try:
        await asyncio.to_thread(error_reports.record_success, day, domain)
    except Exception as storage_error:
        log(f"[BOT] Не удалось сохранить статистику: {type(storage_error).__name__}")

    await finish_progress()
    try:
        await bot.edit_message_text(
            "✅ Видео готово и отправлено.",
            chat_id=message.chat.id,
            message_id=status_message.message_id,
        )
    except Exception as error:
        log(f"[BOT] Не удалось обновить статус отправки: {type(error).__name__}")


@bot.callback_query_handler(func=lambda call: bool(call.data and call.data.startswith("error_report:")))
async def submit_error_report(call):
    report_id = call.data.split(":", 1)[1]
    try:
        saved = await asyncio.to_thread(error_reports.submit, report_id, call.from_user.id)
    except Exception as error:
        log(f"[BOT] Не удалось сохранить отчёт: {type(error).__name__}")
        await bot.answer_callback_query(call.id, "Не удалось сохранить отчёт. Попробуйте ещё раз.", show_alert=True)
        return
    if not saved:
        await bot.answer_callback_query(call.id, "Отчёт недоступен.", show_alert=True)
        return
    await bot.answer_callback_query(call.id, "Отчёт сохранён. Спасибо!", show_alert=True)


def main():
    error_reports.initialize_statistics()
    # для AsyncTeleBot нужно вызывать асинхронный polling
    asyncio.run(bot.infinity_polling())  # или bot.polling(), но infinity_polling рекомендован[web:70]
