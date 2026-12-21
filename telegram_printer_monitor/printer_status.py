"""Printer status labels and Telegram-friendly formatting."""

import html
from datetime import datetime
from zoneinfo import ZoneInfo

from pycentauri import Status

from telegram_printer_monitor.config import settings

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
ACTIVE_PRINT_STATUSES = frozenset({1, 5, 6, 13, 15, 16})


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


def format_status(status: Status) -> str:
    info = status.print_info
    if info is None:
        return "No hay información de impresión disponible."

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
    lines.append("Cama: " + format_temperature(status.temp_bed, status.temp_bed_target))
    if status.temp_chamber is not None:
        lines.append(f"Cámara: {status.temp_chamber:.1f} °C")
    if info.print_speed is not None:
        lines.append(f"Velocidad: {info.print_speed}%")
    return "\n".join(lines)


def print_status_code(status: Status) -> int | None:
    if status.print_info is None:
        return None
    return status.print_info.status


def status_label(status_code: int | None) -> str:
    if status_code is None:
        return "desconocido"
    return STATUS_NAMES.get(status_code, f"estado {status_code}")
