"""Demo booking system of the fictional resort: free units, exact prices and 3-day reserves.

It stands in for the resort's own system. The bot talks to it only over HTTP and has two operations.
"""
import hmac
import os
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel

HOLD_DAYS = 3
MAX_NIGHTS = 60
MAX_ACTIVE_RESERVES = 8
WEEKEND_NIGHTS = (4, 5)  # Friday and Saturday nights

SCHEMA = """
create extension if not exists btree_gist;
create table if not exists units (
    unit text primary key,
    name text not null,
    kind text not null,
    cap int not null check (cap > 0),
    location text not null,
    weekday_price int not null check (weekday_price > 0),
    weekend_price int not null check (weekend_price > 0)
);
create table if not exists bookings (
    id bigserial primary key,
    unit text not null references units(unit),
    date_from date not null,
    date_to date not null,
    people int not null check (people > 0),
    guest text not null,
    phone text not null,
    price int not null check (price > 0),
    status text not null default 'reserve' check (status in ('reserve', 'paid')),
    hold_until date,
    created_at timestamptz not null default now(),
    check (date_to > date_from),
    -- Two guests cannot hold the same unit on the same night, whatever the code above does.
    constraint no_double_booking exclude using gist (unit with =, daterange(date_from, date_to) with &&)
);
"""
LAKE, FAR = "Вигадане Озеро", "Дальній Берег (окрема локація)"
UNITS = (
    [(f"c{n}", f"Лісова хатинка № {n}", "cabin", 2, LAKE, 1500, 1900) for n in (1, 2, 3)]
    + [(f"c{n}", f"Хатинка з антресоллю № {n}", "loft", 4, LAKE, 2200, 2700) for n in (4, 5, 6, 7)]
    + [("c8", "Хатинка з сауною", "sauna", 2, LAKE, 2600, 3200),
       ("c9", "Сімейний будиночок", "family", 6, LAKE, 3400, 4100),
       ("f1", "Дальній Берег: великий будинок", "far_house", 12, FAR, 9000, 11000),
       ("f2", "Дальній Берег: будиночок з лазнею", "far_sauna", 7, FAR, 5200, 6400)])


class BookingError(Exception):
    def __init__(self, code: str, text: str):
        super().__init__(f"{code}: {text}")


class Search(BaseModel):
    p_from: date
    p_to: date
    p_people: int


class Reserve(Search):
    p_unit: str
    p_guest: str
    p_phone: str
    p_wa_id: str


def today() -> date:
    return datetime.now(ZoneInfo("Europe/Kyiv")).date()


def price(unit: dict, d_from: date, d_to: date) -> int:
    nights = [d_from + timedelta(days=i) for i in range((d_to - d_from).days)]
    return sum(unit["weekend_price"] if n.weekday() in WEEKEND_NIGHTS else unit["weekday_price"] for n in nights)


def check_stay(d_from: date, d_to: date, people: int) -> None:
    if d_to <= d_from:
        raise BookingError("bad_dates", "check-out must be after check-in")
    if d_from < today():
        raise BookingError("past_date", "check-in is in the past")
    if (d_to - d_from).days > MAX_NIGHTS:
        raise BookingError("too_long", f"at most {MAX_NIGHTS} nights")
    if people < 1:
        raise BookingError("bad_people", "at least one guest")


class BookingStore:
    def __init__(self, url: str):
        self.url = url

    def conn(self):
        return psycopg.connect(self.url, row_factory=dict_row, connect_timeout=5)

    def init(self) -> None:
        with self.conn() as c:
            c.execute(SCHEMA)
            for u in UNITS:
                c.execute("insert into units values (%s, %s, %s, %s, %s, %s, %s) on conflict (unit) do nothing", u)

    def free_units(self, d_from: date, d_to: date, people: int) -> list[dict]:
        check_stay(d_from, d_to, people)
        with self.conn() as c:
            rows = c.execute(
                """select * from units u where cap >= %s and not exists (
                       select 1 from bookings b where b.unit = u.unit
                       and daterange(b.date_from, b.date_to) && daterange(%s, %s)
                       and (b.status = 'paid' or b.hold_until >= %s))
                   order by unit""", (people, d_from, d_to, today())).fetchall()
        return [{"unit": u["unit"], "name": u["name"], "kind": u["kind"], "cap": u["cap"], "location": u["location"],
                 "price": price(u, d_from, d_to)} for u in rows]

    def create_reserve(self, r: Reserve) -> dict:
        check_stay(r.p_from, r.p_to, r.p_people)
        if r.p_phone != f"+{r.p_wa_id}":
            raise BookingError("phone_mismatch", "the phone must be the WhatsApp sender")
        if not re.fullmatch(r"\+[0-9]{8,15}", r.p_phone):
            raise BookingError("bad_phone", "international format is required")
        if sum(ch.isalpha() for ch in r.p_guest) < 2:
            raise BookingError("bad_name", "the guest's name is required")
        hold_until = today() + timedelta(days=HOLD_DAYS)
        try:
            with self.conn() as c:
                # One phone at a time: otherwise parallel requests could pass the limit check together.
                c.execute("select pg_advisory_xact_lock(hashtext(%s))", (r.p_phone,))
                c.execute("delete from bookings where status = 'reserve' and hold_until < %s", (today(),))
                unit = c.execute("select * from units where unit = %s", (r.p_unit,)).fetchone()
                if unit is None:
                    raise BookingError("unit_not_found", "no such unit")
                if r.p_people > unit["cap"]:
                    raise BookingError("bad_people", f"this unit is for {unit['cap']} guests at most")
                active = c.execute("select count(*) as n from bookings where phone = %s and status = 'reserve'",
                                   (r.p_phone,)).fetchone()["n"]
                if active >= MAX_ACTIVE_RESERVES:
                    raise BookingError("too_many", f"{MAX_ACTIVE_RESERVES} active reserves from this number")
                total = price(unit, r.p_from, r.p_to)
                row = c.execute(
                    """insert into bookings (unit, date_from, date_to, people, guest, phone, price, hold_until)
                       values (%s, %s, %s, %s, %s, %s, %s, %s) returning id""",
                    (r.p_unit, r.p_from, r.p_to, r.p_people, r.p_guest, r.p_phone, total, hold_until)).fetchone()
        except psycopg.errors.ExclusionViolation:
            raise BookingError("dates_busy", "these dates are already taken")
        return {"id": f"r{row['id']}", "unit": r.p_unit, "from": r.p_from.isoformat(), "to": r.p_to.isoformat(),
                "hold_until": hold_until.isoformat(), "price": total, "location": unit["location"]}


def create_app(store: BookingStore, api_key: str) -> FastAPI:
    if not api_key:
        raise RuntimeError("BOOKING_API_KEY must be set in .env")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store.init()
        yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(BookingError)
    def on_error(request, exc: BookingError):
        return JSONResponse({"message": str(exc)}, status_code=400)

    def authorized(key: str | None) -> bool:
        return hmac.compare_digest((key or "").encode(), api_key.encode())

    @app.get("/health")
    def health():
        with store.conn() as c:
            c.execute("select 1")
        return {"status": "ok"}

    @app.post("/rpc/free_units")
    def free_units(body: Search, apikey: str | None = Header(default=None)):
        if not authorized(apikey):
            return JSONResponse({"message": "unauthorized: bad api key"}, status_code=401)
        return store.free_units(body.p_from, body.p_to, body.p_people)

    @app.post("/rpc/create_reserve")
    def create_reserve(body: Reserve, apikey: str | None = Header(default=None)):
        if not authorized(apikey):
            return JSONResponse({"message": "unauthorized: bad api key"}, status_code=401)
        return store.create_reserve(body)

    return app


def main() -> FastAPI:
    return create_app(BookingStore(os.environ["BOOKING_DATABASE_URL"]), os.environ.get("BOOKING_API_KEY", ""))
