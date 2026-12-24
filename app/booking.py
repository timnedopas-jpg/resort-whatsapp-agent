"""Client for the resort's booking API. The bot can only search free units and create a reserve."""
import time
from dataclasses import dataclass
from datetime import date

import httpx


@dataclass
class BookingError(Exception):
    code: str      # e.g. "past_date", "no_prices", "dates_busy", "network"
    message: str   # human text from the booking API

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def parse_db_error(text: str) -> BookingError:
    """Errors come as JSON {"message": "code: text"}."""
    if ":" in text:
        code, msg = text.split(":", 1)
        code = code.strip()
        if code and " " not in code:
            return BookingError(code, msg.strip())
    return BookingError("db_error", text.strip())


class BookingClient:
    def __init__(self, url: str, key: str, timeout: float = 10.0, retries: int = 2):
        self.url = url
        self.key = key
        self.timeout = timeout
        self.retries = retries

    def _rpc(self, fn: str, payload: dict, retry: bool):
        headers = {"apikey": self.key, "Content-Type": "application/json"}
        attempts = self.retries + 1 if retry else 1
        last_exc: Exception | None = None
        for i in range(attempts):
            try:
                r = httpx.post(f"{self.url}/rpc/{fn}", json=payload, headers=headers, timeout=self.timeout)
            except httpx.HTTPError as exc:
                last_exc = exc
                time.sleep(0.5 * (2 ** i))
                continue
            if r.status_code >= 500 and retry and i < attempts - 1:
                time.sleep(0.5 * (2 ** i))
                continue
            if r.status_code >= 400:
                try:
                    msg = r.json().get("message", r.text)
                except ValueError:
                    msg = r.text
                raise parse_db_error(msg)
            return r.json()
        raise BookingError("network", f"booking API is unavailable: {type(last_exc).__name__}")

    def free_units(self, date_from: date, date_to: date, people: int) -> list[dict]:
        # Read-only function, safe to retry.
        return self._rpc("free_units",
                         {"p_from": date_from.isoformat(), "p_to": date_to.isoformat(), "p_people": people},
                         retry=True)

    def create_reserve(self, unit: str, date_from: date, date_to: date, people: int,
                       guest: str, phone: str) -> dict:
        # Writes to the DB: never retried automatically (a retry could create a second reserve).
        wa_id = phone.lstrip("+")
        return self._rpc("create_reserve",
                         {"p_unit": unit, "p_from": date_from.isoformat(), "p_to": date_to.isoformat(),
                          "p_people": people, "p_guest": guest, "p_phone": phone, "p_wa_id": wa_id},
                         retry=False)
