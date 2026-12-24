import os
from types import SimpleNamespace

import pytest

from app.agent import KYIV, Bot
from app.config import Settings
from app.confirm import consent
from app.db import Database

TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres@localhost:5433/bot_test?host=/tmp/pg")


def text_block(t):
    return SimpleNamespace(type="text", text=t)


def tool_block(name, args, id_="tu_1"):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input=args)


def response(*blocks, inp=1000, out=50):
    return SimpleNamespace(content=list(blocks), stop_reason="end_turn",
                           usage=SimpleNamespace(input_tokens=inp, output_tokens=out,
                                                 cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeLLM:
    """Returns scripted responses in order and records what it was called with."""
    def __init__(self, responses=None, error=None):
        self.responses = list(responses or [])
        self.error = error
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.responses.pop(0)


class FakeBooking:
    def __init__(self, units=None):
        self.units = units if units is not None else [
            {"unit": "c2", "name": "Будиночок 1", "kind": "house", "cap": 4, "location": "main", "price": 3000},
            {"unit": "f1", "name": "Дальній Берег 1", "kind": "house", "cap": 4, "location": "far_shore", "price": 2800},
        ]
        self.free_calls = []
        self.reserve_calls = []

    def free_units(self, date_from, date_to, people):
        self.free_calls.append((date_from, date_to, people))
        return [u for u in self.units if u["cap"] >= people]

    def create_reserve(self, unit, date_from, date_to, people, guest, phone):
        self.reserve_calls.append(dict(unit=unit, date_from=date_from, date_to=date_to, people=people,
                                       guest=guest, phone=phone))
        return {"id": "w123", "hold_until": "2027-01-04", "unit": unit, "price": 3000, "location": "main"}


def make_settings(**overrides):
    base = dict(database_url=TEST_DB, booking_url="http://booking.example", booking_key="k",
                anthropic_api_key="k", test_mode=True, test_password="secret-pass",
                session_secret="s" * 40, cookie_secure=False)
    base.update(overrides)
    return Settings(**base)


@pytest.fixture(autouse=True)
def noon(monkeypatch):
    """Administrators are at work and "today" is fixed, so replies do not depend on when the tests run."""
    from datetime import datetime
    monkeypatch.setattr("app.agent.kyiv_now", lambda: datetime(2026, 12, 20, 12, 0, tzinfo=KYIV))


@pytest.fixture
def db():
    d = Database(TEST_DB)
    d.init_schema()
    with d.conn() as c:
        c.execute("truncate conversations, messages, processed_messages, handoffs, reserves, llm_usage, inbox, flags, turns, http_errors cascade")
    return d


CONSENTS = " ".join(consent(make_settings(), loc, "uk") for loc in ("lake", "far_shore"))


def consented(db, phone="+380441112233"):
    """Conversation where the bot already showed the price and the consent text (required before a reserve)."""
    cid = db.create_conversation(phone)
    db.add_message(cid, "assistant", [
        {"type": "text", "text": "Хатинка з антресоллю — 3 000 грн. Дальній Берег (окрема локація), будинок — 2 800 грн. "
                                 + CONSENTS}])
    return cid


@pytest.fixture
def make_bot(db):
    def _make(llm, booking=None, **settings):
        return Bot(make_settings(**settings), db, booking or FakeBooking(), llm)
    return _make
