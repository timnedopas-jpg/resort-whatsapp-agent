"""Checks inside the app once a minute: spending, 5xx, waiting time, unsent notifications, the daily summary."""
import logging
import time as clock_time
from collections import Counter
from datetime import datetime, time, timedelta, timezone

from .agent import KYIV, REASONS_UK, kyiv_now
from .config import Settings
from .db import Database
from .telegram import Telegram

log = logging.getLogger("monitor")
SUMMARY_HOUR = 21
SPEND_WARNING = 0.8
UNSENT_MINUTES = 10


ERROR_WINDOW_SECONDS = 5 * 60
P95_WINDOW_MINUTES = 60
P95_MIN_ANSWERS = 5


class ErrorCounter:
    """5xx answers of the app. Kept in memory first: the database itself may be the reason for the errors."""
    def __init__(self, clock=clock_time.monotonic):
        self.clock = clock
        self.window: list[tuple[float, str]] = []
        self.unsaved: list[tuple] = []

    def add(self, status: int, path: str) -> None:
        self.window = [w for w in self.window if self.clock() - w[0] <= ERROR_WINDOW_SECONDS] + [(self.clock(), path)]
        self.unsaved = self.unsaved[-999:] + [(datetime.now(timezone.utc), status, path)]

    def recent(self, seconds: float) -> int:
        return len(self.paths(seconds))

    def paths(self, seconds: float) -> list[str]:
        return [path for at, path in self.window if self.clock() - at <= seconds]


class Monitor:
    def __init__(self, settings: Settings, db: Database, telegram: Telegram, errors: ErrorCounter | None = None):
        self.errors = errors or ErrorCounter()
        self.s = settings
        self.db = db
        self.telegram = telegram

    def tick(self) -> None:
        paths = self.errors.paths(ERROR_WINDOW_SECONDS)
        if len(paths) >= self.s.alert_5xx:
            log.error("5xx errors in 5 minutes: %s (%s)", len(paths),
                      ", ".join(f"{p}: {n}" for p, n in Counter(paths).most_common(3)))
        rows = list(self.errors.unsaved)
        if rows:
            self.db.save_http_errors(rows)
            self.errors.unsaved = self.errors.unsaved[len(rows):]
        answers, p95 = self.db.wait_p95(P95_WINDOW_MINUTES)
        if answers >= P95_MIN_ANSWERS and p95 > self.s.alert_p95_seconds:
            log.error("guests wait too long: P95 in the last hour %.0f s (answers: %s)", p95, answers)
        now = kyiv_now()
        today = now.date().isoformat()
        spent = self.db.cost_since(datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0))
        if spent >= self.s.daily_limit_usd * SPEND_WARNING and self.db.get_flag("spend_warning") != today:
            self.db.set_flag("spend_warning", today)
            log.error("LLM spending today $%.2f of $%.2f", spent, self.s.daily_limit_usd)
        unsent = self.db.unsent_admin_notifications(UNSENT_MINUTES)
        if unsent:
            log.error("admin notifications not delivered: %s (older than %s min)", unsent, UNSENT_MINUTES)
        if now.hour >= SUMMARY_HOUR and self.db.get_flag("summary") != today:
            if self.telegram.send(self.summary(now)):
                self.db.set_flag("summary", today)

    def summary(self, now: datetime) -> str:
        start = datetime.combine(now.date(), time(0), tzinfo=KYIV)
        d = self.db.day_stats(start, start + timedelta(days=1))
        reasons = ", ".join(f"{REASONS_UK.get(r['reason'], r['reason'])}: {r['n']}" for r in d["handoffs"]) or "none"
        wait = "median {:.0f} s, P95 {:.0f} s".format(*d["wait"]) if d["wait"] else "no data"
        tokens = "median {}, P95 {}".format(*(f"{t:,.0f}".replace(",", " ") for t in d["tokens"])) \
            if d["tokens"] else "no data"
        return (f"📊 Bot «Fictional Lake», {now:%d.%m}\n"
                f"Guests in WhatsApp: {d['whatsapp']}, on the test website: {d['web']}\n"
                f"Guest messages: {d['messages']}\n"
                f"Reserves: {d['reserves']} (test: {d['test_reserves']})\n"
                f"Passed to the administrator: {reasons}\n"
                f"Messages not sent: {d['failed']}\n"
                f"Answer time: {wait}\n"
                f"Tokens per answer: {tokens}\n"
                f"5xx errors: {d['errors']}\n"
                f"LLM spending: ${d['cost']:.3f}")
