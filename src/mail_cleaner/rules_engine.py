from __future__ import annotations

import time
import unicodedata
from dataclasses import dataclass
from typing import Any

from mail_cleaner.config import CategoryConfig, RuleConfig, RulesDocument, SafetyConfig


@dataclass
class ClassificationDecision:
    category: str
    planned_action: str  # protect | label_and_archive | trash | none
    matched_rule: str
    classified_by: str  # safety | rule | ai | default
    confidence: float = 1.0
    ai_reason: str = ""


def _domain_matches(sender_domain: str, target_domains: list[str]) -> bool:
    if not sender_domain or not target_domains:
        return False
    sd = sender_domain.lower().strip()
    for d in target_domains:
        td = d.lower().strip()
        if not td:
            continue
        if sd == td or sd.endswith("." + td):
            return True
    return False


def fold_text(text: str) -> str:
    """Lowercase and strip diacritics so 'Zásilka' matches 'zasilka' and vice versa."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _any_keyword_in(text: str, keywords: list[str]) -> bool:
    if not text or not keywords:
        return False
    folded = fold_text(text)
    return any(fold_text(kw.strip()) in folded for kw in keywords if kw.strip())


def resolve_action(
    action: str,
    trash_after_days: int | None,
    age_days: float,
) -> str:
    """Resolve effective action considering age threshold."""
    if action in {"trash", "trash_if_old"}:
        if trash_after_days is not None and trash_after_days > 0 and age_days < trash_after_days:
            return "label_and_archive"
        return "trash"
    if action in {"protect", "label_and_archive"}:
        return action
    return "none"


def evaluate_safety(msg: dict[str, Any], safety: SafetyConfig) -> ClassificationDecision | None:
    """Protect starred, important, sent, or whitelisted messages from ever being trashed."""
    if safety.protect_starred and msg.get("is_starred"):
        return ClassificationDecision(
            category="PERSONAL_WORK",
            planned_action="protect",
            matched_rule="safety:starred",
            classified_by="safety",
        )
    if safety.protect_important_label and msg.get("is_important"):
        return ClassificationDecision(
            category="PERSONAL_WORK",
            planned_action="protect",
            matched_rule="safety:important",
            classified_by="safety",
        )
    if safety.protect_sent_by_me and msg.get("is_sent"):
        return ClassificationDecision(
            category="PERSONAL_WORK",
            planned_action="protect",
            matched_rule="safety:sent",
            classified_by="safety",
        )

    sender_email = str(msg.get("sender_email", "")).lower().strip()
    sender_domain = str(msg.get("sender_domain", "")).lower().strip()

    if sender_email and sender_email in {e.lower().strip() for e in safety.protected_emails}:
        return ClassificationDecision(
            category="PERSONAL_WORK",
            planned_action="protect",
            matched_rule="safety:protected_email",
            classified_by="safety",
        )
    if _domain_matches(sender_domain, safety.protected_domains):
        return ClassificationDecision(
            category="PERSONAL_WORK",
            planned_action="protect",
            matched_rule="safety:protected_domain",
            classified_by="safety",
        )
    return None


def rule_matches_message(msg: dict[str, Any], rule: RuleConfig, now_ms: int) -> bool:
    """Evaluate deterministic rule match criteria against a message dict."""
    if not rule.enabled:
        return False

    m = rule.match
    age_days = max(0.0, (now_ms - int(msg.get("internal_date_ms", 0))) / 86_400_000.0)

    # 1. Filters (all configured filters must pass)
    has_filters = False
    if m.has_unsubscribe is not None:
        has_filters = True
        if bool(msg.get("has_unsubscribe")) != m.has_unsubscribe:
            return False
    if m.is_unread is not None:
        has_filters = True
        if bool(msg.get("is_unread")) != m.is_unread:
            return False
    if m.min_age_days is not None:
        has_filters = True
        if age_days < m.min_age_days:
            return False
    if m.max_age_days is not None:
        has_filters = True
        if age_days > m.max_age_days:
            return False

    # 2. Positive matchers
    sender_email = str(msg.get("sender_email", "")).lower().strip()
    sender_domain = str(msg.get("sender_domain", "")).lower().strip()
    subject = str(msg.get("subject", ""))
    snippet = str(msg.get("snippet", ""))
    labels = set(msg.get("label_ids") or [])

    matcher_results: list[bool] = []
    if m.sender_domains:
        matcher_results.append(_domain_matches(sender_domain, m.sender_domains))
    if m.sender_emails:
        allowed_emails = {e.lower().strip() for e in m.sender_emails if e.strip()}
        matcher_results.append(sender_email in allowed_emails)
    if m.subject_keywords:
        matcher_results.append(_any_keyword_in(subject, m.subject_keywords))
    if m.snippet_keywords:
        matcher_results.append(_any_keyword_in(snippet, m.snippet_keywords))
    if m.any_gmail_labels:
        target_labels = set(m.any_gmail_labels)
        matcher_results.append(bool(labels & target_labels))

    if not matcher_results:
        return has_filters

    if m.match_mode == "all":
        return all(matcher_results)
    return any(matcher_results)


def classify_with_rules(
    msg: dict[str, Any],
    rules_doc: RulesDocument,
    now_ms: int | None = None,
) -> ClassificationDecision | None:
    """Apply safety checks and deterministic rules. Returns None if unmatched."""
    if now_ms is None:
        now_ms = int(time.time() * 1000)

    safety_decision = evaluate_safety(msg, rules_doc.safety)
    if safety_decision is not None:
        return safety_decision

    age_days = max(0.0, (now_ms - int(msg.get("internal_date_ms", 0))) / 86_400_000.0)

    for rule in rules_doc.rules:
        if rule_matches_message(msg, rule, now_ms):
            cat_cfg = rules_doc.categories.get(rule.category)
            effective_days = (
                rule.trash_after_days
                if rule.trash_after_days is not None
                else (cat_cfg.trash_after_days if cat_cfg else None)
            )
            planned = resolve_action(rule.action, effective_days, age_days)
            return ClassificationDecision(
                category=rule.category,
                planned_action=planned,
                matched_rule=rule.name,
                classified_by="rule",
                confidence=1.0,
            )

    return None


def decision_for_category(
    category: str,
    rules_doc: RulesDocument,
    msg: dict[str, Any],
    classified_by: str,
    confidence: float,
    reason: str = "",
    now_ms: int | None = None,
) -> ClassificationDecision:
    """Build a ClassificationDecision from a category name using rules.yaml category defaults."""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    age_days = max(0.0, (now_ms - int(msg.get("internal_date_ms", 0))) / 86_400_000.0)
    cat_cfg: CategoryConfig | None = rules_doc.categories.get(category)
    if cat_cfg is None:
        return ClassificationDecision(
            category="UNCLASSIFIED",
            planned_action="none",
            matched_rule="",
            classified_by=classified_by,
            confidence=confidence,
            ai_reason=reason,
        )
    planned = resolve_action(cat_cfg.action, cat_cfg.trash_after_days, age_days)
    return ClassificationDecision(
        category=category,
        planned_action=planned,
        matched_rule=f"category:{category}",
        classified_by=classified_by,
        confidence=confidence,
        ai_reason=reason,
    )
