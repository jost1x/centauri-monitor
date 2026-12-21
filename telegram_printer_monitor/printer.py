"""Client operations for the Centauri Carbon printer."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from http import HTTPStatus
from pathlib import Path
from typing import TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

from loguru import logger
from pycentauri import Printer, Status, discover

from telegram_printer_monitor.config import settings

DISCOVERY_TIMEOUT_SECONDS = 3.0
THUMBNAIL_REQUEST_TIMEOUT_SECONDS = 3
THUMBNAIL_MAX_ATTEMPTS = 3
THUMBNAIL_RETRY_DELAY_SECONDS = 2
CAMERA_STREAM_PORT = 3031
VIDEO_ENCODING_TIMEOUT_GRACE_SECONDS = 20
PRINTER_OPERATION_MAX_ATTEMPTS = 3
PRINTER_RETRY_BASE_DELAY_SECONDS = 1
PRINTER_RETRY_MAX_DELAY_SECONDS = 4

ResultT = TypeVar("ResultT")


class CentauriPrinter:
    """Small application-facing wrapper around pycentauri."""

    def __init__(self, host: str = settings.printer_host) -> None:
        self.host = host
        self.mainboard_id: str | None = None

    async def _connect_once(self, *, enable_control: bool = False) -> Printer:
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
        return await Printer.connect(
            self.host,
            enable_control=enable_control,
            mainboard_id=self.mainboard_id,
        )

    async def _retry_operation(
        self,
        operation_name: str,
        operation: Callable[[], Awaitable[ResultT]],
    ) -> ResultT:
        retry_delay = PRINTER_RETRY_BASE_DELAY_SECONDS
        for attempt in range(1, PRINTER_OPERATION_MAX_ATTEMPTS + 1):
            try:
                return await operation()
            except asyncio.CancelledError:
                raise
            except Exception:
                if attempt == PRINTER_OPERATION_MAX_ATTEMPTS:
                    raise
                logger.warning(
                    "Printer {} attempt {}/{} failed; retrying in {} seconds",
                    operation_name,
                    attempt,
                    PRINTER_OPERATION_MAX_ATTEMPTS,
                    retry_delay,
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(
                    retry_delay * 2,
                    PRINTER_RETRY_MAX_DELAY_SECONDS,
                )

        raise RuntimeError("printer retry loop exited without a result")

    async def _connect_with_retries(self, *, enable_control: bool = False) -> Printer:
        async def connect() -> Printer:
            return await self._connect_once(enable_control=enable_control)

        return await self._retry_operation("connect", connect)

    async def status(self) -> Status:
        async def read_status() -> Status:
            async with await self._connect_once() as printer:
                return await printer.status()

        return await self._retry_operation("status", read_status)

    async def watch_status(self) -> AsyncIterator[Status]:
        """Yield printer status updates for the lifetime of the connection."""
        async with await self._connect_with_retries() as printer:
            async for status in printer.watch():
                yield status

    async def snapshot(self) -> bytes:
        async def capture_snapshot() -> bytes:
            async with await self._connect_once() as printer:
                return await printer.snapshot()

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

        await self._retry_operation("camera video", capture_video)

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
