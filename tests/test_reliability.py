"""Regression coverage for polling, printer monitoring, and print transitions."""

import asyncio
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pycentauri import Status
from pycentauri.models import PrintStatus

from telegram_printer_monitor import bot as bot_module
from telegram_printer_monitor import handlers as handlers_module
from telegram_printer_monitor import monitor as monitor_module
from telegram_printer_monitor import printer as printer_module
from telegram_printer_monitor.monitor import monitor_prints
from telegram_printer_monitor.printer import CentauriPrinter


def make_status(code: int) -> Status:
    return Status.from_payload(
        {
            "PrintInfo": {
                "Status": code,
                "Filename": "part.gcode",
                "TaskId": "task-id",
                "ErrNum": 7,
            }
        }
    )


class StatusStreamPrinter:
    def __init__(self, statuses: list[Status]) -> None:
        self.statuses = statuses
        self.drained = asyncio.Event()

    async def watch_status(self):
        for status in self.statuses:
            yield status
        self.drained.set()
        await asyncio.Event().wait()

    async def print_thumbnail(self, task_id: str) -> bytes | None:
        return None


def make_application(printer: object) -> SimpleNamespace:
    return SimpleNamespace(
        bot_data={"printer": printer},
        bot=SimpleNamespace(
            send_message=AsyncMock(),
            send_photo=AsyncMock(),
        ),
    )


def test_print_monitor_handles_start_and_terminal_transitions(monkeypatch) -> None:
    async def run() -> list[str]:
        printer = StatusStreamPrinter(
            [
                make_status(PrintStatus.IDLE),
                make_status(PrintStatus.FILE_CHECKING),
                make_status(PrintStatus.PRINT_START),
                make_status(PrintStatus.PRINTING),
                make_status(PrintStatus.PAUSING),
                make_status(PrintStatus.PAUSED),
                make_status(PrintStatus.RESUMING),
                make_status(PrintStatus.PRINTING),
                make_status(PrintStatus.STOPPING),
                make_status(PrintStatus.STOPPED),
                make_status(PrintStatus.PRINTER_CHECKING),
                make_status(PrintStatus.PRINTING),
                make_status(PrintStatus.ERROR),
            ]
        )
        app = make_application(printer)
        monkeypatch.setattr(
            monitor_module,
            "settings",
            SimpleNamespace(allowed_chat_ids=[42]),
        )
        task = asyncio.create_task(monitor_prints(app))
        await printer.drained.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return [call.args[1] for call in app.bot.send_message.await_args_list]

    messages = asyncio.run(run())
    assert messages == [
        "🖨️ Impresión iniciada: part.gcode",
        "⏹️ Impresión detenida: part.gcode",
        "🖨️ Impresión iniciada: part.gcode",
        "⚠️ La impresora reportó un error en: part.gcode (código 7)",
    ]


def test_monitor_notifies_once_for_disconnect_and_recovery(monkeypatch) -> None:
    class ReconnectingPrinter:
        def __init__(self) -> None:
            self.calls = 0
            self.recovered = asyncio.Event()

        async def watch_status(self):
            self.calls += 1
            if self.calls <= 3:
                raise ConnectionError("printer offline")
                yield  # Keep this a valid async generator.
            self.recovered.set()
            yield make_status(PrintStatus.IDLE)
            await asyncio.Event().wait()

    async def run() -> list[str]:
        printer = ReconnectingPrinter()
        app = make_application(printer)
        sent_with_attempts: list[tuple[int, str]] = []
        recovery_notified = asyncio.Event()

        async def record_message(chat_id: int, message: str) -> None:
            sent_with_attempts.append((printer.calls, message))
            if message == "✅ Se recuperó la conexión con la impresora.":
                recovery_notified.set()

        app.bot.send_message = AsyncMock(side_effect=record_message)
        monkeypatch.setattr(
            monitor_module,
            "settings",
            SimpleNamespace(allowed_chat_ids=[42]),
        )
        monkeypatch.setattr(monitor_module, "MONITOR_RETRY_BASE_DELAY_SECONDS", 0)
        task = asyncio.create_task(monitor_prints(app))
        await printer.recovered.wait()
        await recovery_notified.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return sent_with_attempts

    messages = asyncio.run(run())
    assert messages == [
        (
            3,
            "⚠️ Se perdió la conexión con la impresora tras 3 intentos. "
            "Seguiré intentando reconectar.",
        ),
        (4, "✅ Se recuperó la conexión con la impresora."),
    ]


def test_connection_alert_cooldown_suppresses_flaps_and_allows_later_notice() -> None:
    cooldown = monitor_module.ConnectionAlertCooldown(cooldown_seconds=600)

    assert cooldown.on_disconnect(now=100)
    assert not cooldown.on_disconnect(now=200)
    assert cooldown.on_reconnect()

    assert not cooldown.on_disconnect(now=400)
    assert not cooldown.on_reconnect()

    assert cooldown.on_disconnect(now=700)
    assert cooldown.on_reconnect()


def test_monitor_retry_backoff_doubles_and_caps() -> None:
    delay = monitor_module.MONITOR_RETRY_BASE_DELAY_SECONDS
    schedule = []
    for _ in range(6):
        schedule.append(delay)
        delay = monitor_module.next_retry_delay(delay)

    assert schedule == [5, 10, 20, 40, 60, 60]


def test_paused_monitor_refreshes_stale_status_every_three_minutes(monkeypatch) -> None:
    async def run() -> tuple[list[int], asyncio.Event]:
        refreshed_attempts: list[int] = []
        refreshed_twice = asyncio.Event()
        resumed = asyncio.Event()
        pause_event = asyncio.Event()
        pause_event.set()

        class PausedPrinter:
            def cached_status(self):
                return SimpleNamespace(
                    age_seconds=monitor_module.STATUS_CACHE_TTL_SECONDS + 1
                )

            async def status(self, *, max_attempts: int):
                refreshed_attempts.append(max_attempts)
                if len(refreshed_attempts) >= 2:
                    refreshed_twice.set()
                return make_status(PrintStatus.IDLE)

            async def watch_status(self):
                resumed.set()
                await asyncio.Event().wait()
                yield make_status(PrintStatus.IDLE)

        printer = PausedPrinter()
        loop = asyncio.get_running_loop()
        app = make_application(printer)
        app.bot_data.update(
            {
                "monitor_pause_event": pause_event,
                "monitor_pause_changed": asyncio.Event(),
                "monitor_pause_active": asyncio.Event(),
                "monitor_paused_until": loop.time() + 0.04,
            }
        )
        assert monitor_module.PAUSED_STATUS_REFRESH_SECONDS == 3 * 60
        monkeypatch.setattr(monitor_module, "PAUSED_STATUS_REFRESH_SECONDS", 0.01)
        task = asyncio.create_task(monitor_prints(app))
        await refreshed_twice.wait()
        await resumed.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return refreshed_attempts, resumed

    attempts, resumed = asyncio.run(run())
    assert attempts[:2] == [1, 1]
    assert resumed.is_set()


def test_thumbnail_fetch_retries_until_preview_is_available(monkeypatch) -> None:
    async def run() -> bytes | None:
        printer = CentauriPrinter("printer.local")
        to_thread = AsyncMock(side_effect=[None, None, b"rendered-png"])
        monkeypatch.setattr(printer_module.asyncio, "to_thread", to_thread)
        monkeypatch.setattr(printer_module, "THUMBNAIL_RETRY_DELAY_SECONDS", 0)
        result = await printer.print_thumbnail("task-id")
        assert to_thread.await_count == 3
        return result

    assert asyncio.run(run()) == b"rendered-png"


def test_status_read_retries_with_exponential_backoff(monkeypatch) -> None:
    class ConnectedPrinter:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def status(self):
            return "ready"

    async def run() -> tuple[str, AsyncMock, AsyncMock]:
        printer = CentauriPrinter("printer.local")
        connect = AsyncMock(
            side_effect=[ConnectionError("temporary failure")] * 2
            + [ConnectedPrinter()]
        )
        sleep = AsyncMock()
        monkeypatch.setattr(printer, "_connect_once", connect)
        monkeypatch.setattr(printer_module.asyncio, "sleep", sleep)
        result = await printer.status()
        return result, connect, sleep

    result, connect, sleep = asyncio.run(run())
    assert result == "ready"
    assert connect.await_count == 3
    assert [call.args[0] for call in sleep.await_args_list] == [1, 2]


def test_status_cache_expires_after_ttl(monkeypatch) -> None:
    now = 100.0
    monkeypatch.setattr(printer_module.time, "monotonic", lambda: now)
    printer = CentauriPrinter("printer.local")
    printer._remember_status(make_status(PrintStatus.PRINTING))

    assert printer.fresh_cached_status() is not None
    now += printer_module.STATUS_CACHE_TTL_SECONDS
    assert printer.fresh_cached_status() is not None
    now += 0.1
    assert printer.fresh_cached_status() is None
    assert printer.status_age_seconds == pytest.approx(
        printer_module.STATUS_CACHE_TTL_SECONDS + 0.1
    )


def test_state_handler_responds_from_fresh_cache(monkeypatch) -> None:
    async def run() -> tuple[AsyncMock, AsyncMock]:
        printer = CentauriPrinter("printer.local")
        printer._remember_status(make_status(PrintStatus.PRINTING))
        printer.status = AsyncMock(side_effect=ConnectionError("printer offline"))
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=42),
            effective_message=message,
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"printer": printer})
        )
        monkeypatch.setattr(handlers_module, "ALLOWED_CHAT_IDS", {42})

        await handlers_module.state(update, context)
        return printer.status, message.reply_text

    status, reply_text = asyncio.run(run())
    status.assert_not_awaited()
    message = reply_text.await_args.args[0]
    assert "Estado: <b>Imprimiendo</b>" in message
    assert "Estado actualizado hace" in message
    assert "vigencia: 60 s" in message


def test_state_during_pause_uses_stale_cache_without_connecting(monkeypatch) -> None:
    async def run() -> tuple[AsyncMock, AsyncMock]:
        printer = CentauriPrinter("printer.local")
        printer._remember_status(make_status(PrintStatus.PRINTING))
        printer._last_status_monotonic = time.monotonic() - 90
        printer.status = AsyncMock(side_effect=AssertionError("unexpected SDCP call"))
        message = SimpleNamespace(reply_text=AsyncMock())
        pause_event = asyncio.Event()
        pause_event.set()
        app = SimpleNamespace(
            bot_data={"printer": printer, "monitor_pause_event": pause_event}
        )
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=42), effective_message=message
        )
        context = SimpleNamespace(application=app, args=[])
        monkeypatch.setattr(handlers_module, "ALLOWED_CHAT_IDS", {42})

        await handlers_module.state(update, context)
        return printer.status, message.reply_text

    status, reply_text = asyncio.run(run())
    status.assert_not_awaited()
    response = reply_text.await_args.args[0]
    assert "Monitor SDCP pausado" in response
    assert "hace 1 min 30 s" in response
    assert "/estado ahora" in response


def test_state_now_forces_one_shot_read_while_monitor_is_paused(monkeypatch) -> None:
    async def run() -> tuple[AsyncMock, AsyncMock]:
        printer = CentauriPrinter("printer.local")
        current = make_status(PrintStatus.PRINTING)
        printer.status = AsyncMock(return_value=current)
        message = SimpleNamespace(reply_text=AsyncMock())
        pause_event = asyncio.Event()
        pause_event.set()
        app = SimpleNamespace(
            bot_data={"printer": printer, "monitor_pause_event": pause_event}
        )
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=42), effective_message=message
        )
        context = SimpleNamespace(application=app, args=["ahora"])
        monkeypatch.setattr(handlers_module, "ALLOWED_CHAT_IDS", {42})

        await handlers_module.state(update, context)
        return printer.status, message.reply_text

    status, reply_text = asyncio.run(run())
    status.assert_awaited_once_with()
    assert "Estado: <b>Imprimiendo</b>" in reply_text.await_args.args[0]


def test_status_stream_populates_the_status_cache(monkeypatch) -> None:
    status = make_status(PrintStatus.PRINTING)

    class ConnectedPrinter:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def watch(self):
            yield status
            await asyncio.Event().wait()

    async def run() -> CentauriPrinter:
        printer = CentauriPrinter("printer.local")
        monkeypatch.setattr(
            printer,
            "_connect_with_retries",
            AsyncMock(return_value=ConnectedPrinter()),
        )
        stream = printer.watch_status()
        assert await anext(stream) == status
        await stream.aclose()
        printer._connect_with_retries.assert_awaited_once_with(
            push_period_ms=printer_module.MONITOR_PUSH_PERIOD_MS
        )
        return printer

    printer = asyncio.run(run())
    cached = printer.fresh_cached_status()
    assert cached is not None
    assert cached.status == status


def test_state_reports_last_contact_when_cached_status_expired(monkeypatch) -> None:
    async def run() -> AsyncMock:
        printer = SimpleNamespace(
            status=AsyncMock(side_effect=ConnectionError("printer offline")),
            fresh_cached_status=Mock(return_value=None),
            last_status_at=datetime.now().astimezone(),
            status_age_seconds=80.0,
        )
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=42),
            effective_message=message,
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"printer": printer})
        )
        monkeypatch.setattr(handlers_module, "ALLOWED_CHAT_IDS", {42})
        monkeypatch.setattr(printer_module, "PRINTER_RETRY_BASE_DELAY_SECONDS", 0)

        await handlers_module.state(update, context)
        return message.reply_text

    reply_text = asyncio.run(run())
    assert "No pude obtener el estado de la impresora." in reply_text.await_args.args[0]
    assert "Última respuesta:" in reply_text.await_args.args[0]
    assert "hace 1 min 20 s" in reply_text.await_args.args[0]


def test_video_recording_retries_transient_camera_errors(monkeypatch, tmp_path) -> None:
    async def run() -> tuple[AsyncMock, AsyncMock]:
        printer = CentauriPrinter("printer.local")
        record_once = AsyncMock(side_effect=[ConnectionError("camera not ready"), None])
        sleep = AsyncMock()
        monkeypatch.setattr(printer, "_record_video_once", record_once)
        monkeypatch.setattr(printer_module.asyncio, "sleep", sleep)
        await printer.record_video(tmp_path / "clip.mp4", 8)
        return record_once, sleep

    record_once, sleep = asyncio.run(run())
    assert record_once.await_count == 2
    assert [call.args[0] for call in sleep.await_args_list] == [10]


def test_camera_snapshot_waits_for_video_recording(monkeypatch, tmp_path) -> None:
    async def run() -> tuple[asyncio.Event, asyncio.Event, CentauriPrinter]:
        video_started = asyncio.Event()
        finish_video = asyncio.Event()
        snapshot_started = asyncio.Event()

        async def record_once(_path, _duration):
            video_started.set()
            await finish_video.wait()

        class ConnectedPrinter:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def snapshot(self):
                snapshot_started.set()
                return b"jpeg"

        printer = CentauriPrinter("printer.local")
        monkeypatch.setattr(
            printer, "_record_video_once", AsyncMock(side_effect=record_once)
        )
        monkeypatch.setattr(
            printer, "_connect_once", AsyncMock(return_value=ConnectedPrinter())
        )
        video_task = asyncio.create_task(printer.record_video(tmp_path / "clip.mp4", 8))
        await video_started.wait()
        snapshot_task = asyncio.create_task(printer.snapshot())
        await asyncio.sleep(0)
        assert printer.camera_busy
        assert not snapshot_started.is_set()
        finish_video.set()
        await video_task
        assert await snapshot_task == b"jpeg"
        return video_started, snapshot_started, printer

    video_started, snapshot_started, printer = asyncio.run(run())
    assert video_started.is_set()
    assert snapshot_started.is_set()
    assert not printer.camera_busy


def test_video_handler_acknowledges_recording_before_sending_clip(monkeypatch) -> None:
    async def run() -> tuple[list[str], AsyncMock]:
        events: list[str] = []

        async def record_video(path, _duration):
            events.append("record")
            path.write_bytes(b"mp4")

        async def reply_text(message):
            events.append(message)

        async def send_video(**_kwargs):
            events.append("video")

        printer = SimpleNamespace(record_video=AsyncMock(side_effect=record_video))
        message = SimpleNamespace(
            reply_text=AsyncMock(side_effect=reply_text),
            chat_id=42,
        )
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=42),
            effective_message=message,
        )
        app = SimpleNamespace(
            bot_data={"printer": printer},
            bot=SimpleNamespace(send_video=AsyncMock(side_effect=send_video)),
        )
        context = SimpleNamespace(
            application=app,
            args=[],
        )
        monkeypatch.setattr(handlers_module, "ALLOWED_CHAT_IDS", {42})
        monkeypatch.setattr(
            handlers_module,
            "settings",
            SimpleNamespace(video_duration_seconds=8),
        )

        await handlers_module.video(update, context)
        task = app.bot_data["video_task"]
        await task
        return events, message.reply_text

    events, reply_text = asyncio.run(run())
    assert events == [
        "🎥 Prepararé y grabaré 8 segundos. Pausaré el monitor SDCP durante la "
        "captura y te enviaré el video al terminar.",
        "record",
        "video",
    ]
    reply_text.assert_awaited_once()


def test_video_handler_rejects_second_recording_while_first_runs(monkeypatch) -> None:
    async def run() -> tuple[AsyncMock, AsyncMock]:
        started = asyncio.Event()
        finish = asyncio.Event()

        async def record_video(_path, _duration):
            started.set()
            await finish.wait()

        printer = SimpleNamespace(record_video=AsyncMock(side_effect=record_video))
        app = SimpleNamespace(
            bot_data={"printer": printer},
            bot=SimpleNamespace(send_video=AsyncMock(), send_message=AsyncMock()),
        )

        def make_update() -> tuple[SimpleNamespace, SimpleNamespace]:
            message = SimpleNamespace(chat_id=42, reply_text=AsyncMock())
            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=42), effective_message=message
            )
            context = SimpleNamespace(application=app, args=[])
            return update, context

        monkeypatch.setattr(handlers_module, "ALLOWED_CHAT_IDS", {42})
        monkeypatch.setattr(
            handlers_module, "settings", SimpleNamespace(video_duration_seconds=8)
        )
        first_update, first_context = make_update()
        second_update, second_context = make_update()
        await handlers_module.video(first_update, first_context)
        task = app.bot_data["video_task"]
        await started.wait()
        await handlers_module.video(second_update, second_context)
        finish.set()
        await task
        return printer.record_video, second_update.effective_message.reply_text

    record_video, reply_text = asyncio.run(run())
    record_video.assert_awaited_once()
    reply_text.assert_awaited_once_with(
        "Ya hay una grabación en curso. Espera a que termine."
    )


def test_stop_confirmation_is_single_use_and_stops_only_once(monkeypatch) -> None:
    async def run() -> tuple[AsyncMock, AsyncMock]:
        token = "confirmation-token"
        printer = SimpleNamespace(
            status=AsyncMock(return_value=make_status(PrintStatus.PRINTING)),
            stop=AsyncMock(),
        )
        pending = handlers_module.StopConfirmation(
            chat_id=42,
            message_id=501,
            created_at=handlers_module.time.monotonic(),
        )
        app = SimpleNamespace(
            bot_data={
                "printer": printer,
                "pending_stop_confirmations": {token: pending},
            }
        )
        query = SimpleNamespace(
            data=f"stop:yes:{token}",
            message=SimpleNamespace(chat=SimpleNamespace(id=42), message_id=501),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(callback_query=query)
        context = SimpleNamespace(application=app)
        monkeypatch.setattr(handlers_module, "ALLOWED_CHAT_IDS", {42})

        await handlers_module.stop_confirmation(update, context)
        await handlers_module.stop_confirmation(update, context)
        return printer.stop, query.answer

    stop, answer = asyncio.run(run())
    stop.assert_awaited_once()
    assert answer.await_count == 2
    assert answer.await_args.kwargs == {"show_alert": True}


def test_stop_confirmation_rejects_expired_and_malformed_callbacks(monkeypatch) -> None:
    async def run() -> tuple[AsyncMock, AsyncMock, AsyncMock]:
        token = "expired-token"
        printer = SimpleNamespace(
            status=AsyncMock(return_value=make_status(PrintStatus.PRINTING)),
            stop=AsyncMock(),
        )
        app = SimpleNamespace(
            bot_data={
                "printer": printer,
                "pending_stop_confirmations": {
                    token: handlers_module.StopConfirmation(
                        chat_id=42,
                        message_id=501,
                        created_at=(
                            handlers_module.time.monotonic()
                            - handlers_module.STOP_CONFIRMATION_TTL_SECONDS
                            - 1
                        ),
                    )
                },
            }
        )
        query = SimpleNamespace(
            data=f"stop:yes:{token}",
            message=SimpleNamespace(chat=SimpleNamespace(id=42), message_id=501),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(callback_query=query)
        context = SimpleNamespace(application=app)
        monkeypatch.setattr(handlers_module, "ALLOWED_CHAT_IDS", {42})
        await handlers_module.stop_confirmation(update, context)
        query.data = "stop:stop:unrecognized"
        await handlers_module.stop_confirmation(update, context)
        return printer.stop, printer.status, query.answer

    stop, status, answer = asyncio.run(run())
    stop.assert_not_awaited()
    status.assert_not_awaited()
    assert answer.await_count == 2
    assert answer.await_args.kwargs == {"show_alert": True}


def test_run_uses_bounded_telegram_bootstrap_retries(monkeypatch) -> None:
    app = SimpleNamespace(run_polling=Mock())
    monkeypatch.setattr(bot_module, "build_application", lambda: app)
    monkeypatch.setattr(
        bot_module,
        "settings",
        SimpleNamespace(allowed_chat_ids=[42], printer_host="printer.local"),
    )

    bot_module.run()

    app.run_polling.assert_called_once_with(
        bootstrap_retries=bot_module.TELEGRAM_BOOTSTRAP_RETRIES
    )


def test_control_handler_uses_registered_command_not_message_text(monkeypatch) -> None:
    async def run() -> tuple[AsyncMock, AsyncMock]:
        printer = SimpleNamespace(
            status=AsyncMock(return_value=make_status(PrintStatus.PRINTING)),
            pause=AsyncMock(),
        )
        message = SimpleNamespace(
            text="/not-the-command",
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=42),
            effective_message=message,
        )
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"printer": printer})
        )
        monkeypatch.setattr(handlers_module, "ALLOWED_CHAT_IDS", {42})

        await handlers_module.control_handler("pausar")(update, context)
        return printer.pause, message.reply_text

    pause, reply_text = asyncio.run(run())
    pause.assert_awaited_once()
    reply_text.assert_awaited_once_with("Impresión pausada.")
