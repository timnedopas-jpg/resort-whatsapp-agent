from datetime import date, timedelta

from app.agent import FALLBACK_UK, mark_cache, mask_phone
from app.prompts import build_system_prompt
from app.booking import parse_db_error

from .conftest import FakeLLM, FakeBooking, consented, make_settings, response, text_block, tool_block

FROM, TO = "2027-01-10", "2027-01-12"


def find(people=2, id_="tu_f"):
    return tool_block("find_free_units", {"date_from": FROM, "date_to": TO, "people": people}, id_)


def reserve(unit="c2", people=2, name="Шевченко Тарас Григорович", id_="tu_r"):
    return tool_block("create_reserve", {"unit": unit, "date_from": FROM, "date_to": TO,
                                         "people": people, "guest_name": name}, id_)


def last_tool_result(llm):
    """Content of the tool_result the bot sent back to the LLM on the last call."""
    msg = llm.calls[-1]["messages"][-1]
    return [b for b in msg["content"] if b["type"] == "tool_result"][-1]


def test_test_mode_never_writes_to_the_booking_api(db, make_bot):
    sb = FakeBooking()
    llm = FakeLLM([response(find()), response(reserve()), response(text_block("Резерв готовий"))])
    bot = make_bot(llm, sb, test_mode=True)
    cid = consented(db, "+380441112233")
    result = bot.handle(cid, "Хочу домик 10-12 січня на двох, Шевченко Тарас Григорович")
    assert sb.reserve_calls == []                       # nothing written to booking API
    assert any("ТЕСТ" in n for n in result.notes)
    assert "TEST-" in last_tool_result(llm)["content"]
    with db.conn() as c:
        row = c.execute("select is_test, unit from reserves").fetchone()
    assert row == {"is_test": True, "unit": "c2"}


def test_reserve_refused_for_unit_not_offered(db, make_bot):
    sb = FakeBooking()
    llm = FakeLLM([response(reserve(unit="c2")), response(text_block("ok"))])
    bot = make_bot(llm, sb, test_mode=False)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "забронюй c2")
    tr = last_tool_result(llm)
    assert tr["is_error"] and "not_offered" in tr["content"]
    assert sb.reserve_calls == []


def test_real_mode_phone_comes_from_conversation_not_model(db, make_bot):
    sb = FakeBooking()
    bad = tool_block("create_reserve", {"unit": "c2", "date_from": FROM, "date_to": TO, "people": 2,
                                        "guest_name": "Іван Петренко", "phone": "+380449999999"}, "tu_r")
    llm = FakeLLM([response(find()), response(bad), response(text_block("ok"))])
    bot = make_bot(llm, sb, test_mode=False)
    cid = consented(db, "+380441112233")
    bot.handle(cid, "резерв")
    assert len(sb.reserve_calls) == 1
    assert sb.reserve_calls[0]["phone"] == "+380441112233"


def test_bad_name_rejected(db, make_bot):
    sb = FakeBooking()
    llm = FakeLLM([response(find()), response(reserve(name="1234")), response(text_block("ok"))])
    bot = make_bot(llm, sb, test_mode=False)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "x")
    assert "bad_name" in last_tool_result(llm)["content"]
    assert sb.reserve_calls == []


def test_same_reserve_not_created_twice(db, make_bot):
    sb = FakeBooking()
    llm = FakeLLM([response(find()), response(reserve(id_="a")), response(reserve(id_="b")),
                   response(text_block("ok"))])
    bot = make_bot(llm, sb, test_mode=False)
    cid = consented(db, "+380441112233")
    bot.handle(cid, "x")
    assert len(sb.reserve_calls) == 1
    assert "already_reserved" in last_tool_result(llm)["content"]


def test_handoff_is_saved_and_shown(db, make_bot):
    llm = FakeLLM([response(tool_block("handoff_to_admin", {"reason": "discount", "summary": "Просить знижку"})),
                   response(text_block("Адміністратор вам зателефонує"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    result = bot.handle(cid, "Дайте знижку")
    with db.conn() as c:
        row = c.execute("select reason from handoffs").fetchone()
    assert row["reason"] == "discount"
    assert any("зателефонувати гостю" in n for n in result.notes)
    assert result.replies == ["Адміністратор вам зателефонує."]


def test_receipt_image_reaches_llm_as_text(db, make_bot):
    llm = FakeLLM([response(text_block("Дякуємо"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "квитанція.jpg", kind="image")
    first = llm.calls[0]["messages"][-1]["content"][0]["text"]
    assert first.startswith("[Гість надіслав фото]")


def test_llm_error_gives_fallback_and_handoff(db, make_bot):
    bot = make_bot(FakeLLM(error=RuntimeError("down")))
    cid = db.create_conversation("+380441112233")
    result = bot.handle(cid, "Привіт")
    assert result.replies == [FALLBACK_UK]
    with db.conn() as c:
        assert c.execute("select count(*) n from handoffs").fetchone()["n"] == 1


def test_daily_limit_stops_llm_calls(db, make_bot):
    llm = FakeLLM([response(text_block("hi"))])
    bot = make_bot(llm, daily_limit_usd=0.0)
    cid = db.create_conversation("+380441112233")
    result = bot.handle(cid, "Привіт")
    assert llm.calls == []
    assert result.replies == [FALLBACK_UK]


def test_usage_and_cost_logged(db, make_bot):
    llm = FakeLLM([response(text_block("hi"), inp=1_000_000, out=0)])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    result = bot.handle(cid, "Привіт")
    assert abs(result.cost_usd - 0.10) < 1e-9          # 1M input tokens * $0.10
    assert abs(db.conversation_cost(cid) - 0.10) < 1e-6


def test_history_never_starts_with_tool_result_and_drops_dangling_tool_use(db, make_bot):
    llm = FakeLLM([response(find()), response(text_block("Ось варіанти"))] + [response(text_block("ok"))] * 10)
    bot = make_bot(llm, history_messages=3)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "10-12 січня, двоє")
    # simulate a crash that left a tool_use without its result
    db.add_message(cid, "assistant", [{"type": "tool_use", "id": "x", "name": "find_free_units", "input": {}}])
    bot.handle(cid, "а ще?")
    msgs = llm.calls[-1]["messages"]
    assert msgs[0]["role"] == "user"
    assert all(b["type"] == "text" for b in msgs[0]["content"])
    for m in msgs:
        for b in m["content"]:
            assert not (b["type"] == "tool_use" and b["id"] == "x")
    roles = [m["role"] for m in msgs]
    assert all(a != b for a, b in zip(roles, roles[1:]))   # roles alternate


def test_system_prompt_is_static_for_caching():
    p = build_system_prompt(make_settings())
    assert str(date.today().year) not in p
    assert "electronic assistant" in p


def test_purge_deletes_old_chats_only(db):
    old = db.create_conversation("+380441112233")
    fresh = db.create_conversation("+380441112244")
    booked = db.create_conversation("+380441112255")
    with db.conn() as c:
        c.execute("update conversations set last_message_at = now() - interval '10 days' where id in (%s, %s)",
                  (old, booked))
    db.set_checkout(booked, date.today() + timedelta(days=20))   # future checkout -> keep
    deleted = db.purge_old(date.today(), 5)
    assert deleted == [old]
    assert db.get_conversation(old) is None
    assert db.get_conversation(fresh) is not None
    assert db.get_conversation(booked) is not None


def test_mask_phone():
    assert mask_phone("+380441234912") == "+380 4** *** 912"


def test_parse_db_error():
    e = parse_db_error("dates_busy: ці дати вже зайняті")
    assert e.code == "dates_busy" and e.message == "ці дати вже зайняті"
    assert parse_db_error("something weird happened").code == "db_error"


def test_up_to_8_reserves_per_chat_then_too_many(db, make_bot):
    # The booking API allows 8 unpaid reserves per WhatsApp number; test mode must mirror it.
    units = [{"unit": f"c{i}", "name": f"Будиночок {i}", "kind": "house", "cap": 4, "location": "main",
              "price": 3000} for i in range(1, 10)]
    sb = FakeBooking(units)
    script = [response(find(people=2))]
    script += [response(reserve(unit=f"c{i}", id_=f"r{i}")) for i in range(1, 10)]
    script += [response(text_block("ok"))]
    llm = FakeLLM(script)
    bot = make_bot(llm, sb, test_mode=True)
    cid = consented(db, "+48123456789")      # foreign numbers are allowed now
    bot.handle(cid, "9 будиночків")
    with db.conn() as c:
        assert c.execute("select count(*) n from reserves").fetchone()["n"] == 8
    assert "too_many" in last_tool_result(llm)["content"]


def test_thinking_blocks_are_sent_back_unchanged(db, make_bot):
    # Haiku 5.5 returns thinking blocks with a signature; the API rejects them if we strip fields.
    from types import SimpleNamespace
    thinking = SimpleNamespace(type="thinking", model_dump=lambda **kw: {
        "type": "thinking", "thinking": "plan", "signature": "SIG123"})
    llm = FakeLLM([response(thinking, find()), response(text_block("Ось варіанти"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "10-12 січня, двоє")
    assistant = llm.calls[-1]["messages"][-2]
    assert assistant["role"] == "assistant"
    assert {"type": "thinking", "thinking": "plan", "signature": "SIG123"} in assistant["content"]


def test_prompt_rules_have_tourist_tax_and_shelter():
    p = build_system_prompt(make_settings())
    rules = p.split("## Rules")[1]
    assert "30,00" in rules and "shelter" in rules


def test_reserve_refused_until_consent_text_was_sent(db, make_bot):
    sb = FakeBooking()
    llm = FakeLLM([response(find()), response(reserve()), response(text_block("ok"))])
    bot = make_bot(llm, sb, test_mode=False)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "Котедж 10-12 січня на двох, Шевченко Тарас Григорович")
    assert "consent_not_sent" in last_tool_result(llm)["content"]
    assert sb.reserve_calls == []


def test_reserve_allowed_after_consent_text(db, make_bot):
    s = make_settings()
    sb = FakeBooking()
    llm = FakeLLM([response(text_block("Котедж, 3 000 грн. Згода: " + s.consent_text + " Напишіть ПІБ.")),
                   response(find()), response(reserve()), response(text_block("ok"))])
    bot = make_bot(llm, sb, test_mode=False)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "Привіт")
    bot.handle(cid, "Шевченко Тарас Григорович")
    assert len(sb.reserve_calls) == 1


def test_cache_mark_is_on_the_last_block_of_the_request_and_not_in_the_db(db, make_bot):
    mark = {"type": "ephemeral"}
    llm = FakeLLM([response(find(id_="tu_1"), find(people=3, id_="tu_2")), response(text_block("ok")),
                   response(text_block("ok 2"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    bot.handle(cid, "Котедж 10-12 січня на двох")
    bot.handle(cid, "Дякую")
    assert len(llm.calls) == 3
    for call in llm.calls:
        blocks = [b for m in call["messages"] for b in m["content"]]
        assert [i for i, b in enumerate(blocks) if "cache_control" in b] == [len(blocks) - 1]
        assert blocks[-1]["cache_control"] == mark
        assert [b.get("cache_control") for b in call["system"]][:2] == [mark, None]   # the first mark is unchanged
    assert llm.calls[1]["messages"][-1]["content"][-1]["tool_use_id"] == "tu_2"
    with db.conn() as c:
        rows = c.execute("select content::text as t from messages where conversation_id = %s", (cid,)).fetchall()
    assert len(rows) == 6 and not any("cache_control" in r["t"] for r in rows)


def test_cache_mark_skips_unsuitable_blocks_and_does_not_change_the_source():
    good = {"type": "text", "text": "a"}
    tail = [{"type": "thinking", "thinking": "t", "signature": "s"}, {"type": "text", "text": " "}]
    source = [{"role": "user", "content": [good, *tail]}]
    assert mark_cache(source)[0]["content"] == [{**good, "cache_control": {"type": "ephemeral"}}, *tail]
    assert source == [{"role": "user", "content": [good, *tail]}] and "cache_control" not in good
    assert mark_cache([{"role": "user", "content": tail}]) == [{"role": "user", "content": tail}]
    assert mark_cache([]) == []
