import pytest
from fastapi.testclient import TestClient

import base64

from app.web import create_app
from app.worker import Worker

from .conftest import make_settings


class CountingBot:
    def __init__(self, db=None):
        self.calls = []
        self.db = db

    def handle_batch(self, cid, inputs):
        from app.agent import TurnResult
        self.calls.append(inputs)
        text = " | ".join(i.text for i in inputs)
        self.db.add_message(cid, "user", [{"type": "text", "text": i.text} for i in inputs])
        self.db.add_message(cid, "assistant", [{"type": "text", "text": f"echo {text}"}])
        return TurnResult(replies=[f"echo {text}"])


@pytest.fixture
def client(db, tmp_path):
    bot = CountingBot(db)
    settings = make_settings(max_messages_per_minute=3, media_dir=str(tmp_path))
    worker = Worker(db, bot, None, debounce_seconds=0, media_dir=tmp_path)
    app = create_app(settings, db, bot, worker, run_background=False)
    with TestClient(app) as c:
        c.bot, c.worker = bot, worker
        yield c


def login(c):
    r = c.post("/login", data={"password": "secret-pass"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def new_conv(c, phone="+380441112233"):
    return c.post("/api/conversations", json={"phone": phone}).json()["conversation_id"]


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


def test_chat_requires_login(client):
    r = client.post("/api/conversations", json={"phone": "+380441112233"})
    assert r.status_code == 401
    assert client.get("/", follow_redirects=False).status_code == 303


def test_wrong_password_gives_no_session(client):
    r = client.post("/login", data={"password": "nope"}, follow_redirects=False)
    assert r.headers["location"] == "/login?error=1"
    assert "ra_session" not in r.cookies
    assert client.post("/api/conversations", json={"phone": "+380441112233"}).status_code == 401


def test_forged_cookie_rejected(client):
    client.cookies.set("ra_session", "9999999999.deadbeef")
    assert client.post("/api/conversations", json={"phone": "+380441112233"}).status_code == 401


def test_same_message_twice_processed_once(client):
    login(client)
    cid = new_conv(client)
    body = {"conversation_id": cid, "message_id": "msg-00000001", "text": "Привіт"}
    assert client.post("/api/chat", json=body).json() == {"queued": True}
    assert client.post("/api/chat", json=body).json()["duplicate"] is True
    client.worker.run_due()
    assert len(client.bot.calls) == 1 and client.bot.calls[0][0].text == "Привіт"


def test_reply_appears_after_worker_runs(client):
    login(client)
    cid = new_conv(client)
    client.post("/api/chat", json={"conversation_id": cid, "message_id": "msg-00000010", "text": "Привіт"})
    before = client.get(f"/api/conversations/{cid}/messages").json()
    assert before["pending"] is True and before["messages"][-1]["text"] == "Привіт"
    client.worker.run_due()
    after = client.get(f"/api/conversations/{cid}/messages").json()
    assert after["pending"] is False and after["messages"][-1] == {"from": "bot", "text": "echo Привіт"}


def test_rate_limit_per_phone(client, db):
    login(client)
    cid = new_conv(client)
    for i in range(3):
        db.add_inbox(cid, "text", f"m{i}")  # 3 messages in the last minute
    r = client.post("/api/chat", json={"conversation_id": cid, "message_id": "msg-00000002", "text": "ще"})
    assert r.status_code == 429 and "Too many" in r.json()["detail"]


def test_bad_phone_rejected(client):
    login(client)
    r = client.post("/api/conversations", json={"phone": "+38abc0671112"})
    assert r.status_code == 422


def test_messages_endpoint_hides_tool_calls(client, db):
    login(client)
    cid = new_conv(client)
    db.add_message(cid, "user", [{"type": "text", "text": "Привіт"}])
    db.add_message(cid, "assistant", [{"type": "tool_use", "id": "1", "name": "find_free_units", "input": {}}])
    db.add_message(cid, "user", [{"type": "tool_result", "tool_use_id": "1", "content": "secret tool data"}])
    db.add_message(cid, "assistant", [{"type": "text", "text": "Вітаю"}])
    msgs = client.get(f"/api/conversations/{cid}/messages").json()["messages"]
    assert msgs == [{"from": "guest", "text": "Привіт"}, {"from": "bot", "text": "Вітаю"}]


def test_app_refuses_to_start_without_secrets(db):
    with pytest.raises(RuntimeError):
        create_app(make_settings(test_password=""), db, CountingBot(), None)


def test_photos_are_public_and_served(client):
    r = client.get("/photos/cabin/1.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert client.get("/photos/../../app/config.py").status_code == 404


PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def test_photo_upload_is_saved_and_queued(client, tmp_path):
    login(client)
    cid = new_conv(client)
    r = client.post("/api/chat", json={"conversation_id": cid, "message_id": "msg-00000020", "kind": "image",
                                       "media": base64.b64encode(PNG_1PX).decode(), "media_type": "image/png"})
    assert r.status_code == 200
    files = list((tmp_path / cid).iterdir())
    assert len(files) == 1 and files[0].read_bytes() == PNG_1PX
    assert client.get(f"/api/conversations/{cid}/messages").json()["messages"][-1]["text"] == "📷 Photo"


def test_fake_image_rejected(client):
    login(client)
    cid = new_conv(client)
    r = client.post("/api/chat", json={"conversation_id": cid, "message_id": "msg-00000021", "kind": "image",
                                       "media": base64.b64encode(b"<?php evil ?>").decode(), "media_type": "image/png"})
    assert r.status_code == 415


def test_unsupported_media_type_rejected(client):
    login(client)
    cid = new_conv(client)
    r = client.post("/api/chat", json={"conversation_id": cid, "message_id": "msg-00000022", "kind": "voice",
                                       "media": base64.b64encode(b"x").decode(), "media_type": "application/pdf"})
    assert r.status_code == 415
