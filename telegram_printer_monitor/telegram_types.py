"""Shared type aliases for Telegram application and bot data."""

import asyncio
from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict

from telegram.ext import Application, CallbackContext, ExtBot, JobQueue

from telegram_printer_monitor.printer import CentauriPrinter


@dataclass(frozen=True)
class StopConfirmation:
    chat_id: int
    message_id: int
    created_at: float


class BotData(TypedDict):
    printer: CentauriPrinter
    pending_stop_confirmations: dict[str, StopConfirmation]
    monitor_task: NotRequired[asyncio.Task[None]]
    video_task: NotRequired[asyncio.Task[None]]
    monitor_pause_event: NotRequired[asyncio.Event]
    monitor_pause_changed: NotRequired[asyncio.Event]
    monitor_pause_active: NotRequired[asyncio.Event]
    monitor_paused_until: NotRequired[float]


type TelegramContext = CallbackContext[
    ExtBot[None], dict[Any, Any], dict[Any, Any], BotData
]
type TelegramApplication = Application[
    ExtBot[None],
    TelegramContext,
    dict[Any, Any],
    dict[Any, Any],
    BotData,
    JobQueue[TelegramContext] | None,
]
