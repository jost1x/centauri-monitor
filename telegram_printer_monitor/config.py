"""Load and validate application settings."""

import sys
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dynaconf import Dynaconf
from loguru import logger
from pydantic import BaseModel, ConfigDict, SecretStr, field_validator, model_validator

DEFAULT_VIDEO_DURATION_SECONDS = 8
MIN_VIDEO_DURATION_SECONDS = 3
MAX_VIDEO_DURATION_SECONDS = 30

dynaconf = cast(Any, Dynaconf(envvar_prefix=False, load_dotenv=True))


class AppSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    telegram_bot_token: SecretStr
    printer_host: str
    allowed_chat_ids: list[int]
    log_level: str = "INFO"
    timezone: str = "America/Santiago"
    video_duration_seconds: int = DEFAULT_VIDEO_DURATION_SECONDS
    ffmpeg_path: str = "ffmpeg"

    @model_validator(mode="before")
    @classmethod
    def parse_chat_ids(cls, values: Any) -> Any:
        if isinstance(values, dict):
            values = cast(dict[str, object], values.copy())
            chat_ids = values.get("allowed_chat_ids")
            if isinstance(chat_ids, str):
                values["allowed_chat_ids"] = [
                    value.strip() for value in chat_ids.split(",") if value.strip()
                ]
            elif isinstance(chat_ids, int):
                values["allowed_chat_ids"] = [chat_ids]
        return values

    @field_validator("telegram_bot_token", "printer_host")
    @classmethod
    def require_nonempty(cls, value: Any) -> Any:
        if isinstance(value, SecretStr):
            if not value.get_secret_value().strip():
                raise ValueError("must not be empty")
        elif not value.strip():
            raise ValueError("must not be empty")
        return value

    @field_validator("video_duration_seconds")
    @classmethod
    def validate_video_duration(cls, value: int) -> int:
        if not MIN_VIDEO_DURATION_SECONDS <= value <= MAX_VIDEO_DURATION_SECONDS:
            raise ValueError(
                "must be between "
                f"{MIN_VIDEO_DURATION_SECONDS} and {MAX_VIDEO_DURATION_SECONDS} seconds"
            )
        return value

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise ValueError("must be a valid IANA timezone name") from error
        return value


settings = AppSettings.model_validate(
    {
        "telegram_bot_token": dynaconf.get("TELEGRAM_BOT_TOKEN"),
        "printer_host": dynaconf.get("PRINTER_HOST"),
        "allowed_chat_ids": dynaconf.get("ALLOWED_CHAT_IDS", ""),
        "log_level": dynaconf.get("LOG_LEVEL", "INFO"),
        "timezone": dynaconf.get("TIMEZONE", "America/Santiago"),
        "video_duration_seconds": dynaconf.get(
            "VIDEO_DURATION_SECONDS", DEFAULT_VIDEO_DURATION_SECONDS
        ),
        "ffmpeg_path": dynaconf.get("FFMPEG_PATH", "ffmpeg"),
    }
)

logger.remove()
logger.add(sys.stderr, level=settings.log_level.upper())
