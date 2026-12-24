"""Bot's own Postgres: conversations, messages, handoffs, reserves, LLM usage.

All SQL uses parameters (%s). Never f-strings with data.
"""
import json
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

SCHEMA = """
create table if not exists conversations (
    id uuid primary key,
    phone text not null,
    channel text not null default 'web',
    state jsonb not null default '{}'::jsonb,
    checkout_date date,
    created_at timestamptz not null default now(),
    last_message_at timestamptz not null default now()
);
create index if not exists conversations_phone_idx on conversations (phone);

create table if not exists messages (
    id bigserial primary key,
    conversation_id uuid not null references conversations(id) on delete cascade,
    role text not null,
    content jsonb not null,
    created_at timestamptz not null default now()
);
create index if not exists messages_conv_idx on messages (conversation_id, id);
-- expand: allow 'media' rows (photos sent to the guest)
alter table messages drop constraint if exists messages_role_check;
alter table messages add constraint messages_role_check
    check (role in ('user', 'assistant', 'system_note', 'media', 'notice'));

-- Idempotency: one incoming message id (WhatsApp wamid or web client id) is processed once.
create table if not exists processed_messages (
    message_id text primary key,
    conversation_id uuid references conversations(id) on delete cascade,
    reply jsonb,
    created_at timestamptz not null default now()
);

create table if not exists handoffs (
    id bigserial primary key,
    conversation_id uuid not null references conversations(id) on delete cascade,
    reason text not null,
    summary text not null,
    created_at timestamptz not null default now()
);

create table if not exists reserves (
    id bigserial primary key,
    conversation_id uuid not null references conversations(id) on delete cascade,
    external_id text,
    unit text not null,
    date_from date not null,
    date_to date not null,
    people int not null,
    guest_name text not null,
    price numeric,
    is_test boolean not null,
    created_at timestamptz not null default now()
);

-- Incoming guest items waiting for the debounce (several quick messages -> one bot turn).
create table if not exists inbox (
    id bigserial primary key,
    conversation_id uuid not null references conversations(id) on delete cascade,
    kind text not null check (kind in ('text', 'image', 'voice', 'other')),
    text text not null default '',
    media_path text,
    media_type text,
    created_at timestamptz not null default now(),
    processed_at timestamptz
);
create index if not exists inbox_pending_idx on inbox (conversation_id) where processed_at is null;

alter table handoffs add column if not exists media jsonb not null default '[]'::jsonb;

alter table conversations add column if not exists wa_user_id text not null default '';
alter table conversations add column if not exists guest_name text not null default '';
alter table inbox add column if not exists media_id text;
alter table reserves add column if not exists hold_until date;
alter table reserves add column if not exists reminded_at timestamptz;

create table if not exists outbox (
    id bigserial primary key,
    conversation_id uuid not null references conversations(id) on delete cascade,
    recipient jsonb not null,
    message jsonb not null,
    media_path text,
    to_admin boolean not null default false,
    attempts int not null default 0,
    next_attempt_at timestamptz not null default now(),
    sent_at timestamptz,
    failed_at timestamptz,
    wamid text,
    error text,
    created_at timestamptz not null default now()
);
create index if not exists outbox_pending_idx on outbox (id) where sent_at is null and failed_at is null;
create index if not exists outbox_wamid_idx on outbox (wamid);

-- Metrics, no guest data.
create table if not exists turns (
    id bigserial primary key,
    wait_seconds numeric(10, 2) not null,
    tokens int not null,
    llm_calls int not null,
    cost_usd numeric(12, 6) not null,
    created_at timestamptz not null default now()
);
create index if not exists turns_created_idx on turns (created_at);
create table if not exists http_errors (
    id bigserial primary key,
    status int not null,
    path text not null,
    created_at timestamptz not null default now()
);

create table if not exists flags (
    key text primary key,
    value text not null,
    updated_at timestamptz not null default now()
);

create table if not exists llm_usage (
    id bigserial primary key,
    conversation_id uuid references conversations(id) on delete set null,
    model text not null,
    input_tokens int not null,
    output_tokens int not null,
    cache_read_tokens int not null default 0,
    cache_write_tokens int not null default 0,
    cost_usd numeric(12, 6) not null,
    created_at timestamptz not null default now()
);
create index if not exists llm_usage_created_idx on llm_usage (created_at);
"""


class Database:
    def __init__(self, url: str):
        self.url = url

    @contextmanager
    def conn(self):
        with psycopg.connect(self.url, row_factory=dict_row, connect_timeout=5) as c:
            yield c

    def init_schema(self) -> None:
        with self.conn() as c:
            c.execute(SCHEMA)

    # --- conversations -------------------------------------------------
    def create_conversation(self, phone: str, channel: str = "web") -> str:
        cid = str(uuid.uuid4())
        with self.conn() as c:
            c.execute("insert into conversations (id, phone, channel) values (%s, %s, %s)", (cid, phone, channel))
        return cid

    def get_conversation(self, cid: str) -> dict | None:
        with self.conn() as c:
            return c.execute("select * from conversations where id = %s", (cid,)).fetchone()

    def update_state(self, cid: str, state: dict) -> None:
        with self.conn() as c:
            c.execute("update conversations set state = %s where id = %s", (Jsonb(state), cid))

    def set_checkout(self, cid: str, checkout: date) -> None:
        # Keep the latest checkout: retention counts from it.
        with self.conn() as c:
            c.execute(
                "update conversations set checkout_date = greatest(coalesce(checkout_date, %s), %s) where id = %s",
                (checkout, checkout, cid),
            )

    # --- messages ------------------------------------------------------
    def add_message(self, cid: str, role: str, content: list | str) -> None:
        with self.conn() as c:
            c.execute(
                "insert into messages (conversation_id, role, content) values (%s, %s, %s)",
                (cid, role, Jsonb(content)),
            )
            c.execute("update conversations set last_message_at = now() where id = %s", (cid,))

    def get_messages(self, cid: str) -> list[dict]:
        with self.conn() as c:
            return c.execute(
                "select role, content, created_at from messages where conversation_id = %s order by id", (cid,)
            ).fetchall()

    def count_user_messages(self, phone: str, since: datetime) -> int:
        with self.conn() as c:
            row = c.execute(
                """select count(*) as n from inbox i join conversations cv on cv.id = i.conversation_id
                   where cv.phone = %s and i.created_at >= %s""",
                (phone, since),
            ).fetchone()
            return row["n"]

    # --- whatsapp --------------------------------------------------------
    def receive(self, m, max_per_minute: int, max_per_day: int) -> str:
        """Stores one incoming WhatsApp message in one transaction. Returns queued | duplicate | limited."""
        with self.conn() as c:
            c.execute("select pg_advisory_xact_lock(hashtext(%s))", (m.user_id or m.phone,))
            if c.execute("select 1 from processed_messages where message_id = %s", (m.id,)).fetchone():
                return "duplicate"
            row = c.execute(
                """select id::text as cid from conversations where channel = 'whatsapp'
                   and ((%(p)s <> '' and phone = %(p)s) or (%(u)s <> '' and wa_user_id = %(u)s))
                   order by created_at desc limit 1""", {"p": m.phone, "u": m.user_id}).fetchone()
            if row:
                cid = row["cid"]
                c.execute(
                    """update conversations set phone = coalesce(nullif(%s, ''), phone),
                       wa_user_id = coalesce(nullif(%s, ''), wa_user_id),
                       guest_name = coalesce(nullif(%s, ''), guest_name) where id = %s""",
                    (m.phone, m.user_id, m.name, cid))
            else:
                cid = str(uuid.uuid4())
                c.execute("insert into conversations (id, phone, channel, wa_user_id, guest_name) "
                          "values (%s, %s, 'whatsapp', %s, %s)", (cid, m.phone, m.user_id, m.name))
            new = c.execute("insert into processed_messages (message_id, conversation_id) values (%s, %s) "
                            "on conflict (message_id) do nothing returning message_id", (m.id, cid)).fetchone()
            if new is None:
                return "duplicate"
            n = c.execute(
                """select count(*) filter (where created_at > now() - interval '1 minute') as minute, count(*) as day
                   from inbox where conversation_id = %s and created_at > now() - interval '1 day'""", (cid,)).fetchone()
            if n["minute"] >= max_per_minute or n["day"] >= max_per_day:
                return "limited"
            c.execute("insert into inbox (conversation_id, kind, text, media_id, media_type) values (%s, %s, %s, %s, %s)",
                      (cid, m.kind, m.text, m.media_id, m.media_type))
            return "queued"

    def set_media_path(self, inbox_id: int, path: str) -> None:
        with self.conn() as c:
            c.execute("update inbox set media_path = %s where id = %s", (path, inbox_id))

    def enqueue(self, cid: str, recipient: dict, messages: list[dict], to_admin: bool = False,
                media_path: str | None = None) -> None:
        with self.conn() as c:
            for m in messages:
                c.execute("insert into outbox (conversation_id, recipient, message, media_path, to_admin) "
                          "values (%s, %s, %s, %s, %s)", (cid, Jsonb(recipient), Jsonb(m), media_path, to_admin))

    def outbox_due(self) -> list[dict]:
        """The oldest unsent message of every recipient: the order inside one chat is kept."""
        with self.conn() as c:
            return c.execute(
                """select * from (select distinct on (recipient) * from outbox
                       where sent_at is null and failed_at is null order by recipient, id) q
                   where next_attempt_at <= now() order by id""").fetchall()

    def outbox_sent(self, row_id: int, wamid: str) -> None:
        with self.conn() as c:
            c.execute("update outbox set sent_at = now(), wamid = %s, error = null where id = %s", (wamid, row_id))

    def outbox_failed(self, row_id: int, error: str, retry_in: int | None) -> None:
        with self.conn() as c:
            c.execute(
                """update outbox set attempts = attempts + 1, error = %s, sent_at = null, wamid = null,
                   next_attempt_at = now() + make_interval(secs => %s),
                   failed_at = case when %s then now() end where id = %s""",
                (error, retry_in or 0, retry_in is None, row_id))

    def outbox_drop_attachment(self, row_id: int, template: str) -> None:
        with self.conn() as c:
            c.execute("update outbox set media_path = null, message = jsonb_set(message, '{template,name}', %s) where id = %s",
                      (Jsonb(template), row_id))

    def outbox_by_wamid(self, wamid: str) -> dict | None:
        with self.conn() as c:
            return c.execute("select * from outbox where wamid = %s", (wamid,)).fetchone()

    def reserves_to_remind(self, today: date, hold_until: date) -> list[dict]:
        with self.conn() as c:
            return c.execute(
                """select r.* from reserves r join conversations cv on cv.id = r.conversation_id
                   where cv.channel = 'whatsapp' and r.hold_until = %s and r.reminded_at is null and r.date_from > %s
                   and not exists (select 1 from handoffs h where h.conversation_id = r.conversation_id
                                   and h.reason in ('payment', 'cancel') and h.created_at >= r.created_at)
                   order by r.id""", (hold_until, today)).fetchall()

    def save_reminder(self, cid: str, reserve_ids: list[int], text: str, recipient: dict, message: dict) -> None:
        with self.conn() as c:
            c.execute("update reserves set reminded_at = now() where id = any(%s)", (reserve_ids,))
            c.execute("insert into messages (conversation_id, role, content) values (%s, 'notice', %s)", (cid, Jsonb(text)))
            c.execute("insert into outbox (conversation_id, recipient, message) values (%s, %s, %s)",
                      (cid, Jsonb(recipient), Jsonb(message)))

    def list_chats(self, limit: int = 200) -> list[dict]:
        with self.conn() as c:
            return c.execute(
                """select cv.id::text as id, cv.phone, cv.channel, cv.last_message_at,
                   coalesce((select guest_name from reserves r where r.conversation_id = cv.id order by r.id desc limit 1),
                            cv.guest_name) as name,
                   (select reason from handoffs h where h.conversation_id = cv.id order by h.id desc limit 1) as reason
                   from conversations cv
                   where exists (select 1 from inbox i where i.conversation_id = cv.id)
                   order by cv.last_message_at desc limit %s""", (limit,)).fetchall()

    # --- inbox / debounce ------------------------------------------------
    def add_inbox(self, cid: str, kind: str, text: str = "", media_path: str | None = None,
                  media_type: str | None = None, at: datetime | None = None) -> int:
        with self.conn() as c:
            return c.execute(
                """insert into inbox (conversation_id, kind, text, media_path, media_type, created_at)
                   values (%s, %s, %s, %s, %s, coalesce(%s, now())) returning id""",
                (cid, kind, text, media_path, media_type, at),
            ).fetchone()["id"]

    def due_conversations(self, quiet_seconds: float, now: datetime | None = None) -> list[str]:
        """Conversations whose newest pending item is older than the debounce window."""
        with self.conn() as c:
            rows = c.execute(
                """select conversation_id::text as cid from inbox where processed_at is null
                   group by conversation_id
                   having max(created_at) <= coalesce(%s, now()) - make_interval(secs => %s)""",
                (now, quiet_seconds),
            ).fetchall()
            return [r["cid"] for r in rows]

    def take_inbox(self, cid: str) -> list[dict]:
        with self.conn() as c:
            return c.execute(
                """update inbox set processed_at = now() where conversation_id = %s and processed_at is null
                   returning id, kind, text, media_id, media_path, media_type, created_at""",
                (cid,),
            ).fetchall()

    def pending_inbox(self, cid: str) -> list[dict]:
        with self.conn() as c:
            return c.execute(
                "select kind, text from inbox where conversation_id = %s and processed_at is null order by id",
                (cid,),
            ).fetchall()

    def media_paths(self, cid: str, kind: str = "image") -> list[str]:
        with self.conn() as c:
            rows = c.execute(
                """select media_path from inbox where conversation_id = %s and kind = %s
                   and media_path is not null order by id""", (cid, kind)).fetchall()
            return [r["media_path"] for r in rows]

    # --- idempotency ---------------------------------------------------
    def claim_message(self, message_id: str, cid: str) -> bool:
        """True if this message id is new (we must process it). False if it was seen before."""
        with self.conn() as c:
            row = c.execute(
                "insert into processed_messages (message_id, conversation_id) values (%s, %s) "
                "on conflict (message_id) do nothing returning message_id",
                (message_id, cid),
            ).fetchone()
            return row is not None

    def save_reply(self, message_id: str, reply: dict) -> None:
        with self.conn() as c:
            c.execute("update processed_messages set reply = %s where message_id = %s", (Jsonb(reply), message_id))

    def get_reply(self, message_id: str) -> dict | None:
        with self.conn() as c:
            row = c.execute("select reply from processed_messages where message_id = %s", (message_id,)).fetchone()
            return row["reply"] if row else None

    # --- handoffs / reserves --------------------------------------------
    def add_handoff(self, cid: str, reason: str, summary: str, media: list[str] | None = None) -> int:
        with self.conn() as c:
            return c.execute(
                "insert into handoffs (conversation_id, reason, summary, media) values (%s, %s, %s, %s) returning id",
                (cid, reason, summary, Jsonb(media or [])),
            ).fetchone()["id"]

    def add_reserve(self, cid: str, external_id: str | None, unit: str, date_from: date, date_to: date,
                    people: int, guest_name: str, price, is_test: bool, hold_until: date | None = None) -> int:
        with self.conn() as c:
            return c.execute(
                """insert into reserves (conversation_id, external_id, unit, date_from, date_to, people,
                   guest_name, price, is_test, hold_until)
                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id""",
                (cid, external_id, unit, date_from, date_to, people, guest_name, price, is_test, hold_until),
            ).fetchone()["id"]

    def reserves(self, cid: str) -> list[dict]:
        with self.conn() as c:
            return c.execute("select * from reserves where conversation_id = %s order by id", (cid,)).fetchall()

    # --- flags / monitoring ----------------------------------------------
    def get_flag(self, key: str) -> str:
        with self.conn() as c:
            row = c.execute("select value from flags where key = %s", (key,)).fetchone()
            return row["value"] if row else ""

    def set_flag(self, key: str, value: str) -> None:
        with self.conn() as c:
            c.execute("insert into flags (key, value) values (%s, %s) on conflict (key) do update "
                      "set value = excluded.value, updated_at = now()", (key, value))

    def add_turn(self, last_message_at: datetime, tokens: int, llm_calls: int, cost: float) -> None:
        with self.conn() as c:
            c.execute("insert into turns (wait_seconds, tokens, llm_calls, cost_usd) "
                      "values (greatest(extract(epoch from now() - %s), 0), %s, %s, %s)",
                      (last_message_at, tokens, llm_calls, cost))

    def save_http_errors(self, rows: list[tuple]) -> None:
        with self.conn() as c:
            for row in rows:
                c.execute("insert into http_errors (created_at, status, path) values (%s, %s, %s)", row)

    def wait_p95(self, minutes: int) -> tuple[int, float]:
        with self.conn() as c:
            r = c.execute("select count(*) as n, percentile_cont(0.95) within group (order by wait_seconds) as p95 "
                          "from turns where created_at > now() - make_interval(mins => %s)", (minutes,)).fetchone()
            return r["n"], float(r["p95"] or 0)

    def unsent_admin_notifications(self, minutes: int) -> int:
        with self.conn() as c:
            return c.execute("select count(*) as n from outbox where to_admin and sent_at is null "
                             "and created_at < now() - make_interval(mins => %s) and created_at > now() - interval '1 day'",
                             (minutes,)).fetchone()["n"]

    def day_stats(self, start: datetime, end: datetime) -> dict:
        p = {"a": start, "b": end}
        with self.conn() as c:
            d = c.execute(
                """select
                   (select count(distinct i.conversation_id) from inbox i join conversations v on v.id = i.conversation_id
                    where v.channel = 'whatsapp' and i.created_at >= %(a)s and i.created_at < %(b)s) as whatsapp,
                   (select count(distinct i.conversation_id) from inbox i join conversations v on v.id = i.conversation_id
                    where v.channel = 'web' and i.created_at >= %(a)s and i.created_at < %(b)s) as web,
                   (select count(*) from inbox where created_at >= %(a)s and created_at < %(b)s) as messages,
                   (select count(*) from reserves where not is_test and created_at >= %(a)s and created_at < %(b)s) as reserves,
                   (select count(*) from reserves where is_test and created_at >= %(a)s and created_at < %(b)s) as test_reserves,
                   (select count(*) from outbox where failed_at >= %(a)s and failed_at < %(b)s) as failed,
                   (select coalesce(sum(cost_usd), 0)::float from llm_usage
                    where created_at >= %(a)s and created_at < %(b)s) as cost""", p).fetchone()
            d |= c.execute(
                """select percentile_cont(array[0.5, 0.95]) within group (order by wait_seconds::float) as wait,
                   percentile_cont(array[0.5, 0.95]) within group (order by tokens) filter (where tokens > 0) as tokens,
                   (select count(*) from http_errors where created_at >= %(a)s and created_at < %(b)s) as errors
                   from turns where created_at >= %(a)s and created_at < %(b)s""", p).fetchone()
            d["handoffs"] = c.execute("select reason, count(*) as n from handoffs where created_at >= %(a)s "
                                      "and created_at < %(b)s group by reason order by n desc", p).fetchall()
            return d

    # --- usage -----------------------------------------------------------
    def add_usage(self, cid: str | None, model: str, usage: dict, cost: float) -> None:
        with self.conn() as c:
            c.execute(
                """insert into llm_usage (conversation_id, model, input_tokens, output_tokens,
                   cache_read_tokens, cache_write_tokens, cost_usd) values (%s, %s, %s, %s, %s, %s, %s)""",
                (cid, model, usage.get("input_tokens", 0), usage.get("output_tokens", 0),
                 usage.get("cache_read_tokens", 0), usage.get("cache_write_tokens", 0), cost),
            )

    def cost_since(self, since: datetime) -> float:
        with self.conn() as c:
            row = c.execute("select coalesce(sum(cost_usd), 0) as s from llm_usage where created_at >= %s",
                            (since,)).fetchone()
            return float(row["s"])

    def conversation_cost(self, cid: str) -> float:
        with self.conn() as c:
            row = c.execute("select coalesce(sum(cost_usd), 0) as s from llm_usage where conversation_id = %s",
                            (cid,)).fetchone()
            return float(row["s"])

    # --- retention -------------------------------------------------------
    def purge_old(self, today: date, days_after_checkout: int) -> list[str]:
        """Delete chats N days after checkout; chats without a booking N days after the last message.
        Returns deleted conversation ids (their media folders must be removed too)."""
        cutoff = today - timedelta(days=days_after_checkout)
        with self.conn() as c:
            rows = c.execute(
                """delete from conversations
                   where coalesce(checkout_date, (last_message_at at time zone 'Europe/Kyiv')::date) < %s
                   returning id::text as cid""",
                (cutoff,),
            ).fetchall()
            c.execute("delete from processed_messages where created_at < now() - interval '30 days'")
            c.execute("delete from turns where created_at < now() - interval '90 days'")
            c.execute("delete from http_errors where created_at < now() - interval '90 days'")
            return [r["cid"] for r in rows]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
