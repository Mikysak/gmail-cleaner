# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Mail Cleaner: a single-user, Dockerized Gmail cleaner (FastAPI web UI + CLI) that syncs message metadata into SQLite, classifies it with `config/rules.yaml` plus a local LLM, then labels, archives or trashes mail and can create Gmail filters. UI text, log messages and docs are in Czech; keep it that way. Operational details (setup, config table, troubleshooting) live in `RUNBOOK.md`.

## Commands (PowerShell, repo root)

Everything runs in Docker; there is no local venv. `src/` is baked into the image, so rebuild after code changes before testing or restarting.

```powershell
docker compose build mail-cleaner
```
```powershell
docker compose run --rm --no-deps -v "${PWD}/tests:/app/tests" --entrypoint pytest mail-cleaner -q /app/tests
```
Single test: append `/app/tests/test_engine.py -k rerun` (any `-k` expression). Tests are not in the image, hence the volume mount. Add `-v "${PWD}/src:/app/src"` to test uncommitted source without rebuilding. Expected: 30 passed.

```powershell
docker compose up -d --no-deps mail-cleaner
```
Redeploys only the app; `mail-cleaner-mistral-vllm` keeps running (reloading the model takes about 3 minutes). Restarting kills any running sync/classify job, which is safe because both resume.

CLI inside the container: `docker compose exec mail-cleaner python -m mail_cleaner.cli {auth,sync,classify,analyze,clean,serve}`; `clean` is a dry-run unless `--apply`.

No linter or formatter is configured.

## Architecture

`cli.py` (entrypoint, `serve` is the Docker default) → `web.py:create_app` wires `Settings` (`config.py`), `Database` (`database.py`), `GmailClient` (`gmail_client.py`) and `MailCleanerEngine` (`engine.py`). Long operations run through a `JobManager` in `web.py` that allows **one job at a time** (a second start returns 409), and the UI polls `/api/status`. APScheduler runs sync → classify → clean on `AUTO_SYNC_CRON`. Clean is a dry-run unless `auto_clean_enabled`.

**Settings precedence:** env / `.env` → `data/runtime_config.json`. The web settings form writes to `runtime_config.json`, which wins over env (`apply_runtime_overrides`). Only fields in `RUNTIME_OVERRIDE_FIELDS` are overridable there.

**Classification pipeline** (`engine.classify_all`):
1. `rules_engine.classify_with_rules`: safety first (starred/important/sent/protected senders), then `rules.yaml` rules in order, **first match wins**. New high-priority rules must go near the top. The 1-click sender buttons (`analyzer.add_sender_rule`) insert right after the safety rule. Keyword matching is case- and diacritics-insensitive (`fold_text`).
2. Rule-unmatched messages go to AI. A message already classified by AI keeps its verdict (`reuse_ai`), so reruns only send new or failed mail.
3. Remaining messages are grouped by `(sender_email, subject_template(subject))`. One representative per group is sent and its verdict is copied to the siblings. Personal webmail domains (`FREE_WEBMAIL_DOMAINS`) are never grouped. The sender-only cache is off by default (`ai_sender_cache`) because the subject must decide.
4. Batches run in a thread pool (`ai_concurrency`). DB writes happen only on the main thread.
5. `decision_for_category` maps a category to its action from `rules.yaml` `categories`. `_apply_ai_safety_guard` downgrades AI `trash` decisions with confidence < 0.80 to `label_and_archive`.

**AI client** (`ai_classifier.py`): providers `openai` (also used for the local vLLM Mistral at `http://mistral-vllm:8000/v1`), `gemini` and `ollama`. The prompt uses short numeric ids mapped back to Gmail ids. The model answers with a compact `{"1": ["CATEGORY", conf]}` map, enforced via `response_format: json_object`, and `_parse_answer` also salvages truncated output. `classify_batch` recursively halves a batch on HTTP 400 (context limit, `--max-model-len 4096`) or unparsable output.

**Gmail client:** every API call goes through `_with_backoff(fn, cost=...)`, which first reserves quota units in `QuotaThrottle`, a token bucket. Google's limit is 6,000 units per user per minute and `messages.get` costs 20. Keep the `COST_*` constants in sync with Google's quota table when adding calls. 403 `rateLimitExceeded` and 429 are retried, not dropped. Metadata is fetched in HTTP batches of 10 (bigger batches trip burst limits). Sync saves to SQLite every 500 messages and is incremental (it only fetches ids missing from the DB). Modifications use `batchModify` (≤1000 ids). Filters need the extra `gmail.settings.basic` scope, checked via `has_filter_scope()` from `token.json`. Gmail rejects `SPAM` as a filter label, so filters fall back to `TRASH`.

**Filter candidates** (`Database.get_spam_filter_candidates`): only senders whose every cached message (trashed ones included) is NEWSLETTERS/NOTIFICATIONS headed for trash, so a sender that ever sent an order, invoice or personal mail is never offered.

## Conventions and gotchas

- `data/` (OAuth credentials, token, SQLite DB, runtime config) is git-ignored and holds personal data. Never commit it or copy it into the image.
- The repo is mounted at `/app/config`, so edits to `config/rules.yaml` apply without a rebuild. A running classify job keeps the rules it loaded at start.
- The optional vLLM service (compose profile `vllm`, public `vllm/vllm-openai` image) mounts the Mistral model is mounted read-only from `${USERPROFILE}/.cache/huggingface/hub`. `VLLM_USE_V2_MODEL_RUNNER=0` is required on WSL2.
- Tests mock Gmail with fake service objects (`tests/test_gmail_client.py`, `FakeGmailClient` in `tests/test_engine.py`) and mock `httpx.Client` for AI providers. Engine tests that need categories copy the real `config/rules.yaml` into `tmp_path`.
