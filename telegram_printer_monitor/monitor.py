"""Background print monitoring and Telegram notifications."""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass

from loguru import logger
from pycentauri import Status
from pycentauri.models import PrintStatus

from telegram_printer_monitor.config import settings
from telegram_printer_monitor.printer import (
    STATUS_CACHE_TTL_SECONDS,
    CentauriPrinter,
)
from telegram_printer_monitor.printer_status import ACTIVE_PRINT_STATUSES
from telegram_printer_monitor.telegram_types import TelegramApplication

MONITOR_RETRY_BASE_DELAY_SECONDS = 5
MONITOR_RETRY_MAX_DELAY_SECONDS = 60
CONNECTION_FAILURES_BEFORE_ALERT = 3
CONNECTION_ALERT_COOLDOWN_SECONDS = 10 * 60
PAUSED_STATUS_REFRESH_SECONDS = 3 * 60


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


async def watch_until_paused(
    printer: CentauriPrinter, pause_event: asyncio.Event
) -> AsyncIterator[Status]:
    """Read the SDCP stream until a command asks the monitor to disconnect."""
    stream = printer.watch_status()
    status_task: asyncio.Task[Status] | None = None
    pause_task: asyncio.Task[bool] | None = None
    try:
        while True:
            status_task = asyncio.create_task(anext(stream))
            pause_task = asyncio.create_task(pause_event.wait())
            done, _ = await asyncio.wait(
                {status_task, pause_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if pause_task in done:
                status_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                    await status_task
                status_task = None
                return
            pause_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pause_task
            pause_task = None
            try:
                yield status_task.result()
            except StopAsyncIteration:
                return
            finally:
                status_task = None
    finally:
        for task in (status_task, pause_task):
            if task is not None and not task.done():
                task.cancel()
        if status_task is not None:
            await asyncio.gather(status_task, return_exceptions=True)
        if pause_task is not None:
            await asyncio.gather(pause_task, return_exceptions=True)
        await stream.aclose()


async def monitor_prints(application: TelegramApplication) -> None:
    """Notify authorized chats when an observed print starts, completes, or fails."""
    printer: CentauriPrinter = application.bot_data["printer"]
    pause_event: asyncio.Event = application.bot_data.setdefault(
        "monitor_pause_event", asyncio.Event()
    )
    pause_changed: asyncio.Event = application.bot_data.setdefault(
        "monitor_pause_changed", asyncio.Event()
    )
    pause_active: asyncio.Event = application.bot_data.setdefault(
        "monitor_pause_active", asyncio.Event()
    )
    active_print = False
    filename: str | None = None
    first_status = True
    disconnected = False
    consecutive_connection_failures = 0
    retry_delay = MONITOR_RETRY_BASE_DELAY_SECONDS
    connection_alerts = ConnectionAlertCooldown(CONNECTION_ALERT_COOLDOWN_SECONDS)
    paused_status_refresh_at: float | None = None

    while True:
        if pause_event.is_set():
            loop = asyncio.get_running_loop()
            now = loop.time()
            pause_until = application.bot_data.get("monitor_paused_until", 0.0)
            remaining = pause_until - now
            if paused_status_refresh_at is None:
                cached = printer.cached_status()
                age_seconds = (
                    cached.age_seconds
                    if cached is not None
                    else STATUS_CACHE_TTL_SECONDS
                )
                paused_status_refresh_at = now + max(
                    0.0, STATUS_CACHE_TTL_SECONDS - age_seconds
                )

            if remaining <= 0:
                pause_event.clear()
                pause_active.clear()
                pause_changed.clear()
                paused_status_refresh_at = None
                logger.info("Resuming SDCP monitoring after temporary pause")
                continue

            refresh_in = paused_status_refresh_at - now
            if refresh_in <= 0:
                try:
                    await printer.status(max_attempts=1)
                    logger.debug("Refreshed printer status while monitor is paused")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning(
                        "Could not refresh printer status during monitor pause"
                    )
                paused_status_refresh_at = loop.time() + PAUSED_STATUS_REFRESH_SECONDS
                continue

            pause_active.set()
            pause_changed.clear()
            try:
                await asyncio.wait_for(
                    pause_changed.wait(), timeout=min(remaining, refresh_in)
                )
            except TimeoutError:
                pass
            continue
        try:
            async for status in watch_until_paused(printer, pause_event):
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
            if pause_event.is_set():
                pause_active.set()
                continue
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
            if pause_event.is_set():
                pause_active.set()
                continue
            try:
                await asyncio.wait_for(pause_event.wait(), timeout=retry_delay)
            except TimeoutError:
                pass
            retry_delay = next_retry_delay(retry_delay)


async def start_monitor(application: TelegramApplication) -> None:
    application.bot_data["monitor_pause_event"] = asyncio.Event()
    application.bot_data["monitor_pause_changed"] = asyncio.Event()
    application.bot_data["monitor_pause_active"] = asyncio.Event()
    application.bot_data["monitor_paused_until"] = 0.0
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
