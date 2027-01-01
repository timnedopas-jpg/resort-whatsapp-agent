"""The bot: one incoming guest message -> LLM with tools -> reply.

Code (not the model) decides what is allowed: the phone always comes from the conversation,
a reserve is possible only for a unit that find_free_units returned for the same dates and people,
and in TEST_MODE nothing is written to the booking API.
"""
import base64
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import catalog, confirm, pricing
from . import whatsapp as wa
from .confirm import detect_language  # noqa: F401
from .config import Settings
from .db import Database
from .prompts import build_system_prompt
from .texts import ADMIN_TEMPLATE, MAINTENANCE
from .booking import BookingClient, BookingError

log = logging.getLogger("bot")
KYIV = ZoneInfo("Europe/Kyiv")
MAX_TOOL_ROUNDS = 12
MAX_RESERVES_PER_CHAT = 8  # same limit as in the booking API
REASONS_UK = {
    "payment": "надіслав квитанцію про оплату", "human": "хоче поговорити з адміністратором",
    "discount": "просить знижку", "cancel": "хоче скасувати бронювання або повернути кошти",
    "complaint": "скарга", "corporate": "корпоратив або захід", "bath": "хоче забронювати лазню або чан",
    "early_late": "ранній заїзд або пізній виїзд",
    "privacy": "відкликає згоду або просить видалити дані", "holiday": "святкові дати", "maintenance": "у бота технічні роботи",
    "other": "питання до адміністратора",
}
HANDOFF_REASONS = [r for r in REASONS_UK if r not in ("holiday", "maintenance")]  # these two are sent only by the code
OPEN_HOUR, CLOSE_HOUR = 9, 21  # administrators, Kyiv time

ADMIN_REPLY = {
    "uk": {"default": "Адміністратор вам зателефонує.",
           "early_late": "Ранній заїзд або пізній виїзд можливі, якщо котедж вільний, — 500 грн за годину. "
                         "Адміністратор перевірить і підтвердить 🌿",
           "payment": "Дякуємо, адміністратор перевірить оплату і підтвердить бронювання.",
           "human": "Так, звичайно. Телефон адміністратора: +38 044 000 00 01. Якщо лінія зайнята, він вам "
                    "передзвонить 🌿",
           "holiday_night": "На свята діють окремі ціни. Передаю ваш запит адміністратору: він працює з 9:00 "
                            "до 21:00 і зателефонує вам після 9:00 🌿",
           "holiday": "На свята діють окремі ціни. Передаю ваш запит адміністратору, він вам зателефонує 🌿",
           "night": "Дякуємо! Адміністратор працює з 9:00 до 21:00 і зателефонує вам після 9:00.",
           "hold": " Резерв на обрані дати вже діє."},
    "en": {"default": "The administrator will call you.",
           "early_late": "Early check-in or late check-out is possible if the cottage is free: 500 UAH per hour. "
                         "The administrator will check and confirm it 🌿",
           "payment": "Thank you, the administrator will check the payment and confirm the booking.",
           "human": "Sure. The administrator's phone: +38 044 000 00 01. If the line is busy, "
                    "they will call you back 🌿",
           "holiday_night": "Holiday dates have separate prices. I am passing your request to the administrator, who "
                            "works from 9:00 to 21:00 (Kyiv time) and will call you after 9:00 🌿",
           "holiday": "Holiday dates have separate prices. I am passing your request to the administrator, "
                      "who will call you 🌿",
           "night": "Thank you! The administrator works from 9:00 to 21:00 (Kyiv time) and will call you "
                    "after 9:00.",
           "hold": " The reserve for the chosen dates is already active."},
}
NAME_RE = re.compile(r"^[^\W\d_][^\W\d_ '’.\-]*(?:[ '’.\-]+[^\W\d_]+)*[.]?$")

FALLBACK_UK = "Вибачте, зараз технічна пауза. Адміністратор вам зателефонує."
UNSUPPORTED_UK = "Я поки розумію текст, фото і голосові. Напишіть, будь ласка, текстом."
VOICE_FAILED_UK = "Не вдалося розібрати голосове повідомлення. Напишіть, будь ласка, текстом."
PHOTO_MARK = "[Гість надіслав фото]"
PDF_MARK = "[Гість надіслав PDF-файл]"
PHOTO_FAILED_MARK = "[Гість надіслав фото або файл, але його не вдалося завантажити]"
VOICE_MARK = "[Голосове повідомлення гостя. Розпізнаний текст: «{}»]"
VOICE_FAILED_MARK = "[Гість надіслав голосове, але його не вдалося розпізнати]"
OLD_PHOTO_MARK = "[фото від гостя — описане вище в розмові]"

NOTHING_TO_ADD = "-"
NO_MORE = ("Do not repeat or rephrase it. If the guest asked nothing else, answer with a single «-» and nothing more "
           "(it is not shown to the guest).")

TOOLS = [
    {
        "name": "find_free_units",
        "description": "Free units with the exact total price for the stay. Only units where ALL `people` fit "
                       "in one unit. Dates are YYYY-MM-DD; date_to is the check-out day.",
        "input_schema": {
            "type": "object",
            "properties": {
                "date_from": {"type": "string", "description": "check-in date YYYY-MM-DD"},
                "date_to": {"type": "string", "description": "check-out date YYYY-MM-DD"},
                "people": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["date_from", "date_to", "people"],
        },
    },
    {
        "name": "ask_name",
        "description": "Sends the guest the official consent text and asks for the full name. Call it when the guest "
                       "has clearly agreed to a concrete unit, dates, number of people and price.",
        "input_schema": {
            "type": "object",
            "properties": {"location": {"type": "string", "enum": ["lake", "far_shore"]}},
            "required": ["location"],
        },
    },
    {
        "name": "create_reserve",
        "description": "Reserve ONE unit for 3 days. Only for a unit returned by find_free_units for the same "
                       "dates and people, after ask_name and the guest's full name in the next message.",
        "input_schema": {
            "type": "object",
            "properties": {
                "unit": {"type": "string", "description": "unit id from find_free_units"},
                "date_from": {"type": "string"},
                "date_to": {"type": "string"},
                "people": {"type": "integer", "minimum": 1},
                "guest_name": {"type": "string", "description": "ПІБ as the guest wrote it"},
            },
            "required": ["unit", "date_from", "date_to", "people", "guest_name"],
        },
    },
    {
        "name": "bath_price",
        "description": "Exact price of a sauna or hot tub booked separately (not the one included in a cottage). "
                       "You cannot book it: tell the price, and if the guest wants it, call handoff_to_admin 'bath'.",
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(pricing.BATHS),
                         "description": "small / large sauna and tub (hot tub): Fictional Lake; far_shore: sauna at Far Shore"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "people": {"type": "integer", "minimum": 1},
                "hours": {"type": "integer", "minimum": 1, "description": "only if the guest wants more than the base"},
            },
            "required": ["kind", "date", "people"],
        },
    },
    {
        "name": "send_photos",
        "description": "Send up to 4 photos of one cottage TYPE to the guest (type key from the catalog, "
                       "e.g. cabin, loft, sauna, family, far_house, far_sauna).",
        "input_schema": {
            "type": "object",
            "properties": {"type": {"type": "string", "description": "type key from the catalog"}},
            "required": ["type"],
        },
    },
    {
        "name": "handoff_to_admin",
        "description": "Notify an administrator to CALL the guest. Use for payment receipts, requests for a human, "
                       "discounts, cancellations, complaints, corporate events, and anything you cannot answer.",
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "enum": HANDOFF_REASONS},
                "summary": {"type": "string", "description": "1-2 sentences for the administrator, always in Ukrainian"},
            },
            "required": ["reason", "summary"],
        },
    },
]


def kyiv_now() -> datetime:
    return datetime.now(KYIV)


def kyiv_today() -> date:
    return kyiv_now().date()


def admin_is_working() -> bool:
    return OPEN_HOUR <= kyiv_now().hour < CLOSE_HOUR


def _has_number(text: str, value) -> bool:
    """True if the price is in the text, also written as 3 000 or 3,000."""
    plain = re.sub(r"(?<=\d)[\s\u00a0\u202f,.'](?=\d{3}(?!\d))", "", text)
    return re.search(rf"(?<!\d){round(float(value))}(?!\d)", plain) is not None


def mask_phone(phone: str) -> str:
    """+380441234912 -> +380 4** *** 912 (for logs)."""
    digits = phone.lstrip("+")
    if len(digits) < 7:
        return "***"
    return f"+{digits[:3]} {digits[3]}** *** {digits[-3:]}"


def _parse_date(value) -> date:
    return date.fromisoformat(str(value).strip()[:10])


def _offer_key(unit: str, d_from: date, d_to: date, people: int) -> str:
    return f"{unit}|{d_from.isoformat()}|{d_to.isoformat()}|{people}"


def block_to_dict(block) -> dict:
    if isinstance(block, dict):
        return block
    if block.type == "text":
        return {"type": "text", "text": block.text}
    if block.type == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": dict(block.input)}
    # Other blocks (e.g. "thinking" with its signature) must go back to the API unchanged.
    return block.model_dump(exclude_none=True)


def mark_cache(messages: list[dict]) -> list[dict]:
    """Prompt caching: cache_control on the last suitable block of the last message. Returns a copy for the request."""
    if not messages:
        return messages
    content = list(messages[-1]["content"])
    for i in range(len(content) - 1, -1, -1):
        b = content[i]
        # The API rejects cache_control on thinking blocks and on empty text.
        if b["type"] in ("thinking", "redacted_thinking") or (b["type"] == "text" and not b["text"].strip()):
            continue
        content[i] = {**b, "cache_control": {"type": "ephemeral"}}
        break
    return [*messages[:-1], {**messages[-1], "content": content}]


@dataclass
class Input:
    kind: str                      # text | image | voice | other
    text: str = ""                 # text, or the transcript of a voice message
    media_path: str | None = None
    media_type: str | None = None
    failed: bool = False           # voice that could not be transcribed


@dataclass
class TurnResult:
    replies: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)   # visible in the test UI: handoffs, test reserves
    photos: list[dict] = field(default_factory=list)  # [{"type", "caption", "urls"}] sent to the guest
    outgoing: list = field(default_factory=list)     # texts and photo items in the order the guest must see them
    cost_usd: float = 0.0
    tokens: int = 0
    llm_calls: int = 0
    booked: list = field(default_factory=list)       # reserves of this turn, confirmed in one message
    holiday_reported: bool = False
    has_voice: bool = False        # this turn came from a voice message -> no reserve until the guest confirms


    def say(self, text: str) -> None:
        self.replies.append(text)
        self.outgoing.append(text)


class Bot:
    def __init__(self, settings: Settings, db: Database, booking: BookingClient, llm):
        self.s = settings
        self.db = db
        self.booking = booking
        self.llm = llm  # object with .messages.create(**kwargs) (Anthropic client or a fake in tests)
        self.system_prompt = build_system_prompt(settings)
        self.holidays = pricing.parse_periods(settings.holidays)

    # ------------------------------------------------------------------ public
    def handle(self, cid: str, text: str, kind: str = "text") -> TurnResult:
        return self.handle_batch(cid, [Input(kind, text)])

    def handle_batch(self, cid: str, inputs: list[Input]) -> TurnResult:
        """One bot turn for one or several guest items that arrived together (after the debounce)."""
        conv = self.db.get_conversation(cid)
        if conv is None:
            raise ValueError("unknown conversation")
        result = TurnResult(has_voice=any(i.kind == "voice" and not i.failed for i in inputs))
        self.db.add_message(cid, "user", self._guest_blocks(inputs))

        since = self.db.get_flag("maintenance")
        if since:
            self._maintenance(cid, conv, inputs, since, result)
            return result
        if all(i.kind == "other" for i in inputs):
            self._reply(cid, UNSUPPORTED_UK, result)
            return result
        if all(i.kind == "voice" and i.failed for i in inputs):
            self._reply(cid, VOICE_FAILED_UK, result)
            return result

        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        if self.db.cost_since(today_start) >= self.s.daily_limit_usd:
            log.error("daily LLM limit reached, the bot does not answer until tomorrow")
            self._handoff(cid, "other", "Денний ліміт витрат на ШІ вичерпано, бот не відповідає.", result)
            self._reply(cid, FALLBACK_UK, result)
            return result

        lang = self._turn_language(cid, conv, inputs)
        try:
            self._run_llm(cid, conv, result, lang)
        except Exception as exc:  # LLM down after SDK retries, bad response, etc.
            log.error("llm error: %s", type(exc).__name__)
            self._send_confirmation(cid, result, lang)
            self._handoff(cid, "other", f"Технічна помилка бота ({type(exc).__name__}).", result)
            self._reply(cid, FALLBACK_UK, result)
        return result

    def _maintenance(self, cid: str, conv: dict, inputs: list[Input], since: str, result: TurnResult) -> None:
        lang = self._turn_language(cid, conv, inputs)
        has_file = any(i.kind == "image" and i.media_path for i in inputs)
        state = dict(conv.get("state") or {})
        if has_file or state.get("maintenance") != since:
            self.db.update_state(cid, {**state, "maintenance": since})
            text = " ".join(i.text for i in inputs if i.text)[:200]
            self._handoff(cid, "maintenance", f"Гість: {text or 'надіслав файл'}", result, with_media=has_file)
        self._notice(cid, MAINTENANCE["en" if lang == "en" else "uk"], result)

    def _turn_language(self, cid: str, conv: dict, inputs: list[Input]) -> str | None:
        state = dict(conv.get("state") or {})
        found = None
        for i in inputs:
            if i.kind in ("text", "image") and i.text:
                found = detect_language(i.text) or found
            elif i.kind == "voice" and not i.failed and detect_language(i.text) == "uk":
                found = "uk"
        if found and found != state.get("lang"):
            state["lang"] = found
            self.db.update_state(cid, state)
            conv["state"] = state
        if found is None and any(i.kind == "voice" for i in inputs):
            return None
        return state.get("lang")

    @staticmethod
    def _guest_blocks(inputs: list[Input]) -> list[dict]:
        blocks = []
        for i in inputs:
            if i.kind == "text":
                blocks.append({"type": "text", "text": i.text})
            elif i.kind == "image":
                mark = PHOTO_FAILED_MARK if i.failed else PDF_MARK if i.media_type == wa.PDF else PHOTO_MARK
                blocks.append({"type": "text", "text": mark + (f" {i.text}" if i.text else "")})
                if i.media_path:
                    blocks.append({"type": "image_ref", "path": i.media_path, "media_type": i.media_type})
            elif i.kind == "voice":
                blocks.append({"type": "text", "text": VOICE_FAILED_MARK if i.failed else VOICE_MARK.format(i.text)})
            else:
                blocks.append({"type": "text", "text": f"[Гість надіслав непідтримуваний тип: {i.text or i.kind}]"})
        return blocks

    @staticmethod
    def _load_image(ref: dict) -> dict:
        try:
            data = Path(ref["path"]).read_bytes()
        except OSError:
            return {"type": "text", "text": "[фото недоступне]"}
        if ref.get("media_type") == wa.PDF:
            return {"type": "document", "source": {"type": "base64", "media_type": wa.PDF,
                                                   "data": base64.b64encode(data).decode()}}
        return {"type": "image", "source": {"type": "base64", "media_type": ref.get("media_type") or "image/jpeg",
                                            "data": base64.b64encode(data).decode()}}

    # ------------------------------------------------------------------ LLM loop
    def _history(self, cid: str) -> list[dict]:
        rows = [r for r in self.db.get_messages(cid) if r["role"] in ("user", "assistant")]
        # Keep the last N rows, but start at a plain user text (never at a tool_result).
        def plain_user(r) -> bool:
            blocks = r["content"] if isinstance(r["content"], list) else [{"type": "text", "text": r["content"]}]
            return r["role"] == "user" and all(b.get("type") in ("text", "image_ref") for b in blocks)

        # Start at the first plain user text inside the window. If the window holds none (one guest message
        # followed by a long chain of tool calls), go back to the guest message that started the chain.
        start = max(0, len(rows) - self.s.history_messages)
        forward = next((i for i in range(start, len(rows)) if plain_user(rows[i])), None)
        if forward is not None:
            start = forward
        else:
            start = next((i for i in range(start, -1, -1) if plain_user(rows[i])), 0)
        rows = rows[start:]
        last_guest = max((i for i, r in enumerate(rows) if plain_user(r)), default=-1)
        out: list[dict] = []
        for i, r in enumerate(rows):
            content = r["content"] if isinstance(r["content"], list) else [{"type": "text", "text": r["content"]}]
            # Photos go to the model only in the turn they arrive; later they are a short text (cost).
            content = [(self._load_image(b) if i == last_guest else {"type": "text", "text": OLD_PHOTO_MARK})
                       if b.get("type") == "image_ref" else b for b in content]
            # A tool_use must be followed by its tool_result; after a crash it may be missing -> drop it.
            nxt = rows[i + 1] if i + 1 < len(rows) else None
            has_results = (nxt is not None and nxt["role"] == "user" and isinstance(nxt["content"], list)
                           and any(b.get("type") == "tool_result" for b in nxt["content"]))
            if r["role"] == "assistant" and not has_results:
                content = [b for b in content if b.get("type") != "tool_use"]
                if not content:
                    continue
            if out and out[-1]["role"] == r["role"]:
                out[-1]["content"].extend(content)   # API needs alternating roles
            else:
                out.append({"role": r["role"], "content": list(content)})
        return out

    def _run_llm(self, cid: str, conv: dict, result: TurnResult, lang: str | None = None) -> None:
        state = dict(conv.get("state") or {})
        system = [
            {"type": "text", "text": self.system_prompt, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": f"Today (Kyiv): {kyiv_today().isoformat()}."},
        ]
        if lang:
            name = "English" if lang == "en" else "Ukrainian"
            system.append({"type": "text", "text": f"Reply language: {name} (set by the system from the guest's "
                                                    f"latest message; always follow it)."})
        for _ in range(MAX_TOOL_ROUNDS):
            resp = self.llm.messages.create(
                model=self.s.model, max_tokens=self.s.max_tokens, system=system,
                tools=TOOLS, messages=mark_cache(self._history(cid)),
            )
            self._log_usage(cid, resp, result)
            blocks = [block_to_dict(b) for b in resp.content]
            if not any(b["type"] == "tool_use" for b in blocks):
                self._send_confirmation(cid, result, state.get("lang"))
            self.db.add_message(cid, "assistant", blocks)
            for b in blocks:
                text = b.get("text", "").strip() if b["type"] == "text" else ""
                if text and text != NOTHING_TO_ADD and not any(text in earlier for earlier in result.replies):
                    result.say(text)
            tool_uses = [b for b in blocks if b["type"] == "tool_use"]
            if not tool_uses:
                break
            tool_results = []
            for tu in tool_uses:
                output, is_error = self._run_tool(cid, conv, state, tu["name"], tu.get("input") or {}, result)
                tool_results.append({"type": "tool_result", "tool_use_id": tu["id"],
                                     "content": output, "is_error": is_error})
            self.db.update_state(cid, state)
            self.db.add_message(cid, "user", tool_results)
        else:
            raise RuntimeError("too many tool rounds")

    def _log_usage(self, cid: str, resp, result: TurnResult) -> None:
        u = resp.usage
        usage = {
            "input_tokens": getattr(u, "input_tokens", 0) or 0,
            "output_tokens": getattr(u, "output_tokens", 0) or 0,
            "cache_read_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
            "cache_write_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
        }
        cost = (usage["input_tokens"] * self.s.price_input + usage["output_tokens"] * self.s.price_output
                + usage["cache_read_tokens"] * self.s.price_cache_read
                + usage["cache_write_tokens"] * self.s.price_cache_write) / 1_000_000
        self.db.add_usage(cid, self.s.model, usage, cost)
        result.cost_usd += cost
        result.tokens += sum(usage.values())
        result.llm_calls += 1
        log.info("llm call conv=%s in=%s out=%s cache_read=%s cost=$%.6f", cid[:8], usage["input_tokens"],
                 usage["output_tokens"], usage["cache_read_tokens"], cost)

    # ------------------------------------------------------------------ tools
    def _run_tool(self, cid, conv, state, name, args, result) -> tuple[str, bool]:
        try:
            if name == "find_free_units":
                return self._tool_free_units(cid, conv, state, args, result), False
            if name == "ask_name":
                return self._tool_ask_name(cid, state, str(args.get("location")), result), False
            if name == "bath_price":
                return self._tool_bath(cid, conv, state, args, result), False
            if name == "create_reserve":
                return self._tool_reserve(cid, conv, state, args, result), False
            if name == "send_photos":
                return self._tool_photos(cid, state, str(args.get("type", "")).strip(), result), False
            if name == "handoff_to_admin":
                reason = args.get("reason") if args.get("reason") in HANDOFF_REASONS else "other"
                if result.holiday_reported:
                    return "ok: the administrator already has this request. " + NO_MORE, False
                self._handoff(cid, reason, str(args.get("summary", ""))[:500], result)
                self._notice(cid, self._admin_reply(state, reason), result)
                return "ok: administrator notified and the guest is already told who will call and when. " + NO_MORE, False
            return f"error: unknown tool {name}", True
        except BookingError as e:
            if e.code in ("network", "no_prices", "db_error", "bad_wa_id", "phone_mismatch", "bad_phone"):
                log.error("booking API returned an error: %s", e.code)
            return f"error {e.code}: {e.message}", True
        except (ValueError, TypeError) as e:
            return f"error bad_input: {e}", True

    @staticmethod
    def _admin_reply(state: dict, reason: str) -> str:
        t = ADMIN_REPLY["en" if state.get("lang") == "en" else "uk"]
        if admin_is_working():
            return t.get(reason, t["default"])
        if reason == "holiday":
            return t["holiday_night"]
        prefix = t["early_late"] + "\n" if reason == "early_late" else ""
        return prefix + t["night"] + (t["hold"] if state.get("hold_until", "") >= kyiv_today().isoformat() else "")

    def _notice(self, cid: str, text: str, result: TurnResult) -> None:
        """Fixed text sent by the code: the model must not retype it."""
        if not any(text in earlier for earlier in result.replies):
            self.db.add_message(cid, "notice", text)
            result.say(text)

    def _holiday(self, cid: str, state: dict, what: str, result: TurnResult) -> str:
        reported = state.setdefault("holiday_reported", [])
        if what not in reported:
            reported.append(what)
            self._handoff(cid, "holiday", what, result)
        if not result.holiday_reported:
            self._notice(cid, self._admin_reply(state, "holiday"), result)
        result.holiday_reported = True
        return ("holiday dates: no price and no reserve through the bot. The administrator is notified and the guest is "
                "already told so. Do not call handoff_to_admin. " + NO_MORE)

    def _tool_bath(self, cid: str, conv: dict, state: dict, args: dict, result: TurnResult) -> str:
        kind, day, people = str(args["kind"]), _parse_date(args["date"]), int(args["people"])
        if kind not in pricing.BATHS or people < 1:
            raise ValueError("unknown kind or number of people")
        if day < kyiv_today():
            raise ValueError("the date is in the past")
        if pricing.is_holiday_day(self.holidays, day):
            return self._holiday(cid, state, f"{pricing.BATHS[kind]['name']}, {day:%d.%m.%Y}, гостей: {people}", result)
        p = pricing.bath(kind, day, people, int(args["hours"]) if args.get("hours") else None)
        return (f"{p['name']}, {day}, {p['hours']} hours, {people} people: total {p['total']} UAH "
                f"(base {p['base']} UAH for {p['base_hours']} hours and up to {pricing.BASE_PEOPLE} people; extra person "
                f"{pricing.EXTRA_PERSON} UAH, extra hour {p['extra_hour']} UAH). Booking only by the administrator.")

    def _tool_free_units(self, cid: str, conv: dict, state: dict, args: dict, result: TurnResult) -> str:
        d_from, d_to = _parse_date(args["date_from"]), _parse_date(args["date_to"])
        people = int(args["people"])
        if pricing.is_holiday_stay(self.holidays, d_from, d_to):
            return self._holiday(cid, state, f"Проживання {d_from:%d.%m.%Y}–{d_to:%d.%m.%Y}, гостей: {people}", result)
        units = self.booking.free_units(d_from, d_to, people)
        offers = state.setdefault("offers", {})
        for u in units:
            offers[_offer_key(u["unit"], d_from, d_to, people)] = {
                "name": u.get("name"), "price": u.get("price"), "location": u.get("location"), "cap": u.get("cap")}
        if not units:
            return "[] (no single unit fits; try splitting the group or other dates)"
        lines = []
        for u in units:
            t = catalog.type_of_unit(u["unit"])
            type_txt = f"type={t['type']} ({t['name_ua']})" if t else "type=unknown"
            number = u["unit"][1:] if u["unit"].startswith("c") else "-"  # Far Shore codes are not cottage numbers
            lines.append(f"unit={u['unit']} | {type_txt} | number={number} | cap={u.get('cap')} | "
                         f"location={u.get('location')} | total_price_uah={u.get('price')}")
        return "\n".join(lines)

    def _tool_reserve(self, cid, conv, state, args, result) -> str:
        unit = str(args["unit"]).strip()
        d_from, d_to = _parse_date(args["date_from"]), _parse_date(args["date_to"])
        people = int(args["people"])
        name = " ".join(str(args["guest_name"]).split())
        if pricing.is_holiday_stay(self.holidays, d_from, d_to):
            return self._holiday(cid, state, f"Проживання {d_from:%d.%m.%Y}–{d_to:%d.%m.%Y}, гостей: {people}", result)
        location = confirm.location_of(unit)
        key = _offer_key(unit, d_from, d_to, people)
        offer = state.get("offers", {}).get(key)
        if offer is None:
            raise BookingError("not_offered", "first find this unit with find_free_units for the same dates "
                                               "and number of people")
        if len(name) > 60 or sum(ch.isalpha() for ch in name) < 2 or not NAME_RE.match(name):
            raise BookingError("bad_name", "ask for the full name in letters")
        if result.has_voice:
            raise BookingError("voice_not_confirmed", "first ask the guest to confirm what you understood "
                                                       "from the voice message; reserve after they confirm")
        shown = self._shown_before_last_guest_message(cid)
        if not any(confirm.consent(self.s, location, lang) in shown for lang in ("uk", "en")):
            raise BookingError("consent_not_sent", f"call ask_name(location={location}) first; the guest must send the "
                                                    f"full name after that text")
        if not _has_number(shown, offer["price"]):
            raise BookingError("price_not_shown", f"first show the guest this unit, dates, people and its price "
                                                   f"{offer['price']} UAH, wait for a clear yes, then reserve")
        if location == "far_shore" and not re.search(r"окрем\w+ локац|separate location", shown, re.I):
            raise BookingError("location_warning", "first warn the guest that Дальній Берег is a separate location "
                                                    "and wait for a yes, then reserve")
        reserved = state.setdefault("reserved", [])
        if key in reserved:
            raise BookingError("already_reserved", "this reserve already exists in this chat")
        if len(reserved) >= MAX_RESERVES_PER_CHAT:
            raise BookingError("too_many", f"this number already has {MAX_RESERVES_PER_CHAT} active reserves")

        phone = conv["phone"]  # from the conversation, never from the model
        if not phone:
            raise BookingError("hidden_phone", "WhatsApp hides this guest's number, a reserve is impossible. Ask the guest "
                                                "to write a phone number for the call, then handoff_to_admin 'other' with it")
        if self.s.test_mode:
            ext_id = "TEST-" + uuid.uuid4().hex[:8]
            hold_until = kyiv_today() + timedelta(days=3)
            price = offer["price"]
            result.notes.append(f"🧪 ТЕСТ: резерв {unit} {d_from}–{d_to} на «{name}» НЕ записано в базу.")
        else:
            res = self.booking.create_reserve(unit, d_from, d_to, people, name, phone)
            ext_id, hold_until = res["id"], res["hold_until"]
            price = res.get("price")
        reserved.append(key)
        self.db.add_reserve(cid, ext_id, unit, d_from, d_to, people, name, price, self.s.test_mode,
                            date.fromisoformat(str(hold_until)[:10]))
        self.db.set_checkout(cid, d_to)
        total = price if price is not None else offer["price"]
        state["hold_until"] = max(str(hold_until), state.get("hold_until", ""))
        result.booked.append(confirm.Booked(unit, d_from, d_to, people, total))
        return (f"ok: reserve id={ext_id}, unit={unit}, hold_until={hold_until}, total_price_uah={total}, "
                f"location={location}. The booking confirmation (prepayment, payment details, rules, tourist tax, "
                f"shelter) and the request for the receipt are already sent to the guest by the system. "
                + NO_MORE)

    def _send_confirmation(self, cid: str, result: TurnResult, lang: str | None) -> None:
        if not result.booked:
            return
        booked, result.booked = result.booked, []
        details = {"lake": self.s.payment_details, "far_shore": self.s.payment_details_far_shore}
        for text in confirm.build(lang or "uk", booked, details, self.s.tourist_tax):
            self._notice(cid, text, result)

    def _shown_before_last_guest_message(self, cid: str) -> str:
        texts, pending = [], []
        for r in self.db.get_messages(cid):
            if r["role"] == "notice":
                pending.append(r["content"])
            elif r["role"] == "assistant":
                pending += [b.get("text", "") for b in r["content"] if b.get("type") == "text"]
            elif r["role"] == "user" and not any(b.get("type") == "tool_result" for b in r["content"]):
                texts, pending = texts + pending, []
        return "\n".join(texts)

    def _tool_photos(self, cid: str, state: dict, type_key: str, result: TurnResult) -> str:
        t = catalog.types().get(type_key)
        if t is None:
            raise BookingError("unknown_type", "use a type key from the catalog")
        urls = catalog.photos(type_key)
        item = {"type": type_key, "caption": t["name_en" if state.get("lang") == "en" else "name_ua"], "urls": urls}
        result.photos.append(item)
        result.outgoing.append(item)
        self.db.add_message(cid, "media", item)
        return f"ok: {len(urls)} photos of {t['name_ua']} sent to the guest"

    def _tool_ask_name(self, cid: str, state: dict, location: str, result: TurnResult) -> str:
        if location not in ("lake", "far_shore"):
            raise ValueError("location must be lake or far_shore")
        lang = "en" if state.get("lang") == "en" else "uk"
        self._notice(cid, confirm.consent(self.s, location, lang) + "\n\n" + confirm.ASK_NAME[lang], result)
        return "ok: the consent text and the request for the full name are sent. Wait for the guest's answer. " + NO_MORE

    # ------------------------------------------------------------------ helpers
    def _handoff(self, cid: str, reason: str, summary: str, result: TurnResult,
                 with_media: bool = False) -> None:
        media = self.db.media_paths(cid, "image")[-3:] if reason == "payment" or with_media else []
        self.db.add_handoff(cid, reason, summary, media)
        conv = self.db.get_conversation(cid)
        fields = self._admin_fields(conv, reason, summary)
        note = ("🔔 Потрібно зателефонувати гостю\n"
                "Гість: {}\nТелефон: {}\nПричина: {}\nБронювання: {}\nПереписка: {}").format(*fields)
        if conv["channel"] == "whatsapp":
            suffix = ("_pdf" if media[-1].endswith(".pdf") else "_photo") if media else ""
            self.db.enqueue(cid, wa.recipient(self.s.admin_phone, ""),
                            [wa.template_message(ADMIN_TEMPLATE + suffix, "uk", fields)], to_admin=True,
                            media_path=media[-1] if media else None)
        if media:
            note += f"\n📎 Фото від гостя: {len(media)}"
        result.notes.append(note)
        self.db.add_message(cid, "system_note", note)
        log.info("handoff conv=%s reason=%s", cid[:8], reason)

    def _admin_fields(self, conv: dict, reason: str, summary: str) -> list[str]:
        cid = str(conv["id"])
        reserves = self.db.reserves(cid)
        names = {"lake": "Вигадане Озеро", "far_shore": "Дальній Берег"}
        lines = []
        for r in reserves:
            t = catalog.type_of_unit(r["unit"])
            lines.append(f"{names[confirm.location_of(r['unit'])]}, {t['name_ua'] if t else r['unit']} ({r['unit']}), "
                         f"{r['date_from']:%d.%m.%y}–{r['date_to']:%d.%m.%y}, резерв {r['external_id']}")
        if reserves:
            name = reserves[-1]["guest_name"]
        else:
            name = f"{conv['guest_name']} (ім'я з WhatsApp)" if conv["guest_name"] else "ПІБ ще не вказано"
        return [name, conv["phone"] or "прихований у WhatsApp, див. переписку",
                f"{REASONS_UK[reason]}. {summary}"[:400], "; ".join(lines)[:350] or "немає",
                f"{self.s.public_url}/c/{cid}"]

    def _reply(self, cid: str, text: str, result: TurnResult) -> None:
        self.db.add_message(cid, "assistant", [{"type": "text", "text": text}])
        result.say(text)
