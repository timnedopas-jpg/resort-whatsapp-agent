"""Prices that are not in the booking API (sauna, hot tub) and the holiday rule. All numbers are invented."""
from datetime import date

BASE_PEOPLE = 4
EXTRA_PERSON = 400
WEEKEND = (4, 5, 6)  # Fri, Sat, Sun
BATHS = {
    "small": {"name": "Мала лазня", "hours": 2, "weekday": 1800, "weekend": 2200, "extra_hour": 500},
    "large": {"name": "Велика лазня", "hours": 3, "weekday": 2400, "weekend": 2800, "extra_hour": 500},
    "tub": {"name": "Чан", "hours": 2, "weekday": 2000, "weekend": 2000, "extra_hour": 500},
    "far_shore": {"name": "Лазня на Дальньому Березі", "hours": 3, "weekday": 2600, "weekend": 3300, "extra_hour": 800},
}


def bath(kind: str, day: date, people: int, hours: int | None = None) -> dict:
    b = BATHS[kind]
    hours = max(hours or b["hours"], b["hours"])
    base = b["weekend"] if day.weekday() in WEEKEND else b["weekday"]
    extra_people = max(0, people - BASE_PEOPLE)
    total = base + extra_people * EXTRA_PERSON + (hours - b["hours"]) * b["extra_hour"]
    return {"name": b["name"], "hours": hours, "base_hours": b["hours"], "base": base, "total": total,
            "extra_hour": b["extra_hour"]}


def parse_periods(text: str) -> list[tuple[date, date]]:
    """'2026-12-24:2027-01-02,2027-05-01:2027-05-03' -> list of inclusive periods."""
    periods = []
    for part in filter(None, (p.strip() for p in text.split(","))):
        start, end = (date.fromisoformat(x) for x in part.split(":"))
        if end < start:
            raise ValueError(f"bad holiday period {part}")
        periods.append((start, end))
    return periods


def is_holiday_stay(periods: list[tuple[date, date]], d_from: date, d_to: date) -> bool:
    return any(d_from <= end and d_to > start for start, end in periods)


def is_holiday_day(periods: list[tuple[date, date]], day: date) -> bool:
    return any(start <= day <= end for start, end in periods)
