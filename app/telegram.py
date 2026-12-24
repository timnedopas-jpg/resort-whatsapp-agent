"""Alerts for the owner of the bot in Telegram. Off if TELEGRAM_* is empty. No guest data in the texts."""
import logging
import queue
import threading
import time

import httpx

log = logging.getLogger("telegram")
REPEAT_SECONDS = 30 * 60


class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id

    def send(self, text: str) -> bool:
        if not self.token or not self.chat_id:
            return False
        for attempt in range(3):
            try:
                r = httpx.post(f"https://api.telegram.org/bot{self.token}/sendMessage", timeout=10,
                               json={"chat_id": self.chat_id, "text": text[:3500]})
                if r.status_code == 200:
                    return True
                reason = str(r.status_code)
            except httpx.HTTPError as exc:
                reason = type(exc).__name__
            time.sleep(attempt)
        log.warning("telegram alert not sent: %s", reason)
        return False


class AlertHandler(logging.Handler):
    """Sends every ERROR to Telegram in the background, the same kind of error at most once in 30 minutes."""
    def __init__(self, telegram: Telegram, clock=time.monotonic):
        super().__init__(logging.ERROR)
        self.telegram = telegram
        self.clock = clock
        self.last: dict[tuple, float] = {}
        self.queue: queue.Queue = queue.Queue(maxsize=100)
        threading.Thread(target=self._run, daemon=True).start()

    def emit(self, record: logging.LogRecord) -> None:
        key = (record.name, str(record.msg))
        now = self.clock()
        if key in self.last and now - self.last[key] < REPEAT_SECONDS:
            return
        self.last[key] = now
        try:
            self.queue.put_nowait(f"🔴 Bot «Fictional Lake»\n{record.name}: {record.getMessage()[:500]}")
        except queue.Full:
            pass

    def _run(self) -> None:
        while True:
            self.telegram.send(self.queue.get())
            self.queue.task_done()


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs full URLs, the Telegram URL contains the token
