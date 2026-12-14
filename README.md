# Mail Cleaner & Sorter

A containerised, single-user cleaner and sorter for large Gmail mailboxes (tens of thousands of messages). It syncs
message **metadata** into a local SQLite database, classifies mail with **deterministic rules** plus a **top-sender
analysis**, optionally asks an **AI model** (Gemini, OpenAI-compatible, or local Ollama) about whatever the rules did
not catch, and then labels, archives or trashes mail in Gmail. A small web UI (port 8090) and a CLI drive it.

> The UI, log messages and `RUNBOOK.md` are written in Czech. This README is the English overview;
> `RUNBOOK.md` has the operational details (setup, configuration table, troubleshooting).

## Features

- **Incremental metadata sync.** Only headers (`From`, `Subject`, `Date`, `List-Unsubscribe`, `Precedence`,
  `Auto-Submitted`) plus Gmail's snippet and labels are fetched, via the Gmail batch API with quota throttling and
  exponential backoff. Later runs fetch only message ids that are not in the database yet.
- **Rules first, AI second.** `config/rules.yaml` is evaluated top to bottom, first match wins. Messages no rule
  matches can go to an AI model. Mail from the same sender with the same subject template is classified once and the
  verdict is shared.
- **Top-sender analysis** with one-click buttons that add a sender rule (trash, archive, protect).
- **Gmail filters** can be created for senders that only ever sent newsletters/notifications (the filter moves their
  mail to Spam, or to Trash if Gmail rejects Spam as a filter target).
- **Scheduler.** Sync, classify and clean run on a cron schedule (default every 6 hours); the clean step stays a
  dry run unless you enable auto-clean.
- **Web dashboard** with statistics, dry-run preview, job progress and run history.

## Safety model

- **Dry run is the default.** `clean` only previews unless you pass `--apply` (CLI) or click the apply button (UI).
  The scheduled job is a dry run unless `AUTO_CLEAN_ENABLED=true`.
- **What "apply" does.** Per category action, the app uses Gmail `batchModify` to:
  - `trash`: add the `TRASH` label and your category label, remove `INBOX`;
  - `label_and_archive`: add the category label, remove `INBOX`;
  - `protect`: only add the category label (mail stays in the inbox).
- **Nothing is permanently deleted.** The code never calls Gmail's delete endpoints; "trash" means moving to the
  Gmail Trash, where Gmail keeps messages for about 30 days, so you can restore them.
- **Protection first.** Before any rule runs, the safety block in `rules.yaml` protects starred messages, messages
  labelled `IMPORTANT`, messages you sent, and any `protected_domains` / `protected_emails` you list.
- **AI guard.** If the AI proposes `trash` with a confidence below 0.80, the message is only labelled and archived.
- **Grants.** The OAuth scopes are `gmail.modify` and `gmail.settings.basic` (the latter only for creating filters).
  The app does not request permission to permanently delete mail.

## Requirements

- Docker with Docker Compose (the supported way to run it), or Python 3.10+ with `pip install -r requirements.txt`
  and `PYTHONPATH=src`.
- A Google account and a Google Cloud project with the Gmail API enabled.
- Optional: a Gemini or OpenAI API key, or a local Ollama / OpenAI-compatible server.

`docker-compose.yml` also defines an optional local vLLM service (`mistral-vllm`, compose profile `vllm`, public
`vllm/vllm-openai` image) that needs an NVIDIA GPU and a locally cached Mistral model. Start it with
`docker compose --profile vllm up -d` and point the app at it in `.env` (`AI_PROVIDER=openai`, `AI_MODEL=mistral-7b`,
`OPENAI_BASE_URL=http://mistral-vllm:8000/v1`, `OPENAI_API_KEY=local`).

## Google Cloud setup

1. In the [Google Cloud Console](https://console.cloud.google.com/), create or pick a project and enable the
   **Gmail API**.
2. Configure the **OAuth consent screen** (External) and add your own Google account as a test user.
3. Create credentials: **OAuth client ID**. The web UI flow expects a **Web application** client with the redirect URI
   `http://localhost:8090/auth/callback` (it must match `OAUTH_REDIRECT_URI`). The code also accepts a
   "Desktop app" (`installed`) client JSON, which is what the CLI `auth` command uses.
4. Download the JSON and save it as `data/credentials.json` (or upload it in the web UI setup panel).
5. First login: start the app, open `http://localhost:8090` and use the Gmail connect button, which runs the Google
   consent flow for the two scopes above. Alternatively run `python -m mail_cleaner.cli auth` inside the container.
   The resulting token is stored in `data/token.json`.

## Quick start

```bash
cp .env.example .env          # adjust as needed
docker compose up -d --build
```

Open `http://localhost:8090`, connect Gmail, then:

1. Run a full sync (metadata goes to `data/mail_cleaner.db`).
2. Run classification (rules + optional AI).
3. Review the top-senders table and add one-click rules where useful.
4. Run the dry-run preview and check the counts.
5. Apply the cleanup, or enable `AUTO_CLEAN_ENABLED` once you trust your rules.

## Configuration (`.env`)

Values come from the environment / `.env`. A few can also be changed in the web UI settings form, which stores
them in `data/runtime_config.json` and takes precedence over `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `AUTO_SYNC_CRON` | `0 */6 * * *` | Cron schedule for sync, classify and clean |
| `AUTO_CLEAN_ENABLED` | `false` | When `false`, the scheduled clean is only a dry run |
| `AI_PROVIDER` | `none` | `none`, `gemini`, `openai` or `ollama` |
| `AI_MODEL` | empty | Model name for the chosen provider |
| `AI_BATCH_SIZE` | `10` | Messages per AI request |
| `AI_MAX_MESSAGES_PER_RUN` | `10000` | Upper bound of AI-classified messages per run |
| `AI_CONCURRENCY` | `4` | Parallel AI requests |
| `GEMINI_API_KEY` | empty | Gemini API key |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` | empty / `https://api.openai.com/v1` | OpenAI or compatible endpoint |
| `OLLAMA_BASE_URL` | `http://host.docker.internal:11434` | Local Ollama server |
| `GMAIL_QUOTA_UNITS_PER_MINUTE` | `5400` | Client-side throttle (Google's limit is 6000 units/user/minute) |
| `WEB_HOST` / `WEB_PORT` | `0.0.0.0` / `8090` | Web UI bind address and port |
| `OAUTH_REDIRECT_URI` | `http://localhost:8090/auth/callback` | Must match the Google Cloud client |
| `DATA_DIR`, `RULES_PATH`, `CREDENTIALS_PATH`, `TOKEN_PATH`, `DB_PATH` | under `/app/data`, `/app/config` | File locations inside the container |

The web UI has no login of its own. Do not expose port 8090 to an untrusted network; for example publish the port
as `127.0.0.1:8090:8090` in `docker-compose.yml`.

## Rules (`config/rules.yaml`)

The file has a `safety` block, a `categories` map (Gmail label plus default action) and an ordered `rules` list.
Keyword matching ignores case and diacritics. Generic example:

```yaml
version: 1
safety:
  protect_starred: true
  protect_important_label: true
  protect_sent_by_me: true
  protected_domains: []        # e.g. ["example.org"]
  protected_emails: []         # e.g. ["friend@example.com"]
categories:
  FINANCE:
    gmail_label: Clean/Finance
    action: label_and_archive  # protect | label_and_archive | trash | trash_if_old
    description: Invoices, statements, receipts
  NEWSLETTERS:
    gmail_label: Clean/Newsletters
    action: trash
    trash_after_days: 7
    description: Promotions and bulk mailings
rules:
  - name: Invoices by subject
    category: FINANCE
    action: label_and_archive
    enabled: true
    match:
      match_mode: any          # any | all
      sender_domains: []
      sender_emails: []
      subject_keywords: ["invoice", "receipt"]
      snippet_keywords: []
      any_gmail_labels: []     # e.g. ["STARRED"]
      has_unsubscribe: null    # true / false to test the List-Unsubscribe header
      min_age_days: null
      max_age_days: null
```

Rules are read from the mounted `config/` directory, so edits apply without rebuilding the image (a running
classify job keeps the rules it loaded at start). Put high-priority rules near the top of the list.

## AI providers and privacy

- **Gemini** and **OpenAI** (or any remote OpenAI-compatible endpoint) receive data about your mail. For every message
  that reaches the AI, `ai_classifier.py` sends the sender (the `From` header, cut to 100 characters), the subject (150
  characters), Gmail's snippet, i.e. the first part of the body (160 characters) and whether a `List-Unsubscribe`
  header is present. Full message bodies and attachments are never fetched or sent. Use these providers only if you
  are comfortable sharing that with the provider, or keep `AI_PROVIDER=none` to use rules only
  (`classify --no-ai` does the same for a single run).
- **Ollama** (and a local vLLM / OpenAI-compatible server on your own machine) keeps everything local; the same
  fields are sent, but only to your own host.
- Gmail API traffic goes only to Google.
- Your OAuth client file, token, SQLite database (which holds sender addresses, subjects and snippets) and runtime
  settings live in `data/`, which is git-ignored. Never commit or share that folder. `.env` is git-ignored as well.

## Usage

CLI (inside the container; `serve` is the container default):

```bash
docker compose exec mail-cleaner python -m mail_cleaner.cli auth                 # interactive Google login
docker compose exec mail-cleaner python -m mail_cleaner.cli sync [--full] [--max N]
docker compose exec mail-cleaner python -m mail_cleaner.cli classify [--no-ai]
docker compose exec mail-cleaner python -m mail_cleaner.cli analyze --limit 30   # top senders
docker compose exec mail-cleaner python -m mail_cleaner.cli clean                # dry run
docker compose exec mail-cleaner python -m mail_cleaner.cli clean --apply [--limit N]
```

Web UI at `http://localhost:8090`: connect Gmail, upload credentials, choose the AI provider and test it, run sync /
classify / clean, add one-click sender rules, create Gmail filters and browse messages. Only one long job runs at a
time; a second start is rejected.

## Tests

The tests use fake Gmail services and mocked HTTP, so no account, network or GPU is needed:

```bash
pip install -r requirements.txt
PYTHONPATH=src pytest -q
```

or in Docker:

```bash
docker compose run --rm --no-deps -v "$PWD/tests:/app/tests" --entrypoint pytest mail-cleaner -q /app/tests
```

## License

MIT, see [LICENSE](LICENSE).
