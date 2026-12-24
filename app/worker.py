"""Debounce worker: waits until the guest is quiet for N seconds, then runs one bot turn for everything."""
import logging
import shutil
import time
import uuid
from datetime import date, datetime
from pathlib import Path

from . import whatsapp as wa
from .agent import Bot, Input
from .db import Database

log = logging.getLogger("worker")
EXTENSIONS = wa.IMAGE_TYPES | {wa.PDF: "pdf", "audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a",
                               "audio/amr": "amr", "audio/aac": "aac"}


class Worker:
    def __init__(self, db: Database, bot: Bot, stt, debounce_seconds: float, media_dir, whatsapp=None,
                 alert_tokens: int = 60_000):
        self.alert_tokens = alert_tokens
        self.whatsapp = whatsapp
        self.db = db
        self.bot = bot
        self.stt = stt
        self.debounce_seconds = debounce_seconds
        self.media_dir = Path(media_dir) if media_dir else None
        self.in_flight: set[str] = set()

    def run_due(self, now: datetime | None = None) -> list[str]:
        done = []
        for cid in self.db.due_conversations(self.debounce_seconds, now=now):
            if cid in self.in_flight:
                continue
            self.in_flight.add(cid)
            try:
                self.process(cid)
                done.append(cid)
            except Exception as exc:
                log.error("turn failed conv=%s: %s", cid[:8], type(exc).__name__)
            finally:
                self.in_flight.discard(cid)
        return done

    def process(self, cid: str) -> None:
        rows = self.db.take_inbox(cid)
        if not rows:
            return
        inputs = []
        for r in sorted(rows, key=lambda x: x["id"]):
            if r["media_id"] and not r["media_path"]:
                r["media_path"] = self._download(cid, r)
                if r["media_path"] is None:
                    inputs.append(Input(r["kind"], r["text"], failed=True))
                    continue
            if r["kind"] == "voice":
                try:
                    inputs.append(Input("voice", self.stt.transcribe(r["media_path"], r["media_type"]),
                                        r["media_path"], r["media_type"]))
                except Exception as exc:
                    log.warning("voice transcription failed conv=%s: %s", cid[:8], type(exc).__name__)
                    inputs.append(Input("voice", media_path=r["media_path"], media_type=r["media_type"], failed=True))
            else:
                inputs.append(Input(r["kind"], r["text"], r["media_path"], r["media_type"]))
        result = self.bot.handle_batch(cid, inputs)
        self.db.add_turn(max(r["created_at"] for r in rows), result.tokens, result.llm_calls, result.cost_usd)
        if result.tokens > self.alert_tokens:
            log.error("expensive answer: %s tokens, model calls: %s, $%.4f, chat %s", result.tokens, result.llm_calls,
                      result.cost_usd, cid[:8])
        conv = self.db.get_conversation(cid)
        if conv["channel"] == "whatsapp":
            self.db.enqueue(cid, wa.recipient(conv["phone"], conv["wa_user_id"]), self._messages(result.outgoing))

    def _messages(self, outgoing: list) -> list[dict]:
        out = []
        for item in outgoing:
            if isinstance(item, str):
                out.append(wa.text_message(item))
            else:
                out += [wa.image_message(self.bot.s.public_url + url, item["caption"] if n == 0 else "")
                        for n, url in enumerate(item["urls"])]
        return out

    def _download(self, cid: str, row: dict) -> str | None:
        for attempt in range(3):
            try:
                data = self.whatsapp.download(row["media_id"])
                break
            except wa.SendError as exc:
                log.warning("media download failed conv=%s attempt=%s: %s", cid[:8], attempt + 1, exc)
                if not exc.retry:
                    return None
                time.sleep(2 ** attempt)
        else:
            return None
        ext = EXTENSIONS.get(row["media_type"], "bin")
        folder = self.media_dir / cid
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{uuid.uuid4().hex}.{ext}"
        path.write_bytes(data)
        self.db.set_media_path(row["id"], str(path))
        return str(path)

    def purge(self, today: date, days: int) -> int:
        deleted = self.db.purge_old(today, days)
        for cid in deleted:
            if self.media_dir:
                shutil.rmtree(self.media_dir / cid, ignore_errors=True)
        return len(deleted)
