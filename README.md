# Resort WhatsApp Agent

An AI agent that answers resort guests in WhatsApp: finds free cabins with exact prices, makes a 3-day reserve, takes the payment receipt and hands the guest over to a human when needed.

> Based on a bot I am building for a real resort and published with the owner's permission. **Everything here is fictional**: the resort, prices, rules, phones, photos and the booking system. The real client's data and git history are not included.

<img src="docs/chat.png" width="420" alt="Guest chat"> <img src="docs/admin.png" width="560" alt="Read-only chats for administrators">

## The idea: the model proposes, the code decides

The model talks to the guest and picks a tool. It cannot make a reserve just because it said so. The code refuses unless:

- the unit came back from the search for the same dates and number of people;
- the guest saw the price and the consent text **before** their last message;
- the request did not come from an unconfirmed voice message;
- the phone is the WhatsApp sender, never a number from the text.

## Architecture

```mermaid
flowchart LR
    G[Guest in WhatsApp] --> M[Meta Cloud API]
    M -- signed webhook --> C[Caddy, HTTPS]
    C --> A[FastAPI app]
    C -. app is down .-> S[Standby container]
    A --> I[(Postgres: inbox, chats, outbox, metrics)]
    I -- after 5 quiet seconds --> W[Worker]
    W <--> L[Claude with 6 tools]
    W -- search and reserve --> B[Booking API]
    B --> BD[(Booking Postgres)]
    W --> I
    I -- outbox with retries --> M
    A -- alerts, daily summary --> T[Telegram]
    S -- alerts --> T
```

| What can go wrong | What happens |
|---|---|
| Meta sends the same webhook twice | The message id is unique, it is processed once |
| Two guests want the same cabin | An exclusion constraint in Postgres: 20 parallel requests give 1 reserve and 19 refusals (tested) |
| The guest writes five short messages | Debounce: one answer to all of them |
| The model is down or the daily budget is spent | The guest gets a fixed reply, the administrator gets a request to call |
| WhatsApp rejects or delays a message | Outbox with retries; the order inside a chat is kept |
| The app is down | The standby answers guests and notifies the administrator, Telegram gets an alert |
| A bad release | `/health` fails, `deploy.sh` starts the previous image |
| Prompt injection | Guest text is data; tools have narrow rights and are checked in code |

## Numbers

- **173 tests** on a real Postgres. External services are stubs, nothing is sent to real people.
- Baseline of the original bot on 26 test answers: **P95 10.6 s** from the last guest message to the answer (5 s of it is the debounce), about **23,000 tokens** per answer.
- Alerts: 3 server errors in 5 minutes, P95 above 30 s, more than 60,000 tokens per answer, 80% of the daily LLM budget.
- Prompt caching on the conversation as well as the system prompt: one live booking dialogue (8 model calls) went from $0.0036 to $0.0026 (-28%, single run each).

## Run it

You need Docker and an Anthropic API key. WhatsApp, voice and Telegram are optional: without them you get the web chat.

```bash
cp .env.example .env
# fill in ANTHROPIC_API_KEY, TEST_PASSWORD, SESSION_SECRET (openssl rand -hex 32)
# for a local run set COOKIE_SECURE=false
docker compose up -d --build
curl http://127.0.0.1:8000/health
```

Open http://127.0.0.1:8000 and write as a guest, for example: "A cabin for two, 11–13 January?" Administrators read chats at `/chats`. The bot answers in Ukrainian or English.

## Tests and CI

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://user:password@localhost:5432/bot_test python -m pytest -q
```

GitHub Actions runs the tests, looks for keys and bank accounts in the repository, checks dependencies with `pip-audit`, builds the image and validates the configs.

## Operations

```bash
./deploy.sh                  # build the current commit, check /health, roll back on failure
./deploy.sh <sha>            # start one of the last 5 images
./restore.sh                 # list backups; "check <file>" tests one, "apply <file>" restores it
```

Phones are masked in logs. Chats are deleted 5 days after check-out, or 5 days after the last message if there is no booking.

## Where to look

| File | What is inside |
|---|---|
| `app/agent.py` | The agent loop, tools and all checks before a reserve |
| `app/worker.py`, `app/outbox.py` | Debounce, incoming media, sending with retries |
| `app/whatsapp.py` | Webhook signature, parsing, Cloud API client |
| `app/standby.py`, `app/monitor.py` | Standby, watchdog, metrics and alerts |
| `demo_booking/main.py` | The fictional booking system |
| `DECISIONS.md` | Trade-offs and rejected alternatives |

## Known limits

- No evals with a real model in CI yet: the tests check the code around the model. `scripts/e2e_check.py` is a manual check with the live model.
- Backups are on the same server.
- One server, one worker. It is enough for a resort, not for a thousand of them.

## How it was built

With Claude Code as the coding agent. I set the requirements and business rules, chose the trade-offs in `DECISIONS.md` and checked behaviour with tests and live chats.
