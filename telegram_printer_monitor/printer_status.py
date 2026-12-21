"""Printer status labels and Telegram-friendly formatting."""

import html
from datetime import datetime
from zoneinfo import ZoneInfo

from pycentauri import Status
from pycentauri.models import PrintStatus

from telegram_printer_monitor.config import settings

STATUS_NAMES = {
    PrintStatus.IDLE: "En espera",
    PrintStatus.HOMING: "Homing",
    PrintStatus.STOPPING: "Deteniendo",
    PrintStatus.STOPPED: "Detenida",
    PrintStatus.COMPLETED: "Completada",
    PrintStatus.FILE_CHECKING: "Revisando archivo",
    PrintStatus.PRINTER_CHECKING: "Revisando impresora",
    PrintStatus.RESUMING: "Reanudando",
    PrintStatus.PRINTING: "Imprimiendo",
    PrintStatus.ERROR: "Error",
    PrintStatus.AUTO_LEVELING: "Nivelando",
    PrintStatus.PREHEATING: "Precalentando",
    PrintStatus.RESONANCE_TESTING: "Midiendo resonancia",
    PrintStatus.PRINT_START: "Iniciando impresión",
    PrintStatus.PAUSING: "Pausando",
    PrintStatus.PAUSED: "Pausada",
}
ACTIVE_PRINT_STATUSES = frozenset(
    {
        PrintStatus.FILE_CHECKING,
        PrintStatus.PRINTER_CHECKING,
        PrintStatus.RESUMING,
        PrintStatus.PRINT_START,
        PrintStatus.HOMING,
        PrintStatus.PAUSING,
        PrintStatus.PAUSED,
        PrintStatus.PRINTING,
        PrintStatus.AUTO_LEVELING,
        PrintStatus.PREHEATING,
        PrintStatus.RESONANCE_TESTING,
        PrintStatus.STOPPING,
    }
)
REMAINING_TIME_STATUSES = frozenset(
    {
        PrintStatus.PAUSING,
        PrintStatus.PAUSED,
        PrintStatus.RESUMING,
        PrintStatus.PRINTING,
    }
)
SECONDS_PER_MINUTE = 60
SECONDS_PER_HOUR = 60 * SECONDS_PER_MINUTE


def format_duration(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, SECONDS_PER_HOUR)
    minutes, seconds = divmod(remainder, SECONDS_PER_MINUTE)
    if hours:
        return f"{hours} h {minutes:02} min"
    return f"{minutes} min {seconds:02} s"


def format_temperature(actual: float | None, target: float | None) -> str:
    if actual is None:
        return "—"
    if target is None:
        return f"{actual:.1f} °C"
    return f"{actual:.1f} / {target:.0f} °C"


def format_status(status: Status, observed_at: datetime | None = None) -> str:
    info = status.print_info
    if info is None:
        return "No hay información de impresión disponible."

    state = (
        f"Estado {info.status}"
        if info.status is None
        else STATUS_NAMES.get(info.status, f"Estado {info.status}")
    )
    checked_at = observed_at or datetime.now(ZoneInfo(settings.timezone))
    lines = [
        "🖨️ <b>Elegoo Centauri Carbon</b>",
        f"Estado: <b>{state}</b>",
        f"Última respuesta: {checked_at:%d-%m-%Y %H:%M:%S %Z}",
    ]

    if info.filename:
        lines.append(f"Archivo: <code>{html.escape(info.filename)}</code>")
    if info.progress is not None:
        lines.append(f"Progreso: {info.progress:.1f}%")
    if info.total_layer:
        lines.append(f"Capa: {info.current_layer} / {info.total_layer}")
    if info.current_ticks is not None and info.current_ticks > 0:
        lines.append(f"Transcurrido: {format_duration(info.current_ticks)}")
    if (
        info.total_ticks is not None
        and info.current_ticks is not None
        and info.total_ticks > 0
        and info.status in REMAINING_TIME_STATUSES
    ):
        remaining = max(0, info.total_ticks - info.current_ticks)
        lines.append(f"Restante estimado: {format_duration(remaining)}")

    lines.append(
        "Boquilla: " + format_temperature(status.temp_nozzle, status.temp_nozzle_target)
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
