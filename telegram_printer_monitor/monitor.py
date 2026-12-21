"""Background print monitoring and Telegram notifications."""

import asyncio
from dataclasses import dataclass

from loguru import logger
from pycentauri.models import PrintStatus

from telegram_printer_monitor.config import settings
from telegram_printer_monitor.printer import CentauriPrinter
from telegram_printer_monitor.printer_status import ACTIVE_PRINT_STATUSES
from telegram_printer_monitor.telegram_types import TelegramApplication

MONITOR_RETRY_BASE_DELAY_SECONDS = 5
MONITOR_RETRY_MAX_DELAY_SECONDS = 60
CONNECTION_FAILURES_BEFORE_ALERT = 3
CONNECTION_ALERT_COOLDOWN_SECONDS = 10 * 60


def next_retry_delay(current_delay: float) -> float:
    return min(current_delay * 2, MONITOR_RETRY_MAX_DELAY_SECONDS)


@dataclass
class ConnectionAlertCooldown:
    """Rate-limit loss notices and pair only delivered notices with recovery."""

    cooldown_seconds: float
    last_notified_at: float | None = None
    recovery_pending: bool = False

    def on_disconnect(self, now: float) -> bool:
        if (
            self.last_notified_at is not None
            and now - self.last_notified_at < self.cooldown_seconds
        ):
            return False
        self.last_notified_at = now
        self.recovery_pending = True
        return True

    def on_reconnect(self) -> bool:
        should_notify = self.recovery_pending
        self.recovery_pending = False
        return should_notify


async def notify_print_started(
    application: TelegramApplication,
    printer: CentauriPrinter,
    filename: str | None,
    task_id: str | None,
) -> None:
    message = f"🖨️ Impresión iniciada: {filename or 'sin nombre'}"
    await notify_chats(application, message)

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


async def notify_chats(application: TelegramApplication, message: str) -> None:
    for chat_id in settings.allowed_chat_ids:
        try:
            await application.bot.send_message(chat_id, message)
        except Exception:
            logger.exception("Could not send notification to chat {}", chat_id)


async def monitor_prints(application: TelegramApplication) -> None:
    """Notify authorized chats when an observed print starts, completes, or fails."""
    printer: CentauriPrinter = application.bot_data["printer"]
    active_print = False
    filename: str | None = None
    first_status = True
    disconnected = False
    consecutive_connection_failures = 0
    retry_delay = MONITOR_RETRY_BASE_DELAY_SECONDS
    connection_alerts = ConnectionAlertCooldown(CONNECTION_ALERT_COOLDOWN_SECONDS)

    while True:
        try:
            async for status in printer.watch_status():
                if disconnected:
                    if connection_alerts.on_reconnect():
                        await notify_chats(
                            application,
                            "✅ Se recuperó la conexión con la impresora.",
                        )
                    disconnected = False
                consecutive_connection_failures = 0
                retry_delay = MONITOR_RETRY_BASE_DELAY_SECONDS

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

                if active_print and info.status in {
                    PrintStatus.COMPLETED,
                    PrintStatus.ERROR,
                    PrintStatus.STOPPED,
                }:
                    if info.status == PrintStatus.COMPLETED:
                        message = f"✅ Impresión completada: {filename or 'sin nombre'}"
                    elif info.status == PrintStatus.ERROR:
                        message = (
                            "⚠️ La impresora reportó un error en: "
                            f"{filename or 'sin nombre'}"
                        )
                        if info.err_num:
                            message += f" (código {info.err_num})"
                    else:
                        message = f"⏹️ Impresión detenida: {filename or 'sin nombre'}"

                    await notify_chats(application, message)

                    active_print = False
                    filename = None
                first_status = False
            raise ConnectionError("printer status stream ended")
        except asyncio.CancelledError:
            raise
        except Exception:
            consecutive_connection_failures += 1
            if not disconnected:
                logger.exception(
                    "Printer status monitor disconnected; retrying in {} seconds",
                    retry_delay,
                )
                disconnected = True
            else:
                logger.debug(
                    "Printer connection attempt {} failed; retrying in {} seconds",
                    consecutive_connection_failures,
                    retry_delay,
                )

            if consecutive_connection_failures >= CONNECTION_FAILURES_BEFORE_ALERT:
                now = asyncio.get_running_loop().time()
                if connection_alerts.on_disconnect(now):
                    await notify_chats(
                        application,
                        "⚠️ Se perdió la conexión con la impresora tras "
                        f"{consecutive_connection_failures} intentos. "
                        "Seguiré intentando reconectar.",
                    )
            await asyncio.sleep(retry_delay)
            retry_delay = next_retry_delay(retry_delay)


async def start_monitor(application: TelegramApplication) -> None:
    application.bot_data["monitor_task"] = asyncio.create_task(
        monitor_prints(application), name="printer-status-monitor"
    )


async def stop_monitor(application: TelegramApplication) -> None:
    for task_name in ("monitor_task", "video_task"):
        task = application.bot_data.get(task_name)
        if task is None:
            continue
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
