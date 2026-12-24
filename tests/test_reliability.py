import logging
import os
from datetime import datetime

from fastapi.testclient import TestClient

from app import agent, whatsapp as wa
from app.monitor import Monitor
from app.standby import Standby, Watchdog, create_standby
from app.telegram import AlertHandler, setup_logging
from app.texts import MAINTENANCE

from .conftest import make_settings, response, text_block
from .test_whatsapp import GUEST, JPEG, PAY, WA, FakeWA, count, hook, login, msg, rig  # noqa: F401


class FakeTelegram:
    def __init__(self, ok=True):
        self.sent, self.ok = [], ok

    def send(self, text):
        self.sent.append(text)
        return self.ok


# --- maintenance mode ---------------------------------------------------------
def test_maintenance_answers_without_the_model_and_calls_admin_once(rig, db):
    r = rig(response(text_block("Вітаю")))
    login(r)
    assert r.client.post("/api/maintenance", json={"on": True}).json() == {"maintenance": True}
    for i in range(2):
        r.post(hook(msg(f"m{i}", body="Є вільні котеджі?")))
        r.turn()
    assert r.texts() == [MAINTENANCE["uk"]] * 2 and r.llm.calls == [] and len(r.admin()) == 1
    r.wa.files["f"] = JPEG
    r.post(hook(msg("p", type_="image", id="f", mime_type="image/jpeg")))
    r.turn()
    assert r.admin()[-1]["name"] == "admin_call_guest_photo"
    r.client.post("/api/maintenance", json={"on": False})
    r.post(hook(msg("m9")))
    r.turn()
    assert r.texts()[-1] == "Вітаю"


def test_maintenance_speaks_english_and_needs_login(rig, db):
    r = rig()
    assert r.client.post("/api/maintenance", json={"on": True}).status_code == 401
    db.set_flag("maintenance", "x")
    r.post(hook(msg(body="hello")))
    r.turn()
    assert r.texts() == [MAINTENANCE["en"]]


# --- standby ------------------------------------------------------------------
class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


def make_standby():
    client, tg, clock = FakeWA(), FakeTelegram(), Clock()
    return Standby(make_settings(**WA), client, tg, clock, sleep=lambda s: None), client, tg, clock


def guest(id_, text="Привіт", kind="text", phone="+" + GUEST):
    return wa.Incoming(id_, phone, "UA.42", "Тарас", kind, text)


def test_standby_answers_and_notifies_without_spam():
    s, client, _, clock = make_standby()
    s.handle([guest("1"), guest("1"), guest("2")])
    kinds = [m["type"] for _, m in client.sent]
    assert kinds == ["text", "template"] and client.sent[0][1]["text"]["body"] == MAINTENANCE["uk"]
    s.handle([guest("3", "", "image")])
    assert [m["type"] for _, m in client.sent][2:] == ["template"]
    clock.now += 601
    s.handle([guest("4")])
    assert client.sent[-1][1]["type"] == "text"


def test_standby_ignores_admin_and_reports_failed_sending():
    s, client, tg, _ = make_standby()
    s.handle([guest("1", phone="+380440000001")])
    assert client.sent == []
    client.errors = [wa.SendError("503", retry=True)] * 4
    s.handle([guest("2")])
    assert len(tg.sent) == 1 and len(client.sent) == 1


def test_standby_webhook_checks_signature():
    import hashlib, hmac, json
    s, client, _, _ = make_standby()
    c = TestClient(create_standby(s.s, s))
    body = json.dumps(hook(msg())).encode()
    assert c.post("/webhook", content=body).status_code == 401
    sig = "sha256=" + hmac.new(WA["wa_app_secret"].encode(), body, hashlib.sha256).hexdigest()
    assert c.post("/webhook", content=body, headers={"X-Hub-Signature-256": sig}).status_code == 200
    assert len(client.sent) == 2
    assert TestClient(create_standby(s.s, None)).post("/webhook", content=b"{}").status_code == 404


# --- watchdog -----------------------------------------------------------------
def test_watchdog_reports_down_and_up_once(tmp_path):
    (tmp_path / "bot_x.dump").write_bytes(b"1")
    tg, healthy = FakeTelegram(), [True]
    w = Watchdog(tg, lambda: healthy[0], str(tmp_path))
    w.tick()
    healthy[0] = False
    w.tick(), w.tick()
    assert tg.sent == []
    w.tick(), w.tick()
    assert len(tg.sent) == 1 and "is down" in tg.sent[0]
    healthy[0] = True
    w.tick(), w.tick()
    assert len(tg.sent) == 2 and "works again" in tg.sent[1]


def test_watchdog_reports_missing_and_old_backup(tmp_path):
    tg = FakeTelegram()
    w = Watchdog(tg, lambda: True, str(tmp_path))
    w.tick()
    assert "No fresh backup" in tg.sent[0]
    f = tmp_path / "bot_x.dump"
    f.write_bytes(b"1")
    w.tick()
    old = datetime.now().timestamp() - 27 * 3600
    os.utime(f, (old, old))
    w.tick()
    assert len(tg.sent) == 3


# --- alerts, summary ------------------------------------------------------------
def test_errors_go_to_telegram_without_repeats():
    tg, clock = FakeTelegram(), Clock()
    h = AlertHandler(tg, clock)
    logger = logging.getLogger("t.alerts")
    logger.addHandler(h)
    for i in range(3):
        logger.error("boom %s", i)
    logger.warning("not an alert")
    clock.now += 1801
    logger.error("boom %s", 9)
    h.queue.join()
    logger.removeHandler(h)
    assert len(tg.sent) == 2 and "boom 0" in tg.sent[0] and "boom 9" in tg.sent[1]


def test_httpx_does_not_log_urls_with_the_token():
    setup_logging()
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


def at(monkeypatch, hour):
    now = datetime.now(agent.KYIV).replace(hour=hour, minute=5)
    monkeypatch.setattr("app.monitor.kyiv_now", lambda: now)


def test_summary_once_a_day_and_repeated_if_not_sent(rig, db, monkeypatch):
    r = rig(response(PAY), response(text_block("-")))
    r.post(hook(msg(body="оплатив")))
    r.turn()
    tg = FakeTelegram(ok=False)
    m = Monitor(make_settings(), db, tg)
    at(monkeypatch, 20)
    m.tick()
    assert tg.sent == []
    at(monkeypatch, 21)
    m.tick()
    tg.ok = True
    m.tick(), m.tick()
    assert len(tg.sent) == 2
    assert "Guests in WhatsApp: 1" in tg.sent[1] and "квитанцію" in tg.sent[1] and GUEST not in tg.sent[1]


def test_spending_and_unsent_notifications_are_errors(db, monkeypatch, caplog):
    at(monkeypatch, 12)
    cid = db.create_conversation("+1", "whatsapp")
    db.add_usage(cid, "m", {}, 2.5)
    db.enqueue(cid, {"to": "1"}, [wa.text_message("x")], to_admin=True)
    with db.conn() as c:
        c.execute("update outbox set created_at = now() - interval '11 minutes'")
    m = Monitor(make_settings(), db, FakeTelegram())
    m.tick(), m.tick()
    text = caplog.text
    assert text.count("LLM spending") == 1 and "notifications not delivered: 1" in text
