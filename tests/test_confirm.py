from app.agent import detect_language
from app.prompts import build_system_prompt
from tests.conftest import FakeLLM, FakeBooking, consented, make_settings, response, text_block
from tests.test_bot import find, reserve

DETAILS = "Приват Банк\nUA000000000000000000000000000\nЕДРПОУ 1\nІванов І. І."


def system_text(call) -> str:
    return " ".join(b["text"] for b in call["system"])


def test_detect_language():
    assert detect_language("hello") == "en"
    assert detect_language("Dzień dobry, czy macie wolne domki?") == "en"
    assert detect_language("Привіт, є вільні котеджі?") == "uk"
    assert detect_language("Здравствуйте") == "uk"
    assert detect_language("ok, Привіт") == "uk"
    assert detect_language("25.12 👍") is None
    assert detect_language("") is None


def test_english_greeting_gets_english_language_hint(db, make_bot):
    llm = FakeLLM([response(text_block("Hi!"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "hello")
    assert "Reply language: English" in system_text(llm.calls[-1])


def test_ukrainian_or_russian_gets_ukrainian_hint(db, make_bot):
    llm = FakeLLM([response(text_block("Вітаю")), response(text_block("Вітаю"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "Здравствуйте, есть домик?")
    assert "Reply language: Ukrainian" in system_text(llm.calls[-1])


def test_digits_only_keep_previous_language(db, make_bot):
    llm = FakeLLM([response(text_block("Hi")), response(text_block("Ok"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "hello")
    bot.handle(cid, "2")
    assert "Reply language: English" in system_text(llm.calls[-1])


def test_confirmation_ukrainian_sent_by_code_after_reserve(db, make_bot):
    llm = FakeLLM([response(find()), response(reserve()), response(text_block("Чи можу ще чимось допомогти?"))])
    bot = make_bot(llm, FakeBooking(), payment_details=DETAILS)
    cid = consented(db)
    result = bot.handle(cid, "Бронюю, Шевченко Тарас Григорович")
    confirm = next(r for r in result.replies if "Ваш резерв" in r)
    assert confirm.startswith("Дякуємо! Резерв на 10.01.27 - 12.01.27 створено.")
    assert "1500 грн із 3000 грн" in confirm
    assert "на 2 персони" in confirm
    assert "тваринами" in confirm and "10 днів" in confirm and "15:00" in confirm and "11:00" in confirm
    assert DETAILS in confirm and "30,00" in confirm and "укриття" in confirm
    assert any("квитанції" in r for r in result.replies)
    assert "already sent" in llm.calls[-1]["messages"][-1]["content"][-1]["content"]


def test_confirmation_english_for_english_guest(db, make_bot):
    llm = FakeLLM([response(find()), response(reserve(name="John Smith")), response(text_block("Anything else?"))])
    bot = make_bot(llm, FakeBooking(), payment_details=DETAILS)
    cid = consented(db)
    result = bot.handle(cid, "Book it please, John Smith")
    confirm = next(r for r in result.replies if "Your reserve:" in r)
    assert "3000 UAH" in confirm and "1500 UAH" in confirm and "for 2 guests" in confirm
    assert DETAILS in confirm and "30.00" in confirm and "shelter" in confirm
    assert any("receipt" in r for r in result.replies)


def test_confirmation_without_details_says_admin_will_send(db, make_bot):
    llm = FakeLLM([response(find()), response(reserve()), response(text_block("ok"))])
    bot = make_bot(llm, FakeBooking())
    cid = consented(db)
    result = bot.handle(cid, "Бронюю, Шевченко Тарас Григорович")
    confirm = next(r for r in result.replies if "Ваш резерв" in r)
    assert "[" not in confirm and "адміністратор" in confirm


def test_prompt_says_confirmation_is_sent_by_system():
    p = build_system_prompt(make_settings())
    assert "has ALREADY sent the guest the booking confirmation" in p


def test_payment_details_env_supports_line_breaks(monkeypatch):
    monkeypatch.setenv("PAYMENT_DETAILS", r"Приват Банк\nUA00")
    assert make_settings().payment_details == "Приват Банк\nUA00"


def test_reserve_allowed_after_english_consent_text(db, make_bot):
    s = make_settings()
    sb = FakeBooking()
    cid = db.create_conversation("+380441112233")
    db.add_message(cid, "assistant", [{"type": "text", "text": "3,000 UAH. Before booking: " + s.consent_text_en}])
    llm = FakeLLM([response(find()), response(reserve(name="John Smith")), response(text_block("ok"))])
    bot = make_bot(llm, sb, test_mode=False)
    bot.handle(cid, "Book it, John Smith")
    assert len(sb.reserve_calls) == 1
