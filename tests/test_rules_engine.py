from __future__ import annotations

from pathlib import Path

from mail_cleaner.config import load_rules
from mail_cleaner.rules_engine import classify_with_rules

RULES_PATH = Path(__file__).resolve().parents[1] / "config" / "rules.yaml"


def _msg(**overrides):
    now_ms = 1_700_000_000_000
    base = {
        "id": "m1",
        "internal_date_ms": now_ms - (2 * 86_400_000),  # 2 days old
        "sender_email": "someone@example.com",
        "sender_domain": "example.com",
        "subject": "Hello",
        "snippet": "Normal text",
        "label_ids": ["INBOX"],
        "has_unsubscribe": False,
        "is_unread": True,
        "is_starred": False,
        "is_important": False,
        "is_sent": False,
    }
    base.update(overrides)
    return base, now_ms


def test_safety_protects_starred_and_important():
    rules = load_rules(RULES_PATH)
    msg, now_ms = _msg(is_starred=True, label_ids=["INBOX", "STARRED", "CATEGORY_PROMOTIONS"])
    dec = classify_with_rules(msg, rules, now_ms=now_ms)
    assert dec is not None
    assert dec.category == "PERSONAL_WORK"
    assert dec.planned_action == "protect"
    assert dec.classified_by == "safety"


def test_finance_rule_matches_domain_or_subject():
    rules = load_rules(RULES_PATH)
    msg1, now_ms = _msg(sender_email="info@fakturoid.cz", sender_domain="fakturoid.cz", subject="Nový dokument")
    dec1 = classify_with_rules(msg1, rules, now_ms=now_ms)
    assert dec1 is not None
    assert dec1.category == "FINANCE"
    assert dec1.planned_action == "label_and_archive"

    msg2, _ = _msg(sender_email="billing@vendor.io", sender_domain="vendor.io", subject="Vaše faktura č. 2026-01")
    dec2 = classify_with_rules(msg2, rules, now_ms=now_ms)
    assert dec2 is not None
    assert dec2.category == "FINANCE"
    assert dec2.planned_action == "label_and_archive"


def test_orders_rule_matches_carrier():
    rules = load_rules(RULES_PATH)
    msg, now_ms = _msg(sender_email="noreply@zasilkovna.cz", sender_domain="zasilkovna.cz", subject="Zásilka na cestě")
    dec = classify_with_rules(msg, rules, now_ms=now_ms)
    assert dec is not None
    assert dec.category == "ORDERS"
    assert dec.planned_action == "label_and_archive"


def test_promotions_go_to_trash_immediately():
    rules = load_rules(RULES_PATH)
    msg, now_ms = _msg(
        sender_email="shop@promo.cz",
        sender_domain="promo.cz",
        subject="Velká sleva 50%",
        label_ids=["INBOX", "CATEGORY_PROMOTIONS"],
        has_unsubscribe=True,
    )
    dec = classify_with_rules(msg, rules, now_ms=now_ms)
    assert dec is not None
    assert dec.category == "NEWSLETTERS"
    assert dec.planned_action == "trash"


def test_notifications_age_threshold():
    rules = load_rules(RULES_PATH)
    # 5 days old -> label_and_archive
    fresh, now_ms = _msg(
        sender_email="notifications@github.com",
        sender_domain="github.com",
        subject="[repo] New PR",
        internal_date_ms=1_700_000_000_000 - (5 * 86_400_000),
    )
    dec_fresh = classify_with_rules(fresh, rules, now_ms=now_ms)
    assert dec_fresh is not None
    assert dec_fresh.category == "NOTIFICATIONS"
    assert dec_fresh.planned_action == "label_and_archive"

    # 45 days old -> trash
    old, _ = _msg(
        sender_email="notifications@github.com",
        sender_domain="github.com",
        subject="[repo] Old PR",
        internal_date_ms=now_ms - (45 * 86_400_000),
    )
    dec_old = classify_with_rules(old, rules, now_ms=now_ms)
    assert dec_old is not None
    assert dec_old.category == "NOTIFICATIONS"
    assert dec_old.planned_action == "trash"


def test_personal_email_without_rules_returns_none():
    rules = load_rules(RULES_PATH)
    msg, now_ms = _msg(sender_email="karel@seznam.cz", sender_domain="seznam.cz", subject="Zítra na oběd?")
    assert classify_with_rules(msg, rules, now_ms=now_ms) is None


def test_shipping_notice_is_kept_even_from_promo_shop():
    rules = load_rules(RULES_PATH)
    msg, now_ms = _msg(
        sender_email="info@alza.cz",
        sender_domain="alza.cz",
        subject="Vaše objednávka č. 123456 byla odeslána",
        label_ids=["INBOX", "CATEGORY_PROMOTIONS"],
        has_unsubscribe=True,
    )
    dec = classify_with_rules(msg, rules, now_ms=now_ms)
    assert dec is not None and dec.category == "ORDERS" and dec.planned_action == "protect"


def test_shipping_notice_matches_without_diacritics():
    rules = load_rules(RULES_PATH)
    msg, now_ms = _msg(subject="Zasilka je pripravena k vyzvednuti")
    dec = classify_with_rules(msg, rules, now_ms=now_ms)
    assert dec is not None and dec.category == "ORDERS"


def test_job_offers_go_to_trash():
    rules = load_rules(RULES_PATH)
    msg, now_ms = _msg(sender_email="noreply@jobs.cz", sender_domain="jobs.cz", subject="Nabídka pracovních pozic pro vás")
    dec = classify_with_rules(msg, rules, now_ms=now_ms)
    assert dec is not None and dec.category == "NEWSLETTERS" and dec.planned_action == "trash"


def test_shop_promo_is_no_longer_an_order():
    rules = load_rules(RULES_PATH)
    msg, now_ms = _msg(
        sender_email="info@alza.cz",
        sender_domain="alza.cz",
        subject="Black Friday slevy až 50 %",
        label_ids=["INBOX", "CATEGORY_PROMOTIONS"],
        has_unsubscribe=True,
    )
    dec = classify_with_rules(msg, rules, now_ms=now_ms)
    assert dec is not None and dec.category == "NEWSLETTERS"
