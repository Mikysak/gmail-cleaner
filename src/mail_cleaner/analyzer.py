from __future__ import annotations

from pathlib import Path
from typing import Any

from mail_cleaner.config import RuleConfig, RuleMatchConfig, load_rules, save_rules
from mail_cleaner.database import Database


def get_sender_report(db: Database, limit: int = 50, search: str = "") -> list[dict[str, Any]]:
    """Return top senders ranked by email volume."""
    return db.get_top_senders(limit=limit, search=search)


def add_sender_rule(
    rules_path: Path,
    target: str,
    target_type: str,  # "email" | "domain"
    category: str,
    action: str,  # "protect" | "label_and_archive" | "trash"
) -> str:
    """Persist a 1-click sender/domain rule at the top of rules.yaml (right after safety)."""
    target_clean = target.strip().lower()
    if not target_clean:
        raise ValueError("Prázdný odesílatel nebo doména")

    doc = load_rules(rules_path)

    if action == "protect":
        if target_type == "email":
            if target_clean not in {e.lower() for e in doc.safety.protected_emails}:
                doc.safety.protected_emails.append(target_clean)
        else:
            if target_clean not in {d.lower() for d in doc.safety.protected_domains}:
                doc.safety.protected_domains.append(target_clean)
        save_rules(rules_path, doc)
        return f"Přidáno do chráněných ({target_type}: {target_clean})"

    rule_name = f"Vlastní ({target_type}): {target_clean} -> {category}"
    # Remove any prior custom rule with the exact same name so updates stay clean
    doc.rules = [r for r in doc.rules if r.name != rule_name]

    match_cfg = (
        RuleMatchConfig(sender_emails=[target_clean])
        if target_type == "email"
        else RuleMatchConfig(sender_domains=[target_clean])
    )
    new_rule = RuleConfig(
        name=rule_name,
        category=category,
        action=action,
        trash_after_days=0 if action == "trash" else None,
        enabled=True,
        match=match_cfg,
    )
    # Insert near the top (after starred safety rule if present)
    insert_idx = 1 if doc.rules and "hvězdičkovaných" in doc.rules[0].name else 0
    doc.rules.insert(insert_idx, new_rule)
    save_rules(rules_path, doc)
    return f"Pravidlo uloženo: {rule_name}"
