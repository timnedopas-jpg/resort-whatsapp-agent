# Decisions

What was chosen, why, and what was rejected.

| Decision | Why | Alternative |
|---|---|---|
| The model proposes, the code decides | Rules in a prompt are not reliable enough for money. The code checks that the unit was offered for the same dates, the price and the consent text were shown before the guest's last message, and takes the phone from the conversation | Prompt-only rules |
| Fixed texts (consent, confirmation, payment details, night and holiday replies) are sent by the code | In live tests the model changed these texts when it retyped them | Let the model write everything |
| Unknown unit code is an error | It decides whose bank account the guest sees, so there is no default | Fall back to the main location |
| Small model (Claude Haiku), one environment variable to change it | Cheap and good at tool use | A bigger model if evals show errors |
| Reply language is chosen by the code | The prompt rule failed on a short "hello" | Prompt only |
| Bot has its own Postgres, the booking system is behind an HTTP API with two operations | Different owner and retention; the bot never sees other guests | Shared database |
| Debounce on the server (inbox table and a worker) | Several quick messages become one answer; works the same for the website and WhatsApp | Debounce in the browser |
| Outgoing messages go through an outbox table | A lost notification means a lost receipt. Order is kept per chat, retries last for hours | Send directly from the turn |
| Voice messages: transcript is always confirmed, a reserve is blocked in that turn by the code | Recognition errors in dates and names | Trust the transcript |
| Photos go to the model only in their own turn | Cost | Send them again with the history |
| Two levels of degradation: a maintenance switch, and a standby container without a database | The switch is useless when the app itself is down | Only the switch |
| Alerts in Telegram, metrics in Postgres | One small server, and alerts must not depend on WhatsApp | Prometheus and Grafana |
| Images are tagged with the commit SHA, deploy checks `/health` and rolls back | Any of the last 5 versions can be started in seconds | `latest` tag |
| Backups are on the same server | They save from a bad migration, not from losing the server. Known limit | Off-site storage |
| No WhatsApp SDK and no form parser library | Two small HTTP calls and one form field | More dependencies |
| Demo booking system uses an exclusion constraint | The database refuses overlapping stays even if two requests pass every check at once | Check, then insert |
