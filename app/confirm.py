"""Texts sent to the guest by code: the booking confirmation with payment details for the right location."""
import math
import re
from dataclasses import dataclass
from datetime import date

from app import catalog

CYRILLIC = re.compile(r"[А-Яа-яЁёІіЇїЄєҐґ]")
LETTER = re.compile(r"[^\W\d_]")

UK = """Дякуємо! Резерв на {dates} створено. Бронювання підтвердить адміністратор після передплати 50%: {prepay} грн із {total} грн.

Ваш резерв:
{units}

Реквізити:
{details}
Призначення платежу: Проживання {dates}

Правила:
• Заїзд з 15:00, виїзд до 11:00.
• Скасування пізніше ніж за 10 днів до заїзду — передплата не повертається.
• З тваринами не можна.
• Туристичний збір {tax} грн за добу з особи від 18 років сплачується на місці.
• На території немає укриття.

«Вигадане Озеро»"""

EN = """Thank you! Your reserve for {dates} is created. The administrator confirms the booking after a 50% prepayment: {prepay} UAH of {total} UAH.

Your reserve:
{units}

Payment details:
{details}
Payment reference: Проживання {dates}

Rules:
• Check-in from 15:00, check-out until 11:00.
• Cancellation later than 10 days before arrival: the prepayment is not refunded.
• No pets.
• Tourist tax: {tax} UAH per person per night from 18 years old, paid on site.
• There is no shelter on the territory.

«Fictional Lake»"""

FAR_SHORE_UK = """Дякуємо! Резерв на {dates} створено. Бронювання підтвердить адміністратор після передплати 50%: {prepay} грн із {total} грн.

Ваш резерв:
{units}
📍 Дальній Берег — окрема локація: вул. Прикладна, 2, с. Дальнє.

Реквізити:
{details}
Призначення платежу: Проживання {dates}

Правила:
• Заїзд з 15:00, виїзд до 11:00.
• Застава 2000 грн готівкою при заселенні.
• Скасування пізніше ніж за 10 днів до заїзду — передплата не повертається.
• З тваринами не можна.
• Туристичний збір {tax} грн за добу з особи від 18 років сплачується на місці.
• На території є укриття.

«Дальній Берег»"""

FAR_SHORE_EN = """Thank you! Your reserve for {dates} is created. The administrator confirms the booking after a 50% prepayment: {prepay} UAH of {total} UAH.

Your reserve:
{units}
📍 Far Shore is a separate location: 2 Prykladna St., Dalnie village.

Payment details:
{details}
Payment reference: Проживання {dates}

Rules:
• Check-in from 15:00, check-out until 11:00.
• Deposit: 2000 UAH in cash at check-in.
• Cancellation later than 10 days before arrival: the prepayment is not refunded.
• No pets.
• Tourist tax: {tax} UAH per person per night from 18 years old, paid on site.
• There is a shelter on the territory.

«Far Shore»"""

TEMPLATES = {("lake", "uk"): UK, ("lake", "en"): EN,
             ("far_shore", "uk"): FAR_SHORE_UK, ("far_shore", "en"): FAR_SHORE_EN}

RECEIPT = {"uk": "Коли оплатите, надішліть сюди фото квитанції, будь ласка.",
           "en": "When you have paid, please send a photo of the receipt here."}
NO_DETAILS = {"uk": "Реквізити для оплати надішле адміністратор.",
              "en": "The administrator will send you the payment details."}


ASK_NAME = {"uk": "Якщо все правильно, напишіть ваше прізвище, ім'я та по батькові.",
            "en": "If everything is right, please send your full name."}


def consent(s, location: str, lang: str) -> str:
    text = s.consent_text_en if lang == "en" else s.consent_text
    if location == "far_shore":
        text = (text.replace("комплексом «Вигадане Озеро»", "комплексом «Дальній Берег»")
                .replace("«Fictional Lake» complex", "«Far Shore» complex"))
    return text


def detect_language(text: str) -> str | None:
    if CYRILLIC.search(text or ""):
        return "uk"
    if LETTER.search(text or ""):
        return "en"
    return None


@dataclass(frozen=True)
class Booked:
    unit: str
    d_from: date
    d_to: date
    people: int
    total: float


def location_of(unit: str) -> str:
    """Decides whose bank account the guest sees, so an unknown code is an error, not a default."""
    if re.fullmatch(r"c\d+", unit):
        return "lake"
    if unit in ("f2", "f1"):
        return "far_shore"
    raise ValueError(f"unknown location of unit {unit}")


def _people(n: int, lang: str) -> str:
    if lang == "en":
        return f"{n} guest" + ("" if n == 1 else "s")
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} персону"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} персони"
    return f"{n} персон"


def _unit_line(b: Booked, lang: str, with_number: bool) -> str:
    t = catalog.type_of_unit(b.unit)
    if t is None:
        name = b.unit
    else:
        name = t["name_en"] if lang == "en" else re.sub(r"\s*\(.*\)$", "", t["name_ua"])
    number = f" № {b.unit[1:]}" if with_number and b.unit.startswith("c") else ""
    return f"{name}{number} {'for' if lang == 'en' else 'на'} {_people(b.people, lang)}"


def build(lang: str, booked: list[Booked], details: dict[str, str], tax: str) -> list[str]:
    """One message per location and dates, with one total, then the request for the receipt."""
    lang = "en" if lang == "en" else "uk"
    groups: dict[tuple, list[Booked]] = {}
    for b in booked:
        groups.setdefault((location_of(b.unit), b.d_from, b.d_to), []).append(b)
    texts = []
    for (location, d_from, d_to), items in groups.items():
        total = math.ceil(sum(float(b.total) for b in items))
        texts.append(TEMPLATES[location, lang].format(
            dates=f"{d_from:%d.%m.%y} - {d_to:%d.%m.%y}", total=total, prepay=math.ceil(total / 2),
            units="\n".join(_unit_line(b, lang, len(items) > 1) for b in items),
            details=details.get(location, "").strip() or NO_DETAILS[lang],
            tax=tax.replace(",", ".") if lang == "en" else tax))
    return texts + [RECEIPT[lang]]
