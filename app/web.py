"""WhatsApp webhook and the password-protected website: test chat and read-only chats for administrators."""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import whatsapp as wa
from .agent import Bot, kyiv_today, mask_phone
from .config import Settings
from .db import Database, utc_now
from .monitor import Monitor
from .outbox import Outbox
from .worker import Worker

log = logging.getLogger("web")
STATIC = Path(__file__).parent / "static"
COOKIE = "ra_session"
SESSION_HOURS = 12
PHONE_RE = re.compile(r"^\+[0-9]{8,15}$")
CID_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
MAX_MEDIA_BYTES = 5 * 1024 * 1024
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
AUDIO_TYPES = {"audio/webm": "webm", "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/mpeg": "mp3",
               "audio/ogg": "ogg", "audio/wav": "wav"}


class NewConversation(BaseModel):
    phone: str = Field(min_length=9, max_length=16)


class MaintenanceIn(BaseModel):
    on: bool


class ChatIn(BaseModel):
    conversation_id: str = Field(min_length=36, max_length=36)
    message_id: str = Field(min_length=8, max_length=64)
    text: str = Field(default="", max_length=2000)
    kind: str = Field(default="text", pattern="^(text|image|voice)$")
    media: str = Field(default="", max_length=7_200_000)        # base64, decoded size checked below
    media_type: str = Field(default="", max_length=40)


def _image_signature_ok(data: bytes, media_type: str) -> bool:
    return ((media_type == "image/jpeg" and data[:3] == b"\xff\xd8\xff")
            or (media_type == "image/png" and data[:8] == b"\x89PNG\r\n\x1a\n")
            or (media_type == "image/gif" and data[:4] == b"GIF8")
            or (media_type == "image/webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP"))


def _sign(secret: str, value: str) -> str:
    return hmac.new(secret.encode(), value.encode(), hashlib.sha256).hexdigest()


def make_session(secret: str) -> str:
    expires = str(int(time.time()) + SESSION_HOURS * 3600)
    return f"{expires}.{_sign(secret, expires)}"


def valid_session(secret: str, token: str | None) -> bool:
    if not token or "." not in token:
        return False
    expires, sig = token.split(".", 1)
    if not hmac.compare_digest(sig, _sign(secret, expires)):
        return False
    return expires.isdigit() and int(expires) > time.time()


def _guest_display(text: str, kind: str = "text") -> str:
    if text.startswith("[Гість надіслав PDF"):
        return "📄 PDF" + text.split("]", 1)[-1]
    if kind == "image" or text.startswith("[Гість надіслав фото"):
        return "📷 Photo"
    if kind == "voice":
        return "🎤 Voice (transcribing…)"
    if text.startswith("[Голосове повідомлення гостя"):
        return "🎤 Voice: " + text.split("«", 1)[-1].rstrip("»]")
    if text.startswith("[Гість надіслав голосове"):
        return "🎤 Voice (not recognized)"
    return text


def create_app(settings: Settings, db: Database, bot: Bot, worker: Worker, run_background: bool = True,
               outbox: Outbox | None = None, monitor: Monitor | None = None) -> FastAPI:
    if not settings.test_password or len(settings.session_secret) < 32:
        raise RuntimeError("TEST_PASSWORD and SESSION_SECRET (32+ chars) must be set in .env")
    media_root = Path(settings.media_dir)

    async def purge_loop():
        while True:
            try:
                n = await run_in_threadpool(worker.purge, kyiv_today(), settings.retention_days_after_checkout)
                log.info("retention purge: %s conversations deleted", n)
            except Exception as exc:
                log.error("purge failed: %s", type(exc).__name__)
            await asyncio.sleep(6 * 3600)

    async def debounce_loop():
        while True:
            try:
                await run_in_threadpool(worker.run_due)
            except Exception as exc:
                log.error("debounce loop: %s", type(exc).__name__)
            await asyncio.sleep(1)

    async def monitor_loop():
        while True:
            await asyncio.sleep(60)
            try:
                await run_in_threadpool(monitor.tick)
            except Exception as exc:
                log.error("monitor loop: %s", type(exc).__name__)

    async def outbox_loop():
        ticks = 0
        while True:
            try:
                if ticks % 600 == 0:
                    await run_in_threadpool(outbox.remind_unpaid)
                await run_in_threadpool(outbox.flush)
            except Exception as exc:
                log.error("outbox loop: %s", type(exc).__name__)
            ticks += 1
            await asyncio.sleep(1)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.init_schema()
        loops = [purge_loop, debounce_loop] + ([outbox_loop] if outbox else []) + ([monitor_loop] if monitor else [])
        tasks = [asyncio.create_task(loop()) for loop in loops] if run_background else []
        yield
        for t in tasks:
            t.cancel()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    if monitor:
        @app.middleware("http")
        async def count_errors(request: Request, call_next):
            def count(status: int) -> None:
                if status >= 500 and request.url.path != "/health":   # /health is watched by the standby
                    monitor.errors.add(status, getattr(request.scope.get("route"), "path", "unknown"))
            try:
                resp = await call_next(request)
            except Exception:
                count(500)
                raise
            count(resp.status_code)
            return resp

    # Cottage photos are public (generated illustrations); WhatsApp must be able to fetch them.
    app.mount("/photos", StaticFiles(directory=STATIC / "photos"), name="photos")

    def require_auth(request: Request) -> None:
        if not valid_session(settings.session_secret, request.cookies.get(COOKIE)):
            raise HTTPException(status_code=401, detail="login required")

    @app.get("/health")
    def health():
        try:
            with db.conn() as c:
                c.execute("select 1")
        except Exception:
            return JSONResponse({"status": "db_down"}, status_code=503)
        return {"status": "ok", "test_mode": settings.test_mode}

    @app.get("/webhook")
    def webhook_verify(request: Request):
        q = request.query_params
        token = q.get("hub.verify_token", "")
        if outbox is None or q.get("hub.mode") != "subscribe" \
                or not hmac.compare_digest(token.encode(), settings.wa_verify_token.encode()):
            raise HTTPException(403, "forbidden")
        return PlainTextResponse(q.get("hub.challenge", ""))

    @app.post("/webhook")
    async def webhook(request: Request):
        if outbox is None:
            raise HTTPException(404, "not found")
        if int(request.headers.get("content-length") or 0) > wa.MAX_WEBHOOK_BYTES:
            raise HTTPException(413, "too large")
        body = await request.body()
        if not wa.valid_signature(settings.wa_app_secret, body, request.headers.get("x-hub-signature-256")):
            raise HTTPException(401, "bad signature")
        try:
            incoming, failures = wa.parse(json.loads(body), settings.wa_phone_number_id)
        except (ValueError, AttributeError, TypeError) as exc:
            log.error("webhook not parsed: %s", type(exc).__name__)
            return {"ok": True}
        # A database error gives 500 here, then Meta sends the same webhook again.
        await run_in_threadpool(store, incoming, failures)
        return {"ok": True}

    def store(incoming: list, failures: list) -> None:
        for m in incoming:
            if m.phone and m.phone == settings.admin_phone:
                log.info("message from the administrator's number ignored")
                continue
            status = db.receive(m, settings.max_messages_per_minute, settings.max_messages_per_day)
            log.info("whatsapp %s phone=%s kind=%s", status, mask_phone(m.phone), m.kind)
        for f in failures:
            outbox.delivery_failed(f["id"], f["error"])

    @app.get("/chats")
    @app.get("/c/{cid}")
    def chats_page(request: Request, cid: str = ""):
        if not valid_session(settings.session_secret, request.cookies.get(COOKIE)):
            return RedirectResponse("/login?next=" + quote(request.url.path), status_code=303)
        return FileResponse(STATIC / "chats.html")

    @app.get("/api/chats")
    def chats(request: Request):
        require_auth(request)
        return {"chats": db.list_chats(), "maintenance": bool(db.get_flag("maintenance"))}

    @app.post("/api/maintenance")
    def maintenance(body: MaintenanceIn, request: Request):
        require_auth(request)
        if body.on != bool(db.get_flag("maintenance")):
            db.set_flag("maintenance", utc_now().isoformat() if body.on else "")
            if body.on:
                log.error("maintenance mode is ON")
            else:
                log.error("maintenance mode is OFF, the bot answers as usual")
        return {"maintenance": body.on}

    @app.get("/api/media/{cid}/{name}")
    def media(cid: str, name: str, request: Request):
        require_auth(request)
        path = media_root / cid / name
        if not CID_RE.fullmatch(cid) or not re.fullmatch(r"[0-9a-f]{32}\.[a-z0-9]{2,4}", name) or not path.is_file():
            raise HTTPException(404, "not found")
        return FileResponse(path, headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})

    @app.get("/")
    def index(request: Request):
        if not valid_session(settings.session_secret, request.cookies.get(COOKIE)):
            return RedirectResponse("/login", status_code=303)
        return FileResponse(STATIC / "chat.html")

    @app.get("/login")
    def login_page():
        return FileResponse(STATIC / "login.html")

    @app.post("/login")
    async def login(request: Request):
        # Parse the urlencoded form by hand (no extra dependency for one field).
        raw = (await request.body())[:2048].decode("utf-8", "replace")
        form = parse_qs(raw)
        password = form.get("password", [""])[0]
        target = form.get("next", ["/"])[0]
        if target != "/chats" and not (target.startswith("/c/") and CID_RE.fullmatch(target[3:])):
            target = "/"
        if not hmac.compare_digest(password.encode(), settings.test_password.encode()):
            await asyncio.sleep(1.0)  # slows down guessing
            return RedirectResponse("/login?error=1" + ("" if target == "/" else "&next=" + quote(target)), status_code=303)
        resp = RedirectResponse(target, status_code=303)
        resp.set_cookie(COOKIE, make_session(settings.session_secret), max_age=SESSION_HOURS * 3600,
                        httponly=True, secure=settings.cookie_secure, samesite="lax")  # lax: links from WhatsApp must open
        return resp

    @app.post("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    @app.post("/api/conversations")
    def new_conversation(body: NewConversation, request: Request):
        require_auth(request)
        if not PHONE_RE.match(body.phone):
            raise HTTPException(422, "phone must look like +380XXXXXXXXX")
        cid = db.create_conversation(body.phone, channel="web")
        log.info("new test conversation %s phone=%s", cid[:8], mask_phone(body.phone))
        return {"conversation_id": cid, "test_mode": settings.test_mode}

    @app.get("/api/conversations/{cid}/messages")
    def messages(cid: str, request: Request):
        require_auth(request)
        if not CID_RE.fullmatch(cid) or db.get_conversation(cid) is None:
            raise HTTPException(404, "not found")
        out = []
        for r in db.get_messages(cid):
            c = r["content"]
            if r["role"] == "user" and isinstance(c, list) and c and all(b.get("type") in ("text", "image_ref") for b in c):
                for b in c:
                    if b.get("type") == "text" and b.get("text", "").strip():
                        out.append({"from": "guest", "text": _guest_display(b["text"])})
                    elif b.get("type") == "image_ref":
                        out[-1]["media"] = f"/api/media/{cid}/{Path(b['path']).name}"
                continue
            if r["role"] == "system_note":
                out.append({"from": "note", "text": c})
                continue
            if r["role"] == "notice":
                out.append({"from": "bot", "text": c})
                continue
            if r["role"] == "media":
                out.append({"from": "photos", "caption": c.get("caption"), "urls": c.get("urls", [])})
                continue
            if not isinstance(c, list):
                continue
            texts = [b["text"] for b in c if b.get("type") == "text"
                     and b.get("text", "").strip() not in ("", "-")]
            if texts:
                out.append({"from": "guest" if r["role"] == "user" else "bot", "text": "\n".join(texts)})
        pending = db.pending_inbox(cid)
        for p in pending:
            out.append({"from": "guest", "text": _guest_display(p["text"], p["kind"]), "pending": True})
        return {"messages": out, "pending": len(pending) > 0 or cid in worker.in_flight,
                "cost_usd": round(db.conversation_cost(cid), 5)}

    @app.post("/api/chat")
    def chat(body: ChatIn, request: Request):
        require_auth(request)
        conv = db.get_conversation(body.conversation_id)
        if conv is None:
            raise HTTPException(404, "conversation not found")
        if body.kind == "text" and not body.text.strip():
            raise HTTPException(422, "empty message")

        media_path, media_type = None, None
        if body.kind in ("image", "voice"):
            allowed = IMAGE_TYPES if body.kind == "image" else AUDIO_TYPES
            media_type = body.media_type.split(";")[0].strip().lower()
            if media_type not in allowed:
                raise HTTPException(415, "unsupported media type")
            try:
                data = base64.b64decode(body.media, validate=True)
            except ValueError:
                raise HTTPException(422, "bad media encoding")
            if not data or len(data) > MAX_MEDIA_BYTES:
                raise HTTPException(413, "file too large (max 5 MB)")
            if body.kind == "image" and not _image_signature_ok(data, media_type):
                raise HTTPException(415, "file is not a valid image")

        # Idempotency: the same message id is queued once.
        if not db.claim_message(body.message_id, body.conversation_id):
            return {"queued": True, "duplicate": True}

        now = utc_now()
        if db.count_user_messages(conv["phone"], now - timedelta(minutes=1)) >= settings.max_messages_per_minute \
                or db.count_user_messages(conv["phone"], now - timedelta(days=1)) >= settings.max_messages_per_day:
            raise HTTPException(429, "Too many messages. Please try again a little later.")

        if media_type:
            folder = media_root / body.conversation_id
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{uuid.uuid4().hex}.{(IMAGE_TYPES | AUDIO_TYPES)[media_type]}"
            path.write_bytes(data)
            media_path = str(path)
        db.add_inbox(body.conversation_id, body.kind, body.text.strip(), media_path, media_type)
        return {"queued": True}

    return app
