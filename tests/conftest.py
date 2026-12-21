"""Set safe configuration values before application modules are imported."""

import os

os.environ["TELEGRAM_BOT_TOKEN"] = "123456:pytest-token"
os.environ["PRINTER_HOST"] = "127.0.0.1"
os.environ["ALLOWED_CHAT_IDS"] = "42"
