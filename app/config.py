"""Settings are read only from environment variables (.env on the server). No secrets in code."""
import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


CONSENT_UK = (
    "Щоб оформити резерв, комплексом «Вигадане Озеро» обробляються ваше ім'я та номер телефону. "
    "Продовжуючи, ви погоджуєтеся на таку обробку. Згоду можна відкликати будь-коли, написавши в цей чат.")
CONSENT_EN = (
    "To make a reserve, the «Fictional Lake» complex processes your name and phone number. "
    "By continuing you agree to this processing. You can withdraw your consent at any time by writing in this chat.")


@dataclass(frozen=True)
class Settings:
    # Postgres of the bot itself (chats, usage, handoffs). The resort's own bookings live behind the booking API.
    database_url: str = field(default_factory=lambda: os.environ.get("DATABASE_URL", ""))

    # Booking API of the resort: the bot can only search free units and create a reserve.
    booking_url: str = field(default_factory=lambda: os.environ.get("BOOKING_API_URL", "").rstrip("/"))
    booking_key: str = field(default_factory=lambda: os.environ.get("BOOKING_API_KEY", ""))

    # LLM
    anthropic_api_key: str = field(default_factory=lambda: os.environ.get("ANTHROPIC_API_KEY", ""))
    model: str = field(default_factory=lambda: os.environ.get("LLM_MODEL", "claude-haiku-5-5"))
    max_tokens: int = field(default_factory=lambda: int(os.environ.get("LLM_MAX_TOKENS", "800")))
    # USD per 1M tokens (Haiku 5.5, prompts up to 100K tokens). Used only for cost logging.
    price_input: float = field(default_factory=lambda: float(os.environ.get("PRICE_INPUT", "0.10")))
    price_output: float = field(default_factory=lambda: float(os.environ.get("PRICE_OUTPUT", "0.50")))
    price_cache_read: float = field(default_factory=lambda: float(os.environ.get("PRICE_CACHE_READ", "0.01")))
    price_cache_write: float = field(default_factory=lambda: float(os.environ.get("PRICE_CACHE_WRITE", "0.125")))
    daily_limit_usd: float = field(default_factory=lambda: float(os.environ.get("DAILY_LIMIT_USD", "3")))

    # Incoming media and voice
    openai_api_key: str = field(default_factory=lambda: os.environ.get("OPENAI_API_KEY", ""))
    stt_model: str = field(default_factory=lambda: os.environ.get("STT_MODEL", "gpt-transcribe"))
    stt_prompt: str = field(default_factory=lambda: os.environ.get(
        "STT_PROMPT", "Розмова гостя з заміським комплексом «Вигадане Озеро» про бронювання котеджів, "
                      "дати, кількість гостей, лазню, Дальній Берег. Мова українська або російська, іноді англійська."))
    media_dir: str = field(default_factory=lambda: os.environ.get("MEDIA_DIR", "/data/media"))
    debounce_seconds: float = field(default_factory=lambda: float(os.environ.get("DEBOUNCE_SECONDS", "5")))

    # WhatsApp Cloud API. Empty token = WhatsApp is off, only the website works.
    wa_token: str = field(default_factory=lambda: os.environ.get("WHATSAPP_TOKEN", ""))
    wa_phone_number_id: str = field(default_factory=lambda: os.environ.get("WHATSAPP_PHONE_NUMBER_ID", ""))
    wa_app_secret: str = field(default_factory=lambda: os.environ.get("WHATSAPP_APP_SECRET", ""))
    wa_verify_token: str = field(default_factory=lambda: os.environ.get("WHATSAPP_VERIFY_TOKEN", ""))
    wa_api_version: str = field(default_factory=lambda: os.environ.get("WHATSAPP_API_VERSION", "v26.0"))
    admin_phone: str = field(default_factory=lambda: os.environ.get("ADMIN_PHONE", "+380440000001"))
    public_url: str = field(default_factory=lambda: "https://" + os.environ.get("SITE_ADDRESS", "localhost"))

    telegram_token: str = field(default_factory=lambda: os.environ.get("TELEGRAM_BOT_TOKEN", ""))
    telegram_chat_id: str = field(default_factory=lambda: os.environ.get("TELEGRAM_CHAT_ID", ""))

    alert_5xx: int = field(default_factory=lambda: int(os.environ.get("ALERT_5XX", "3")))
    alert_p95_seconds: float = field(default_factory=lambda: float(os.environ.get("ALERT_P95_SECONDS", "30")))
    alert_tokens: int = field(default_factory=lambda: int(os.environ.get("ALERT_TOKENS", "60000")))

    # Test mode: reserves are NOT written to booking API. Default ON for safety.
    test_mode: bool = field(default_factory=lambda: _bool("TEST_MODE", True))

    # Test website access
    test_password: str = field(default_factory=lambda: os.environ.get("TEST_PASSWORD", ""))
    session_secret: str = field(default_factory=lambda: os.environ.get("SESSION_SECRET", ""))
    cookie_secure: bool = field(default_factory=lambda: _bool("COOKIE_SECURE", True))

    # Limits
    max_messages_per_minute: int = field(default_factory=lambda: int(os.environ.get("MAX_MSG_PER_MIN", "10")))
    max_messages_per_day: int = field(default_factory=lambda: int(os.environ.get("MAX_MSG_PER_DAY", "200")))
    history_messages: int = field(default_factory=lambda: int(os.environ.get("HISTORY_MESSAGES", "20")))
    retention_days_after_checkout: int = field(default_factory=lambda: int(os.environ.get("RETENTION_DAYS", "5")))

    # Business data. Payment details live only in .env, one set per location.
    payment_details: str = field(default_factory=lambda: os.environ.get("PAYMENT_DETAILS", "").replace("\\n", "\n"))
    payment_details_far_shore: str = field(default_factory=lambda: os.environ.get(
        "PAYMENT_DETAILS_FAR_SHORE", "").replace("\\n", "\n"))
    tourist_tax: str = field(default_factory=lambda: os.environ.get("TOURIST_TAX_UAH", "30,00"))
    # Inclusive periods: no price and no reserve, the administrator calls the guest.
    holidays: str = field(default_factory=lambda: os.environ.get("HOLIDAYS", "2026-12-24:2027-01-02"))
    consent_text: str = field(default_factory=lambda: os.environ.get("CONSENT_TEXT", CONSENT_UK))
    consent_text_en: str = field(default_factory=lambda: os.environ.get("CONSENT_TEXT_EN", CONSENT_EN))


def check_whatsapp(s: Settings) -> bool:
    """True if WhatsApp is configured. A half-filled .env is an error, not a silent off."""
    values = [s.wa_token, s.wa_phone_number_id, s.wa_app_secret, s.wa_verify_token]
    if any(values) and not all(values):
        raise RuntimeError("fill all WHATSAPP_* variables in .env or none of them")
    return all(values)


def get_settings() -> Settings:
    return Settings()
