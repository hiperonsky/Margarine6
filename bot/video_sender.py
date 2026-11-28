import asyncio
import json
import os
import subprocess
import tempfile
from pathlib import Path


MAX_VIDEO_BYTES = 50 * 1024**2


def split_video(video_path, parts_dir):
    info = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration,size",
         "-of", "json", video_path], text=True,
    ))["format"]
    estimated = float(info["duration"]) * (MAX_VIDEO_BYTES * 0.90 / int(info["size"]))
    segment_time = max(1, min(600, int(estimated)))
    template = str(parts_dir / "part-%06d.mp4")

    for _ in range(6):
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", video_path, "-c", "copy",
             "-map", "0", "-f", "segment", "-segment_time", str(segment_time),
             "-reset_timestamps", "1", template],
            check=True,
        )
        parts = [(path, path.stat().st_size) for path in sorted(parts_dir.glob("part-*.mp4"))]
        if not parts:
            raise RuntimeError("FFmpeg не создал части видео.")
        largest = max(size for _, size in parts)
        if largest <= MAX_VIDEO_BYTES:
            return parts
        if segment_time == 1:
            break
        for path, _ in parts:
            path.unlink()
        shortened = int(segment_time * min(0.8, 0.9 * MAX_VIDEO_BYTES / largest))
        segment_time = max(1, shortened)

    raise RuntimeError("Не удалось разделить видео на части до 50 МБ.")


async def _notify_admin(bot, admin_id, text):
    try:
        await bot.send_message(admin_id, text)
    except Exception as error:
        print(f"Не удалось уведомить администратора: {type(error).__name__}")


async def send_video_to_user(
    bot, chat_id, user_id, username, url, video_path, width, height, admin_id
):
    path = Path(video_path)
    try:
        size = await asyncio.to_thread(os.path.getsize, path)
        size_mb = size / 1024**2
        if size > MAX_VIDEO_BYTES:
            await bot.send_message(chat_id, "Файл больше 50 МБ. Подготавливаю части для отправки.")
            with tempfile.TemporaryDirectory(prefix="parts-", dir=path.resolve().parent) as directory:
                parts = await asyncio.to_thread(split_video, path, Path(directory))
                if chat_id != admin_id:
                    sizes = "\n".join(
                        f"Часть {index}: {part_size / 1024**2:.2f} МиБ"
                        for index, (_, part_size) in enumerate(parts, 1)
                    )
                    await _notify_admin(
                        bot, admin_id,
                        f"Видео разделено на части.\nID: {user_id}\nИмя: @{username}\n"
                        f"Ссылка: {url}\nИмя файла: {path.name} ({size_mb:.2f} МиБ)\n{sizes}",
                    )
                for index, (part, _) in enumerate(parts, 1):
                    data = await asyncio.to_thread(part.read_bytes)
                    await bot.send_video(
                        chat_id, data, width=width, height=height,
                        caption=f"Часть {index} из {len(parts)}",
                    )
                    print(f"Часть {part} отправлена.")
            return

        data = await asyncio.to_thread(path.read_bytes)
        await bot.send_video(chat_id, data, width=width, height=height)
        await _notify_admin(
            bot, admin_id,
            f"✅ Видео успешно скачано и отправлено пользователю:\n"
            f"ID: {user_id}\nИмя: @{username}\nСсылка: {url}\n"
            f"Имя файла: {path.name}\nРазмер файла: {size_mb:.2f} МиБ",
        )
    except Exception as error:
        if chat_id != admin_id:
            await _notify_admin(bot, admin_id, f"Ошибка при отправке видео: {error}")
        raise
    finally:
        try:
            await asyncio.to_thread(path.unlink)
            print(f"Видео {video_path} удалено.")
        except FileNotFoundError:
            pass
        except OSError as error:
            print(f"Не удалось удалить временное видео: {error}")
