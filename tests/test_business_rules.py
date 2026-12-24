"""Business rules of the resort. The booking API is always a stub here."""
from datetime import date, datetime

import pytest

from app import agent, confirm, pricing
from app.config import Settings
from app.prompts import build_system_prompt

from .conftest import CONSENTS, FakeLLM, FakeBooking, consented, make_settings, response, text_block, tool_block

LAKE, FAR = "LAKE-IBAN", "FAR-IBAN"
NAME = "Шевченко Тарас Григорович"


def find(d_from, d_to, people=2, id_="f"):
    return tool_block("find_free_units", {"date_from": d_from, "date_to": d_to, "people": people}, id_)


def reserve(unit, people=2, id_="r", d_from="2027-01-10", d_to="2027-01-12"):
    return tool_block("create_reserve", {"unit": unit, "date_from": d_from, "date_to": d_to, "people": people,
                                         "guest_name": NAME}, id_)


def results(llm, call=-1):
    return [b["content"] for b in llm.calls[call]["messages"][-1]["content"] if b["type"] == "tool_result"]


def handoffs(db):
    with db.conn() as c:
        return c.execute("select reason, summary from handoffs order by id").fetchall()


def said(db):
    with db.conn() as c:
        return "\n".join(r["content"] for r in c.execute("select content from messages where role = 'notice'").fetchall())


def at(monkeypatch, hour):
    monkeypatch.setattr(agent, "kyiv_now", lambda: datetime(2026, 12, 23, hour, 30, tzinfo=agent.KYIV))


def pay(make_bot, llm, sb=None, **kw):
    return make_bot(llm, sb or FakeBooking(), payment_details=LAKE, payment_details_far_shore=FAR, **kw)


def test_lake_gets_only_its_own_details(db, make_bot):
    llm = FakeLLM([response(find("2027-01-10", "2027-01-12")), response(reserve("c2")), response(text_block("ok"))])
    r = pay(make_bot, llm).handle(consented(db), NAME)
    text = "\n".join(r.replies)
    assert LAKE in text and FAR not in text
    assert "немає укриття" in text and "Проживання 10.01.27 - 12.01.27" in text and "18 років" in text


@pytest.mark.parametrize("unit", ["f2", "f1"])
def test_far_shore_gets_only_its_own_details(db, make_bot, unit):
    sb = FakeBooking([{"unit": unit, "name": "x", "kind": "house", "cap": 7, "location": "Дальній Берег", "price": 2800}])
    llm = FakeLLM([response(find("2027-01-10", "2027-01-12")), response(reserve(unit)), response(text_block("ok"))])
    r = pay(make_bot, llm, sb).handle(consented(db), NAME)
    text = "\n".join(r.replies)
    assert FAR in text and LAKE not in text
    assert "Застава 2000 грн" in text and "є укриття" in text and "немає укриття" not in text and "окрема локація" in text


def test_far_shore_without_details_never_falls_back_to_lake(db, make_bot):
    llm = FakeLLM([response(find("2027-01-10", "2027-01-12")), response(reserve("f1")), response(text_block("ok"))])
    r = make_bot(llm, FakeBooking(), payment_details=LAKE).handle(consented(db), NAME)
    text = "\n".join(r.replies)
    assert LAKE not in text and "надішле адміністратор" in text


def test_unknown_unit_is_refused():
    with pytest.raises(ValueError):
        confirm.location_of("x1")


def test_far_shore_reserve_needs_location_warning(db, make_bot):
    cid = db.create_conversation("+380441112233")
    db.add_message(cid, "assistant", [{"type": "text", "text": "Будинок 2800 грн. " + CONSENTS}])
    sb = FakeBooking()
    llm = FakeLLM([response(find("2027-01-10", "2027-01-12")), response(reserve("f1")), response(text_block("ok"))])
    pay(make_bot, llm, sb, test_mode=False).handle(cid, NAME)
    assert "location_warning" in results(llm)[-1] and sb.reserve_calls == []


def test_reserve_needs_price_shown_before_guest_answer(db, make_bot):
    cid = db.create_conversation("+380441112233")
    db.add_message(cid, "assistant", [{"type": "text", "text": make_settings().consent_text}])
    sb = FakeBooking()
    llm = FakeLLM([response(find("2027-01-10", "2027-01-12")), response(reserve("c2")), response(text_block("ok"))])
    pay(make_bot, llm, sb, test_mode=False).handle(cid, NAME)
    assert "price_not_shown" in results(llm)[-1] and sb.reserve_calls == []


@pytest.mark.parametrize("d_from,d_to,holiday", [
    ("2026-12-23", "2026-12-25", True), ("2027-01-02", "2027-01-03", True), ("2026-12-20", "2027-01-05", True),
    ("2026-12-22", "2026-12-24", False), ("2027-01-03", "2027-01-04", False)])
def test_holiday_dates(db, make_bot, d_from, d_to, holiday):
    sb = FakeBooking()
    llm = FakeLLM([response(find(d_from, d_to)), response(text_block("ok"))])
    pay(make_bot, llm, sb).handle(db.create_conversation("+380441112233"), "є вільні?")
    out = results(llm)[-1]
    if holiday:
        assert sb.free_calls == [] and "3000" not in out and [h["reason"] for h in handoffs(db)] == ["holiday"]
    else:
        assert len(sb.free_calls) == 1 and "3000" in out and handoffs(db) == []


def test_holiday_reserve_blocked_even_if_offered_before(db, make_bot):
    sb = FakeBooking()
    cid = consented(db)
    db.update_state(cid, {"offers": {"c2|2026-12-30|2027-01-01|2": {"price": 3000, "location": "x"}}})
    llm = FakeLLM([response(reserve("c2", d_from="2026-12-30", d_to="2027-01-01")), response(text_block("ok"))])
    pay(make_bot, llm, sb, test_mode=False).handle(cid, NAME)
    assert sb.reserve_calls == [] and handoffs(db)[0]["reason"] == "holiday"


def test_holiday_is_not_reported_twice(db, make_bot):
    llm = FakeLLM([response(find("2026-12-30", "2027-01-01")),
                   response(tool_block("handoff_to_admin", {"reason": "other", "summary": "свята"}, "h")),
                   response(text_block("ok")), response(find("2026-12-30", "2027-01-01")), response(text_block("ok"))])
    bot = pay(make_bot, llm)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "на Новий рік")
    bot.handle(cid, "ну то що?")
    assert len(handoffs(db)) == 1


def test_company_gets_one_message_with_one_total(db, make_bot):
    units = [{"unit": f"c{i}", "name": "x", "kind": "h", "cap": 4, "location": "Вигадане Озеро", "price": 3001}
             for i in (2, 3, 4)]
    cid = consented(db)
    db.add_message(cid, "assistant", [{"type": "text", "text": "3 котеджі по 3001 грн"}])
    llm = FakeLLM([response(find("2027-01-10", "2027-01-12", 4)),
                   response(*[reserve(f"c{i}", 4, f"r{i}") for i in (2, 3, 4)]), response(text_block("Ще щось?"))])
    r = pay(make_bot, llm, FakeBooking(units)).handle(cid, NAME)
    confirms = [x for x in r.replies if "Ваш резерв" in x]
    assert len(confirms) == 1
    assert "4502 грн із 9003 грн" in confirms[0]
    assert all(f"№ {i} на 4 персони" in confirms[0] for i in (2, 3, 4))
    assert r.replies[-1] == "Ще щось?"


def test_both_locations_get_separate_messages(db, make_bot):
    llm = FakeLLM([response(find("2027-01-10", "2027-01-12")), response(reserve("c2", id_="a"), reserve("f1", id_="b")),
                   response(text_block("ok"))])
    r = pay(make_bot, llm).handle(consented(db), NAME)
    confirms = [x for x in r.replies if "Ваш резерв" in x]
    assert len(confirms) == 2 and not any(LAKE in x and FAR in x for x in confirms)


def test_confirmation_is_sent_even_if_llm_fails_after_reserve(db, make_bot):
    llm = FakeLLM([response(find("2027-01-10", "2027-01-12")), response(reserve("c2"))])
    r = pay(make_bot, llm).handle(consented(db), NAME)
    assert any(LAKE in x for x in r.replies)


def test_dates_busy_reaches_the_model(db, make_bot):
    from app.booking import BookingError

    class Busy(FakeBooking):
        def create_reserve(self, *a):
            raise BookingError("dates_busy", "зайнято")
    llm = FakeLLM([response(find("2027-01-10", "2027-01-12")), response(reserve("c2")), response(text_block("ok"))])
    r = pay(make_bot, llm, Busy(), test_mode=False).handle(consented(db), NAME)
    assert "dates_busy" in results(llm)[-1] and not any(LAKE in x for x in r.replies)


@pytest.mark.parametrize("args,total", [
    (("small", date(2027, 1, 14), 4, None), 1800), (("small", date(2027, 1, 15), 4, None), 2200),
    (("small", date(2027, 1, 17), 6, 3), 2200 + 800 + 500), (("large", date(2027, 1, 18), 2, None), 2400),
    (("large", date(2027, 1, 16), 4, None), 2800), (("tub", date(2027, 1, 16), 4, None), 2000),
    (("far_shore", date(2027, 1, 14), 4, None), 2600), (("far_shore", date(2027, 1, 16), 5, 4), 3300 + 400 + 800)])
def test_bath_prices(args, total):
    assert pricing.bath(*args)["total"] == total


def test_bath_on_holiday_has_no_price(db, make_bot):
    llm = FakeLLM([response(tool_block("bath_price", {"kind": "tub", "date": "2026-12-31", "people": 4}, "b")),
                   response(text_block("ok"))])
    pay(make_bot, llm).handle(db.create_conversation("+380441112233"), "чан на 31.12")
    assert "2000" not in results(llm)[-1] and handoffs(db)[0]["reason"] == "holiday"


def handoff(reason):
    return FakeLLM([response(tool_block("handoff_to_admin", {"reason": reason, "summary": "с"}, "h")),
                    response(text_block("ok"))])


def test_night_reply_without_reserve(db, make_bot, monkeypatch):
    at(monkeypatch, 23)
    llm = handoff("payment")
    pay(make_bot, llm).handle(db.create_conversation("+380441112233"), "оплатив")
    assert "після 9:00" in said(db) and "вже діє" not in said(db)


def test_night_reply_with_reserve(db, make_bot, monkeypatch):
    at(monkeypatch, 23)
    cid = db.create_conversation("+380441112233")
    db.update_state(cid, {"hold_until": "2026-12-26"})
    llm = handoff("payment")
    pay(make_bot, llm).handle(cid, "оплатив")
    assert "Резерв на обрані дати вже діє" in said(db)


def test_day_reply_for_human_has_the_right_phone(db, make_bot, monkeypatch):
    at(monkeypatch, 12)
    llm = handoff("human")
    r = pay(make_bot, llm).handle(db.create_conversation("+380441112233"), "покличте людину")
    assert "+38 044 000 00 01" in r.replies[0]
    assert "Телефон: +380441112233" in r.notes[0] and "Причина:" in r.notes[0] and "Бронювання: немає" in r.notes[0]


def test_prompt_facts():
    p = build_system_prompt(make_settings())
    assert "+38 044 000 00 01" in p and "+38 044 000 00 02" in p


def test_far_shore_details_env(monkeypatch):
    monkeypatch.setenv("PAYMENT_DETAILS_FAR_SHORE", r"a\nb")
    assert Settings().payment_details_far_shore == "a\nb"


def ask_name(location="lake", id_="n"):
    return tool_block("ask_name", {"location": location}, id_)


@pytest.mark.parametrize("location,own,other", [("lake", "«Вигадане Озеро»", "Дальній Берег"),
                                                ("far_shore", "комплексом «Дальній Берег»", "Вигадане Озеро")])
def test_consent_is_sent_by_code_for_the_right_location(db, make_bot, location, own, other):
    llm = FakeLLM([response(ask_name(location)), response(text_block("-"))])
    r = pay(make_bot, llm).handle(db.create_conversation("+380441112233"), "так, бронюю")
    assert len(r.replies) == 1
    assert own in r.replies[0] and other not in r.replies[0] and "прізвище" in r.replies[0]


def test_name_given_before_consent_does_not_count(db, make_bot):
    sb = FakeBooking()
    cid = db.create_conversation("+380441112233")
    db.add_message(cid, "assistant", [{"type": "text", "text": "Котедж 3000 грн"}])
    llm = FakeLLM([response(find("2027-01-10", "2027-01-12")), response(ask_name()), response(reserve("c2")),
                   response(text_block("-"))])
    pay(make_bot, llm, sb, test_mode=False).handle(cid, NAME)
    assert "consent_not_sent" in results(llm)[-1] and sb.reserve_calls == []


def test_lake_consent_is_not_enough_for_far_shore(db, make_bot):
    sb = FakeBooking()
    cid = db.create_conversation("+380441112233")
    db.add_message(cid, "assistant", [{"type": "text", "text": "Дальній Берег, 2800 грн. " + make_settings().consent_text}])
    llm = FakeLLM([response(find("2027-01-10", "2027-01-12")), response(reserve("f1")), response(text_block("-"))])
    pay(make_bot, llm, sb, test_mode=False).handle(cid, NAME)
    assert "consent_not_sent" in results(llm)[-1] and sb.reserve_calls == []


def test_dash_means_nothing_to_add(db, make_bot):
    llm = handoff("human")
    llm.responses[-1] = response(text_block("-"))
    r = pay(make_bot, llm).handle(db.create_conversation("+380441112233"), "людину")
    assert len(r.replies) == 1 and "-" != r.replies[0]


@pytest.mark.parametrize("hour", [12, 23])
def test_early_checkin_names_the_price_and_calls_admin(db, make_bot, monkeypatch, hour):
    at(monkeypatch, hour)
    llm = handoff("early_late")
    r = pay(make_bot, llm).handle(db.create_conversation("+380441112233"), "можна заїхати о 10?")
    assert "500 грн за годину" in r.replies[0] and handoffs(db)[0]["reason"] == "early_late"
    assert ("після 9:00" in r.replies[0]) == (hour == 23)
