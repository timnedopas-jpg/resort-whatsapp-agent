"""WhatsApp channel on stubs: nothing is sent to real people."""
import hashlib
import hmac
import json
from datetime import date, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import agent, whatsapp as wa
from app.config import check_whatsapp
from app.outbox import RETRY_SECONDS, Outbox
from app.web import create_app
from app.worker import Worker

from .conftest import FakeLLM, FakeBooking, consented, make_settings, response, text_block, tool_block

SECRET, NUMBER, GUEST = "app-secret", "111", "380441112233"
WA = dict(wa_token="t", wa_phone_number_id=NUMBER, wa_app_secret=SECRET, wa_verify_token="verify",
          public_url="https://bot.example")
JPEG = b"\xff\xd8\xff" + b"0" * 50


class FakeWA:
    def __init__(self):
        self.sent, self.uploads, self.errors, self.files = [], [], [], {}

    def send(self, to, message):
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((to, message))
        return f"wamid.out{len(self.sent)}"

    def upload(self, path):
        self.uploads.append(path)
        return "media-1"

    def download(self, media_id):
        value = self.files[media_id]
        if isinstance(value, Exception):
            raise value
        return value


class Rig:
    def __init__(self, db, make_bot, tmp_path, llm, booking=None, **settings):
        self.db, self.llm, self.wa = db, llm, FakeWA()
        self.bot = make_bot(llm, booking or FakeBooking(), media_dir=str(tmp_path), **WA, **settings)
        self.worker = Worker(db, self.bot, None, 0, tmp_path, self.wa)
        self.outbox = Outbox(db, self.wa)
        self.client = TestClient(create_app(self.bot.s, db, self.bot, self.worker, run_background=False, outbox=self.outbox))

    def post(self, payload, signature=None):
        body = json.dumps(payload).encode()
        sig = signature or "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        return self.client.post("/webhook", content=body, headers={"X-Hub-Signature-256": sig})

    def turn(self):
        self.worker.run_due(now=datetime.now().astimezone() + timedelta(seconds=1))
        while self.outbox.flush():
            pass

    def texts(self, to=GUEST):
        return [m["text"]["body"] for t, m in self.wa.sent if t.get("to") == to and m["type"] == "text"]

    def admin(self):
        return [m["template"] for t, m in self.wa.sent if t == {"to": "380440000001"}]


@pytest.fixture
def rig(db, make_bot, tmp_path):
    return lambda *responses, **kw: Rig(db, make_bot, tmp_path, FakeLLM(list(responses)), **kw)


def msg(id_="wamid.1", type_="text", sender=GUEST, **content):
    m = {"id": id_, "type": type_, "timestamp": "1", **({"from": sender} if sender else {}), "from_user_id": "UA.42"}
    return {**m, type_: content or {"body": "Добрий день"}}


def hook(*messages, statuses=None, number=NUMBER):
    value = {"messaging_product": "whatsapp", "metadata": {"phone_number_id": number},
             "contacts": [{"wa_id": GUEST, "user_id": "UA.42", "profile": {"name": "Тарас"}}]}
    if messages:
        value["messages"] = list(messages)
    if statuses:
        value["statuses"] = statuses
    return {"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{"field": "messages", "value": value}]}]}


def body_params(template):
    return [p["text"] for p in next(c for c in template["components"] if c["type"] == "body")["parameters"]]


def count(db, table):
    with db.conn() as c:
        return c.execute(f"select count(*) as n from {table}").fetchone()["n"]


def test_verify_handshake(rig):
    c = rig().client
    q = {"hub.mode": "subscribe", "hub.challenge": "777"}
    assert c.get("/webhook", params={**q, "hub.verify_token": "verify"}).text == "777"
    assert c.get("/webhook", params={**q, "hub.verify_token": "wrong"}).status_code == 403


def test_bad_or_missing_signature_is_401(rig, db):
    r = rig()
    assert r.post(hook(msg()), signature="sha256=" + "0" * 64).status_code == 401
    assert r.client.post("/webhook", content=b"{}").status_code == 401
    assert count(db, "inbox") == 0


def test_message_gets_an_answer(rig, db):
    r = rig(response(text_block("**Вітаю!**")))
    assert r.post(hook(msg())).status_code == 200
    r.turn()
    assert r.texts() == ["*Вітаю!*"]
    with db.conn() as c:
        conv = c.execute("select phone, channel, guest_name from conversations").fetchone()
    assert conv == {"phone": "+" + GUEST, "channel": "whatsapp", "guest_name": "Тарас"}


def test_same_webhook_twice_gives_one_reserve(rig, db):
    find = tool_block("find_free_units", {"date_from": "2027-01-10", "date_to": "2027-01-12", "people": 2}, "f")
    res = tool_block("create_reserve", {"unit": "c2", "date_from": "2027-01-10", "date_to": "2027-01-12", "people": 2,
                                        "guest_name": "Шевченко Тарас"}, "r")
    sb = FakeBooking()
    r = rig(response(find), response(res), response(text_block("-")), booking=sb, test_mode=False, payment_details="IBAN")
    cid = consented(db, "+" + GUEST)
    with db.conn() as c:
        c.execute("update conversations set channel = 'whatsapp' where id = %s", (cid,))
    for _ in range(3):
        assert r.post(hook(msg(body="Шевченко Тарас"))).status_code == 200
    r.turn()
    r.post(hook(msg(body="Шевченко Тарас")))
    r.turn()
    assert len(sb.reserve_calls) == 1 and sb.reserve_calls[0]["phone"] == "+" + GUEST
    assert sum("IBAN" in t for t in r.texts()) == 1


def test_several_messages_go_to_one_conversation_and_one_turn(rig, db):
    r = rig(response(text_block("ok")))
    r.post(hook(msg("a", body="Привіт")))
    r.post(hook(msg("b", body="є вільні?")))
    r.turn()
    assert count(db, "conversations") == 1 and len(r.llm.calls) == 1


def test_other_number_and_admin_and_reactions_are_ignored(rig, db):
    r = rig()
    r.post(hook(msg(), number="999"))
    r.post(hook(msg(sender="380440000001")))
    r.post(hook(msg(type_="reaction", emoji="👍")))
    assert count(db, "inbox") == 0


def test_garbage_payload_is_accepted_and_skipped(rig, db):
    r = rig()
    for p in ([], {"entry": [None]}, {"entry": [{"changes": [{"field": "messages", "value": None}]}]}, hook({"id": "x"})):
        assert r.post(p).status_code == 200
    assert count(db, "inbox") == 0


def test_database_error_gives_500_so_meta_retries(rig, monkeypatch):
    r = rig()
    monkeypatch.setattr(r.db, "receive", lambda *a: 1 / 0)
    r.client = TestClient(r.client.app, raise_server_exceptions=False)
    assert r.post(hook(msg())).status_code == 500


def test_webhook_is_off_without_settings(db, make_bot, tmp_path):
    bot = make_bot(FakeLLM(), media_dir=str(tmp_path))
    c = TestClient(create_app(bot.s, db, bot, Worker(db, bot, None, 0, tmp_path), run_background=False))
    assert c.post("/webhook", content=b"{}").status_code == 404
    assert c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": ""}).status_code == 403


def test_half_filled_settings_are_an_error():
    assert check_whatsapp(make_settings()) is False and check_whatsapp(make_settings(**WA)) is True
    with pytest.raises(RuntimeError):
        check_whatsapp(make_settings(wa_token="t"))


def test_rate_limit(rig, db):
    r = rig(max_messages_per_minute=2)
    for i in range(5):
        r.post(hook(msg(f"m{i}")))
    assert count(db, "inbox") == 2


def test_photos_are_sent_as_public_links_in_order(rig):
    r = rig(response(tool_block("send_photos", {"type": "sauna"}, "p")), response(text_block("Ось фото")))
    r.post(hook(msg(body="фото лазні")))
    r.turn()
    kinds = [m["type"] for _, m in r.wa.sent]
    assert kinds == ["image"] * 4 + ["text"]
    first = r.wa.sent[0][1]["image"]
    assert first["link"].startswith("https://bot.example/photos/sauna/") and first["caption"] == "Хатинка з сауною"


PAY = tool_block("handoff_to_admin", {"reason": "payment", "summary": "Квитанція\n1750 грн"}, "h")


@pytest.mark.parametrize("type_,mime,data,template,header,block", [
    ("image", "image/jpeg", JPEG, "admin_call_guest_photo", "image", "image"),
    ("document", "application/pdf", b"%PDF-1.4", "admin_call_guest_pdf", "document", "document")])
def test_receipt_goes_to_the_admin_with_the_file(rig, type_, mime, data, template, header, block):
    r = rig(response(PAY), response(text_block("-")))
    r.wa.files["m1"] = data
    r.post(hook(msg(type_=type_, id="m1", mime_type=mime)))
    r.turn()
    assert any(b["type"] == block for b in r.llm.calls[0]["messages"][-1]["content"])
    (t,) = r.admin()
    assert t["name"] == template and t["components"][0]["parameters"][0][header]["id"] == "media-1"
    name, phone, reason, booking, link = body_params(t)
    assert name.startswith("Тарас") and phone == "+" + GUEST and "1750" in reason and "\n" not in reason
    assert booking == "немає" and link.startswith("https://bot.example/c/")
    assert len(r.texts()) == 1


def test_failed_media_download_asks_to_send_again(rig, monkeypatch):
    monkeypatch.setattr("app.worker.time.sleep", lambda s: None)
    r = rig(response(text_block("Надішліть ще раз")))
    r.wa.files["m1"] = wa.SendError("503", retry=True)
    r.post(hook(msg(type_="image", id="m1", mime_type="image/jpeg")))
    r.turn()
    assert "не вдалося завантажити" in r.llm.calls[0]["messages"][-1]["content"][0]["text"]


def test_test_website_never_notifies_the_admin(rig, db):
    r = rig(response(PAY), response(text_block("-")))
    r.bot.handle(db.create_conversation("+380441112233"), "оплатив")
    assert count(db, "handoffs") == 1 and count(db, "outbox") == 0


def due_now(db):
    with db.conn() as c:
        c.execute("update outbox set next_attempt_at = now()")


def test_admin_notification_is_retried_until_sent(rig, db):
    r = rig(response(PAY), response(text_block("-")))
    r.post(hook(msg(body="оплатив")))
    r.worker.run_due(now=datetime.now().astimezone() + timedelta(seconds=1))
    r.wa.errors = [wa.SendError("400 132001: no template", retry=False), wa.SendError("503", retry=True)]
    r.outbox.flush()
    assert r.admin() == []
    r.outbox.flush()
    due_now(db)
    r.outbox.flush()
    due_now(db)
    r.outbox.flush()
    assert len(r.admin()) == 1


def test_async_delivery_failure_requeues_only_the_admin(rig, db):
    r = rig(response(PAY), response(text_block("-")))
    r.post(hook(msg(body="оплатив")))
    r.turn()
    with db.conn() as c:
        ids = {row["to_admin"]: row["wamid"] for row in c.execute("select to_admin, wamid from outbox").fetchall()}
    failed = [{"id": i, "status": "failed", "errors": [{"code": 131026, "title": "Undeliverable"}]} for i in ids.values()]
    r.post(hook(statuses=failed))
    due_now(db)
    r.turn()
    assert len(r.admin()) == 2 and len(r.texts()) == 1


def test_order_is_kept_and_other_chats_are_not_blocked(rig, db):
    r = rig()
    a, b = db.create_conversation("+1", "whatsapp"), db.create_conversation("+2", "whatsapp")
    db.enqueue(a, {"to": "1"}, [wa.text_message("a1"), wa.text_message("a2")])
    db.enqueue(b, {"to": "2"}, [wa.text_message("b1")])
    r.wa.errors = [wa.SendError("503", retry=True)]
    r.outbox.flush()
    r.outbox.flush()
    assert r.texts("1") == [] and r.texts("2") == ["b1"]
    due_now(db)
    r.turn()
    assert r.texts("1") == ["a1", "a2"]


def test_gives_up_after_all_attempts(rig, db):
    r = rig()
    db.enqueue(db.create_conversation("+1", "whatsapp"), {"to": "1"}, [wa.text_message("x")])
    r.wa.errors = [wa.SendError("503", retry=True)] * 20
    for _ in range(20):
        r.outbox.flush()
        due_now(db)
    assert len(r.wa.errors) == 20 - len(RETRY_SECONDS) - 1


def test_hidden_phone_gets_answers_but_no_reserve(rig, db):
    find = tool_block("find_free_units", {"date_from": "2027-01-10", "date_to": "2027-01-12", "people": 2}, "f")
    res = tool_block("create_reserve", {"unit": "c2", "date_from": "2027-01-10", "date_to": "2027-01-12", "people": 2,
                                        "guest_name": "Шевченко Тарас"}, "r")
    sb = FakeBooking()
    r = rig(response(text_block("Котедж 3000 грн")), response(find), response(res), response(text_block("Ваш номер?")),
            booking=sb, test_mode=False)
    r.post(hook(msg("a", sender=None)))
    r.turn()
    with db.conn() as c:
        cid = str(c.execute("select id from conversations").fetchone()["id"])
    db.add_message(cid, "notice", make_settings().consent_text)
    r.post(hook(msg("b", sender=None, body="Шевченко Тарас")))
    r.turn()
    assert sb.reserve_calls == [] and r.wa.sent[-1][0] == {"recipient": "UA.42"}
    assert "hidden_phone" in r.llm.calls[-1]["messages"][-1]["content"][0]["content"]


def reserve_row(db, hold=date(2026, 12, 24), d_from=date(2027, 1, 10), phone="+" + GUEST, lang="uk", channel="whatsapp"):
    cid = db.create_conversation(phone, channel)
    db.update_state(cid, {"lang": lang})
    for unit in ("c2", "c4"):
        db.add_reserve(cid, "w1", unit, d_from, date(2027, 1, 12), 2, "Т", 3000, False, hold)
    return cid


def at(monkeypatch, hour):
    monkeypatch.setattr("app.outbox.kyiv_now", lambda: datetime(2026, 12, 23, hour, 0, tzinfo=agent.KYIV))


def test_reminder_once_for_all_cottages_a_day_before(rig, db, monkeypatch):
    r = rig()
    cid = reserve_row(db)
    at(monkeypatch, 9)
    assert r.outbox.remind_unpaid() == 0
    at(monkeypatch, 10)
    assert r.outbox.remind_unpaid() == 1 and r.outbox.remind_unpaid() == 0
    r.turn()
    (to, m), = r.wa.sent
    assert to == {"to": GUEST} and m["template"]["name"] == "guest_payment_reminder"
    assert body_params(m["template"]) == ["10.01.27–12.01.27", "24.12.26"]
    assert "Нагадування" in db.get_messages(cid)[-1]["content"]


def test_reminder_is_not_sent_when_not_needed(rig, db, monkeypatch):
    r = rig()
    at(monkeypatch, 12)
    db.add_handoff(reserve_row(db), "payment", "чек")
    db.add_handoff(reserve_row(db), "cancel", "скасував")
    reserve_row(db, hold=date(2026, 12, 25))
    reserve_row(db, d_from=date(2026, 12, 23))
    reserve_row(db, channel="web")
    assert r.outbox.remind_unpaid() == 0


def login(r):
    r.client.cookies.clear()
    r.client = TestClient(r.client.app, base_url="https://testserver")
    return r.client.post("/login", data={"password": "secret-pass"}, follow_redirects=False)


def test_admin_pages_need_a_password(rig, db):
    r = rig()
    cid = db.create_conversation("+1", "whatsapp")
    assert r.client.get(f"/c/{cid}", follow_redirects=False).headers["location"] == f"/login?next=/c/{cid}"
    assert r.client.get("/api/chats").status_code == 401
    assert r.client.get(f"/api/media/{cid}/{'0' * 32}.jpg").status_code == 401


def test_admin_reads_chat_and_receipt(rig, db):
    r = rig(response(PAY), response(text_block("-")))
    r.wa.files["m1"] = JPEG
    r.post(hook(msg(type_="image", id="m1", mime_type="image/jpeg")))
    r.turn()
    login(r)
    (chat,) = r.client.get("/api/chats").json()["chats"]
    assert chat["name"] == "Тарас" and chat["reason"] == "payment"
    messages = r.client.get(f"/api/conversations/{chat['id']}/messages").json()["messages"]
    assert r.client.get(messages[0]["media"]).content == JPEG
    assert r.client.get(f"/api/media/{chat['id']}/..%2f..%2fsecret").status_code == 404


def test_login_redirect_is_never_external(rig, db):
    r = rig()
    cid = db.create_conversation("+1", "whatsapp")
    for target, expected in ((f"/c/{cid}", f"/c/{cid}"), ("/chats", "/chats"), ("https://evil.example", "/"),
                             ("//evil.example", "/"), ("/c/../x", "/")):
        resp = r.client.post("/login", data={"password": "secret-pass", "next": target}, follow_redirects=False)
        assert resp.headers["location"] == expected


def test_client_request_format_and_errors(monkeypatch):
    calls = []

    def fake(method, url, headers, timeout, **kw):
        calls.append((method, url, headers, kw))
        return httpx.Response(status, json=answer, request=httpx.Request(method, url))
    monkeypatch.setattr(wa.httpx, "request", fake)
    c = wa.WhatsAppClient("tok", NUMBER, "v26.0")
    status, answer = 200, {"messages": [{"id": "wamid.9"}]}
    assert c.send({"to": GUEST}, wa.text_message("hi")) == "wamid.9"
    method, url, headers, kw = calls[0]
    assert url == "https://graph.facebook.com/v26.0/111/messages" and headers["Authorization"] == "Bearer tok"
    assert kw["json"]["messaging_product"] == "whatsapp" and kw["json"]["to"] == GUEST
    for status, retry in ((400, False), (429, True), (503, True)):
        answer = {"error": {"code": 1, "message": "x"}}
        with pytest.raises(wa.SendError) as e:
            c.send({"to": GUEST}, wa.text_message("hi"))
        assert e.value.retry is retry


def test_rejected_attachment_falls_back_to_text_with_link(rig, db):
    r = rig(response(PAY), response(text_block("-")))
    r.wa.files["m1"] = JPEG
    r.post(hook(msg(type_="image", id="m1", mime_type="image/jpeg")))
    r.worker.run_due(now=datetime.now().astimezone() + timedelta(seconds=1))
    r.wa.upload = lambda path: (_ for _ in ()).throw(wa.SendError("400 bad file", retry=False))
    r.outbox.flush()
    due_now(db)
    r.outbox.flush()
    (t,) = r.admin()
    assert t["name"] == "admin_call_guest" and len(t["components"]) == 1
