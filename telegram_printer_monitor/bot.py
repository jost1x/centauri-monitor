"""Build and run the Telegram bot application."""

from typing import cast

from loguru import logger
from telegram.ext import Application, CallbackQueryHandler, CommandHandler

from telegram_printer_monitor.config import settings
from telegram_printer_monitor.handlers import (
    chat_id,
    control_handler,
    on_error,
    pause_monitor,
    photo,
    start,
    state,
    stop_confirmation,
    video,
)
from telegram_printer_monitor.monitor import start_monitor, stop_monitor
from telegram_printer_monitor.printer import CentauriPrinter
from telegram_printer_monitor.telegram_types import TelegramApplication

TELEGRAM_BOOTSTRAP_RETRIES = 5


def build_application() -> TelegramApplication:
    application = (
        Application.builder()
        .token(settings.telegram_bot_token.get_secret_value())
        .post_init(start_monitor)  # pyright: ignore[reportUnknownMemberType]
        .post_stop(stop_monitor)  # pyright: ignore[reportUnknownMemberType]
        .build()
    )
    application.bot_data["printer"] = CentauriPrinter()
    application.bot_data["pending_stop_confirmations"] = {}

    application.add_handler(CommandHandler("id", chat_id))
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("estado", state))
    application.add_handler(CommandHandler("foto", photo))
    application.add_handler(CommandHandler("video", video))
    application.add_handler(CommandHandler("pausar_monitor", pause_monitor))
    for command in ("pausar", "reanudar", "detener"):
        application.add_handler(CommandHandler(command, control_handler(command)))
    application.add_handler(CallbackQueryHandler(stop_confirmation, pattern=r"^stop:"))
    application.add_error_handler(on_error)
    return cast(TelegramApplication, application)


def run() -> None:
    if not settings.allowed_chat_ids:
        logger.warning(
            "ALLOWED_CHAT_IDS is empty; only the public /id setup command will work"
        )
    logger.info("Starting Telegram bot for printer {}", settings.printer_host)
    build_application().run_polling(bootstrap_retries=TELEGRAM_BOOTSTRAP_RETRIES)
