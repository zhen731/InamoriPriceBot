from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv, set_key

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "monitor.db"


@dataclass
class Settings:
    bot_token: str
    allowed_chat_ids: set[int]
    http_proxy: str | None
    default_check_interval: int
    default_report_interval: int
    webhook_host: str
    webhook_port: int
    webhook_secret: str
    public_ip: str


def load_settings() -> Settings:
    load_dotenv(ENV_PATH, override=True)
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    raw_allowed = os.getenv("ALLOWED_CHAT_IDS", "").strip()
    allowed_ids: set[int] = set()
    if raw_allowed:
        for part in raw_allowed.split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                allowed_ids.add(int(part))

    proxy = os.getenv("HTTP_PROXY", "").strip() or os.getenv("HTTPS_PROXY", "").strip() or None
    default_check = max(10, int(os.getenv("DEFAULT_CHECK_INTERVAL_SEC", "30")))
    default_report = max(0, int(os.getenv("DEFAULT_REPORT_INTERVAL_SEC", "0")))

    webhook_host = os.getenv("WEBHOOK_HOST", "0.0.0.0").strip() or "0.0.0.0"
    webhook_port = int(os.getenv("WEBHOOK_PORT", "8880"))
    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if not webhook_secret:
        webhook_secret = secrets.token_urlsafe(18)
        if ENV_PATH.exists():
            try:
                set_key(str(ENV_PATH), "WEBHOOK_SECRET", webhook_secret, quote_mode="never")
                set_key(str(ENV_PATH), "WEBHOOK_PORT", str(webhook_port), quote_mode="never")
            except Exception:
                pass

    public_ip = os.getenv("PUBLIC_IP", "YOUR_VPS_PUBLIC_IP").strip() or "YOUR_VPS_PUBLIC_IP"

    return Settings(
        bot_token=token,
        allowed_chat_ids=allowed_ids,
        http_proxy=proxy,
        default_check_interval=default_check,
        default_report_interval=default_report,
        webhook_host=webhook_host,
        webhook_port=webhook_port,
        webhook_secret=webhook_secret,
        public_ip=public_ip,
    )
