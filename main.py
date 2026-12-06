import asyncio
import base64
import logging
import math
import os
import re
import tempfile
import time
import subprocess
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import yt_dlp
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart


# ---------- Настройки ----------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    force=True,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
X_COOKIES = os.getenv("X_COOKIES")
X_COOKIES_B64 = os.getenv("X_COOKIES_B64")

MAX_FILE_SIZE = 49 * 1024 * 1024
ALBUM_SIZE = 10

# GIF в Telegram тоже ограничен размером отправляемого файла.
# Оставляем тот же лимит, что и для видео.
MAX_GIF_DURATION = 30  # Защита от случайной конвертации длинных роликов.
GIF_FPS = 15
GIF_WIDTH = 480

if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# ---------- Подготовка cookies ----------

COOKIE_RE = re.compile(
    r"(#HttpOnly_)?(\.?[A-Za-z0-9.\-]+)\s+(TRUE|FALSE)\s+(\S+)\s+"
    r"(TRUE|FALSE)\s+(-?\d+)\s+(\S+)\s+(\S+)",
    re.IGNORECASE,
)


def load_raw_cookies() -> tuple[str | None, str]:
    """Берёт cookies из X_COOKIES_B64 (приоритет) или X_COOKIES."""
    if X_COOKIES_B64 and X_COOKIES_B64.strip():
        try:
            compact = "".join(X_COOKIES_B64.split())
            decoded = base64.b64decode(compact).decode("utf-8-sig")
            return decoded, "X_COOKIES_B64"
        except Exception as e:
            logger.warning(
                "Не удалось декодировать X_COOKIES_B64: %s",
                type(e).__name__,
            )
    return X_COOKIES, "X_COOKIES"


def prepare_cookies() -> str | None:
    """
    Нормализует cookies Netscape, дублирует записи для x.com/twitter.com
    и возвращает содержимое временного cookies.txt.
    Значения cookies не записываются в логи.
    """
    raw, source = load_raw_cookies()

    if not raw or not raw.strip():
        logger.warning(
            "Cookies не заданы (%s пуста). Загрузка будет без авторизации.",
            source,
        )
        return None

    raw = raw.strip().replace("\r\n", "\n").replace("\r", "\n")

    if "\n" not in raw and "\\n" in raw:
        raw = raw.replace("\\n", "\n")
    if "\t" not in raw and "\\t" in raw:
        raw = raw.replace("\\t", "\t")

    logger.info(
        "Источник=%s, длина=%d, строк=%d, табов=%d, "
        "начинается_с_#=%s, есть_auth_token=%s, есть_ct0=%s",
        source,
        len(raw),
        raw.count("\n") + 1,
        raw.count("\t"),
        raw.lstrip().startswith("#"),
        "auth_token" in raw,
        "ct0" in raw,
    )

    result_lines: list[str] = []
    seen: set[str] = set()
    names: set[str] = set()
    expired_auth = False
    now = time.time()

    for m in COOKIE_RE.finditer(raw):
        httponly, domain, subdomains, path, secure, expiry, name, value = (
            m.groups()
        )

        prefix = "#HttpOnly_" if httponly else ""
        base = domain.lstrip(".").lower()

        parts = [
            f"{prefix}{domain}",
            subdomains.upper(),
            path,
            secure.upper(),
            expiry,
            name,
            value,
        ]
        variants = [parts]

        if base in ("x.com", "twitter.com"):
            other = "twitter.com" if base == "x.com" else "x.com"
            dot = "." if domain.startswith(".") else ""
            copy = list(parts)
            copy[0] = f"{prefix}{dot}{other}"
            variants.append(copy)

        names.add(name)
        if name == "auth_token":
            try:
                exp = int(expiry)
                if exp and exp < now:
                    expired_auth = True
            except ValueError:
                pass

        for variant in variants:
            out = "\t".join(variant)
            if out not in seen:
                seen.add(out)
                result_lines.append(out)

    has_auth = "auth_token" in names
    has_ct0 = "ct0" in names

    logger.info(
        "Cookies разобраны: записей=%d, auth_token=%s, ct0=%s",
        len(result_lines),
        has_auth,
        has_ct0,
    )

    if not result_lines:
        logger.warning(
            "Ни одной записи cookie не распознано. "
            "Нужен формат Netscape cookies.txt (7 полей в строке)."
        )
        return None

    if not has_auth or not has_ct0:
        logger.warning(
            "Нет auth_token и/или ct0 — авторизация может не сработать."
        )
    if expired_auth:
        logger.warning("Срок действия auth_token истёк — нужен свежий экспорт.")

    content = "# Netscape HTTP Cookie File\n" + "\n".join(result_lines) + "\n"

    try:
        from yt_dlp.cookies import YoutubeDLCookieJar

        fd, test_path = tempfile.mkstemp(
            prefix="x_cookies_test_",
            suffix=".txt",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)

            jar = YoutubeDLCookieJar(test_path)
            jar.load(ignore_discard=True, ignore_expires=True)

            loaded = {
                c.name
                for c in jar
                if "x.com" in c.domain or "twitter.com" in c.domain
            }
            logger.info(
                "yt-dlp загрузил cookies: всего=%d, auth_token=%s, ct0=%s",
                len(list(jar)),
                "auth_token" in loaded,
                "ct0" in loaded,
            )
        finally:
            try:
                os.remove(test_path)
            except OSError:
                pass
    except Exception as e:
        logger.warning(
            "Проверка cookies через yt-dlp не удалась: %s: %s",
            type(e).__name__,
            e,
        )

    return content


COOKIES_CONTENT = prepare_cookies()


# ---------- Работа со ссылками ----------

def is_x_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower()
        return (
            parsed.scheme in ("http", "https")
            and (
                host == "x.com"
                or host.endswith(".x.com")
                or host == "twitter.com"
                or host.endswith(".twitter.com")
            )
        )
    except ValueError:
        return False


# ---------- Вспомогательные функции yt-dlp ----------

def make_ydl_options(folder: str, output_template: str) -> dict:
    options = {
        "format": "best[ext=mp4]/best",
        "outtmpl": output_template,
        "noplaylist": False,
        "quiet": True,
        "no_warnings": False,
        "logger": logger,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "overwrites": True,
    }

    if COOKIES_CONTENT:
        fd, cookies_path = tempfile.mkstemp(
            prefix="x_cookies_",
            suffix=".txt",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(COOKIES_CONTENT)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

        options["cookiefile"] = cookies_path
        # Сохраняем путь, чтобы удалить его после завершения загрузки.
        options["_temporary_cookie_path"] = cookies_path

    return options


def get_tweet_id(url: str) -> str | None:
    """Извлекает ID публикации X из ссылки."""
    match = re.search(r"/status(?:es)?/(\d+)", url)
    return match.group(1) if match else None


def get_x_media_types(url: str) -> list[str] | None:
    """
    Получает типы вложений публикации через публичный syndication endpoint X.
    Для GIF X возвращает тип animated_gif, хотя сам файл отдаётся как MP4.

    Если endpoint недоступен или формат ответа изменился, возвращает None.
    """
    tweet_id = get_tweet_id(url)
    if not tweet_id:
        return None

    # Токен формируется из ID публикации; endpoint не требует API-ключа.
    token_value = (int(tweet_id) / 1e15) * math.pi
    token = base36_token(token_value)

    endpoint = (
        "https://cdn.syndication.twimg.com/tweet-result"
        f"?id={tweet_id}&lang=en&token={token}"
    )
    request = Request(
        endpoint,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
        },
    )

    try:
        with urlopen(request, timeout=15) as response:
            import json
            data = json.loads(response.read().decode("utf-8"))

        media_details = data.get("mediaDetails") or []
        media_types = [
            str(media.get("type", "")).lower()
            for media in media_details
            if isinstance(media, dict)
        ]

        logger.info(
            "Типы медиа X получены: %s",
            media_types if media_types else "медиа не найдены",
        )
        return media_types

    except Exception as e:
        logger.warning(
            "Не удалось получить типы медиа из X: %s: %s",
            type(e).__name__,
            e,
        )
        return None


def base36_token(value: float) -> str:
    """Переводит положительное число с плавающей точкой в base36."""
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    if value == 0:
        return "0"

    integer_part = int(value)
    fraction_part = value - integer_part

    integer_chars = ""
    while integer_part:
        integer_part, remainder = divmod(integer_part, 36)
        integer_chars = alphabet[remainder] + integer_chars

    fraction_chars = []
    # Токен X использует строковое представление base36 с удалением
    # нулей и точки, поэтому генерируем достаточно знаков дробной части.
    for _ in range(18):
        fraction_part *= 36
        digit = int(fraction_part)
        fraction_chars.append(alphabet[digit])
        fraction_part -= digit

    return (integer_chars or "0") + "".join(fraction_chars).rstrip("0")


def is_animated_gif(media_type: str | None) -> bool:
    return (media_type or "").lower() == "animated_gif"


def download_media(url: str, folder: str) -> list[dict]:
    """
    Скачивает медиафайлы и возвращает элементы вида:
    {"path": Path(...), "is_gif": bool}
    """
    output_template = str(
        Path(folder) / "%(autonumber)05d_%(id)s.%(ext)s"
    )
    media_types = get_x_media_types(url)
    options = make_ydl_options(folder, output_template)
    cookies_path = options.pop("_temporary_cookie_path", None)

    try:
        logger.info(
            "Начинаю загрузку. Авторизация cookies: %s",
            "включена" if COOKIES_CONTENT else "отсутствует",
        )

        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)

        if not info:
            raise RuntimeError("yt-dlp не вернул информацию о публикации.")

        files = sorted(
            (
                path
                for path in Path(folder).iterdir()
                if path.is_file()
                and path.suffix.lower() not in (".part", ".ytdl", ".txt")
                and path.stat().st_size > 0
            ),
            key=lambda path: path.name,
        )

        if not files:
            raise RuntimeError("yt-dlp завершился, но медиафайл не найден.")

        # Сопоставляем скачанные файлы с mediaDetails в исходном порядке.
        # Если X не вернул тип медиа, безопасно считаем файл обычным видео.
        result = []

        for index, path in enumerate(files):
            media_type = (
                media_types[index]
                if media_types and index < len(media_types)
                else None
            )
            result.append({
                "path": path,
                "is_gif": is_animated_gif(media_type),
            })

        logger.info(
            "Медиа загружено: файлов=%d, GIF=%d",
            len(result),
            sum(1 for item in result if item["is_gif"]),
        )
        return result

    finally:
        if cookies_path:
            try:
                os.remove(cookies_path)
            except OSError:
                logger.warning("Не удалось удалить временный файл cookies.")


# ---------- Конвертация MP4 в GIF ----------

def convert_video_to_gif(video_path: Path, folder: str) -> Path:
    """
    Конвертирует MP4 в GIF с оптимизированной палитрой.
    Требуется установленный FFmpeg (ffmpeg должен быть доступен в PATH).
    """
    gif_path = Path(folder) / f"{video_path.stem}.gif"

    # Длительность проверяем через ffprobe, чтобы не запускать
    # неограниченную конвертацию больших роликов.
    probe = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )

    try:
        duration = float(probe.stdout.strip())
    except ValueError:
        duration = 0

    if duration and duration > MAX_GIF_DURATION:
        raise RuntimeError(
            f"GIF-анимация слишком длинная для конвертации ({duration:.1f} с)."
        )

    filters = (
        f"fps={GIF_FPS},"
        f"scale={GIF_WIDTH}:-1:flags=lanczos,"
        "split[s0][s1];"
        "[s0]palettegen=stats_mode=diff[p];"
        "[s1][p]paletteuse=dither=bayer"
    )

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i", str(video_path),
            "-vf", filters,
            "-loop", "0",
            str(gif_path),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=180,
    )

    if not gif_path.exists() or gif_path.stat().st_size == 0:
        raise RuntimeError("FFmpeg не создал GIF-файл.")

    return gif_path


# ---------- Отправка в Telegram ----------

async def send_media(message: types.Message, media_items: list[dict]) -> None:
    """
    Отправляет обычные видео как видео, а распознанные GIF — как анимации.
    Смешанные типы отправляются отдельными сообщениями, поскольку Telegram
    не поддерживает GIF-анимации и видео в одном медиагрупповом альбоме
    через единый тип InputMedia.
    """
    caption_used = False

    for item in media_items:
        path: Path = item["path"]
        is_gif = item["is_gif"]
        caption = None if caption_used else "Готово!"

        if is_gif:
            await message.answer_animation(
                animation=types.FSInputFile(str(path)),
                caption=caption,
            )
        else:
            await message.answer_video(
                video=types.FSInputFile(str(path)),
                caption=caption,
            )

        caption_used = True


# ---------- Команды Telegram ----------

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "Привет! Отправь ссылку на публикацию X (Twitter) с видео или GIF."
    )


@dp.message(F.text)
async def download_video_handler(message: types.Message):
    url = message.text.strip()

    if not is_x_url(url):
        await message.answer(
            "Отправь корректную ссылку на публикацию X (Twitter)."
        )
        return

    status_msg = await message.answer("Скачиваю медиа, подожди...")

    try:
        with tempfile.TemporaryDirectory(prefix="x_media_") as temp_dir:
            media_items = await asyncio.to_thread(
                download_media,
                url,
                temp_dir,
            )

            sendable = []
            skipped = 0

            for item in media_items:
                path = item["path"]

                if item["is_gif"]:
                    try:
                        gif_path = await asyncio.to_thread(
                            convert_video_to_gif,
                            path,
                            temp_dir,
                        )
                        if gif_path.stat().st_size <= MAX_FILE_SIZE:
                            sendable.append({
                                "path": gif_path,
                                "is_gif": True,
                            })
                        else:
                            skipped += 1
                    except Exception:
                        logger.exception(
                            "Не удалось преобразовать %s в GIF; "
                            "отправляю исходное видео.",
                            path.name,
                        )
                        if path.stat().st_size <= MAX_FILE_SIZE:
                            sendable.append({
                                "path": path,
                                "is_gif": False,
                            })
                        else:
                            skipped += 1
                else:
                    if path.stat().st_size <= MAX_FILE_SIZE:
                        sendable.append(item)
                    else:
                        skipped += 1

            if not sendable:
                await status_msg.edit_text(
                    "Не удалось отправить медиа: файлы превышают лимит "
                    "49 МБ или не были скачаны."
                )
                return

            await status_msg.edit_text(
                f"Отправляю медиа ({len(sendable)} шт.)..."
            )

            await send_media(message, sendable)

            if skipped:
                await message.answer(
                    f"Пропущено файлов: {skipped} "
                    "(размер превышает лимит 49 МБ)."
                )

        await status_msg.delete()

    except Exception as e:
        error_text = str(e)
        logger.error(
            "Обработка ссылки завершилась ошибкой: %s: %s",
            type(e).__name__,
            error_text,
        )

        if "No video could be found" in error_text:
            user_text = (
                "В этой публикации не найдено видео. Возможно, X не отдаёт "
                "его без авторизации — проверь cookies в логах хостинга."
            )
        else:
            user_text = (
                "Не удалось скачать медиа. Проверь ссылку и попробуй ещё раз. "
                "Если ошибка повторяется, проверь логи хостинга."
            )

        try:
            await status_msg.edit_text(user_text)
        except Exception:
            logger.exception("Не удалось обновить статусное сообщение.")


# ---------- Запуск ----------

async def main():
    logger.info("Запуск Telegram-бота")
    logger.info("Версия yt-dlp: %s", yt_dlp.version.__version__)

    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
