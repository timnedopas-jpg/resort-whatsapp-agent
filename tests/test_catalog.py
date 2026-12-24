import re
from pathlib import Path

from app import catalog
from app.prompts import build_system_prompt

from .conftest import FakeLLM, FakeBooking, make_settings, response, text_block, tool_block

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
DB_UNITS = {f"c{i}" for i in range(1, 10)} | {"f1", "f2"}


def test_catalog_covers_every_db_unit_once():
    units = [u for t in catalog.load()["types"] for u in t["units"]]
    assert sorted(units) == sorted(DB_UNITS)


def test_every_photo_file_exists():
    for t in catalog.load()["types"]:
        assert t["photos"], t["type"]
        for p in t["photos"]:
            assert (STATIC / p.lstrip("/")).is_file(), p


def test_area_not_in_ready_answers_but_available_on_request():
    for t in catalog.load()["types"]:
        assert "м²" not in t["answer"], t["type"]
    assert "only if the guest asks" in build_system_prompt(make_settings())


def test_send_photos_returns_only_that_type(db, make_bot):
    llm = FakeLLM([response(tool_block("send_photos", {"type": "sauna"}, "p1")), response(text_block("Ось фото"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    r = bot.handle(cid, "Скиньте фото котеджу з лазнею")
    assert len(r.photos) == 1
    urls = r.photos[0]["urls"]
    assert 1 <= len(urls) <= 4 and all(u.startswith("/photos/sauna/") for u in urls)
    assert r.photos[0]["caption"] == "Хатинка з сауною"


def test_send_photos_unknown_type_is_error(db, make_bot):
    llm = FakeLLM([response(tool_block("send_photos", {"type": "palace"}, "p1")), response(text_block("ok"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    r = bot.handle(cid, "фото")
    assert r.photos == []
    tr = llm.calls[-1]["messages"][-1]["content"][0]
    assert tr["is_error"] and "unknown_type" in tr["content"]


def test_free_units_show_catalog_type(db, make_bot):
    sb = FakeBooking([{"unit": "c5", "name": "Котедж №5", "kind": "std", "cap": 4, "location": "Вигадане Озеро",
                        "price": 8700}])
    llm = FakeLLM([response(tool_block("find_free_units", {"date_from": "2027-01-10", "date_to": "2027-01-12",
                                                            "people": 2}, "f")), response(text_block("ok"))])
    bot = make_bot(llm, sb)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "x")
    out = llm.calls[-1]["messages"][-1]["content"][0]["content"]
    assert "type=loft" in out and "Хатинка з антресоллю" in out


def test_photos_survive_reload_in_history_endpoint_format(db, make_bot):
    llm = FakeLLM([response(tool_block("send_photos", {"type": "family"}, "p1")), response(text_block("Ось"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "фото номера з каміном")
    media = [m for m in db.get_messages(cid) if m["role"] == "media"]
    assert len(media) == 1 and media[0]["content"]["urls"]


def test_prompt_has_no_unknown_extra_prices():
    p = build_system_prompt(make_settings())
    assert not re.search(r"чан[^\n]{0,80}\d{3,4}\s*грн", p, re.I)


def test_far_shore_units_have_no_cottage_number(db, make_bot):
    sb = FakeBooking([{"unit": "f2", "name": "Дальній Берег", "kind": "sauna", "cap": 7, "location": "Дальній Берег",
                        "price": 6900}])
    llm = FakeLLM([response(tool_block("find_free_units", {"date_from": "2027-01-10", "date_to": "2027-01-11",
                                                            "people": 6}, "f")), response(text_block("ok"))])
    bot = make_bot(llm, sb)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "x")
    out = llm.calls[-1]["messages"][-1]["content"][0]["content"]
    assert "number=2" not in out and "number=-" in out


def test_same_text_is_not_sent_twice_in_one_turn(db, make_bot):
    llm = FakeLLM([response(text_block("Передам адміністратору. Адміністратор вам зателефонує."),
                            tool_block("handoff_to_admin", {"reason": "other", "summary": "чан"}, "h")),
                   response(text_block("Адміністратор вам зателефонує."))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    r = bot.handle(cid, "чан?")
    assert r.replies == ["Передам адміністратору. Адміністратор вам зателефонує."]


def test_identity_and_language_rules():
    p = build_system_prompt(make_settings())
    assert "Я електронний асистент заміського комплексу «Вигадане Озеро»" in p
    assert "Never answer in Russian" in p


def test_off_topic_is_declined_without_admin():
    p = build_system_prompt(make_settings())
    assert "Completely unrelated" in p and "do NOT call handoff_to_admin" in p


def test_photo_caption_follows_the_guest_language(db, make_bot):
    llm = FakeLLM([response(tool_block("send_photos", {"type": "sauna"}, "p1")), response(text_block("Here you go"))])
    r = make_bot(llm).handle(db.create_conversation("+380441112233"), "photos of the sauna cabin please")
    assert r.photos[0]["caption"] == "Sauna cabin"
