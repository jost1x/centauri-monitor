"""Build and run the Telegram bot application."""

import asyncio

from loguru import logger
from telegram.ext import Application, CallbackQueryHandler, CommandHandler

from telegram_printer_monitor.config import settings
from telegram_printer_monitor.handlers import (
    chat_id,
    control,
    on_error,
    photo,
    start,
    state,
    stop_confirmation,
    video,
)
from telegram_printer_monitor.printer import CentauriPrinter

ACTIVE_PRINT_STATUSES = {1, 5, 6, 13, 15, 16}
COMPLETED_STATUS = 9
ERROR_STATUS = 14


async def notify_print_started(
    application: Application,
    printer: CentauriPrinter,
    filename: str | None,
    task_id: str | None,
) -> None:
    message = f"🖨️ Impresión iniciada: {filename or 'sin nombre'}"
    for chat_id in settings.allowed_chat_ids:
        try:
            await application.bot.send_message(chat_id, message)
        except Exception:
            logger.exception("Could not send print-start notification to chat {}", chat_id)

    if task_id is None:
        return
    preview = await printer.print_thumbnail(task_id)
    if preview is None:
        logger.debug("No rendered preview is available for print task {}", task_id)
        return

    for chat_id in settings.allowed_chat_ids:
        try:
            await application.bot.send_photo(
                chat_id,
                photo=preview,
                caption=f"Vista previa: {filename or 'impresión'}",
            )
        except Exception:
            logger.exception("Could not send print preview to chat {}", chat_id)


async def monitor_prints(application: Application) -> None:
    """Notify authorized chats when an observed print starts, completes, or fails."""
    printer: CentauriPrinter = application.bot_data["printer"]
    active_print = False
    filename: str | None = None
    first_status = True

    while True:
        try:
            async for status in printer.watch_status():
                info = status.print_info
                if info is None or info.status is None:
                    continue

                if info.status in ACTIVE_PRINT_STATUSES:
                    started_now = not active_print
                    active_print = True
                    filename = info.filename or filename
                    if started_now and not first_status:
                        await notify_print_started(
                            application,
                            printer,
                            filename,
                            info.task_id,
                        )
                    first_status = False
                    continue

                if active_print and info.status in {COMPLETED_STATUS, ERROR_STATUS}:
                    if info.status == COMPLETED_STATUS:
                        message = f"✅ Impresión completada: {filename or 'sin nombre'}"
                    else:
                        message = f"⚠️ La impresora reportó un error en: {filename or 'sin nombre'}"
                        if info.err_num:
                            message += f" (código {info.err_num})"

                    for chat_id in settings.allowed_chat_ids:
                        try:
                            await application.bot.send_message(chat_id, message)
                        except Exception:
                            logger.exception("Could not send print notification to chat {}", chat_id)

                    active_print = False
                    filename = None
                first_status = False
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Printer status monitor disconnected; retrying in 15 seconds")
            await asyncio.sleep(15)


async def start_monitor(application: Application) -> None:
    application.bot_data["monitor_task"] = asyncio.create_task(
        monitor_prints(application), name="printer-status-monitor"
    )


async def stop_monitor(application: Application) -> None:
    task = application.bot_data.get("monitor_task")
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def build_application() -> Application:
    application = Application.builder().token(
        settings.telegram_bot_token.get_secret_value()
    ).post_init(start_monitor).post_stop(stop_monitor).build()
    application.bot_data["printer"] = CentauriPrinter()

    application.add_handler(CommandHandler("id", chat_id))
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("estado", state))
    application.add_handler(CommandHandler("foto", photo))
    application.add_handler(CommandHandler("video", video))
    for command in ("pausar", "reanudar", "detener"):
        application.add_handler(CommandHandler(command, control))
    application.add_handler(
        CallbackQueryHandler(stop_confirmation, pattern=r"^stop:")
    )
    application.add_error_handler(on_error)
    return application


def run() -> None:
    if not settings.allowed_chat_ids:
        logger.warning(
            "ALLOWED_CHAT_IDS is empty; only the public /id setup command will work"
        )
    logger.info("Starting Telegram bot for printer {}", settings.printer_host)
    build_application().run_polling()
