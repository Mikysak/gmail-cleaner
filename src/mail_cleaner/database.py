from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """SQLite cache and audit store optimized for 40,000+ Gmail messages."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT,
                    internal_date_ms INTEGER NOT NULL DEFAULT 0,
                    size_estimate INTEGER NOT NULL DEFAULT 0,
                    from_raw TEXT NOT NULL DEFAULT '',
                    sender_name TEXT NOT NULL DEFAULT '',
                    sender_email TEXT NOT NULL DEFAULT '',
                    sender_domain TEXT NOT NULL DEFAULT '',
                    subject TEXT NOT NULL DEFAULT '',
                    snippet TEXT NOT NULL DEFAULT '',
                    label_ids TEXT NOT NULL DEFAULT '[]',
                    has_unsubscribe INTEGER NOT NULL DEFAULT 0,
                    is_unread INTEGER NOT NULL DEFAULT 0,
                    is_starred INTEGER NOT NULL DEFAULT 0,
                    is_important INTEGER NOT NULL DEFAULT 0,
                    is_sent INTEGER NOT NULL DEFAULT 0,
                    is_in_inbox INTEGER NOT NULL DEFAULT 0,
                    is_trashed INTEGER NOT NULL DEFAULT 0,
                    category TEXT,
                    planned_action TEXT,
                    matched_rule TEXT,
                    classified_by TEXT,
                    confidence REAL,
                    ai_reason TEXT,
                    applied_action TEXT,
                    applied_at TEXT,
                    synced_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_messages_sender_email ON messages(sender_email);
                CREATE INDEX IF NOT EXISTS idx_messages_sender_domain ON messages(sender_domain);
                CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(internal_date_ms DESC);
                CREATE INDEX IF NOT EXISTS idx_messages_category ON messages(category);
                CREATE INDEX IF NOT EXISTS idx_messages_planned_action ON messages(planned_action);
                CREATE INDEX IF NOT EXISTS idx_messages_trashed ON messages(is_trashed);

                CREATE TABLE IF NOT EXISTS sync_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS action_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    mode TEXT NOT NULL,
                    total_processed INTEGER NOT NULL DEFAULT 0,
                    trashed_count INTEGER NOT NULL DEFAULT 0,
                    archived_count INTEGER NOT NULL DEFAULT 0,
                    labeled_count INTEGER NOT NULL DEFAULT 0,
                    protected_count INTEGER NOT NULL DEFAULT 0,
                    error_count INTEGER NOT NULL DEFAULT 0,
                    summary_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS sender_ai_cache (
                    sender_email TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0.0,
                    reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                """
            )

    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_state(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_state (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def delete_state(self, key: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM sync_state WHERE key = ?", (key,))

    def get_existing_message_ids(self, ids: list[str]) -> set[str]:
        if not ids:
            return set()
        found: set[str] = set()
        with self.connect() as conn:
            # SQLite parameter limit safety: chunk by 900
            for i in range(0, len(ids), 900):
                chunk = ids[i : i + 900]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT id FROM messages WHERE id IN ({placeholders})", chunk
                ).fetchall()
                found.update(str(r["id"]) for r in rows)
        return found

    def upsert_messages(self, messages: list[dict[str, Any]]) -> int:
        if not messages:
            return 0
        now = utc_now_iso()
        rows = []
        for m in messages:
            labels = m.get("label_ids", [])
            labels_json = json.dumps(labels, ensure_ascii=False)
            rows.append(
                (
                    m["id"],
                    m.get("thread_id", ""),
                    int(m.get("internal_date_ms", 0)),
                    int(m.get("size_estimate", 0)),
                    m.get("from_raw", ""),
                    m.get("sender_name", ""),
                    m.get("sender_email", "").lower(),
                    m.get("sender_domain", "").lower(),
                    m.get("subject", ""),
                    m.get("snippet", ""),
                    labels_json,
                    1 if m.get("has_unsubscribe") else 0,
                    1 if "UNREAD" in labels else 0,
                    1 if "STARRED" in labels else 0,
                    1 if "IMPORTANT" in labels else 0,
                    1 if "SENT" in labels else 0,
                    1 if "INBOX" in labels else 0,
                    1 if "TRASH" in labels else 0,
                    now,
                )
            )

        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO messages (
                    id, thread_id, internal_date_ms, size_estimate,
                    from_raw, sender_name, sender_email, sender_domain,
                    subject, snippet, label_ids, has_unsubscribe,
                    is_unread, is_starred, is_important, is_sent, is_in_inbox, is_trashed,
                    synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    thread_id = excluded.thread_id,
                    internal_date_ms = excluded.internal_date_ms,
                    size_estimate = excluded.size_estimate,
                    from_raw = excluded.from_raw,
                    sender_name = excluded.sender_name,
                    sender_email = excluded.sender_email,
                    sender_domain = excluded.sender_domain,
                    subject = excluded.subject,
                    snippet = excluded.snippet,
                    label_ids = excluded.label_ids,
                    has_unsubscribe = excluded.has_unsubscribe,
                    is_unread = excluded.is_unread,
                    is_starred = excluded.is_starred,
                    is_important = excluded.is_important,
                    is_sent = excluded.is_sent,
                    is_in_inbox = excluded.is_in_inbox,
                    is_trashed = excluded.is_trashed,
                    synced_at = excluded.synced_at
                """,
                rows,
            )
        return len(rows)

    def iter_active_messages(self, only_unclassified: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM messages WHERE is_trashed = 0"
        if only_unclassified:
            query += " AND (category IS NULL OR category = '')"
        query += " ORDER BY internal_date_ms DESC"
        with self.connect() as conn:
            rows = conn.execute(query).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def get_unclassified_messages(self, limit: int = 500) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM messages
                WHERE is_trashed = 0 AND (category IS NULL OR category = '' OR category = 'UNCLASSIFIED')
                ORDER BY internal_date_ms DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def update_classifications(self, updates: list[dict[str, Any]]) -> int:
        if not updates:
            return 0
        rows = [
            (
                u.get("category"),
                u.get("planned_action"),
                u.get("matched_rule"),
                u.get("classified_by"),
                u.get("confidence"),
                u.get("ai_reason"),
                u["id"],
            )
            for u in updates
        ]
        with self.connect() as conn:
            conn.executemany(
                """
                UPDATE messages SET
                    category = ?,
                    planned_action = ?,
                    matched_rule = ?,
                    classified_by = ?,
                    confidence = ?,
                    ai_reason = ?
                WHERE id = ?
                """,
                rows,
            )
        return len(rows)

    def mark_applied(self, message_ids: list[str], action: str) -> None:
        if not message_ids:
            return
        now = utc_now_iso()
        trashed_flag = 1 if action == "trash" else 0
        with self.connect() as conn:
            for i in range(0, len(message_ids), 900):
                chunk = message_ids[i : i + 900]
                placeholders = ",".join("?" for _ in chunk)
                if action == "trash":
                    conn.execute(
                        f"""
                        UPDATE messages
                        SET applied_action = ?, applied_at = ?, is_trashed = 1, is_in_inbox = 0
                        WHERE id IN ({placeholders})
                        """,
                        [action, now, *chunk],
                    )
                elif action == "label_and_archive":
                    conn.execute(
                        f"""
                        UPDATE messages
                        SET applied_action = ?, applied_at = ?, is_in_inbox = 0
                        WHERE id IN ({placeholders})
                        """,
                        [action, now, *chunk],
                    )
                else:
                    conn.execute(
                        f"""
                        UPDATE messages
                        SET applied_action = ?, applied_at = ?
                        WHERE id IN ({placeholders})
                        """,
                        [action, now, *chunk],
                    )
        _ = trashed_flag

    def get_pending_actions(self, limit: int | None = None) -> list[dict[str, Any]]:
        query = """
            SELECT * FROM messages
            WHERE is_trashed = 0
              AND planned_action IN ('trash', 'label_and_archive', 'protect')
              AND (applied_action IS NULL OR applied_action != planned_action)
            ORDER BY internal_date_ms DESC
        """
        params: tuple[Any, ...] = ()
        if limit is not None:
            query += " LIMIT ?"
            params = (limit,)
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def get_sender_ai_cache(self, sender_emails: list[str]) -> dict[str, dict[str, Any]]:
        if not sender_emails:
            return {}
        result: dict[str, dict[str, Any]] = {}
        with self.connect() as conn:
            for i in range(0, len(sender_emails), 900):
                chunk = [s.lower() for s in sender_emails[i : i + 900]]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM sender_ai_cache WHERE sender_email IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    result[str(r["sender_email"])] = dict(r)
        return result

    def upsert_sender_ai_cache(self, entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        now = utc_now_iso()
        rows = [
            (
                e["sender_email"].lower(),
                e["category"],
                float(e.get("confidence", 0.0)),
                e.get("reason", ""),
                now,
            )
            for e in entries
            if e.get("sender_email")
        ]
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO sender_ai_cache (sender_email, category, confidence, reason, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(sender_email) DO UPDATE SET
                    category = excluded.category,
                    confidence = excluded.confidence,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                rows,
            )

    def get_overview_stats(self) -> dict[str, Any]:
        with self.connect() as conn:
            totals = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_messages,
                    SUM(CASE WHEN is_trashed = 0 THEN 1 ELSE 0 END) AS active_messages,
                    SUM(CASE WHEN is_trashed = 1 THEN 1 ELSE 0 END) AS trashed_messages,
                    SUM(CASE WHEN is_trashed = 0 AND is_in_inbox = 1 THEN 1 ELSE 0 END) AS inbox_messages,
                    SUM(CASE WHEN is_trashed = 0 AND is_unread = 1 THEN 1 ELSE 0 END) AS unread_messages,
                    COALESCE(SUM(CASE WHEN is_trashed = 0 THEN size_estimate ELSE 0 END), 0) AS total_bytes,
                    SUM(CASE WHEN is_trashed = 0 AND planned_action = 'trash' AND (applied_action IS NULL OR applied_action != 'trash') THEN 1 ELSE 0 END) AS pending_trash,
                    SUM(CASE WHEN is_trashed = 0 AND planned_action = 'label_and_archive' AND (applied_action IS NULL OR applied_action != 'label_and_archive') THEN 1 ELSE 0 END) AS pending_archive
                FROM messages
                """
            ).fetchone()

            by_category = conn.execute(
                """
                SELECT
                    COALESCE(category, 'UNCLASSIFIED') AS category,
                    COALESCE(planned_action, 'none') AS planned_action,
                    COUNT(*) AS count,
                    COALESCE(SUM(size_estimate), 0) AS bytes
                FROM messages
                WHERE is_trashed = 0
                GROUP BY COALESCE(category, 'UNCLASSIFIED'), COALESCE(planned_action, 'none')
                ORDER BY count DESC
                """
            ).fetchall()

            last_runs = conn.execute(
                "SELECT * FROM action_runs ORDER BY id DESC LIMIT 10"
            ).fetchall()

        return {
            "total_messages": int(totals["total_messages"] or 0),
            "active_messages": int(totals["active_messages"] or 0),
            "trashed_messages": int(totals["trashed_messages"] or 0),
            "inbox_messages": int(totals["inbox_messages"] or 0),
            "unread_messages": int(totals["unread_messages"] or 0),
            "total_mb": round(float(totals["total_bytes"] or 0) / (1024 * 1024), 2),
            "pending_trash": int(totals["pending_trash"] or 0),
            "pending_archive": int(totals["pending_archive"] or 0),
            "by_category": [dict(r) for r in by_category],
            "last_runs": [dict(r) for r in last_runs],
        }

    def get_spam_filter_candidates(
        self, exclude_domains: set[str], limit: int = 30, min_count: int = 5
    ) -> list[dict[str, Any]]:
        """Senders whose EVERY cached message (incl. already trashed) is a newsletter/notification
        headed for Trash. A sender with even one order, invoice or personal mail is never offered."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    sender_email,
                    MAX(sender_name) AS sender_name,
                    sender_domain,
                    COUNT(*) AS count,
                    SUM(is_trashed) AS trashed_count,
                    MAX(internal_date_ms) AS newest_ms
                FROM messages
                WHERE sender_email != ''
                GROUP BY sender_email, sender_domain
                HAVING COUNT(*) >= ?
                   AND SUM(CASE WHEN category IN ('NEWSLETTERS', 'NOTIFICATIONS') THEN 0 ELSE 1 END) = 0
                   AND SUM(CASE WHEN planned_action = 'trash' OR applied_action = 'trash' THEN 1 ELSE 0 END) = COUNT(*)
                   AND SUM(is_starred) = 0 AND SUM(is_important) = 0 AND SUM(is_sent) = 0
                ORDER BY count DESC
                """,
                (min_count,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            if d["sender_domain"] in exclude_domains:
                continue
            out.append(d)
            if len(out) >= limit:
                break
        return out

    def get_top_senders(self, limit: int = 50, search: str = "") -> list[dict[str, Any]]:
        where = "WHERE is_trashed = 0 AND sender_email != ''"
        params: list[Any] = []
        if search:
            where += " AND (sender_email LIKE ? OR sender_domain LIKE ? OR sender_name LIKE ?)"
            q = f"%{search.lower()}%"
            params.extend([q, q, q])
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    sender_email,
                    MAX(sender_name) AS sender_name,
                    sender_domain,
                    COUNT(*) AS count,
                    SUM(is_unread) AS unread_count,
                    SUM(has_unsubscribe) AS unsubscribe_count,
                    COALESCE(SUM(size_estimate), 0) AS total_bytes,
                    MIN(internal_date_ms) AS oldest_ms,
                    MAX(internal_date_ms) AS newest_ms,
                    MAX(category) AS sample_category,
                    MAX(planned_action) AS sample_action
                FROM messages
                {where}
                GROUP BY sender_email, sender_domain
                ORDER BY count DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            d["total_mb"] = round(float(d["total_bytes"]) / (1024 * 1024), 2)
            results.append(d)
        return results

    def get_messages_sample(
        self,
        category: str | None = None,
        planned_action: str | None = None,
        search: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where = ["is_trashed = 0"]
        params: list[Any] = []
        if category:
            if category == "UNCLASSIFIED":
                where.append("(category IS NULL OR category = '' OR category = 'UNCLASSIFIED')")
            else:
                where.append("category = ?")
                params.append(category)
        if planned_action:
            where.append("planned_action = ?")
            params.append(planned_action)
        if search:
            where.append("(sender_email LIKE ? OR subject LIKE ?)")
            q = f"%{search}%"
            params.extend([q, q])
        params.append(limit)
        sql = f"""
            SELECT * FROM messages
            WHERE {' AND '.join(where)}
            ORDER BY internal_date_ms DESC
            LIMIT ?
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def record_run_start(self, mode: str) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO action_runs (started_at, mode) VALUES (?, ?)",
                (utc_now_iso(), mode),
            )
            return int(cur.lastrowid)

    def record_run_finish(
        self,
        run_id: int,
        total_processed: int,
        trashed_count: int,
        archived_count: int,
        labeled_count: int,
        protected_count: int,
        error_count: int,
        summary: dict[str, Any],
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE action_runs SET
                    finished_at = ?,
                    total_processed = ?,
                    trashed_count = ?,
                    archived_count = ?,
                    labeled_count = ?,
                    protected_count = ?,
                    error_count = ?,
                    summary_json = ?
                WHERE id = ?
                """,
                (
                    utc_now_iso(),
                    total_processed,
                    trashed_count,
                    archived_count,
                    labeled_count,
                    protected_count,
                    error_count,
                    json.dumps(summary, ensure_ascii=False),
                    run_id,
                ),
            )

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["label_ids"] = json.loads(d.get("label_ids") or "[]")
        except json.JSONDecodeError:
            d["label_ids"] = []
        return d
