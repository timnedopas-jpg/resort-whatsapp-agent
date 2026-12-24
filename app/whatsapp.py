"""WhatsApp Cloud API: webhook signature, parsing of incoming messages, sending."""
import hashlib
import hmac
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path

import httpx

GRAPH = "https://graph.facebook.com"
MAX_WEBHOOK_BYTES = 3 * 1024 * 1024
MAX_MEDIA_BYTES = 16 * 1024 * 1024
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
PDF = "application/pdf"
IGNORED_TYPES = {"reaction", "system", "edit", "revoke", "ephemeral"}


def valid_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header[7:].encode(), expected.encode())


@dataclass
class Incoming:
    id: str
    phone: str          # "+380..." or "" if WhatsApp hides the number (username users)
    user_id: str
    name: str
    kind: str           # text | image | voice | other
    text: str = ""
    media_id: str | None = None
    media_type: str | None = None


def _phone(value) -> str:
    digits = str(value or "")
    return f"+{digits}" if re.fullmatch(r"[1-9][0-9]{7,14}", digits) else ""


def _content(m: dict) -> tuple[str, str, str | None, str | None]:
    t = m.get("type")
    if t == "text":
        return "text", m["text"]["body"], None, None
    if t == "button":
        return "text", m["button"]["text"], None, None
    if t == "interactive":
        reply = m["interactive"].get("button_reply") or m["interactive"].get("list_reply") or {}
        return "text", reply.get("title", ""), None, None
    if t in ("image", "audio", "document"):
        media = m[t]
        media_type = str(media.get("mime_type", "")).split(";")[0].strip().lower()
        if t == "audio":
            return "voice", "", media["id"], media_type
        if media_type in IMAGE_TYPES or media_type == PDF:
            return "image", media.get("caption", ""), media["id"], media_type
    return "other", str(t), None, None


def parse(payload: dict, phone_number_id: str) -> tuple[list[Incoming], list[dict]]:
    """Returns guest messages and delivery failures [{"id", "error"}]. Events of other numbers are skipped."""
    incoming, failures = [], []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            if change.get("field") != "messages" or (value.get("metadata") or {}).get("phone_number_id") != phone_number_id:
                continue
            contacts = value.get("contacts") or []
            for m in value.get("messages") or []:
                if m.get("type") in IGNORED_TYPES or not m.get("id"):
                    continue
                user_id = m.get("from_user_id") or ""
                contact = next((c for c in contacts if c.get("wa_id") and c.get("wa_id") == m.get("from")
                                or user_id and c.get("user_id") == user_id), {})
                phone = _phone(m.get("from"))
                if not phone and not user_id:
                    continue
                try:
                    kind, text, media_id, media_type = _content(m)
                except (KeyError, TypeError):
                    kind, text, media_id, media_type = "other", str(m.get("type")), None, None
                incoming.append(Incoming(m["id"], phone, user_id, str((contact.get("profile") or {}).get("name", ""))[:60],
                                         kind, text[:2000], media_id, media_type))
            for s in value.get("statuses") or []:
                if s.get("status") == "failed":
                    errors = s.get("errors") or [{}]
                    failures.append({"id": s.get("id"), "error": f"{errors[0].get('code')}: {errors[0].get('title')}"})
    return incoming, failures


class SendError(Exception):
    def __init__(self, message: str, retry: bool):
        super().__init__(message)
        self.retry = retry


class WhatsAppClient:
    def __init__(self, token: str, phone_number_id: str, version: str, timeout: float = 15.0):
        self.base = f"{GRAPH}/{version}"
        self.phone_number_id = phone_number_id
        self.headers = {"Authorization": f"Bearer {token}"}
        self.timeout = timeout

    def _request(self, method: str, url: str, **kw) -> httpx.Response:
        try:
            r = httpx.request(method, url, headers=self.headers, timeout=self.timeout, **kw)
        except httpx.HTTPError as exc:
            raise SendError(type(exc).__name__, retry=True)
        if r.status_code >= 400:
            try:
                e = r.json().get("error", {})
                text = f"{r.status_code} {e.get('code')}: {e.get('message')}"
            except ValueError:
                text = str(r.status_code)
            raise SendError(text[:300], retry=r.status_code == 429 or r.status_code >= 500)
        return r

    def send(self, to: dict, message: dict) -> str:
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", **to, **message}
        r = self._request("POST", f"{self.base}/{self.phone_number_id}/messages", json=body)
        return r.json()["messages"][0]["id"]

    def upload(self, path: str) -> str:
        p = Path(path)
        media_type = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        r = self._request("POST", f"{self.base}/{self.phone_number_id}/media",
                          data={"messaging_product": "whatsapp", "type": media_type},
                          files={"file": (p.name, p.read_bytes(), media_type)})
        return r.json()["id"]

    def download(self, media_id: str) -> bytes:
        info = self._request("GET", f"{self.base}/{media_id}",
                             params={"phone_number_id": self.phone_number_id}).json()
        if int(info.get("file_size") or 0) > MAX_MEDIA_BYTES:
            raise SendError("file too large", retry=False)
        data = self._request("GET", info["url"]).content
        if not data or len(data) > MAX_MEDIA_BYTES:
            raise SendError("empty or too large file", retry=False)
        return data


def recipient(phone: str, user_id: str) -> dict:
    return {"to": phone.lstrip("+")} if phone else {"recipient": user_id}


def text_message(text: str) -> dict:
    # WhatsApp bold is *x*, the model writes **x**.
    return {"type": "text", "text": {"preview_url": False, "body": re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)[:4096]}}


def image_message(url: str, caption: str = "") -> dict:
    return {"type": "image", "image": {"link": url, **({"caption": caption} if caption else {})}}


def template_message(name: str, language: str, params: list[str]) -> dict:
    # Template parameters must be one line without long runs of spaces.
    clean = [re.sub(r"\s+", " ", str(p)).strip() or "—" for p in params]
    return {"type": "template", "template": {"name": name, "language": {"code": language}, "components": [
        {"type": "body", "parameters": [{"type": "text", "text": p} for p in clean]}]}}


def with_header(message: dict, kind: str, media_id: str) -> dict:
    """kind: image | document"""
    media = {"id": media_id, **({"filename": "receipt.pdf"} if kind == "document" else {})}
    t = message["template"]
    header = {"type": "header", "parameters": [{"type": kind, kind: media}]}
    return {"type": "template", "template": {**t, "components": [header, *t["components"]]}}
