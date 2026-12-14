from __future__ import annotations

import argparse
import json
import logging
import sys

import uvicorn

from mail_cleaner.analyzer import get_sender_report
from mail_cleaner.config import get_settings
from mail_cleaner.database import Database
from mail_cleaner.engine import MailCleanerEngine
from mail_cleaner.gmail_client import GmailClient
from mail_cleaner.web import create_app


def _print_progress(msg: str, current: int, total: int) -> None:
    if total > 0:
        print(f"[{current}/{total}] {msg}", flush=True)
    else:
        print(f"[*] {msg}", flush=True)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    parser = argparse.ArgumentParser(
        prog="mail-cleaner",
        description="Automatický čistič a sortovač Gmailu (40k+ mailů)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("auth", help="Spustit interaktivní Google OAuth přihlášení (uloží token.json)")

    sync_p = sub.add_parser("sync", help="Synchronizovat metadata zpráv z Gmailu do lokální SQLite")
    sync_p.add_argument("--full", action="store_true", help="Kompletní kontrola všech ID ve schránce")
    sync_p.add_argument("--max", type=int, default=None, help="Max počet zpráv (pro testování)")

    cls_p = sub.add_parser("classify", help="Roztřídit zprávy (pravidla + volitelně AI)")
    cls_p.add_argument("--no-ai", action="store_true", help="Použít pouze deterministická pravidla")

    analyze_p = sub.add_parser("analyze", help="Vypsat největší zaplňovače schránky (Top odesílatelé)")
    analyze_p.add_argument("--limit", type=int, default=30)
    analyze_p.add_argument("--search", type=str, default="")

    clean_p = sub.add_parser("clean", help="Spustit úklid (výchozí je dry-run)")
    clean_p.add_argument("--apply", action="store_true", help="Skutečně aplikovat štítky, archivaci a Koš v Gmailu")
    clean_p.add_argument("--limit", type=int, default=None, help="Max počet zpráv k úpravě v jednom běhu")

    serve_p = sub.add_parser("serve", help="Spustit webové rozhraní a plánovač")
    serve_p.add_argument("--host", type=str, default=None)
    serve_p.add_argument("--port", type=int, default=None)

    args = parser.parse_args(argv)
    settings = get_settings()
    db = Database(settings.db_path)
    gmail = GmailClient(settings.credentials_path, settings.token_path)
    engine = MailCleanerEngine(settings, db, gmail)

    if args.command == "auth":
        gmail.authenticate_interactive_cli()
        profile = gmail.get_profile()
        print(f"Přihlášeno jako: {profile.get('emailAddress')}")
        return 0

    if args.command == "sync":
        res = engine.sync(full=args.full, max_messages=args.max, progress_cb=_print_progress)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.command == "classify":
        res = engine.classify_all(use_ai=not args.no_ai, progress_cb=_print_progress)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.command == "analyze":
        senders = get_sender_report(db, limit=args.limit, search=args.search)
        for idx, s in enumerate(senders, start=1):
            print(
                f"{idx:>2}. {s['count']:>5}x | {s['total_mb']:>6.2f} MB | "
                f"unsub={s['unsubscribe_count']:>4} | {s['sender_email']} [{s['sample_category']}]"
            )
        return 0

    if args.command == "clean":
        res = engine.clean(dry_run=not args.apply, limit=args.limit, progress_cb=_print_progress)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.command == "serve":
        app = create_app(settings=settings, enable_scheduler=True)
        uvicorn.run(
            app,
            host=args.host or settings.web_host,
            port=args.port or settings.web_port,
        )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
