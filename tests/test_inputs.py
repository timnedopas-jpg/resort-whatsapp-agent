import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.agent import UNSUPPORTED_UK, VOICE_FAILED_UK, Input
from app.worker import Worker

from .conftest import FakeLLM, FakeBooking, consented, make_settings, response, text_block, tool_block

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


class FakeSTT:
    def __init__(self, text="Хочу котедж на 10 січня", fail=False):
        self.text, self.fail, self.calls = text, fail, 0

    def transcribe(self, path, media_type):
        self.calls += 1
        if self.fail:
            raise RuntimeError("stt down")
        return self.text


def now():
    return datetime.now(timezone.utc)


def make_worker(db, bot, stt=None, media_dir=None):
    return Worker(db, bot, stt or FakeSTT(), debounce_seconds=5, media_dir=media_dir)


# --- debounce --------------------------------------------------------------
def test_quick_messages_wait_for_quiet_then_one_turn(db, make_bot, tmp_path):
    llm = FakeLLM([response(text_block("Вітаю! На які дати?"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    t0 = now() - timedelta(seconds=3)
    db.add_inbox(cid, "text", "Добрий день", at=t0)
    db.add_inbox(cid, "text", "Є вільні котеджі?", at=t0 + timedelta(seconds=1))
    db.add_inbox(cid, "text", "Нас двоє", at=t0 + timedelta(seconds=2))
    w = make_worker(db, bot, media_dir=tmp_path)
    assert w.run_due(now=now()) == []                       # last message 1 s ago -> still waiting
    assert w.run_due(now=now() + timedelta(seconds=6)) == [cid]
    assert len(llm.calls) == 1
    texts = [b["text"] for b in llm.calls[0]["messages"][-1]["content"] if b["type"] == "text"]
    assert texts == ["Добрий день", "Є вільні котеджі?", "Нас двоє"]


def test_message_after_the_turn_is_a_new_turn(db, make_bot, tmp_path):
    llm = FakeLLM([response(text_block("1")), response(text_block("2"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    w = make_worker(db, bot, media_dir=tmp_path)
    db.add_inbox(cid, "text", "перше", at=now() - timedelta(seconds=10))
    w.run_due(now=now())
    db.add_inbox(cid, "text", "друге", at=now() - timedelta(seconds=10))
    w.run_due(now=now())
    assert len(llm.calls) == 2


# --- photos ----------------------------------------------------------------
def test_photo_is_shown_to_the_model_in_its_turn_only(db, make_bot, tmp_path):
    img = tmp_path / "a.png"
    img.write_bytes(PNG_1PX)
    llm = FakeLLM([response(text_block("Я правильно розумію, що на фото котедж?")), response(text_block("ok"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    bot.handle_batch(cid, [Input("image", media_path=str(img), media_type="image/png")])
    first = llm.calls[0]["messages"][-1]["content"]
    assert any(b["type"] == "image" and b["source"]["media_type"] == "image/png" for b in first)
    bot.handle_batch(cid, [Input("text", "так")])
    older = llm.calls[1]["messages"][0]["content"]
    assert not any(b["type"] == "image" for b in older)       # not re-sent every turn (cost)
    assert any("фото" in b.get("text", "") for b in older)


def test_payment_handoff_carries_the_receipt_photo(db, make_bot, tmp_path):
    img = tmp_path / "r.png"
    img.write_bytes(PNG_1PX)
    llm = FakeLLM([response(tool_block("handoff_to_admin", {"reason": "payment", "summary": "Квитанція 4350 грн"}, "h")),
                   response(text_block("Дякуємо, адміністратор перевірить оплату"))])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    db.add_inbox(cid, "image", media_path=str(img), media_type="image/png", at=now() - timedelta(seconds=10))
    make_worker(db, bot, media_dir=tmp_path).run_due(now=now())
    with db.conn() as c:
        row = c.execute("select reason, media from handoffs").fetchone()
    assert row["reason"] == "payment" and row["media"] == [str(img)]


# --- voice -----------------------------------------------------------------
def test_voice_is_transcribed_and_reserve_blocked_until_confirmed(db, make_bot, tmp_path):
    sb = FakeBooking()
    llm = FakeLLM([response(tool_block("find_free_units", {"date_from": "2027-01-10", "date_to": "2027-01-12",
                                                            "people": 2}, "f")),
                   response(tool_block("create_reserve", {"unit": "c2", "date_from": "2027-01-10",
                                                          "date_to": "2027-01-12", "people": 2,
                                                          "guest_name": "Шевченко Тарас"}, "r")),
                   response(text_block("Я правильно зрозумів?"))])
    bot = make_bot(llm, sb, test_mode=False)
    cid = consented(db)
    audio = tmp_path / "v.webm"
    audio.write_bytes(b"fake")
    db.add_inbox(cid, "voice", media_path=str(audio), media_type="audio/webm", at=now() - timedelta(seconds=10))
    stt = FakeSTT("Забронюйте котедж c2 на 10-12 січня, Шевченко Тарас")
    make_worker(db, bot, stt, media_dir=tmp_path).run_due(now=now())
    assert stt.calls == 1
    first = llm.calls[0]["messages"][-1]["content"][0]["text"]
    assert "Голосове" in first and "Шевченко Тарас" in first
    assert sb.reserve_calls == []
    tr = llm.calls[-1]["messages"][-1]["content"][0]
    assert tr["is_error"] and "voice_not_confirmed" in tr["content"]


def test_voice_transcription_failure_gets_fixed_reply_without_llm(db, make_bot, tmp_path):
    llm = FakeLLM([])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    audio = tmp_path / "v.webm"
    audio.write_bytes(b"fake")
    db.add_inbox(cid, "voice", media_path=str(audio), media_type="audio/webm", at=now() - timedelta(seconds=10))
    make_worker(db, bot, FakeSTT(fail=True), media_dir=tmp_path).run_due(now=now())
    assert llm.calls == []
    texts = [r["content"][0]["text"] for r in db.get_messages(cid) if r["role"] == "assistant"]
    assert texts == [VOICE_FAILED_UK]


def test_unsupported_input_gets_fixed_reply_without_llm(db, make_bot):
    llm = FakeLLM([])
    bot = make_bot(llm)
    cid = db.create_conversation("+380441112233")
    r = bot.handle_batch(cid, [Input("other", "sticker")])
    assert llm.calls == [] and r.replies == [UNSUPPORTED_UK]


def test_purge_removes_media_folder(db, make_bot, tmp_path):
    bot = make_bot(FakeLLM([]))
    cid = db.create_conversation("+380441112233")
    folder = Path(tmp_path) / cid
    folder.mkdir()
    (folder / "x.png").write_bytes(PNG_1PX)
    with db.conn() as c:
        c.execute("update conversations set last_message_at = now() - interval '30 days' where id = %s", (cid,))
    w = make_worker(db, bot, media_dir=tmp_path)
    w.purge(today=datetime.now().date(), days=5)
    assert not folder.exists()


def test_stt_sends_context_hint(monkeypatch, tmp_path):
    import httpx
    from app.stt import OpenAITranscriber
    sent = {}

    class R:
        def raise_for_status(self): pass
        def json(self): return {"text": "Хочу котедж"}

    def fake_post(url, headers, data, files, timeout):
        sent.update(data)
        return R()

    monkeypatch.setattr(httpx, "post", fake_post)
    f = tmp_path / "v.webm"
    f.write_bytes(b"x")
    t = OpenAITranscriber("sk-test", "gpt-transcribe", prompt="Вигадане Озеро, котедж")
    assert t.transcribe(str(f), "audio/webm") == "Хочу котедж"
    assert sent["model"] == "gpt-transcribe" and "Вигадане Озеро" in sent["prompt"]


def test_prompt_unclear_voice_answered_in_ukrainian():
    from app.prompts import build_system_prompt
    p = build_system_prompt(make_settings())
    assert "transcript looks like nonsense" in p and "answer in Ukrainian" in p
