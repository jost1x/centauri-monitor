"""Telegram command and callback handlers."""

import asyncio
import tempfile
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

from loguru import logger
from pycentauri.models import PrintStatus
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import ContextTypes

from telegram_printer_monitor.config import (
    MAX_VIDEO_DURATION_SECONDS,
    MIN_VIDEO_DURATION_SECONDS,
    settings,
)
from telegram_printer_monitor.printer import (
    STATUS_CACHE_TTL_SECONDS,
    CentauriPrinter,
)
from telegram_printer_monitor.printer_status import (
    ACTIVE_PRINT_STATUSES,
    format_duration,
    format_status,
    print_status_code,
    status_label,
)
from telegram_printer_monitor.telegram_types import (
    StopConfirmation,
    TelegramApplication,
    TelegramContext,
)

ALLOWED_CHAT_IDS = set(settings.allowed_chat_ids)
VIDEO_DURATION_ARGUMENT_COUNT = 1
MONITOR_PAUSE_DEFAULT_MINUTES = 30
MONITOR_PAUSE_MAX_MINUTES = 24 * 60
STOP_CONFIRMATION_TTL_SECONDS = 120
ControlName = Literal["pausar", "reanudar", "detener"]
ControlOperation = Literal["pause", "resume", "stop"]
UpdateHandler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Coroutine[Any, Any, None]]


@dataclass(frozen=True)
class ControlCommand:
    allowed_statuses: frozenset[int]
    operation: ControlOperation | None
    success_message: str | None
    rejected_message: str
    needs_confirmation: bool = False


CONTROL_COMMANDS: dict[ControlName, ControlCommand] = {
    "pausar": ControlCommand(
        allowed_statuses=frozenset({PrintStatus.PRINTING}),
        operation="pause",
        success_message="Impresión pausada.",
        rejected_message=(
            "Solo puedo pausar mientras la impresora está imprimiendo "
            "(estado actual: {status})."
        ),
    ),
    "reanudar": ControlCommand(
        allowed_statuses=frozenset({PrintStatus.PAUSED}),
        operation="resume",
        success_message="Impresión reanudada.",
        rejected_message=(
            "Solo puedo reanudar una impresión pausada (estado actual: {status})."
        ),
    ),
    "detener": ControlCommand(
        allowed_statuses=ACTIVE_PRINT_STATUSES,
        operation="stop",
        success_message="Se solicitó detener la impresión.",
        rejected_message=(
            "No hay una impresión activa para detener (estado actual: {status})."
        ),
        needs_confirmation=True,
    ),
}


def authorized(update: Update) -> bool:
    chat = update.effective_chat
    return chat is not None and chat.id in ALLOWED_CHAT_IDS


def get_printer(context: ContextTypes.DEFAULT_TYPE) -> CentauriPrinter:
    typed_context = cast(TelegramContext, context)
    application = cast(TelegramApplication, cast(Any, typed_context).application)
    return application.bot_data["printer"]


async def deny(update: Update) -> None:
    message = update.effective_message
    if message is not None:
        await message.reply_text("No tienes autorización para usar este bot.")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    message = update.effective_message
    if message is None:
        return
    await message.reply_text(
        "Monitor de la Centauri Carbon listo.\n"
        "Usa los botones o los comandos: /estado, /foto, /video [segundos], "
        "/pausar, /reanudar, /detener, /pausar_monitor [minutos]",
        reply_markup=ReplyKeyboardMarkup(
            [
                ["/estado", "/foto"],
                ["/video", "/pausar", "/reanudar"],
                ["/detener", "/pausar_monitor"],
            ],
            resize_keyboard=True,
            is_persistent=True,
            input_field_placeholder="Elige una acción de la impresora",
        ),
    )


async def pause_monitor(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Temporarily close the continuous printer status subscription."""
    if not authorized(update):
        await deny(update)
        return
    message = update.effective_message
    if message is None:
        return

    minutes = MONITOR_PAUSE_DEFAULT_MINUTES
    if context.args:
        if len(context.args) != 1:
            await message.reply_text(
                f"Uso: /pausar_monitor [minutos], entre 1 y "
                f"{MONITOR_PAUSE_MAX_MINUTES}."
            )
            return
        try:
            minutes = int(context.args[0])
        except ValueError:
            await message.reply_text(
                f"Uso: /pausar_monitor [minutos], entre 1 y "
                f"{MONITOR_PAUSE_MAX_MINUTES}."
            )
            return
        if not 1 <= minutes <= MONITOR_PAUSE_MAX_MINUTES:
            await message.reply_text(
                f"La pausa debe ser de 1 a {MONITOR_PAUSE_MAX_MINUTES} minutos."
            )
            return

    application = cast(
        TelegramApplication,
        cast(Any, cast(TelegramContext, context)).application,
    )
    pause_event = cast(asyncio.Event, application.bot_data.get("monitor_pause_event"))
    pause_until = asyncio.get_running_loop().time() + minutes * 60
    application.bot_data["monitor_paused_until"] = pause_until
    pause_event.set()
    pause_changed = cast(
        asyncio.Event, application.bot_data.get("monitor_pause_changed")
    )
    pause_changed.set()
    pause_active = cast(asyncio.Event, application.bot_data.get("monitor_pause_active"))
    monitor_task = application.bot_data.get("monitor_task")
    if monitor_task is not None and not monitor_task.done():
        await pause_active.wait()
    await message.reply_text(
        f"Pausé el monitor durante {minutes} min y cerré su suscripción SDCP. "
        "Se reconectará automáticamente al terminar."
    )


async def chat_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the caller's numeric chat ID for initial allowlist setup."""
    chat = update.effective_chat
    message = update.effective_message
    if chat is not None and message is not None:
        await message.reply_text(f"Chat ID: {chat.id}")


async def state(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    message = update.effective_message
    if message is None:
        return
    if getattr(context, "args", []) not in ([], ["ahora"]):
        await message.reply_text("Uso: /estado [ahora].")
        return
    force_refresh = getattr(context, "args", []) == ["ahora"]
    printer = get_printer(context)
    application = cast(
        TelegramApplication,
        cast(Any, cast(TelegramContext, context)).application,
    )
    pause_event = application.bot_data.get("monitor_pause_event")
    monitor_paused = pause_event is not None and pause_event.is_set()

    if monitor_paused and not force_refresh:
        cached = printer.cached_status()
        if cached is None:
            await message.reply_text(
                "El monitor SDCP está pausado y no hay un estado guardado. "
                "Usa /estado ahora para consultar la impresora."
            )
            return
        await message.reply_text(
            format_status(cached.status, cached.observed_at)
            + "\n\n"
            + "Monitor SDCP pausado; estado guardado hace "
            + f"{format_duration(cached.age_seconds)}. "
            + "Usa /estado ahora para consultar la impresora.",
            parse_mode="HTML",
        )
        return

    cached = printer.fresh_cached_status()
    if cached is not None and not force_refresh:
        await message.reply_text(
            format_status(cached.status, cached.observed_at)
            + "\n\n"
            + f"Estado actualizado hace {format_duration(cached.age_seconds)} "
            + f"(vigencia: {STATUS_CACHE_TTL_SECONDS} s).",
            parse_mode="HTML",
        )
        return
    try:
        current = await printer.status()
        await message.reply_text(
            format_status(current, printer.last_status_at), parse_mode="HTML"
        )
    except Exception:
        logger.exception("Could not read printer status")
        cached = printer.fresh_cached_status()
        if cached is not None:
            await message.reply_text(
                format_status(cached.status, cached.observed_at)
                + "\n\n⚠️ Sin conexión ahora. Mostrando el último estado recibido "
                + f"hace {format_duration(cached.age_seconds)}.",
                parse_mode="HTML",
            )
            return

        last_seen = printer.last_status_at
        age_seconds = printer.status_age_seconds
        if last_seen is None or age_seconds is None:
            await message.reply_text("No pude obtener el estado de la impresora.")
            return
        await message.reply_text(
            "No pude obtener el estado de la impresora. "
            f"Última respuesta: {last_seen:%d-%m-%Y %H:%M:%S %Z} "
            f"(hace {format_duration(age_seconds)})."
        )


async def photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    message = update.effective_message
    if message is None:
        return
    printer = get_printer(context)
    if printer.camera_busy:
        await message.reply_text(
            "La cámara está ocupada; tomaré la foto cuando termine la operación actual."
        )
    try:
        frame = await printer.snapshot()
        await message.reply_photo(photo=frame, caption="Cámara de la impresora")
    except Exception:
        logger.exception("Could not get printer snapshot")
        await message.reply_text("No pude obtener una captura de la cámara.")


async def video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    message = update.effective_message
    if message is None:
        return

    typed_context = cast(TelegramContext, context)
    application = cast(TelegramApplication, cast(Any, typed_context).application)
    existing_task = application.bot_data.get("video_task")
    if existing_task is not None and not existing_task.done():
        await message.reply_text("Ya hay una grabación en curso. Espera a que termine.")
        return

    duration = settings.video_duration_seconds
    if context.args:
        if len(context.args) != VIDEO_DURATION_ARGUMENT_COUNT:
            await message.reply_text(
                "Uso: /video [segundos], entre "
                f"{MIN_VIDEO_DURATION_SECONDS} y {MAX_VIDEO_DURATION_SECONDS}."
            )
            return
        try:
            duration = int(context.args[0])
        except ValueError:
            await message.reply_text(
                "Uso: /video [segundos], entre "
                f"{MIN_VIDEO_DURATION_SECONDS} y {MAX_VIDEO_DURATION_SECONDS}."
            )
            return
        if not MIN_VIDEO_DURATION_SECONDS <= duration <= MAX_VIDEO_DURATION_SECONDS:
            await message.reply_text(
                "La duración debe estar entre "
                f"{MIN_VIDEO_DURATION_SECONDS} y {MAX_VIDEO_DURATION_SECONDS} segundos."
            )
            return

    await message.reply_text(
        f"🎥 Prepararé y grabaré {duration} segundos. "
        "Pausaré el monitor SDCP durante la captura y te enviaré el video al terminar."
    )
    task = asyncio.create_task(
        record_and_send_video(application, message.chat_id, duration),
        name="printer-video-recording",
    )
    application.bot_data["video_task"] = task


async def record_and_send_video(
    application: TelegramApplication, chat_id: int, duration: int
) -> None:
    temporary_file = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
    video_path = Path(temporary_file.name)
    temporary_file.close()
    pause_event = application.bot_data.get("monitor_pause_event")
    pause_changed = application.bot_data.get("monitor_pause_changed")
    pause_active = application.bot_data.get("monitor_pause_active")
    monitor_task = application.bot_data.get("monitor_task")
    owns_monitor_pause = False
    video_pause_until: float | None = None
    try:
        if (
            pause_event is not None
            and pause_changed is not None
            and pause_active is not None
            and monitor_task is not None
            and not monitor_task.done()
        ):
            loop = asyncio.get_running_loop()
            now = loop.time()
            previous_pause_until = application.bot_data.get("monitor_paused_until", 0.0)
            already_paused = pause_event.is_set() and previous_pause_until > now
            if not already_paused:
                pause_active.clear()
                video_pause_until = now + duration + 60
                application.bot_data["monitor_paused_until"] = video_pause_until
                owns_monitor_pause = True
            pause_event.set()
            pause_changed.set()
            await pause_active.wait()

        await application.bot_data["printer"].record_video(video_path, duration)
        with video_path.open("rb") as clip:
            await application.bot.send_video(
                chat_id=chat_id,
                video=clip,
                caption=f"Cámara de la impresora ({duration} s)",
            )
    except asyncio.CancelledError:
        raise
    except FileNotFoundError:
        logger.exception("FFmpeg executable was not found")
        await application.bot.send_message(
            chat_id,
            "No encuentro FFmpeg en el servidor. Instálalo y vuelve a intentarlo.",
        )
    except Exception:
        logger.exception("Could not record printer video")
        await application.bot.send_message(
            chat_id, "No pude grabar el video de la cámara."
        )
    finally:
        if (
            owns_monitor_pause
            and video_pause_until is not None
            and application.bot_data.get("monitor_paused_until") == video_pause_until
        ):
            application.bot_data["monitor_paused_until"] = (
                asyncio.get_running_loop().time()
            )
            if pause_changed is not None:
                pause_changed.set()
        video_path.unlink(missing_ok=True)
        if application.bot_data.get("video_task") is asyncio.current_task():
            del application.bot_data["video_task"]


async def control(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    command_name: ControlName,
) -> None:
    if not authorized(update):
        await deny(update)
        return
    message = update.effective_message
    if message is None:
        return
    command = CONTROL_COMMANDS[command_name]
    printer = get_printer(context)
    try:
        status = await printer.status()
        status_code = print_status_code(status)
    except Exception:
        logger.exception(
            "Could not read printer status before control: {}", command_name
        )
        await message.reply_text(
            "No pude consultar el estado de la impresora; no ejecuté la acción."
        )
        return

    if status_code not in command.allowed_statuses:
        await message.reply_text(
            command.rejected_message.format(status=status_label(status_code))
        )
        return

    if command.needs_confirmation:
        token = uuid4().hex
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Sí, detener impresión", callback_data=f"stop:yes:{token}"
                    ),
                    InlineKeyboardButton("Cancelar", callback_data=f"stop:no:{token}"),
                ]
            ]
        )
        confirmation_message = await message.reply_text(
            "¿Confirmas que quieres detener la impresión?", reply_markup=keyboard
        )
        application = cast(
            TelegramApplication,
            cast(Any, cast(TelegramContext, context)).application,
        )
        pending_confirmations = application.bot_data["pending_stop_confirmations"]
        now = time.monotonic()
        for pending_token, pending in tuple(pending_confirmations.items()):
            if now - pending.created_at > STOP_CONFIRMATION_TTL_SECONDS:
                del pending_confirmations[pending_token]
        application.bot_data["pending_stop_confirmations"][token] = StopConfirmation(
            chat_id=message.chat_id,
            message_id=confirmation_message.message_id,
            created_at=now,
        )
        return

    try:
        if command.operation is None or command.success_message is None:
            raise RuntimeError("control command is missing its operation")
        match command.operation:
            case "pause":
                await printer.pause()
            case "resume":
                await printer.resume()
            case "stop":
                await printer.stop()
        await message.reply_text(command.success_message)
    except Exception:
        logger.exception("Printer control failed: {}", command_name)
        await message.reply_text("No pude ejecutar esa acción.")


def control_handler(command_name: ControlName) -> UpdateHandler:
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await control(update, context, command_name)

    return handler


async def stop_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if query.message is None or query.message.chat.id not in ALLOWED_CHAT_IDS:
        await query.answer("No autorizado", show_alert=True)
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[0] != "stop" or parts[1] not in {"yes", "no"}:
        await query.answer("Confirmación no válida.", show_alert=True)
        return
    action, token = parts[1], parts[2]
    application = cast(
        TelegramApplication, cast(Any, cast(TelegramContext, context)).application
    )
    pending = application.bot_data["pending_stop_confirmations"].get(token)
    if (
        pending is None
        or pending.chat_id != query.message.chat.id
        or pending.message_id != query.message.message_id
    ):
        await query.answer("Esta confirmación ya no está disponible.", show_alert=True)
        return
    if time.monotonic() - pending.created_at > STOP_CONFIRMATION_TTL_SECONDS:
        del application.bot_data["pending_stop_confirmations"][token]
        await query.answer(
            "La confirmación venció. Ejecuta /detener nuevamente.", show_alert=True
        )
        return
    del application.bot_data["pending_stop_confirmations"][token]
    await query.answer()
    if action == "no":
        await query.edit_message_text("Acción cancelada.")
        return
    try:
        printer = get_printer(context)
        status = await printer.status()
        status_code = print_status_code(status)
        stop_command = CONTROL_COMMANDS["detener"]
        if status_code not in stop_command.allowed_statuses:
            await query.edit_message_text(
                "La impresión ya no está activa "
                f"(estado actual: {status_label(status_code)}); no se detuvo."
            )
            return
        await printer.stop()
        await query.edit_message_text("Se solicitó detener la impresión.")
    except Exception:
        logger.exception("Printer stop failed")
        await query.edit_message_text("No pude detener la impresión.")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.opt(exception=context.error).error("Unhandled Telegram error")
