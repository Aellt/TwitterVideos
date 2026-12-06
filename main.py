import asyncio
import base64
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart


# ---------- Настройки ----------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    force=True,  # убирает дублирование строк в логах
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
X_COOKIES = os.getenv("X_COOKIES")
X_COOKIES_B64 = os.getenv("X_COOKIES_B64")

MAX_FILE_SIZE = 49 * 1024 * 1024  # лимит Bot API на отправку файла
ALBUM_SIZE = 10                   # максимум элементов в альбоме Telegram

if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# ---------- Подготовка cookies ----------

# Одна запись Netscape cookies.txt: 7 полей, разделённых любыми пробельными
# символами (табы, пробелы, даже переносы, если панель всё испортила).
COOKIE_RE = re.compile(
    r"(#HttpOnly_)?(\.?[A-Za-z0-9.\-]+)\s+(TRUE|FALSE)\s+(\S+)\s+"
    r"(TRUE|FALSE)\s+(-?\d+)\s+(\S+)\s+(\S+)",
    re.IGNORECASE,
)


def load_raw_cookies() -> tuple[str | None, str]:
    """Берёт cookies из X_COOKIES_B64 (приоритет) или из X_COOKIES."""
    if X_COOKIES_B64 and X_COOKIES_B64.strip():
        try:
            compact = "".join(X_COOKIES_B64.split())
            decoded = base64.b64decode(compact).decode("utf-8-sig")
            return decoded, "X_COOKIES_B64"
        except Exception as e:
            logger.warning(
                "Не удалось декодировать X_COOKIES_B64: %s", type(e).__name__
            )
    return X_COOKIES, "X_COOKIES"


def prepare_cookies() -> str | None:
    """
    Находит все записи cookies в тексте независимо от того, как панель
    испортила переносы и табы, дублирует их для x.com и twitter.com
    и возвращает содержимое Netscape cookies.txt.
    Значения cookies никогда не попадают в логи.
    """
    raw, source = load_raw_cookies()

    if not raw or not raw.strip():
        logger.warning(
            "Cookies не заданы (%s пуста). Загрузка будет без авторизации.",
            source,
        )
        return None

    raw = raw.strip().replace("\r\n", "\n").replace("\r", "\n")

    # Если панель сохранила переносы или табы как буквальные \n и \t.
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
        (
            httponly,
            domain,
            subdomains,
            path,
            secure,
            expiry,
            name,
            value,
        ) = m.groups()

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

        # Дублируем куки для второго домена (x.com <-> twitter.com).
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
            "Ни одной записи cookie не распознано. Проверь формат: "
            "нужен Netscape cookies.txt (7 полей в строке). "
            "Надёжнее передать файл через X_COOKIES_B64."
        )
        return None

    if not has_auth or not has_ct0:
        logger.warning(
            "Нет auth_token и/или ct0 для x.com/twitter.com — "
            "авторизация не заработает, экспортируй cookies заново."
        )
    if expired_auth:
        logger.warning(
            "Срок действия auth_token истёк — нужен свежий экспорт."
        )

    content = "# Netscape HTTP Cookie File\n" + "\n".join(result_lines) + "\n"

    # Проверяем, что yt-dlp сам читает получившийся файл.
    try:
        from yt_dlp.cookies import YoutubeDLCookieJar

        fd, test_path = tempfile.mkstemp(
            prefix="x_cookies_test_", suffix=".txt"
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


# ---------- Определение GIF ----------

def entry_is_gif(entry: dict) -> bool:
    """
    GIF в X — это короткий MP4 без звука на video.twimg.com/tweet_video/.
    Признак №1: в URL есть tweet_video.
    Признак №2: yt-dlp явно сообщил, что аудио нет (acodec == "none").
    Значение None (кодек неизвестен) GIF-ом не считаем, чтобы обычные
    видео со звуком не уходили как анимации.
    """
    candidates = [entry] + list(entry.get("requested_formats") or [])
    candidates += list(entry.get("formats") or [])

    for item in candidates:
        if "tweet_video" in (item.get("url") or ""):
            return True

    return entry.get("acodec") == "none" and bool(entry.get("vcodec"))


# ---------- Скачивание видео ----------

def download_videos(url: str, folder: str) -> list[tuple[Path, bool]]:
    """Скачивает все видео поста, возвращает [(файл, is_gif), ...] по порядку."""
    # autonumber гарантирует уникальные имена и сохраняет порядок видео.
    output_template = str(
        Path(folder) / "%(autonumber)05d_%(id)s.%(ext)s"
    )
    cookies_path = None

    try:
        ydl_opts = {
            "format": "best[ext=mp4]/best",
            "outtmpl": output_template,
            "noplaylist": False,    # скачиваем все видео поста, не только первое
            "quiet": True,
            "no_warnings": False,
            "logger": logger,
            "socket_timeout": 30,
            "retries": 3,
            "fragment_retries": 3,
            "overwrites": True,
        }

        # Передаём cookies через временный файл Netscape.
        if COOKIES_CONTENT:
            fd, cookies_path = tempfile.mkstemp(
                prefix="x_cookies_",
                suffix=".txt",
            )
            try:
                with os.fdopen(
                    fd, "w", encoding="utf-8", newline="\n"
                ) as cookies_file:
                    cookies_file.write(COOKIES_CONTENT)
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise

            ydl_opts["cookiefile"] = cookies_path

        logger.info(
            "Начинаю загрузку видео. Авторизация cookies: %s",
            "включена" if COOKIES_CONTENT else "отсутствует",
        )

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)

        # Один пост может содержать несколько видео (playlist).
        if info and info.get("_type") == "playlist":
            entries = info.get("entries") or []
        else:
            entries = [info] if info else []
        entries = [e for e in entries if e]

        gif_flags = [entry_is_gif(e) for e in entries]

        # Ищем только результат загрузки в нашей временной папке.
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
            raise RuntimeError("yt-dlp завершился, но видеофайл не найден.")

        # Сопоставляем по порядку; если длины не совпали — всё считаем видео.
        if len(gif_flags) != len(files):
            logger.warning(
                "Число записей (%d) не совпало с числом файлов (%d), "
                "GIF не определяю.",
                len(gif_flags),
                len(files),
            )
            gif_flags = [False] * len(files)

        logger.info(
            "Загружено: файлов=%d, размеры=%s, gif=%s",
            len(files),
            [path.stat().st_size for path in files],
            gif_flags,
        )
        return list(zip(files, gif_flags))

    finally:
        # Не оставляем временный файл авторизации.
        if cookies_path:
            try:
                os.remove(cookies_path)
            except OSError:
                logger.warning("Не удалось удалить временный файл cookies.")


# ---------- Отправка в Telegram ----------

async def send_videos(
    message: types.Message, items: list[tuple[Path, bool]]
) -> None:
    """GIF — как анимации по одной, обычные видео — одним видео или альбомами."""
    gifs = [path for path, is_gif in items if is_gif]
    videos = [path for path, is_gif in items if not is_gif]
    first = True

    # answer_animation нельзя положить в альбом вместе с видео,
    # поэтому GIF отправляются отдельными сообщениями.
    for path in gifs:
        await message.answer_animation(
            animation=types.FSInputFile(str(path)),
            caption="Готово!" if first else None,
        )
        first = False

    for start in range(0, len(videos), ALBUM_SIZE):
        chunk = videos[start:start + ALBUM_SIZE]
        caption = "Готово!" if first else None
        first = False

        if len(chunk) == 1:
            await message.answer_video(
                video=types.FSInputFile(str(chunk[0])),
                caption=caption,
            )
        else:
            media = [
                types.InputMediaVideo(
                    media=types.FSInputFile(str(path)),
                    caption=caption if index == 0 else None,
                )
                for index, path in enumerate(chunk)
            ]
            await message.answer_media_group(media=media)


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

    status_msg = await message.answer("Скачиваю видео, подожди...")

    try:
        with tempfile.TemporaryDirectory(prefix="x_video_") as temp_dir:
            files = await asyncio.to_thread(
                download_videos, url, temp_dir
            )

            sendable = [
                (path, is_gif)
                for path, is_gif in files
                if path.stat().st_size <= MAX_FILE_SIZE
            ]
            skipped = len(files) - len(sendable)

            if not sendable:
                await status_msg.edit_text(
                    "Видео слишком большое для отправки "
                    "этим ботом через стандартный Telegram Bot API."
                )
                return

            await status_msg.edit_text(
                f"Отправляю видео ({len(sendable)} шт.)..."
                if len(sendable) > 1
                else "Отправляю видео..."
            )

            await send_videos(message, sendable)

            if skipped:
                await message.answer(
                    f"Пропущено видео: {skipped} (больше 49 МБ, "
                    "не помещаются в лимит Telegram Bot API)."
                )

        await status_msg.delete()

    except Exception as e:
        # Текст ошибки yt-dlp не содержит cookies, его безопасно логировать.
        error_text = str(e)
        logger.error(
            "Обработка ссылки завершилась ошибкой: %s: %s",
            type(e).__name__,
            error_text,
        )

        if "No video could be found" in error_text:
            user_text = (
                "В этом посте не найдено видео. Возможно, X не отдаёт "
                "его без авторизации — проверь cookies в логах хостинга."
            )
        else:
            user_text = (
                "Не удалось скачать видео. Проверь ссылку и попробуй ещё раз. "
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
