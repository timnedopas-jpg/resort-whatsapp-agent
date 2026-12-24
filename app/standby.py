"""Standby container: answers guests when the main app is down and watches the app, backups and disk.

Works without the database. Caddy sends /webhook here only when the app's /health fails.
"""
import json
import logging
import shutil
import threading
import time
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse

from . import whatsapp as wa
from .config import Settings, check_whatsapp, get_settings
from .confirm import detect_language
from .texts import ADMIN_TEMPLATE, MAINTENANCE
from .telegram import Telegram, setup_logging

log = logging.getLogger("standby")
CHECK_SECONDS = 20
FAILS_BEFORE_ALERT = 3
REPLY_EVERY = 10 * 60
NOTIFY_EVERY = 60 * 60
BACKUP_MAX_AGE = 26 * 3600
DISK_LIMIT = 0.85


class Standby:
    def __init__(self, settings: Settings, client, telegram: Telegram, clock=time.time, sleep=time.sleep):
        self.s, self.client, self.telegram, self.clock, self.sleep = settings, client, telegram, clock, sleep
        self.seen: dict[str, float] = {}
        self.replied: dict[str, float] = {}
        self.notified: dict[str, float] = {}

    def handle(self, incoming: list[wa.Incoming]) -> None:
        now = self.clock()
        for d in (self.seen, self.replied, self.notified):
            for k in [k for k, t in d.items() if now - t > 24 * 3600]:
                del d[k]
        for m in incoming:
            guest = m.phone or m.user_id
            if m.id in self.seen or m.phone == self.s.admin_phone:
                continue
            self.seen[m.id] = now
            if now - self.replied.get(guest, 0) >= REPLY_EVERY:
                self.replied[guest] = now
                self._send(wa.recipient(m.phone, m.user_id),
                           wa.text_message(MAINTENANCE["en" if detect_language(m.text) == "en" else "uk"]))
            if m.kind == "image" or now - self.notified.get(guest, 0) >= NOTIFY_EVERY:
                self.notified[guest] = now
                what = "надіслав фото або файл (можливо, квитанцію), він не зберігся" if m.kind == "image" else m.text[:200]
                self._send(wa.recipient(self.s.admin_phone, ""), wa.template_message(ADMIN_TEMPLATE, "uk", [
                    f"{m.name or 'Гість'} (ім'я з WhatsApp)", m.phone or "прихований у WhatsApp",
                    f"бот тимчасово не працює. Гість: {what}", "невідомо", f"{self.s.public_url}/chats"]))

    def _send(self, to: dict, message: dict) -> None:
        for attempt in range(4):
            try:
                self.client.send(to, message)
                return
            except wa.SendError as exc:
                log.warning("standby send failed: %s", exc)
                if not exc.retry:
                    break
                self.sleep(5 * (attempt + 1))
        self.telegram.send("🔴 The standby could not send a WhatsApp message")


class Watchdog:
    def __init__(self, telegram: Telegram, app_is_healthy, backups_dir: str, clock=time.time):
        self.telegram, self.app_is_healthy, self.backups, self.clock = telegram, app_is_healthy, Path(backups_dir), clock
        self.fails = 0
        self.problems: set[str] = set()

    def tick(self) -> None:
        self.fails = 0 if self.app_is_healthy() else self.fails + 1
        if self.fails == 0 or self.fails >= FAILS_BEFORE_ALERT:
            self._state("app", self.fails > 0, "🔴 The bot is down. The standby answers guests.",
                        "🟢 The bot works again.")
        dumps = [p.stat().st_mtime for p in self.backups.glob("bot_*.dump")]
        self._state("backup", not dumps or self.clock() - max(dumps) > BACKUP_MAX_AGE,
                    "🔴 No fresh backup of the bot database (older than 26 hours).", "🟢 Backups work again.")
        disk = shutil.disk_usage(self.backups)
        self._state("disk", disk.used / disk.total > DISK_LIMIT, "🔴 The server disk is more than 85% full.",
                    "🟢 There is free disk space again.")

    def _state(self, name: str, bad: bool, down: str, up: str) -> None:
        if bad and name not in self.problems:
            self.problems.add(name)
            self.telegram.send(down)
        elif not bad and name in self.problems:
            self.problems.discard(name)
            self.telegram.send(up)


def create_standby(settings: Settings, standby: Standby | None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/webhook")
    def verify():
        raise HTTPException(503, "main app is down")

    @app.post("/webhook")
    async def webhook(request: Request, background: BackgroundTasks):
        if standby is None:
            raise HTTPException(404, "not found")
        if int(request.headers.get("content-length") or 0) > wa.MAX_WEBHOOK_BYTES:
            raise HTTPException(413, "too large")
        body = await request.body()
        if not wa.valid_signature(settings.wa_app_secret, body, request.headers.get("x-hub-signature-256")):
            raise HTTPException(401, "bad signature")
        try:
            incoming, _ = wa.parse(json.loads(body), settings.wa_phone_number_id)
        except (ValueError, AttributeError, TypeError):
            return PlainTextResponse("ok")
        background.add_task(standby.handle, incoming)
        return PlainTextResponse("ok")

    return app


def app_health() -> bool:
    try:
        return httpx.get("http://app:8000/health", timeout=5).status_code == 200
    except httpx.HTTPError:
        return False


def main() -> FastAPI:
    setup_logging()
    s = get_settings()
    telegram = Telegram(s.telegram_token, s.telegram_chat_id)
    client = wa.WhatsAppClient(s.wa_token, s.wa_phone_number_id, s.wa_api_version) if check_whatsapp(s) else None
    watchdog = Watchdog(telegram, app_health, "/backups")

    def loop():
        time.sleep(60)
        while True:
            try:
                watchdog.tick()
            except Exception as exc:
                log.warning("watchdog: %s", type(exc).__name__)
            time.sleep(CHECK_SECONDS)
    threading.Thread(target=loop, daemon=True).start()
    return create_standby(s, Standby(s, client, telegram) if client else None)
