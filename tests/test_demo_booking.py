"""The demo booking system on a real Postgres, and the bot's client against it."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import catalog
from app.booking import BookingClient, BookingError
from demo_booking.main import UNITS, BookingStore, create_app, today

from .conftest import TEST_DB

URL = os.environ.get("TEST_BOOKING_DATABASE_URL", TEST_DB)
PHONE = "+380440001122"


@pytest.fixture
def store():
    s = BookingStore(URL)
    s.init()
    with s.conn() as c:
        c.execute("truncate bookings")
    return s


@pytest.fixture
def client(store, monkeypatch):
    web = TestClient(create_app(store, "key"))

    def post(url, json, headers, timeout):
        return web.post(url.removeprefix("http://booking"), json=json, headers=headers)
    monkeypatch.setattr(httpx, "post", post)
    return BookingClient("http://booking", "key")


def monday(weeks=4):
    d = today() + timedelta(weeks=weeks)
    return d - timedelta(days=d.weekday())


def reserve(client, unit="c1", start=None, nights=2, people=2, phone=PHONE):
    start = start or monday()
    return client.create_reserve(unit, start, start + timedelta(days=nights), people, "Тест Гість", phone)


def test_units_match_the_catalog():
    assert {u[0]: (u[2], u[3]) for u in UNITS} == {
        u: (t["type"], t["max_guests"]) for t in catalog.load()["types"] for u in t["units"]}


def test_search_price_and_reserve(client):
    start = monday()
    units = {u["unit"]: u for u in client.free_units(start, start + timedelta(days=2), 2)}
    assert units["c1"]["price"] == 3000 and len(units) == len(UNITS)
    res = reserve(client)
    assert res["price"] == 3000 and res["hold_until"] == (today() + timedelta(days=3)).isoformat()
    assert "c1" not in {u["unit"] for u in client.free_units(start, start + timedelta(days=2), 2)}


def test_weekend_nights_cost_more(client):
    friday = monday() + timedelta(days=4)
    units = {u["unit"]: u for u in client.free_units(friday, friday + timedelta(days=3), 2)}
    assert units["c1"]["price"] == 1900 + 1900 + 1500


def test_twenty_parallel_reserves_give_one_booking(client, store):
    def attempt(i):
        try:
            reserve(client, phone=f"+3804400{i:05d}")
            return "ok"
        except BookingError as e:
            return e.code
    with ThreadPoolExecutor(20) as pool:
        results = list(pool.map(attempt, range(20)))
    assert sorted(set(results)) == ["dates_busy", "ok"] and results.count("ok") == 1
    with store.conn() as c:
        assert c.execute("select count(*) as n from bookings").fetchone()["n"] == 1


def test_back_to_back_stays_are_allowed(client):
    reserve(client, start=monday())
    reserve(client, start=monday() + timedelta(days=2))


def test_expired_hold_frees_the_dates(client, store):
    reserve(client)
    with store.conn() as c:
        c.execute("update bookings set hold_until = %s", (today() - timedelta(days=1),))
    assert "c1" in {u["unit"] for u in client.free_units(monday(), monday() + timedelta(days=2), 2)}
    reserve(client, phone="+380440003344")


@pytest.mark.parametrize("kw,code", [
    ({"unit": "zz"}, "unit_not_found"), ({"people": 3}, "bad_people"), ({"nights": 0}, "bad_dates"),
    ({"nights": 61}, "too_long"), ({"start": date(2020, 1, 1)}, "past_date"), ({"phone": "+12"}, "bad_phone")])
def test_errors_have_codes(client, kw, code):
    with pytest.raises(BookingError) as e:
        reserve(client, **kw)
    assert e.value.code == code


def test_at_most_eight_reserves_from_one_phone(client):
    for i in range(8):
        reserve(client, start=monday(4 + i))
    with pytest.raises(BookingError) as e:
        reserve(client, start=monday(20))
    assert e.value.code == "too_many"


def test_wrong_key_is_refused(client):
    client.key = "nope"
    with pytest.raises(BookingError) as e:
        reserve(client)
    assert e.value.code == "unauthorized"
