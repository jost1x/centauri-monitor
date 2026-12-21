"""Telegram command and callback handlers."""

import html
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from loguru import logger
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import ContextTypes

from telegram_printer_monitor.config import settings
from telegram_printer_monitor.printer import CentauriPrinter

STATUS_NAMES = {
    0: "En espera",
    1: "Homing",
    5: "Pausando",
    6: "Pausada",
    7: "Deteniendo",
    8: "Detenida",
    9: "Completada",
    13: "Imprimiendo",
    14: "Error",
    15: "Nivelando",
    16: "Precalentando",
}
ALLOWED_CHAT_IDS = set(settings.allowed_chat_ids)
ACTIVE_PRINT_STATUSES = {1, 5, 6, 13, 15, 16}


def authorized(update: Update) -> bool:
    chat = update.effective_chat
    return chat is not None and chat.id in ALLOWED_CHAT_IDS


def get_printer(context: ContextTypes.DEFAULT_TYPE) -> CentauriPrinter:
    return context.application.bot_data["printer"]


def format_duration(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours} h {minutes:02} min"
    return f"{minutes} min {seconds:02} s"


def format_temperature(actual: float | None, target: float | None) -> str:
    if actual is None:
        return "—"
    if target is None:
        return f"{actual:.1f} °C"
    return f"{actual:.1f} / {target:.0f} °C"


def format_status(status) -> str:
    info = status.print_info
    state = STATUS_NAMES.get(info.status, f"Estado {info.status}")
    checked_at = datetime.now(ZoneInfo(settings.timezone))
    lines = [
        "🖨️ <b>Elegoo Centauri Carbon</b>",
        f"Estado: <b>{state}</b>",
        f"Consultado: {checked_at:%d-%m-%Y %H:%M:%S %Z}",
    ]

    if info.filename:
        lines.append(f"Archivo: <code>{html.escape(info.filename)}</code>")
    if info.progress is not None:
        lines.append(f"Progreso: {info.progress:.1f}%")
    if info.total_layer:
        lines.append(f"Capa: {info.current_layer} / {info.total_layer}")
    if info.current_ticks > 0:
        lines.append(f"Transcurrido: {format_duration(info.current_ticks)}")
    if info.total_ticks > 0 and info.status in {5, 6, 12, 13}:
        remaining = max(0, info.total_ticks - info.current_ticks)
        lines.append(f"Restante estimado: {format_duration(remaining)}")

    lines.append(
        "Boquilla: "
        + format_temperature(status.temp_nozzle, status.temp_nozzle_target)
    )
    lines.append(
        "Cama: " + format_temperature(status.temp_bed, status.temp_bed_target)
    )
    if status.temp_chamber is not None:
        lines.append(f"Cámara: {status.temp_chamber:.1f} °C")
    if info.print_speed is not None:
        lines.append(f"Velocidad: {info.print_speed}%")
    return "\n".join(lines)


def print_status_code(status) -> int | None:
    if status.print_info is None:
        return None
    return status.print_info.status


def status_label(status_code: int | None) -> str:
    if status_code is None:
        return "desconocido"
    return STATUS_NAMES.get(status_code, f"estado {status_code}")


async def deny(update: Update) -> None:
    if update.effective_message:
        await update.effective_message.reply_text("No tienes autorización para usar este bot.")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    await update.effective_message.reply_text(
        "Monitor de la Centauri Carbon listo.\n"
        "Usa los botones o los comandos: /estado, /foto, /video [segundos], "
        "/pausar, /reanudar, /detener",
        reply_markup=ReplyKeyboardMarkup(
            [
                ["/estado", "/foto"],
                ["/video", "/pausar", "/reanudar"],
                ["/detener"],
            ],
            resize_keyboard=True,
            is_persistent=True,
            input_field_placeholder="Elige una acción de la impresora",
        ),
    )


async def chat_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the caller's numeric chat ID for initial allowlist setup."""
    chat = update.effective_chat
    if chat is not None and update.effective_message is not None:
        await update.effective_message.reply_text(f"Chat ID: {chat.id}")


async def state(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    try:
        current = await get_printer(context).status()
        await update.effective_message.reply_text(
            format_status(current), parse_mode="HTML"
        )
    except Exception:
        logger.exception("Could not read printer status")
        await update.effective_message.reply_text("No pude obtener el estado de la impresora.")


async def photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    try:
        frame = await get_printer(context).snapshot()
        await update.effective_message.reply_photo(photo=frame, caption="Cámara de la impresora")
    except Exception:
        logger.exception("Could not get printer snapshot")
        await update.effective_message.reply_text("No pude obtener una captura de la cámara.")


async def video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return

    duration = settings.video_duration_seconds
    if context.args:
        if len(context.args) != 1:
            await update.effective_message.reply_text(
                "Uso: /video [segundos], entre 3 y 30."
            )
            return
        try:
            duration = int(context.args[0])
        except ValueError:
            await update.effective_message.reply_text(
                "Uso: /video [segundos], entre 3 y 30."
            )
            return
        if not 3 <= duration <= 30:
            await update.effective_message.reply_text(
                "La duración debe estar entre 3 y 30 segundos."
            )
            return

    temporary_file = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
    video_path = Path(temporary_file.name)
    temporary_file.close()
    try:
        await get_printer(context).record_video(
            video_path, duration
        )
        with video_path.open("rb") as clip:
            await update.effective_message.reply_video(
                video=clip,
                caption=f"Cámara de la impresora ({duration} s)",
            )
    except FileNotFoundError:
        logger.exception("FFmpeg executable was not found")
        await update.effective_message.reply_text(
            "No encuentro FFmpeg en el servidor. Instálalo y vuelve a intentarlo."
        )
    except Exception:
        logger.exception("Could not record printer video")
        await update.effective_message.reply_text("No pude grabar el video de la cámara.")
    finally:
        video_path.unlink(missing_ok=True)


async def control(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not authorized(update):
        await deny(update)
        return
    action = update.effective_message.text.split()[0].lstrip("/")
    printer = get_printer(context)
    try:
        status = await printer.status()
        status_code = print_status_code(status)
    except Exception:
        logger.exception("Could not read printer status before control: {}", action)
        await update.effective_message.reply_text(
            "No pude consultar el estado de la impresora; no ejecuté la acción."
        )
        return

    if action == "detener":
        if status_code not in ACTIVE_PRINT_STATUSES:
            await update.effective_message.reply_text(
                "No hay una impresión activa para detener "
                f"(estado actual: {status_label(status_code)})."
            )
            return
        keyboard = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("Sí, detener impresión", callback_data="stop:yes"),
                InlineKeyboardButton("Cancelar", callback_data="stop:no"),
            ]]
        )
        await update.effective_message.reply_text(
            "¿Confirmas que quieres detener la impresión?", reply_markup=keyboard
        )
        return

    if action == "pausar" and status_code != 13:
        await update.effective_message.reply_text(
            "Solo puedo pausar mientras la impresora está imprimiendo "
            f"(estado actual: {status_label(status_code)})."
        )
        return
    if action == "reanudar" and status_code != 6:
        await update.effective_message.reply_text(
            "Solo puedo reanudar una impresión pausada "
            f"(estado actual: {status_label(status_code)})."
        )
        return

    try:
        if action == "pausar":
            await printer.pause()
            message = "Impresión pausada."
        else:
            await printer.resume()
            message = "Impresión reanudada."
        await update.effective_message.reply_text(message)
    except Exception:
        logger.exception("Printer control failed: {}", action)
        await update.effective_message.reply_text("No pude ejecutar esa acción.")


async def stop_confirmation(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if query is None:
        return
    if query.message is None or query.message.chat_id not in ALLOWED_CHAT_IDS:
        await query.answer("No autorizado", show_alert=True)
        return
    await query.answer()
    if query.data == "stop:no":
        await query.edit_message_text("Acción cancelada.")
        return
    try:
        printer = get_printer(context)
        status = await printer.status()
        status_code = print_status_code(status)
        if status_code not in ACTIVE_PRINT_STATUSES:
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
