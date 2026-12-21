"""Shared type aliases for Telegram application and bot data."""

import asyncio
from typing import Any, NotRequired, TypedDict

from telegram.ext import Application, CallbackContext, ExtBot, JobQueue

from telegram_printer_monitor.printer import CentauriPrinter


class BotData(TypedDict):
    printer: CentauriPrinter
    monitor_task: NotRequired[asyncio.Task[None]]


TelegramContext = CallbackContext[ExtBot[None], dict[Any, Any], dict[Any, Any], BotData]
TelegramApplication = Application[
    ExtBot[None],
    TelegramContext,
    dict[Any, Any],
    dict[Any, Any],
    BotData,
    JobQueue[TelegramContext] | None,
]
