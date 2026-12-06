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
