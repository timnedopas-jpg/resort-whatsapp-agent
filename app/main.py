"""Entry point: uvicorn app.main:app"""
import logging

import anthropic

from .agent import Bot
from .config import check_whatsapp, get_settings
from .db import Database
from .monitor import ErrorCounter, Monitor
from .outbox import Outbox
from .stt import OpenAITranscriber
from .booking import BookingClient
from .telegram import AlertHandler, Telegram, setup_logging
from .web import create_app
from .whatsapp import WhatsAppClient
from .worker import Worker

setup_logging()

settings = get_settings()
telegram = Telegram(settings.telegram_token, settings.telegram_chat_id)
logging.getLogger().addHandler(AlertHandler(telegram))
db = Database(settings.database_url)
booking = BookingClient(settings.booking_url, settings.booking_key)
llm = anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=30.0, max_retries=3)
bot = Bot(settings, db, booking, llm)
stt = OpenAITranscriber(settings.openai_api_key, settings.stt_model, settings.stt_prompt)
whatsapp = (WhatsAppClient(settings.wa_token, settings.wa_phone_number_id, settings.wa_api_version)
            if check_whatsapp(settings) else None)
worker = Worker(db, bot, stt, settings.debounce_seconds, settings.media_dir, whatsapp, settings.alert_tokens)
app = create_app(settings, db, bot, worker, outbox=Outbox(db, whatsapp) if whatsapp else None,
                 monitor=Monitor(settings, db, telegram, ErrorCounter()))
