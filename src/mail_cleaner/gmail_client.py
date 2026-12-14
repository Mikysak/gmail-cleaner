from __future__ import annotations

import json
import logging
import os
import threading
import time
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Callable

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow, InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

logger = logging.getLogger(__name__)

GMAIL_MODIFY_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
# Needed only for creating Gmail filters (users.settings.filters.*)
GMAIL_FILTERS_SCOPE = "https://www.googleapis.com/auth/gmail.settings.basic"
SCOPES = [GMAIL_MODIFY_SCOPE, GMAIL_FILTERS_SCOPE]
METADATA_HEADERS = ["From", "Subject", "Date", "List-Unsubscribe", "Precedence", "Auto-Submitted"]

# Gmail API quota units per call, limits valid since 2026-05-01
# (https://developers.google.com/workspace/gmail/api/reference/quota)
COST_MESSAGES_GET = 20  # format=metadata/minimal; full/raw costs 60
COST_MESSAGES_LIST = 5
COST_BATCH_MODIFY = 50
COST_LABELS_LIST = 1
COST_LABELS_CREATE = 5
COST_PROFILE = 1
COST_FILTERS = 5

# Google limit is 6 000 units / user / minute per project and cannot be raised per user;
# keep ~10 % headroom => ~270 messages.get per minute.
DEFAULT_QUOTA_UNITS_PER_MINUTE = 5_400
RATE_LIMIT_REASONS = ("rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded")
TRANSIENT_STATUSES = {429, 500, 502, 503, 504}


def is_rate_limit_error(exc: BaseException) -> bool:
    """True for Gmail per-user quota errors (429, or 403 with a rate-limit reason)."""
    if not isinstance(exc, HttpError):
        return False
    status = getattr(exc.resp, "status", 0)
    if status == 429:
        return True
    if status != 403:
        return False
    content = exc.content.decode("utf-8", "replace") if isinstance(exc.content, bytes) else str(exc.content or "")
    text = content + " " + str(exc)
    return any(reason in text for reason in RATE_LIMIT_REASONS)


def is_retryable_error(exc: BaseException) -> bool:
    if not isinstance(exc, HttpError):
        return False
    return getattr(exc.resp, "status", 0) in TRANSIENT_STATUSES or is_rate_limit_error(exc)


class QuotaThrottle:
    """Token bucket that spreads Gmail calls evenly instead of bursting at the start of a minute.

    Refills `units_per_minute / 60` units per second and holds at most `burst` units, so even the
    first minute stays under `units_per_minute + burst`. A request bigger than the bucket waits
    until enough units have accumulated (the bucket goes into debt rather than deadlocking).
    """

    def __init__(
        self,
        units_per_minute: int,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        burst: float | None = None,
    ) -> None:
        self.units_per_minute = max(1, int(units_per_minute))
        self.rate = self.units_per_minute / 60.0
        self.capacity = float(burst) if burst is not None else self.units_per_minute / 9.0
        self._clock = clock
        self._sleep = sleep
        self._tokens = self.capacity
        self._last = clock()
        self._blocked_until = 0.0
        self._lock = threading.Lock()

    def _refill(self, now: float) -> None:
        elapsed = max(0.0, now - self._last)
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
        self._last = max(self._last, now)

    def acquire(self, units: int) -> float:
        """Reserve `units`; returns total seconds slept while waiting for budget."""
        units_f = float(max(1, int(units)))
        waited = 0.0
        with self._lock:
            now = self._clock()
            if now < self._blocked_until:
                pause = self._blocked_until - now
                self._sleep(pause)
                waited += pause
                now = self._clock()
            self._refill(now)
            if self._tokens >= units_f:
                self._tokens -= units_f
                return waited
            pause = (units_f - self._tokens) / self.rate
            self._sleep(pause)
            waited += pause
            self._last = max(self._last, self._clock())
            self._tokens = 0.0
            return waited

    def penalize(self, seconds: float) -> None:
        """After Google reported a rate limit, block all calls for `seconds` and drain the bucket."""
        with self._lock:
            now = self._clock()
            self._blocked_until = max(self._blocked_until, now + seconds)
            self._tokens = 0.0
            self._last = max(self._last, self._blocked_until)


def parse_sender(from_raw: str) -> tuple[str, str, str]:
    """Return (sender_name, sender_email, sender_domain) from a From header."""
    name, addr = parseaddr(from_raw or "")
    addr = addr.strip().lower()
    domain = addr.split("@", 1)[1] if "@" in addr else ""
    return name.strip(), addr, domain


def parse_gmail_metadata(raw_msg: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized fields from a Gmail API metadata response."""
    payload = raw_msg.get("payload", {})
    headers_list = payload.get("headers", [])
    headers: dict[str, str] = {}
    for h in headers_list:
        h_name = str(h.get("name", "")).lower()
        if h_name and h_name not in headers:
            headers[h_name] = str(h.get("value", ""))

    from_raw = headers.get("from", "")
    sender_name, sender_email, sender_domain = parse_sender(from_raw)
    has_unsubscribe = bool(
        headers.get("list-unsubscribe")
        or headers.get("precedence", "").lower() in {"bulk", "list"}
        or headers.get("auto-submitted", "").lower() not in {"", "no"}
    )

    return {
        "id": raw_msg["id"],
        "thread_id": raw_msg.get("threadId", ""),
        "internal_date_ms": int(raw_msg.get("internalDate", 0)),
        "size_estimate": int(raw_msg.get("sizeEstimate", 0)),
        "from_raw": from_raw,
        "sender_name": sender_name,
        "sender_email": sender_email,
        "sender_domain": sender_domain,
        "subject": headers.get("subject", ""),
        "snippet": raw_msg.get("snippet", ""),
        "label_ids": raw_msg.get("labelIds", []),
        "has_unsubscribe": has_unsubscribe,
    }


class GmailClient:
    """Wrapper around Gmail API v1 with batch metadata fetching and label/trash actions."""

    def __init__(
        self,
        credentials_path: Path,
        token_path: Path,
        quota_units_per_minute: int | None = None,
        throttle: QuotaThrottle | None = None,
    ) -> None:
        self.credentials_path = credentials_path
        self.token_path = token_path
        self._service: Any = None
        self._label_cache: dict[str, str] = {}
        if throttle is None:
            if quota_units_per_minute is None:
                quota_units_per_minute = int(
                    os.environ.get("GMAIL_QUOTA_UNITS_PER_MINUTE", DEFAULT_QUOTA_UNITS_PER_MINUTE)
                )
            throttle = QuotaThrottle(quota_units_per_minute)
        self.throttle = throttle

    def has_credentials_file(self) -> bool:
        return self.credentials_path.exists()

    def has_valid_token(self) -> bool:
        creds = self._load_credentials()
        return creds is not None and creds.valid

    def _load_credentials(self) -> Credentials | None:
        if not self.token_path.exists():
            return None
        try:
            creds = Credentials.from_authorized_user_file(str(self.token_path), SCOPES)
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
                self._save_credentials(creds)
            return creds
        except Exception as exc:
            logger.warning("Failed to load/refresh Gmail token: %s", exc)
            return None

    def _save_credentials(self, creds: Credentials) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(creds.to_json(), encoding="utf-8")

    def authenticate_interactive_cli(self) -> Credentials:
        """Run OAuth flow suitable for CLI / Docker console."""
        creds = self._load_credentials()
        if creds and creds.valid:
            return creds
        if not self.credentials_path.exists():
            raise FileNotFoundError(
                f"Chybí soubor {self.credentials_path}. Stáhni OAuth credentials.json z Google Cloud Console."
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(self.credentials_path), SCOPES)
        # Try local server first; if headless/Docker, user can copy URL and paste code
        try:
            creds = flow.run_local_server(port=8099, open_browser=False)
        except Exception:
            creds = flow.run_console()
        self._save_credentials(creds)
        self._service = None
        return creds

    def create_web_oauth_flow(self, redirect_uri: str, state: str | None = None) -> Flow:
        if not self.credentials_path.exists():
            raise FileNotFoundError(
                f"Chybí soubor {self.credentials_path}. Nahraj OAuth credentials.json do složky data/."
            )
        flow = Flow.from_client_secrets_file(
            str(self.credentials_path),
            scopes=SCOPES,
            state=state,
        )
        flow.redirect_uri = redirect_uri
        return flow

    def finish_web_oauth(self, flow: Flow, authorization_response: str) -> str:
        flow.fetch_token(authorization_response=authorization_response)
        creds = flow.credentials
        self._save_credentials(creds)
        self._service = None
        profile = self.get_profile()
        return str(profile.get("emailAddress", ""))

    @property
    def service(self) -> Any:
        if self._service is None:
            creds = self._load_credentials()
            if not creds or not creds.valid:
                raise RuntimeError("Gmail účet není přihlášen (chybí platný token.json).")
            self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._service

    def granted_scopes(self) -> set[str]:
        """Scopes the user actually granted (stored in token.json), not the ones we ask for."""
        if not self.token_path.exists():
            return set()
        try:
            data = json.loads(self.token_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return set()
        scopes = data.get("scopes") or []
        if isinstance(scopes, str):
            scopes = scopes.split()
        return {str(x) for x in scopes}

    def has_filter_scope(self) -> bool:
        return GMAIL_FILTERS_SCOPE in self.granted_scopes()

    def list_filters(self) -> list[dict[str, Any]]:
        resp = self._with_backoff(
            lambda: self.service.users().settings().filters().list(userId="me").execute(), cost=COST_FILTERS
        )
        return list(resp.get("filter", []))

    def create_sender_filter(self, sender_email: str, to_spam: bool = True) -> tuple[str, str]:
        """Create a Gmail filter for future mail from `sender_email`.

        Tries "move to Spam" first; if Gmail rejects SPAM as a filter label, falls back to
        "delete" (Trash). Returns (filter_id, "SPAM" | "TRASH").
        """
        targets = ["SPAM", "TRASH"] if to_spam else ["TRASH"]
        last_exc: Exception | None = None
        for target in targets:
            body = {
                "criteria": {"from": sender_email},
                "action": {"addLabelIds": [target], "removeLabelIds": ["INBOX"]},
            }
            try:
                created = self._with_backoff(
                    lambda b=body: self.service.users().settings().filters().create(userId="me", body=b).execute(),
                    cost=COST_FILTERS,
                )
                return str(created.get("id", "")), target
            except HttpError as exc:
                if getattr(exc.resp, "status", 0) == 400 and target != targets[-1]:
                    logger.info("Gmail odmítl filtr do %s (%s), zkouším %s.", target, exc, targets[-1])
                    last_exc = exc
                    continue
                raise
        raise RuntimeError(f"Filtr pro {sender_email} se nepodařilo vytvořit: {last_exc}")

    def get_profile(self) -> dict[str, Any]:
        return self._with_backoff(
            lambda: self.service.users().getProfile(userId="me").execute(), cost=COST_PROFILE
        )

    def list_message_ids(
        self,
        query: str = "-in:trash -in:spam",
        max_messages: int | None = None,
        page_callback: Callable[[int], None] | None = None,
    ) -> list[str]:
        """List message IDs using maxResults=500 pages."""
        ids: list[str] = []
        page_token: str | None = None
        while True:
            batch_limit = 500
            if max_messages is not None:
                remaining = max_messages - len(ids)
                if remaining <= 0:
                    break
                batch_limit = min(500, remaining)

            resp = self._with_backoff(
                lambda pt=page_token, ml=batch_limit: self.service.users()
                .messages()
                .list(userId="me", q=query, maxResults=ml, pageToken=pt)
                .execute(),
                cost=COST_MESSAGES_LIST,
            )
            msgs = resp.get("messages", [])
            ids.extend(m["id"] for m in msgs)
            if page_callback:
                page_callback(len(ids))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return ids

    def fetch_messages_metadata_batch(
        self,
        message_ids: list[str],
        batch_size: int = 50,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch metadata for many messages using Gmail Batch HTTP requests.

        Every batch first reserves its quota units in the throttle. Items that fail with a
        rate-limit or transient error are retried with growing pauses; messages that still
        fail are skipped and picked up by the next incremental sync.
        """
        results: list[dict[str, Any]] = []
        total = len(message_ids)
        max_rounds = 6

        for start in range(0, total, batch_size):
            chunk = message_ids[start : start + batch_size]
            pending = list(chunk)
            pause = 5.0

            for round_no in range(max_rounds):
                retry_ids: list[str] = []
                rate_limited = False

                def _cb(request_id: str, response: Any, exception: Any) -> None:
                    nonlocal rate_limited
                    if exception is not None:
                        if is_retryable_error(exception):
                            retry_ids.append(request_id)
                            rate_limited = rate_limited or is_rate_limit_error(exception)
                        elif isinstance(exception, HttpError) and exception.resp.status == 404:
                            logger.debug("Message %s no longer exists (404)", request_id)
                        else:
                            logger.warning("Batch metadata error for %s: %s", request_id, exception)
                    elif response:
                        results.append(parse_gmail_metadata(response))

                batch = self.service.new_batch_http_request(callback=_cb)
                for msg_id in pending:
                    batch.add(
                        self.service.users()
                        .messages()
                        .get(
                            userId="me",
                            id=msg_id,
                            format="metadata",
                            metadataHeaders=METADATA_HEADERS,
                        ),
                        request_id=msg_id,
                    )
                self._with_backoff(batch.execute, cost=COST_MESSAGES_GET * len(pending))

                if not retry_ids:
                    break
                pending = retry_ids
                if round_no == max_rounds - 1:
                    logger.warning(
                        "Gmail: %d zpráv se nepodařilo načíst ani po %d pokusech, dotáhne je další sync.",
                        len(pending),
                        max_rounds,
                    )
                    break
                if rate_limited:
                    logger.warning(
                        "Gmail kvóta vyčerpána (%d zpráv v dávce), pauza %.0fs...", len(pending), pause
                    )
                    self.throttle.penalize(pause)
                else:
                    time.sleep(min(pause, 5.0))
                pause = min(pause * 2.0, 60.0)

            if progress_callback:
                progress_callback(min(start + len(chunk), total), total)

        return results

    def ensure_label(self, label_name: str) -> str:
        """Get or create a Gmail label ID by human-readable name (supports nested 'Clean/...')."""
        if not self._label_cache:
            resp = self._with_backoff(
                lambda: self.service.users().labels().list(userId="me").execute(), cost=COST_LABELS_LIST
            )
            for lbl in resp.get("labels", []):
                self._label_cache[str(lbl["name"])] = str(lbl["id"])

        if label_name in self._label_cache:
            return self._label_cache[label_name]

        created = self._with_backoff(
            lambda: self.service.users()
            .labels()
            .create(
                userId="me",
                body={
                    "name": label_name,
                    "labelListVisibility": "labelShow",
                    "messageListVisibility": "show",
                },
            )
            .execute(),
            cost=COST_LABELS_CREATE,
        )
        label_id = str(created["id"])
        self._label_cache[label_name] = label_id
        return label_id

    def batch_modify_messages(
        self,
        message_ids: list[str],
        add_label_ids: list[str] | None = None,
        remove_label_ids: list[str] | None = None,
    ) -> int:
        """Modify labels (archive, label, or move to TRASH) in batches of up to 1000 IDs."""
        if not message_ids:
            return 0
        body_base: dict[str, Any] = {}
        if add_label_ids:
            body_base["addLabelIds"] = add_label_ids
        if remove_label_ids:
            body_base["removeLabelIds"] = remove_label_ids
        if not body_base:
            return 0

        modified = 0
        for i in range(0, len(message_ids), 1000):
            chunk = message_ids[i : i + 1000]
            body = {**body_base, "ids": chunk}
            self._with_backoff(
                lambda b=body: self.service.users().messages().batchModify(userId="me", body=b).execute(),
                cost=COST_BATCH_MODIFY,
            )
            modified += len(chunk)
        return modified

    def _with_backoff(self, fn: Callable[[], Any], cost: int = 5, max_retries: int = 6) -> Any:
        delay = 2.0
        for attempt in range(max_retries):
            self.throttle.acquire(cost)
            try:
                return fn()
            except HttpError as exc:
                if is_retryable_error(exc) and attempt < max_retries - 1:
                    status = getattr(exc.resp, "status", 0)
                    if is_rate_limit_error(exc):
                        wait = max(delay, 10.0)
                        logger.warning("Gmail kvóta vyčerpána (%s), pauza %.0fs...", status, wait)
                        self.throttle.penalize(wait)
                    else:
                        wait = delay
                        logger.warning("Gmail API transient %s, retrying in %.1fs...", status, wait)
                        time.sleep(wait)
                    delay = min(delay * 2.0, 64.0)
                    continue
                raise
