from __future__ import annotations

import logging
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from mail_cleaner.ai_classifier import VALID_CATEGORIES as AI_CATEGORIES, AIClassifier
from mail_cleaner.config import RulesDocument, Settings, load_rules
from mail_cleaner.database import Database
from mail_cleaner.gmail_client import GmailClient
from mail_cleaner.rules_engine import (
    ClassificationDecision,
    classify_with_rules,
    decision_for_category,
)

logger = logging.getLogger(__name__)


_SUBJECT_PREFIX = re.compile(r"^\s*((re|fw|fwd|odp|vs|tr)\s*:\s*)+", re.IGNORECASE)
_SUBJECT_DIGITS = re.compile(r"\d+")


def subject_template(subject: str) -> str:
    """Normalize a subject for grouping: drop Re:/Fwd:, mask numbers, collapse whitespace."""
    text = _SUBJECT_PREFIX.sub("", (subject or "").lower())
    text = _SUBJECT_DIGITS.sub("#", text)
    return " ".join(text.split())

ProgressCallback = Callable[[str, int, int], None]

FREE_WEBMAIL_DOMAINS = {
    "gmail.com",
    "googlemail.com",
    "seznam.cz",
    "email.cz",
    "post.cz",
    "centrum.cz",
    "atlas.cz",
    "volny.cz",
    "outlook.com",
    "hotmail.com",
    "live.com",
    "yahoo.com",
    "icloud.com",
    "me.com",
    "proton.me",
    "protonmail.com",
}


class MailCleanerEngine:
    """Coordinates Gmail sync, classification (rules + AI), and safe cleanup."""

    def __init__(self, settings: Settings, db: Database, gmail: GmailClient) -> None:
        self.settings = settings
        self.db = db
        self.gmail = gmail
        self.ai = AIClassifier(settings)

    def sync(
        self,
        full: bool = False,
        max_messages: int | None = None,
        progress_cb: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Sync message metadata from Gmail into SQLite cache."""
        last_sync_epoch_str = self.db.get_state("last_sync_epoch")
        is_incremental = (not full) and (last_sync_epoch_str is not None)

        query = "-in:trash -in:spam"
        if is_incremental and last_sync_epoch_str:
            # 24h overlap buffer for safety against clock/timezone skew
            after_epoch = max(0, int(last_sync_epoch_str) - 86400)
            query = f"after:{after_epoch} -in:trash -in:spam"

        if progress_cb:
            progress_cb("Načítám seznam ID zpráv z Gmailu...", 0, 0)

        all_ids = self.gmail.list_message_ids(
            query=query,
            max_messages=max_messages,
            page_callback=(
                (lambda count: progress_cb(f"Nalezeno {count} zpráv v Gmailu...", count, 0))
                if progress_cb
                else None
            ),
        )

        existing = self.db.get_existing_message_ids(all_ids)
        missing_ids = [mid for mid in all_ids if mid not in existing]

        fetched_count = 0
        if missing_ids:
            if progress_cb:
                progress_cb(
                    f"Stahuji metadata pro {len(missing_ids)} nových zpráv...",
                    0,
                    len(missing_ids),
                )
            # Chunk into 500-message saves so progress persists in SQLite even for 40k+
            for start in range(0, len(missing_ids), 500):
                chunk = missing_ids[start : start + 500]
                msgs = self.gmail.fetch_messages_metadata_batch(
                    chunk,
                    batch_size=10,  # small batches = no burst of concurrent requests -> fewer 403 rate limits
                    progress_callback=(
                        (
                            lambda done, _tot, offset=start, grand=len(missing_ids): progress_cb(
                                f"Stažena metadata: {offset + done}/{grand}",
                                offset + done,
                                grand,
                            )
                        )
                        if progress_cb
                        else None
                    ),
                )
                fetched_count += self.db.upsert_messages(msgs)

        self.db.set_state("last_sync_epoch", str(int(time.time())))
        try:
            profile = self.gmail.get_profile()
            if profile.get("emailAddress"):
                self.db.set_state("user_email", str(profile["emailAddress"]))
        except Exception as exc:
            logger.debug("Could not fetch profile during sync: %s", exc)

        return {
            "mode": "incremental" if is_incremental else "full",
            "listed_ids": len(all_ids),
            "already_cached": len(existing),
            "newly_fetched": fetched_count,
        }

    def classify_all(
        self,
        use_ai: bool = True,
        progress_cb: ProgressCallback | None = None,
        reuse_ai: bool = True,
    ) -> dict[str, Any]:
        """Classify active cached messages using rules.yaml and optional AI fallback.

        With `reuse_ai`, messages the AI already classified keep that verdict (rules still win),
        so a rerun only sends new or failed messages to the model.
        """
        rules_doc: RulesDocument = load_rules(self.settings.rules_path)
        active_msgs = self.db.iter_active_messages()
        now_ms = int(time.time() * 1000)

        updates: list[dict[str, Any]] = []
        unmatched: list[dict[str, Any]] = []
        rule_matched_count = 0

        total = len(active_msgs)
        for idx, msg in enumerate(active_msgs, start=1):
            decision = classify_with_rules(msg, rules_doc, now_ms=now_ms)
            if decision is not None:
                rule_matched_count += 1
                updates.append(self._decision_to_update(msg["id"], decision))
            else:
                unmatched.append(msg)

            if len(updates) >= 2000:
                self.db.update_classifications(updates)
                updates.clear()
            if progress_cb and idx % 2000 == 0:
                progress_cb(f"Vyhodnoceno pravidly: {idx}/{total}", idx, total)

        if updates:
            self.db.update_classifications(updates)
            updates.clear()

        ai_classified_count = 0
        ai_cache_hits = 0
        ai_reused = 0
        ai_errors = 0

        if use_ai and self.ai.is_enabled() and unmatched:
            # 1. Check sender AI cache first for automated/bulk senders
            sender_emails = list({m["sender_email"] for m in unmatched if m.get("sender_email")})
            ai_cache = self.db.get_sender_ai_cache(sender_emails)

            still_needed: list[dict[str, Any]] = []
            for msg in unmatched:
                se = msg.get("sender_email", "")
                sd = msg.get("sender_domain", "")
                # Keep a verdict the AI already gave this message instead of asking again; only the
                # action is recomputed, in case the category settings in rules.yaml changed.
                if (
                    reuse_ai
                    and msg.get("classified_by") == "ai"
                    and msg.get("category") in AI_CATEGORIES
                ):
                    dec = self._apply_ai_safety_guard(
                        decision_for_category(
                            str(msg["category"]),
                            rules_doc,
                            msg,
                            classified_by="ai",
                            confidence=float(msg.get("confidence") or 0.0),
                            reason=str(msg.get("ai_reason") or ""),
                            now_ms=now_ms,
                        )
                    )
                    updates.append(self._decision_to_update(msg["id"], dec))
                    ai_reused += 1
                    continue
                # Sender-only cache ignores the subject, so it is off unless explicitly enabled.
                cached = ai_cache.get(se) if self.settings.ai_sender_cache else None
                if cached and sd not in FREE_WEBMAIL_DOMAINS and float(cached.get("confidence", 0)) >= 0.85:
                    dec = self._apply_ai_safety_guard(
                        decision_for_category(
                            cached["category"],
                            rules_doc,
                            msg,
                            classified_by="ai_cache",
                            confidence=float(cached["confidence"]),
                            reason=cached.get("reason", ""),
                            now_ms=now_ms,
                        )
                    )
                    updates.append(self._decision_to_update(msg["id"], dec))
                    ai_cache_hits += 1
                else:
                    still_needed.append(msg)

            if updates:
                self.db.update_classifications(updates)
                updates.clear()

            # 2. Run batched LLM classification up to ai_max_messages_per_run
            to_classify = still_needed[: self.settings.ai_max_messages_per_run]
            batch_size = max(1, self.settings.ai_batch_size)
            new_cache_entries: list[dict[str, Any]] = []

            # One representative per (automated sender, subject template): the same shop can send
            # both "objednávka odeslána" and promo mail, so the subject is part of the key. Numbers
            # are masked so "objednávka č. 123" and "č. 456" share one verdict. Personal webmail
            # senders (gmail.com, seznam.cz...) are classified one by one.
            siblings: dict[str, list[dict[str, Any]]] = defaultdict(list)
            representatives: list[dict[str, Any]] = []
            rep_by_key: dict[tuple[str, str], dict[str, Any]] = {}
            for msg in to_classify:
                se = msg.get("sender_email", "")
                if se and msg.get("sender_domain", "") not in FREE_WEBMAIL_DOMAINS:
                    key = (se, subject_template(msg.get("subject", "")))
                    rep = rep_by_key.get(key)
                    if rep is not None:
                        siblings[rep["id"]].append(msg)
                        continue
                    rep_by_key[key] = msg
                representatives.append(msg)
            if len(representatives) < len(to_classify):
                logger.info(
                    "AI: %d zpráv, %d reprezentantů (1 na odesílatele + předmět).",
                    len(to_classify),
                    len(representatives),
                )

            batches = [
                representatives[s : s + batch_size] for s in range(0, len(representatives), batch_size)
            ]

            def _run_batch(batch: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], Any]:
                try:
                    return batch, self.ai.classify_batch(batch)
                except Exception as exc:  # reported in the main thread
                    return batch, exc

            # Parallel requests: local servers (vLLM --max-num-seqs) and cloud APIs both batch them.
            workers = max(1, int(getattr(self.settings, "ai_concurrency", 1)))
            done_count = 0
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for batch, preds in pool.map(_run_batch, batches):
                    done_count += len(batch) + sum(len(siblings.get(m["id"], [])) for m in batch)
                    if progress_cb:
                        progress_cb(
                            f"AI klasifikace ({self.ai.provider}): {done_count}/{len(to_classify)}",
                            done_count,
                            len(to_classify),
                        )
                    if isinstance(preds, Exception):
                        logger.warning("AI batch classification failed: %s", preds)
                        ai_errors += 1
                        continue

                    for msg in batch:
                        pred = preds.get(msg["id"])
                        if not pred:
                            continue
                        for target in [msg, *siblings.get(msg["id"], [])]:
                            dec = self._apply_ai_safety_guard(
                                decision_for_category(
                                    pred["category"],
                                    rules_doc,
                                    target,
                                    classified_by="ai",
                                    confidence=float(pred["confidence"]),
                                    reason=pred.get("reason", ""),
                                    now_ms=now_ms,
                                )
                            )
                            updates.append(self._decision_to_update(target["id"], dec))
                            ai_classified_count += 1

                        se = msg.get("sender_email", "")
                        sd = msg.get("sender_domain", "")
                        if se and sd not in FREE_WEBMAIL_DOMAINS and float(pred["confidence"]) >= 0.85:
                            new_cache_entries.append(
                                {
                                    "sender_email": se,
                                    "category": pred["category"],
                                    "confidence": pred["confidence"],
                                    "reason": pred.get("reason", ""),
                                }
                            )

                    if updates:
                        self.db.update_classifications(updates)
                        updates.clear()

            if new_cache_entries:
                self.db.upsert_sender_ai_cache(new_cache_entries)

            # Remaining beyond limit or failed -> mark UNCLASSIFIED
            classified_ids = {m["id"] for m in to_classify}
            leftover = [m for m in still_needed if m["id"] not in classified_ids]
        else:
            leftover = unmatched

        # Ensure unmatched messages that don't yet have an AI classification are marked cleanly
        leftover_updates = [
            {
                "id": m["id"],
                "category": "UNCLASSIFIED",
                "planned_action": "none",
                "matched_rule": "",
                "classified_by": "default",
                "confidence": 0.0,
                "ai_reason": "",
            }
            for m in leftover
            if not (m.get("classified_by") in {"ai", "ai_cache"} and m.get("category") not in {None, "", "UNCLASSIFIED"})
        ]
        if leftover_updates:
            for start in range(0, len(leftover_updates), 2000):
                self.db.update_classifications(leftover_updates[start : start + 2000])

        return {
            "total_active": total,
            "rule_matched": rule_matched_count,
            "ai_cache_hits": ai_cache_hits,
            "ai_classified": ai_classified_count,
            "ai_reused": ai_reused,
            "ai_errors": ai_errors,
            "unclassified": len(leftover_updates),
        }

    def clean(
        self,
        dry_run: bool = True,
        limit: int | None = None,
        progress_cb: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Execute planned actions (or preview in dry-run) against Gmail API."""
        rules_doc = load_rules(self.settings.rules_path)
        pending = self.db.get_pending_actions(limit=limit)
        mode = "dry_run" if dry_run else "apply"
        run_id = self.db.record_run_start(mode)

        grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
        for m in pending:
            action = m.get("planned_action") or "none"
            category = m.get("category") or "UNCLASSIFIED"
            if action in {"trash", "label_and_archive", "protect"}:
                grouped[(action, category)].append(m["id"])

        trashed_count = 0
        archived_count = 0
        labeled_count = 0
        protected_count = 0
        error_count = 0
        breakdown: dict[str, int] = {}

        total_items = sum(len(ids) for ids in grouped.values())
        processed = 0

        for (action, category), ids in grouped.items():
            key = f"{category}:{action}"
            breakdown[key] = len(ids)
            cat_cfg = rules_doc.categories.get(category)
            label_name = cat_cfg.gmail_label if cat_cfg else f"Clean/{category}"

            if dry_run:
                if action == "trash":
                    trashed_count += len(ids)
                elif action == "label_and_archive":
                    archived_count += len(ids)
                    labeled_count += len(ids)
                elif action == "protect":
                    protected_count += len(ids)
                    labeled_count += len(ids)
                processed += len(ids)
                continue

            try:
                label_id = self.gmail.ensure_label(label_name)
                if action == "trash":
                    self.gmail.batch_modify_messages(
                        ids,
                        add_label_ids=["TRASH", label_id],
                        remove_label_ids=["INBOX"],
                    )
                    self.db.mark_applied(ids, "trash")
                    trashed_count += len(ids)
                elif action == "label_and_archive":
                    self.gmail.batch_modify_messages(
                        ids,
                        add_label_ids=[label_id],
                        remove_label_ids=["INBOX"],
                    )
                    self.db.mark_applied(ids, "label_and_archive")
                    archived_count += len(ids)
                    labeled_count += len(ids)
                elif action == "protect":
                    self.gmail.batch_modify_messages(
                        ids,
                        add_label_ids=[label_id],
                    )
                    self.db.mark_applied(ids, "protect")
                    protected_count += len(ids)
                    labeled_count += len(ids)
            except Exception as exc:
                logger.exception("Error applying %s for %s: %s", action, category, exc)
                error_count += len(ids)

            processed += len(ids)
            if progress_cb:
                progress_cb(
                    f"Zpracováno {processed}/{total_items} ({category} -> {action})",
                    processed,
                    total_items,
                )

        summary = {
            "mode": mode,
            "total_pending": len(pending),
            "trashed": trashed_count,
            "archived": archived_count,
            "labeled": labeled_count,
            "protected": protected_count,
            "errors": error_count,
            "breakdown": breakdown,
        }
        self.db.record_run_finish(
            run_id=run_id,
            total_processed=len(pending),
            trashed_count=trashed_count,
            archived_count=archived_count,
            labeled_count=labeled_count,
            protected_count=protected_count,
            error_count=error_count,
            summary=summary,
        )
        return summary

    @staticmethod
    def _apply_ai_safety_guard(decision: ClassificationDecision) -> ClassificationDecision:
        """Never auto-trash an AI-classified email when confidence < 0.80."""
        if decision.planned_action == "trash" and decision.confidence < 0.80:
            decision.planned_action = "label_and_archive"
            decision.ai_reason = f"[Nízká jistota {decision.confidence:.2f} -> archiv místo koše] {decision.ai_reason}".strip()
        return decision

    @staticmethod
    def _decision_to_update(msg_id: str, decision: ClassificationDecision) -> dict[str, Any]:
        return {
            "id": msg_id,
            "category": decision.category,
            "planned_action": decision.planned_action,
            "matched_rule": decision.matched_rule,
            "classified_by": decision.classified_by,
            "confidence": decision.confidence,
            "ai_reason": decision.ai_reason,
        }
