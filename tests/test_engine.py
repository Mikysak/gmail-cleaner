from __future__ import annotations

import shutil
import time
from pathlib import Path

from mail_cleaner.analyzer import add_sender_rule, get_sender_report
from mail_cleaner.config import Settings
from mail_cleaner.database import Database
from mail_cleaner.engine import MailCleanerEngine
from mail_cleaner.gmail_client import parse_gmail_metadata


class FakeGmailClient:
    def __init__(self, messages):
        self.messages = {m["id"]: m for m in messages}
        self.labels = {"INBOX": "INBOX", "TRASH": "TRASH"}
        self.modifications = []

    def list_message_ids(self, query="", max_messages=None, page_callback=None):
        ids = list(self.messages.keys())
        if max_messages is not None:
            ids = ids[:max_messages]
        if page_callback:
            page_callback(len(ids))
        return ids

    def fetch_messages_metadata_batch(self, message_ids, batch_size=50, progress_callback=None):
        out = [parse_gmail_metadata(self.messages[mid]) for mid in message_ids if mid in self.messages]
        if progress_callback:
            progress_callback(len(out), len(message_ids))
        return out

    def get_profile(self):
        return {"emailAddress": "user@gmail.com"}

    def ensure_label(self, label_name):
        if label_name not in self.labels:
            self.labels[label_name] = f"LBL_{len(self.labels)}"
        return self.labels[label_name]

    def batch_modify_messages(self, message_ids, add_label_ids=None, remove_label_ids=None):
        self.modifications.append(
            {
                "ids": list(message_ids),
                "add": add_label_ids or [],
                "remove": remove_label_ids or [],
            }
        )
        return len(message_ids)


def _raw_gmail_msg(mid: str, sender: str, subject: str, labels: list[str], age_days: int = 2, unsub: bool = False):
    ts_ms = int((time.time() - age_days * 86400) * 1000)
    headers = [
        {"name": "From", "value": sender},
        {"name": "Subject", "value": subject},
    ]
    if unsub:
        headers.append({"name": "List-Unsubscribe", "value": "<mailto:unsub@example.com>"})
    return {
        "id": mid,
        "threadId": f"t_{mid}",
        "internalDate": str(ts_ms),
        "sizeEstimate": 20480,
        "snippet": f"Snippet for {subject}",
        "labelIds": labels,
        "payload": {"headers": headers},
    }


def test_full_pipeline_sync_classify_dry_run_and_apply(tmp_path: Path):
    rules_src = Path(__file__).resolve().parents[1] / "config" / "rules.yaml"
    rules_dst = tmp_path / "rules.yaml"
    shutil.copy(rules_src, rules_dst)

    settings = Settings(
        data_dir=tmp_path,
        rules_path=rules_dst,
        db_path=tmp_path / "mail.db",
        credentials_path=tmp_path / "credentials.json",
        token_path=tmp_path / "token.json",
        ai_provider="none",
    )
    db = Database(settings.db_path)

    raw_msgs = [
        _raw_gmail_msg("m1", "Marketing <promo@eshop.cz>", "Velký výprodej -50%", ["INBOX", "CATEGORY_PROMOTIONS"], unsub=True),
        _raw_gmail_msg("m2", "Fakturoid <robot@fakturoid.cz>", "Faktura 2026001", ["INBOX"]),
        _raw_gmail_msg("m3", "Kamarád <pepa@seznam.cz>", "Ahoj, jdeš na pivo?", ["INBOX", "STARRED"]),
    ]
    gmail = FakeGmailClient(raw_msgs)
    engine = MailCleanerEngine(settings, db, gmail)  # type: ignore[arg-type]

    # 1. Sync
    sync_res = engine.sync(full=True)
    assert sync_res["newly_fetched"] == 3

    # 2. Classify
    cls_res = engine.classify_all(use_ai=False)
    assert cls_res["rule_matched"] == 3

    # 3. Dry run does not mutate Gmail
    dry_res = engine.clean(dry_run=True)
    assert dry_res["trashed"] == 1
    assert dry_res["archived"] == 1
    assert dry_res["protected"] == 1
    assert gmail.modifications == []

    # 4. Apply mutates Gmail and persists applied_action
    apply_res = engine.clean(dry_run=False)
    assert apply_res["trashed"] == 1
    assert apply_res["archived"] == 1
    assert apply_res["protected"] == 1
    assert len(gmail.modifications) == 3

    # Second run has nothing pending
    second_dry = engine.clean(dry_run=True)
    assert second_dry["total_pending"] == 0

    # Sender report & 1-click rule
    top = get_sender_report(db, limit=10)
    assert len(top) >= 2
    msg = add_sender_rule(rules_dst, "custom@spammer.cz", "email", "NEWSLETTERS", "trash")
    assert "Pravidlo uloženo" in msg


def test_ai_classifies_one_message_per_automated_sender(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        rules_path=tmp_path / "rules.yaml",
        db_path=tmp_path / "mail.db",
        credentials_path=tmp_path / "credentials.json",
        token_path=tmp_path / "token.json",
        ai_provider="none",
    )
    (tmp_path / "rules.yaml").write_text("rules: []\n", encoding="utf-8")
    db = Database(settings.db_path)
    raw_msgs = [
        _raw_gmail_msg(f"a{i}", "Neznamy obchod <info@xyz-unknown.cz>", f"Zprava {i}", ["INBOX"]) for i in range(5)
    ] + [
        _raw_gmail_msg("p1", "Pepa <pepa@gmail.com>", "Ahoj", ["INBOX"]),
        _raw_gmail_msg("p2", "Pepa <pepa@gmail.com>", "Cus", ["INBOX"]),
    ]
    engine = MailCleanerEngine(settings, db, FakeGmailClient(raw_msgs))  # type: ignore[arg-type]
    engine.sync(full=True)

    seen: list[list[str]] = []

    class FakeAI:
        provider = "fake"

        def is_enabled(self):
            return True

        def classify_batch(self, batch):
            seen.append([m["id"] for m in batch])
            return {m["id"]: {"category": "NOTIFICATIONS", "confidence": 0.9, "reason": ""} for m in batch}

    engine.ai = FakeAI()  # type: ignore[assignment]
    res = engine.classify_all(use_ai=True)

    sent = [mid for b in seen for mid in b]
    assert len([m for m in sent if m.startswith("a")]) == 1  # one representative for the shop
    assert {"p1", "p2"} <= set(sent)  # webmail senders are classified individually
    assert res["ai_classified"] == 7


def test_subject_template_groups_numbers_but_not_different_subjects():
    from mail_cleaner.engine import subject_template

    assert subject_template("Re: Objednávka č. 123 odeslána") == subject_template("Objednávka č. 456 odeslána")
    assert subject_template("Objednávka č. 1 odeslána") != subject_template("Sleva 30 % jen dnes")


def test_rerun_reuses_existing_ai_verdicts(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        rules_path=tmp_path / "rules.yaml",
        db_path=tmp_path / "mail.db",
        credentials_path=tmp_path / "credentials.json",
        token_path=tmp_path / "token.json",
        ai_provider="none",
    )
    shutil.copy(Path(__file__).resolve().parents[1] / "config" / "rules.yaml", tmp_path / "rules.yaml")
    db = Database(settings.db_path)
    raw = [_raw_gmail_msg("x1", "Shop <a@shop-unknown.cz>", "Neco", ["INBOX"])]
    engine = MailCleanerEngine(settings, db, FakeGmailClient(raw))  # type: ignore[arg-type]
    engine.sync(full=True)
    calls: list[str] = []

    class FakeAI:
        provider = "fake"

        def is_enabled(self):
            return True

        def classify_batch(self, batch):
            calls.extend(m["id"] for m in batch)
            return {m["id"]: {"category": "FINANCE", "confidence": 0.9, "reason": "x"} for m in batch}

    engine.ai = FakeAI()  # type: ignore[assignment]
    engine.classify_all(use_ai=True)
    second = engine.classify_all(use_ai=True)

    assert calls == ["x1"]  # the model is asked only once
    assert second["ai_reused"] == 1


def test_spam_filter_candidates_skip_senders_with_any_important_mail(tmp_path: Path):
    db = Database(tmp_path / "mail.db")
    msgs = []
    for i in range(6):
        msgs.append(parse_gmail_metadata(_raw_gmail_msg(f"s{i}", "Spam <promo@spam.cz>", f"Sleva {i}", ["INBOX"])))
        msgs.append(parse_gmail_metadata(_raw_gmail_msg(f"w{i}", "Wish <info@wish.com>", f"Akce {i}", ["INBOX"])))
    db.upsert_messages(msgs)
    upd = []
    for m in msgs:
        upd.append({"id": m["id"], "category": "NEWSLETTERS", "planned_action": "trash", "matched_rule": "",
                    "classified_by": "rule", "confidence": 1.0, "ai_reason": ""})
    upd[-1].update(category="ORDERS", planned_action="protect")  # one shipping notice from wish
    db.update_classifications(upd)

    cands = db.get_spam_filter_candidates(exclude_domains=set())
    assert [c["sender_email"] for c in cands] == ["promo@spam.cz"]
    assert db.get_spam_filter_candidates(exclude_domains={"spam.cz"}) == []
