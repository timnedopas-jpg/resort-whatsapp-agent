"""Durable queue of outgoing WhatsApp messages: saved in Postgres first, then sent with retries."""
import logging
from datetime import date, timedelta

from . import whatsapp as wa
from .agent import CLOSE_HOUR, kyiv_now
from .db import Database
from .texts import ADMIN_TEMPLATE

log = logging.getLogger("outbox")
RETRY_SECONDS = [10, 30, 120, 600, 1800, 3600, 7200]
REMINDER_FROM_HOUR = 10
REMINDER_TEMPLATE = "guest_payment_reminder"
REMINDER_TEXT = {
    "uk": "Нагадування: ваш резерв на {} чекає на передплату до {}. Надішліть, будь ласка, квитанцію в цей чат 🌿",
    "en": "Reminder: your reserve for {} waits for the prepayment until {}. Please send the receipt in this chat 🌿",
}


class Outbox:
    def __init__(self, db: Database, client: wa.WhatsAppClient):
        self.db = db
        self.client = client

    def flush(self) -> int:
        sent = 0
        for row in self.db.outbox_due():
            try:
                message = row["message"]
                if row["media_path"]:
                    kind = "document" if row["media_path"].endswith(".pdf") else "image"
                    message = wa.with_header(message, kind, self.client.upload(row["media_path"]))
                wamid = self.client.send(row["recipient"], message)
            except (wa.SendError, OSError) as exc:
                transient = getattr(exc, "retry", False)
                retry = transient or row["to_admin"]
                if row["to_admin"] and row["media_path"] and not transient:
                    self.db.outbox_drop_attachment(row["id"], ADMIN_TEMPLATE)
                self._failed(row, str(exc), retry)
                continue
            self.db.outbox_sent(row["id"], wamid)
            sent += 1
        return sent

    def delivery_failed(self, wamid: str, error: str) -> None:
        row = self.db.outbox_by_wamid(wamid)
        if row:
            self._failed(row, error, row["to_admin"])

    def _failed(self, row: dict, error: str, retry: bool) -> None:
        attempt = row["attempts"]
        delay = RETRY_SECONDS[attempt] if retry and attempt < len(RETRY_SECONDS) else None
        self.db.outbox_failed(row["id"], error, delay)
        if delay is None:
            log.error("message not sent, no attempts left: id=%s to_admin=%s %s", row["id"], row["to_admin"], error)
        else:
            log.warning("send failed id=%s to_admin=%s attempt=%s retry in %ss: %s", row["id"], row["to_admin"],
                        attempt + 1, delay, error)

    def remind_unpaid(self) -> int:
        """Once, a day before the reserve ends, if the guest has not sent a receipt."""
        now = kyiv_now()
        if not REMINDER_FROM_HOUR <= now.hour < CLOSE_HOUR:
            return 0
        groups: dict[tuple, list[int]] = {}
        for r in self.db.reserves_to_remind(now.date(), now.date() + timedelta(days=1)):
            key = (str(r["conversation_id"]), r["date_from"], r["date_to"], r["hold_until"])
            groups.setdefault(key, []).append(r["id"])
        for (cid, d_from, d_to, hold), ids in groups.items():
            conv = self.db.get_conversation(cid)
            lang = "en" if (conv["state"] or {}).get("lang") == "en" else "uk"
            params = [f"{_d(d_from)}–{_d(d_to)}", _d(hold)]
            self.db.save_reminder(cid, ids, REMINDER_TEXT[lang].format(*params),
                                  wa.recipient(conv["phone"], conv["wa_user_id"]),
                                  wa.template_message(REMINDER_TEMPLATE, lang, params))
        return len(groups)


def _d(value: date) -> str:
    return f"{value:%d.%m.%y}"

