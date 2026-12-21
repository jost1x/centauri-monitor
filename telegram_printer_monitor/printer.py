"""Client operations for the Centauri Carbon printer."""

import asyncio
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from typing import TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from loguru import logger
from pycentauri import Printer, Status, discover

from telegram_printer_monitor.config import settings

DISCOVERY_TIMEOUT_SECONDS = 3.0
THUMBNAIL_REQUEST_TIMEOUT_SECONDS = 3
THUMBNAIL_MAX_ATTEMPTS = 3
THUMBNAIL_RETRY_DELAY_SECONDS = 2
CAMERA_STREAM_PORT = 3031
VIDEO_ENCODING_TIMEOUT_GRACE_SECONDS = 20
VIDEO_MAX_ATTEMPTS = 2
VIDEO_RETRY_DELAY_SECONDS = 10
PRINTER_OPERATION_MAX_ATTEMPTS = 3
PRINTER_RETRY_BASE_DELAY_SECONDS = 1
PRINTER_RETRY_MAX_DELAY_SECONDS = 4
STATUS_CACHE_TTL_SECONDS = 60
MONITOR_PUSH_PERIOD_MS = 10_000

ResultT = TypeVar("ResultT")


@dataclass(frozen=True)
class CachedPrinterStatus:
    status: Status
    observed_at: datetime
    age_seconds: float


class CentauriPrinter:
    """Small application-facing wrapper around pycentauri."""

    def __init__(self, host: str = settings.printer_host) -> None:
        self.host = host
        self.mainboard_id: str | None = None
        self._last_status: Status | None = None
        self._last_status_at: datetime | None = None
        self._last_status_monotonic: float | None = None
        self._camera_lock = asyncio.Lock()

    @property
    def last_status_at(self) -> datetime | None:
        return self._last_status_at

    @property
    def status_age_seconds(self) -> float | None:
        if self._last_status_monotonic is None:
            return None
        return max(0.0, time.monotonic() - self._last_status_monotonic)

    @property
    def camera_busy(self) -> bool:
        return self._camera_lock.locked()

    def cached_status(self) -> CachedPrinterStatus | None:
        age_seconds = self.status_age_seconds
        if (
            self._last_status is None
            or self._last_status_at is None
            or age_seconds is None
        ):
            return None
        return CachedPrinterStatus(
            status=self._last_status,
            observed_at=self._last_status_at,
            age_seconds=age_seconds,
        )

    def fresh_cached_status(self) -> CachedPrinterStatus | None:
        cached = self.cached_status()
        if cached is None or cached.age_seconds > STATUS_CACHE_TTL_SECONDS:
            return None
        return cached

    def _remember_status(self, status: Status) -> None:
        self._last_status = status
        self._last_status_at = datetime.now(ZoneInfo(settings.timezone))
        self._last_status_monotonic = time.monotonic()

    async def _connect_once(
        self,
        *,
        enable_control: bool = False,
        push_period_ms: int | None = None,
    ) -> Printer:
        if self.mainboard_id is None:
            discovered = await discover(
                timeout=DISCOVERY_TIMEOUT_SECONDS,
                broadcast_address=self.host,
            )
            self.mainboard_id = next(
                (
                    printer.mainboard_id
                    for printer in discovered
                    if printer.host == self.host and printer.mainboard_id
                ),
                None,
            )
        if push_period_ms is None:
            return await Printer.connect(
                self.host,
                enable_control=enable_control,
                mainboard_id=self.mainboard_id,
            )
        return await Printer.connect(
            self.host,
            enable_control=enable_control,
            mainboard_id=self.mainboard_id,
            push_period_ms=push_period_ms,
        )

    async def _retry_operation(
        self,
        operation_name: str,
        operation: Callable[[], Awaitable[ResultT]],
        *,
        max_attempts: int = PRINTER_OPERATION_MAX_ATTEMPTS,
        retry_base_delay_seconds: int = PRINTER_RETRY_BASE_DELAY_SECONDS,
        retry_max_delay_seconds: int = PRINTER_RETRY_MAX_DELAY_SECONDS,
    ) -> ResultT:
        retry_delay = retry_base_delay_seconds
        for attempt in range(1, max_attempts + 1):
            try:
                return await operation()
            except asyncio.CancelledError:
                raise
            except Exception:
                if attempt == max_attempts:
                    raise
                logger.warning(
                    "Printer {} attempt {}/{} failed; retrying in {} seconds",
                    operation_name,
                    attempt,
                    max_attempts,
                    retry_delay,
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(
                    retry_delay * 2,
                    retry_max_delay_seconds,
                )

        raise RuntimeError("printer retry loop exited without a result")

    async def _connect_with_retries(
        self,
        *,
        enable_control: bool = False,
        push_period_ms: int | None = None,
    ) -> Printer:
        async def connect() -> Printer:
            return await self._connect_once(
                enable_control=enable_control,
                push_period_ms=push_period_ms,
            )

        return await self._retry_operation("connect", connect)

    async def status(
        self, *, max_attempts: int = PRINTER_OPERATION_MAX_ATTEMPTS
    ) -> Status:
        async def read_status() -> Status:
            async with await self._connect_once() as printer:
                return await printer.status()

        status = await self._retry_operation(
            "status", read_status, max_attempts=max_attempts
        )
        self._remember_status(status)
        return status

    async def watch_status(self) -> AsyncGenerator[Status]:
        """Yield printer status updates for the lifetime of the connection."""
        async with await self._connect_with_retries(
            push_period_ms=MONITOR_PUSH_PERIOD_MS
        ) as printer:
            async for status in printer.watch():
                self._remember_status(status)
                yield status

    async def snapshot(self) -> bytes:
        async def capture_snapshot() -> bytes:
            async with await self._connect_once() as printer:
                return await printer.snapshot()

        async with self._camera_lock:
            return await self._retry_operation("camera snapshot", capture_snapshot)

    async def print_thumbnail(self, task_id: str) -> bytes | None:
        """Fetch the printer's rendered preview for a print task, when available."""
        url = (
            f"http://{self.host}/board-resource/history_image/"
            f"{quote(task_id, safe='')}.png"
        )

        def fetch() -> bytes | None:
            try:
                with urlopen(
                    url, timeout=THUMBNAIL_REQUEST_TIMEOUT_SECONDS
                ) as response:
                    if (
                        response.status != HTTPStatus.OK
                        or response.headers.get_content_type() != "image/png"
                    ):
                        return None
                    return response.read()
            except HTTPError, URLError, TimeoutError, OSError:
                return None

        for attempt in range(THUMBNAIL_MAX_ATTEMPTS):
            preview = await asyncio.to_thread(fetch)
            if preview is not None:
                return preview
            if attempt + 1 < THUMBNAIL_MAX_ATTEMPTS:
                await asyncio.sleep(THUMBNAIL_RETRY_DELAY_SECONDS)
        return None

    async def record_video(self, output_path: Path, duration_seconds: int) -> None:
        """Record a short MP4 clip, retrying transient camera failures."""

        async def capture_video() -> None:
            await self._record_video_once(output_path, duration_seconds)

        async with self._camera_lock:
            await self._retry_operation(
                "camera video",
                capture_video,
                max_attempts=VIDEO_MAX_ATTEMPTS,
                retry_base_delay_seconds=VIDEO_RETRY_DELAY_SECONDS,
                retry_max_delay_seconds=VIDEO_RETRY_DELAY_SECONDS,
            )

    async def _record_video_once(
        self, output_path: Path, duration_seconds: int
    ) -> None:
        process = await asyncio.create_subprocess_exec(
            settings.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            f"http://{self.host}:{CAMERA_STREAM_PORT}/video",
            "-t",
            str(duration_seconds),
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(output_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=duration_seconds + VIDEO_ENCODING_TIMEOUT_GRACE_SECONDS,
            )
        except TimeoutError:
            process.kill()
            await process.communicate()
            raise RuntimeError("FFmpeg timed out while recording the camera") from None
        except asyncio.CancelledError:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            raise
        if process.returncode:
            message = stderr.decode(errors="replace").strip()
            raise RuntimeError(f"FFmpeg could not record the camera: {message}")

    async def pause(self) -> None:
        async with await self._connect_with_retries(enable_control=True) as printer:
            await printer.pause()

    async def resume(self) -> None:
        async with await self._connect_with_retries(enable_control=True) as printer:
            await printer.resume()

    async def stop(self) -> None:
        async with await self._connect_with_retries(enable_control=True) as printer:
            await printer.stop()
