from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import agent
from app.monitor import ErrorCounter, Monitor

from .conftest import make_settings, response, text_block
from .test_reliability import FakeTelegram, at
from .test_whatsapp import hook, msg, rig  # noqa: F401


def monitor(db, tg=None, errors=None):
    return Monitor(make_settings(), db, tg or FakeTelegram(), errors)


def add_turns(db, waits, tokens=10_000, minutes_ago=5):
    with db.conn() as c:
        for w in waits:
            c.execute("insert into turns (wait_seconds, tokens, llm_calls, cost_usd, created_at) "
                      "values (%s, %s, 1, 0.001, now() - make_interval(mins => %s))", (w, tokens, minutes_ago))


# --- 5xx ----------------------------------------------------------------------
def client_with_errors(r):
    errors = ErrorCounter()
    from app.web import create_app
    app = create_app(r.bot.s, r.db, r.bot, r.worker, run_background=False, outbox=r.outbox,
                     monitor=monitor(r.db, errors=errors))
    r.client = TestClient(app, raise_server_exceptions=False)
    return errors


def test_server_errors_are_counted_and_guest_errors_are_not(rig, db, monkeypatch):  # noqa: F811
    r = rig()
    errors = client_with_errors(r)
    r.client.get("/nothing-here")
    assert r.post(hook(msg()), signature="sha256=bad").status_code == 401
    assert errors.recent(300) == 0
    monkeypatch.setattr(r.db, "receive", lambda *a: 1 / 0)
    for i in range(2):
        assert r.post(hook(msg(f"m{i}"))).status_code == 500
    assert errors.recent(300) == 2


def test_health_failures_are_left_to_the_watchdog(rig, db, monkeypatch):  # noqa: F811
    r = rig()
    errors = client_with_errors(r)
    monkeypatch.setattr(r.db, "conn", lambda: 1 / 0)
    assert r.client.get("/health").status_code == 503
    assert errors.recent(300) == 0


def test_alert_on_three_errors_in_five_minutes(db, monkeypatch, caplog):
    at(monkeypatch, 12)
    now = [1000.0]
    errors = ErrorCounter(clock=lambda: now[0])
    m = monitor(db, errors=errors)
    errors.add(500, "/webhook"), errors.add(503, "/webhook")
    m.tick()
    now[0] += 301
    errors.add(500, "/webhook"), errors.add(500, "/webhook")
    m.tick()
    assert "5xx" not in caplog.text
    errors.add(502, "/api/chat")
    m.tick()
    assert "5xx errors in 5 minutes: 3" in caplog.text and "/webhook" in caplog.text


def test_errors_survive_a_restart_in_the_summary(db, monkeypatch):
    at(monkeypatch, 12)
    errors = ErrorCounter()
    errors.add(500, "/webhook")
    m = monitor(db, errors=errors)
    m.tick(), m.tick()
    assert "5xx errors: 1" in monitor(db).summary(datetime.now(agent.KYIV))


def test_errors_are_kept_while_the_database_is_down(db, monkeypatch):
    at(monkeypatch, 12)
    errors = ErrorCounter()
    errors.add(500, "/webhook")
    m = monitor(db, errors=errors)
    real = db.save_http_errors
    monkeypatch.setattr(db, "save_http_errors", lambda rows: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        m.tick()
    monkeypatch.setattr(db, "save_http_errors", real)
    m.tick()
    assert "5xx errors: 1" in m.summary(datetime.now(agent.KYIV))


# --- waiting time ---------------------------------------------------------------
@pytest.mark.parametrize("waits,minutes,alert", [
    ([8] * 10 + [100, 100], 5, True),
    ([8] * 12, 5, False),
    ([100] * 4, 5, False),
    ([100] * 10, 61, False)])
def test_p95_alert(db, monkeypatch, caplog, waits, minutes, alert):
    at(monkeypatch, 12)
    add_turns(db, waits, minutes_ago=minutes)
    monitor(db).tick()
    assert ("P95" in caplog.text) is alert


# --- tokens -----------------------------------------------------------------------
def test_turn_is_measured(rig, db):  # noqa: F811
    r = rig(response(text_block("Вітаю"), inp=9000, out=100))
    r.post(hook(msg()))
    with db.conn() as c:
        c.execute("update inbox set created_at = now() - interval '7 seconds'")
    r.turn()
    with db.conn() as c:
        t = c.execute("select * from turns").fetchone()
    assert t["tokens"] == 9100 and t["llm_calls"] == 1 and 7 <= float(t["wait_seconds"]) < 9 and float(t["cost_usd"]) > 0


def test_expensive_answer_is_an_alert(rig, db, caplog):  # noqa: F811
    r = rig(response(text_block("a"), inp=59_000, out=100), response(text_block("b"), inp=60_500, out=100))
    r.post(hook(msg("1")))
    r.turn()
    assert "expensive answer" not in caplog.text
    r.post(hook(msg("2")))
    r.turn()
    assert "60600 tokens" in caplog.text


def test_answers_without_the_model_do_not_spoil_token_metrics(rig, db):  # noqa: F811
    r = rig()
    db.set_flag("maintenance", "x")
    r.post(hook(msg()))
    r.turn()
    add_turns(db, [8], tokens=10_000)
    assert "Tokens per answer: median 10 000" in monitor(db).summary(datetime.now(agent.KYIV))


def test_summary_without_data(db):
    text = monitor(db).summary(datetime.now(agent.KYIV))
    assert "Answer time: no data" in text and "5xx errors: 0" in text


def test_old_metrics_are_deleted(db):
    add_turns(db, [8], minutes_ago=91 * 24 * 60)
    add_turns(db, [8])
    db.save_http_errors([(datetime.now(timezone.utc) - timedelta(days=91), 500, "/x")])
    db.purge_old(datetime.now().date(), 5)
    with db.conn() as c:
        assert c.execute("select (select count(*) from turns) as t, (select count(*) from http_errors) as e").fetchone() \
            == {"t": 1, "e": 0}
