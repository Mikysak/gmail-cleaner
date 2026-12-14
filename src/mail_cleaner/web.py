from __future__ import annotations

import json
import logging
import os
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote
from typing import Any, AsyncIterator

import httpx
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from mail_cleaner.ai_classifier import AIClassifier
from mail_cleaner.analyzer import add_sender_rule, get_sender_report
from mail_cleaner.config import Settings, get_settings, load_rules, save_runtime_overrides
from mail_cleaner.database import Database
from mail_cleaner.engine import FREE_WEBMAIL_DOMAINS, MailCleanerEngine
from mail_cleaner.gmail_client import GmailClient

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


class JobManager:
    """Thread-safe single-flight background task runner for sync/classify/clean."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = False
        self.current_task = ""
        self.message = "Připraveno"
        self.progress_current = 0
        self.progress_total = 0
        self.last_result: dict[str, Any] | None = None
        self.last_error: str | None = None

    def start(self, task_name: str, fn: Any) -> bool:
        with self._lock:
            if self.running:
                return False
            self.running = True
            self.current_task = task_name
            self.message = f"Spouštím: {task_name}..."
            self.progress_current = 0
            self.progress_total = 0
            self.last_error = None

        def _worker() -> None:
            try:
                res = fn(self._on_progress)
                with self._lock:
                    self.last_result = res
                    self.message = f"Dokončeno: {task_name}"
            except Exception as exc:
                logger.exception("Background job %s failed", task_name)
                with self._lock:
                    self.last_error = str(exc)
                    self.message = f"Chyba ({task_name}): {exc}"
            finally:
                with self._lock:
                    self.running = False

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return True

    def _on_progress(self, msg: str, current: int, total: int) -> None:
        with self._lock:
            self.message = msg
            self.progress_current = current
            self.progress_total = total

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "current_task": self.current_task,
                "message": self.message,
                "progress_current": self.progress_current,
                "progress_total": self.progress_total,
                "last_result": self.last_result,
                "last_error": self.last_error,
            }


def create_app(settings: Settings | None = None, enable_scheduler: bool = True) -> FastAPI:
    cfg = settings or get_settings()
    db = Database(cfg.db_path)
    gmail = GmailClient(cfg.credentials_path, cfg.token_path)
    engine = MailCleanerEngine(cfg, db, gmail)
    jobs = JobManager()
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    oauth_states: dict[str, Any] = {}

    scheduler: BackgroundScheduler | None = None

    def scheduled_pipeline() -> None:
        if not gmail.has_valid_token():
            logger.info("Scheduled run skipped: Gmail is not authenticated yet.")
            return

        def _run(progress_cb: Any) -> dict[str, Any]:
            sync_res = engine.sync(full=False, progress_cb=progress_cb)
            cls_res = engine.classify_all(use_ai=True, progress_cb=progress_cb)
            clean_res = engine.clean(
                dry_run=not cfg.auto_clean_enabled,
                progress_cb=progress_cb,
            )
            return {"sync": sync_res, "classify": cls_res, "clean": clean_res}

        jobs.start("Plánovaný automatický běh", _run)

    def _sync_scheduler_job() -> None:
        if scheduler is None:
            return
        cron_expr = cfg.auto_sync_cron.strip()
        if cron_expr:
            scheduler.add_job(
                scheduled_pipeline,
                CronTrigger.from_crontab(cron_expr),
                id="auto_mail_cleaner",
                replace_existing=True,
            )
        elif scheduler.get_job("auto_mail_cleaner") is not None:
            scheduler.remove_job("auto_mail_cleaner")

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        nonlocal scheduler
        if enable_scheduler:
            try:
                scheduler = BackgroundScheduler()
                scheduler.start()
                _sync_scheduler_job()
                if cfg.auto_sync_cron.strip():
                    logger.info("APScheduler started with cron: %s", cfg.auto_sync_cron)
            except Exception as exc:
                logger.warning("Failed to start scheduler (%s): %s", cfg.auto_sync_cron, exc)
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)

    app = FastAPI(title="Mail Cleaner", version="0.1.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = db
    app.state.gmail = gmail
    app.state.engine = engine
    app.state.jobs = jobs

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def dashboard(
        request: Request,
        category: str | None = Query(default=None),
        search: str = Query(default=""),
        setup_msg: str = Query(default=""),
        setup_err: str = Query(default=""),
    ) -> HTMLResponse:
        stats = db.get_overview_stats()
        senders = get_sender_report(db, limit=40, search=search)
        messages = db.get_messages_sample(category=category, search=search, limit=50)
        rules_doc = load_rules(cfg.rules_path)
        has_credentials = gmail.has_credentials_file()
        has_token = gmail.has_valid_token()
        has_synced = stats["total_messages"] > 0
        has_classified = any(
            r["category"] != "UNCLASSIFIED" for r in stats["by_category"]
        )
        filter_scope = has_token and gmail.has_filter_scope()
        filter_candidates, filter_error = _filter_candidates(rules_doc, with_existing=filter_scope)
        has_dry_run = any(r["mode"] == "dry_run" for r in stats["last_runs"])
        has_applied = any(r["mode"] == "apply" for r in stats["last_runs"])

        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "stats": stats,
                "senders": senders,
                "messages": messages,
                "rules_doc": rules_doc,
                "selected_category": category or "",
                "search": search,
                "setup_msg": setup_msg,
                "setup_err": setup_err,
                "has_credentials": has_credentials,
                "has_token": has_token,
                "has_synced": has_synced,
                "has_classified": has_classified,
                "has_dry_run": has_dry_run,
                "has_applied": has_applied,
                "oauth_redirect_uri": cfg.oauth_redirect_uri,
                "user_email": db.get_state("user_email", ""),
                "ai_provider": cfg.ai_provider,
                "ai_model": cfg.ai_model,
                "ollama_base_url": cfg.ollama_base_url,
                "openai_base_url": cfg.openai_base_url,
                "has_gemini_key": bool(cfg.gemini_api_key.strip()),
                "has_openai_key": bool(cfg.openai_api_key.strip()),
                "ai_enabled": engine.ai.is_enabled(),
                "auto_sync_cron": cfg.auto_sync_cron,
                "auto_clean_enabled": cfg.auto_clean_enabled,
                "job": jobs.snapshot(),
                "filter_scope": filter_scope,
                "filter_candidates": filter_candidates,
                "filter_error": filter_error,
            },
        )

    @app.get("/auth/login")
    def auth_login() -> RedirectResponse:
        if not gmail.has_credentials_file():
            raise HTTPException(
                status_code=400,
                detail=f"Chybí {cfg.credentials_path}. Stáhni OAuth credentials.json z Google Cloud Console do složky data/.",
            )
        if cfg.oauth_redirect_uri.startswith("http://localhost") or cfg.oauth_redirect_uri.startswith("http://127.0.0.1"):
            os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
        state = secrets.token_urlsafe(24)
        flow = gmail.create_web_oauth_flow(cfg.oauth_redirect_uri, state=state)
        auth_url, _ = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="true",
            prompt="consent",
        )
        oauth_states[state] = flow
        return RedirectResponse(url=auth_url)

    @app.get("/auth/callback")
    def auth_callback(request: Request, state: str = "", code: str = "", error: str = "") -> RedirectResponse:
        if error:
            raise HTTPException(status_code=400, detail=f"Google OAuth chyba: {error}")
        flow = oauth_states.pop(state, None)
        if flow is None:
            raise HTTPException(status_code=400, detail="Neplatný nebo expirovaný OAuth state.")
        if cfg.oauth_redirect_uri.startswith("http://localhost") or cfg.oauth_redirect_uri.startswith("http://127.0.0.1"):
            os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
        auth_response = str(request.url)
        if cfg.oauth_redirect_uri.startswith("http://") and auth_response.startswith("https://"):
            auth_response = "http://" + auth_response[len("https://") :]
        email_addr = gmail.finish_web_oauth(flow, auth_response)
        if email_addr:
            db.set_state("user_email", email_addr)
        return RedirectResponse(url="/", status_code=303)

    @app.post("/api/setup/credentials")
    async def api_upload_credentials(
        file: UploadFile | None = File(default=None),
        credentials_json: str = Form(default=""),
    ) -> JSONResponse:
        raw_text = credentials_json.strip()
        if file is not None and file.filename:
            raw_bytes = await file.read()
            raw_text = raw_bytes.decode("utf-8", errors="replace").strip()

        if not raw_text:
            raise HTTPException(status_code=400, detail="Nahraj soubor credentials.json nebo vlož jeho obsah.")

        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"Neplatný JSON formát: {exc}") from exc

        client_block = parsed.get("web") or parsed.get("installed")
        if not isinstance(parsed, dict) or not isinstance(client_block, dict):
            raise HTTPException(
                status_code=400,
                detail="JSON neobsahuje objekt 'web' ani 'installed' z Google Cloud Console.",
            )
        if not client_block.get("client_id") or not client_block.get("client_secret"):
            raise HTTPException(
                status_code=400,
                detail="Chybí 'client_id' nebo 'client_secret' v OAuth souboru.",
            )

        cfg.credentials_path.parent.mkdir(parents=True, exist_ok=True)
        cfg.credentials_path.write_text(json.dumps(parsed, indent=2, ensure_ascii=False), encoding="utf-8")

        warning = ""
        redirect_uris = client_block.get("redirect_uris", [])
        if "web" in parsed and cfg.oauth_redirect_uri not in redirect_uris:
            warning = (
                f"Pozor: v redirect_uris chybí {cfg.oauth_redirect_uri}. "
                "Pokud Google OAuth skončí chybou redirect_uri_mismatch, přidej tuto URI v Google Cloud Console."
            )

        return JSONResponse({"saved": True, "warning": warning})

    @app.post("/api/setup/disconnect")
    def api_disconnect_gmail() -> JSONResponse:
        if cfg.token_path.exists():
            cfg.token_path.unlink()
        gmail._service = None
        db.delete_state("user_email")
        return JSONResponse({"disconnected": True})

    @app.post("/api/setup/settings")
    def api_save_settings(
        ai_provider: str = Form(default="none"),
        ai_model: str = Form(default=""),
        gemini_api_key: str = Form(default=""),
        openai_api_key: str = Form(default=""),
        openai_base_url: str = Form(default="https://api.openai.com/v1"),
        ollama_base_url: str = Form(default="http://host.docker.internal:11434"),
        auto_sync_cron: str = Form(default="0 */6 * * *"),
        auto_clean_enabled: bool = Form(default=False),
    ) -> JSONResponse:
        provider_clean = ai_provider.strip().lower()
        if provider_clean not in {"none", "gemini", "openai", "ollama"}:
            raise HTTPException(status_code=400, detail="Nepodporovaný AI provider.")

        cron_clean = auto_sync_cron.strip()
        if cron_clean:
            try:
                CronTrigger.from_crontab(cron_clean)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Neplatný cron výraz: {exc}") from exc

        updates: dict[str, Any] = {
            "ai_provider": provider_clean,
            "ai_model": ai_model.strip(),
            "openai_base_url": openai_base_url.strip() or "https://api.openai.com/v1",
            "ollama_base_url": ollama_base_url.strip() or "http://host.docker.internal:11434",
            "auto_sync_cron": cron_clean,
            "auto_clean_enabled": bool(auto_clean_enabled),
        }
        if gemini_api_key.strip():
            updates["gemini_api_key"] = gemini_api_key.strip()
        if openai_api_key.strip():
            updates["openai_api_key"] = openai_api_key.strip()

        save_runtime_overrides(cfg, updates)
        engine.ai = AIClassifier(cfg)
        _sync_scheduler_job()
        return JSONResponse(
            {
                "saved": True,
                "ai_provider": cfg.ai_provider,
                "ai_enabled": engine.ai.is_enabled(),
                "auto_sync_cron": cfg.auto_sync_cron,
                "auto_clean_enabled": cfg.auto_clean_enabled,
            }
        )

    @app.post("/api/setup/test-ai")
    def api_test_ai(
        ai_provider: str = Form(default=""),
        ollama_base_url: str = Form(default=""),
        openai_base_url: str = Form(default=""),
    ) -> JSONResponse:
        provider = (ai_provider or cfg.ai_provider).strip().lower()
        if provider == "none":
            return JSONResponse({"ok": True, "message": "AI je vypnuté (používají se jen pravidla)."})

        if provider == "ollama":
            base = (ollama_base_url or cfg.ollama_base_url).rstrip("/")
            try:
                with httpx.Client(timeout=5.0) as client:
                    resp = client.get(f"{base}/api/tags")
                    resp.raise_for_status()
                    data = resp.json()
                models = [m.get("name") for m in data.get("models", []) if m.get("name")]
                return JSONResponse(
                    {
                        "ok": True,
                        "models": models,
                        "message": f"Ollama připojena ({len(models)} dostupných modelů).",
                    }
                )
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Nelze se připojit k Ollama ({base}): {exc}") from exc

        if provider == "gemini":
            if not cfg.gemini_api_key.strip():
                raise HTTPException(status_code=400, detail="Nejprve ulož GEMINI_API_KEY.")
            return JSONResponse({"ok": True, "message": "Gemini API klíč je uložen a připraven."})

        if provider == "openai":
            base = (openai_base_url or cfg.openai_base_url).rstrip("/")
            if base.startswith("https://api.openai.com") and not cfg.openai_api_key.strip():
                raise HTTPException(status_code=400, detail="Nejprve ulož OPENAI_API_KEY.")
            try:
                headers = (
                    {"Authorization": f"Bearer {cfg.openai_api_key.strip()}"}
                    if cfg.openai_api_key.strip()
                    else {}
                )
                with httpx.Client(timeout=5.0) as client:
                    resp = client.get(f"{base}/models", headers=headers)
                    resp.raise_for_status()
                    data = resp.json()
                models = [m.get("id") for m in data.get("data", []) if m.get("id")]
                return JSONResponse(
                    {
                        "ok": True,
                        "models": models,
                        "message": f"Endpoint připojen ({len(models)} dostupných modelů).",
                    }
                )
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Nelze se připojit k API ({base}): {exc}") from exc

        raise HTTPException(status_code=400, detail=f"Neznámý provider: {provider}")

    @app.get("/api/status")
    def api_status() -> JSONResponse:
        return JSONResponse(
            {
                "job": jobs.snapshot(),
                "stats": db.get_overview_stats(),
                "has_credentials": gmail.has_credentials_file(),
                "has_token": gmail.has_valid_token(),
            }
        )

    @app.post("/api/sync")
    def api_sync(full: bool = Form(default=False)) -> JSONResponse:
        if not gmail.has_valid_token():
            raise HTTPException(status_code=400, detail="Nejprve připoj Gmail účet.")
        started = jobs.start(
            "Synchronizace Gmailu" + (" (kompletní)" if full else " (přírůstková)"),
            lambda cb: engine.sync(full=full, progress_cb=cb),
        )
        if not started:
            raise HTTPException(status_code=409, detail="Jiná úloha již běží.")
        return JSONResponse({"started": True})

    @app.post("/api/classify")
    def api_classify(use_ai: bool = Form(default=True)) -> JSONResponse:
        started = jobs.start(
            "Klasifikace zpráv (pravidla + AI)" if use_ai else "Klasifikace zpráv (pravidla)",
            lambda cb: engine.classify_all(use_ai=use_ai, progress_cb=cb),
        )
        if not started:
            raise HTTPException(status_code=409, detail="Jiná úloha již běží.")
        return JSONResponse({"started": True})

    @app.post("/api/clean")
    def api_clean(dry_run: bool = Form(default=True)) -> JSONResponse:
        if not dry_run and not gmail.has_valid_token():
            raise HTTPException(status_code=400, detail="Nejprve připoj Gmail účet.")
        label = "Dry-Run náhled úklidu" if dry_run else "Úklid Gmailu (Aplikovat)"
        started = jobs.start(label, lambda cb: engine.clean(dry_run=dry_run, progress_cb=cb))
        if not started:
            raise HTTPException(status_code=409, detail="Jiná úloha již běží.")
        return JSONResponse({"started": True, "dry_run": dry_run})

    @app.post("/api/rules/sender")
    def api_add_sender_rule(
        target: str = Form(...),
        target_type: str = Form(default="email"),
        category: str = Form(...),
        action: str = Form(...),
    ) -> RedirectResponse:
        add_sender_rule(
            rules_path=cfg.rules_path,
            target=target,
            target_type=target_type,
            category=category,
            action=action,
        )
        # Re-run deterministic classification synchronously (fast in SQLite)
        engine.classify_all(use_ai=False)
        return RedirectResponse(url="/", status_code=303)

    def _filter_candidates(rules_doc: Any, with_existing: bool) -> tuple[list[dict[str, Any]], str]:
        """Top pure-spam senders for Gmail filters, marked if a filter for them already exists."""
        exclude = set(FREE_WEBMAIL_DOMAINS) | {d.lower() for d in rules_doc.safety.protected_domains}
        protected_emails = {e.lower() for e in rules_doc.safety.protected_emails}
        candidates = [
            c
            for c in db.get_spam_filter_candidates(exclude_domains=exclude, limit=30)
            if c["sender_email"].lower() not in protected_emails
        ]
        error = ""
        if with_existing:
            try:
                existing = {
                    str(f.get("criteria", {}).get("from", "")).lower(): f for f in gmail.list_filters()
                }
            except Exception as exc:  # show the page even if Gmail is unreachable
                existing, error = {}, f"Nelze načíst filtry z Gmailu: {exc}"
            for c in candidates:
                f = existing.get(c["sender_email"].lower())
                c["filter_target"] = ",".join(f.get("action", {}).get("addLabelIds", [])) if f else ""
        return candidates, error

    @app.post("/api/filters/create")
    def api_create_filters(senders: list[str] = Form(default=[])) -> RedirectResponse:
        if not gmail.has_valid_token():
            raise HTTPException(status_code=400, detail="Nejprve připoj Gmail účet.")
        if not gmail.has_filter_scope():
            return RedirectResponse(
                url="/?setup_err=" + quote("Chybí oprávnění pro filtry: klikni na Povolit filtry a znovu se přihlas."),
                status_code=303,
            )
        rules_doc = load_rules(cfg.rules_path)
        allowed, _ = _filter_candidates(rules_doc, with_existing=True)
        allowed_map = {c["sender_email"].lower(): c for c in allowed}
        created: dict[str, int] = {"SPAM": 0, "TRASH": 0}
        skipped, failed = 0, []
        for sender in {x.strip().lower() for x in senders if x.strip()}:
            cand = allowed_map.get(sender)
            if cand is None or cand.get("filter_target"):
                skipped += 1  # not a safe candidate any more, or filter already exists
                continue
            try:
                _, target = gmail.create_sender_filter(sender, to_spam=True)
                created[target] += 1
            except Exception as exc:
                logger.warning("Filtr pro %s selhal: %s", sender, exc)
                failed.append(sender)
        msg = f"Vytvořeno filtrů: {created['SPAM']} do Spamu, {created['TRASH']} do Koše; přeskočeno {skipped}."
        if failed:
            msg += f" Selhalo: {', '.join(failed[:5])}"
        return RedirectResponse(url=f"/?setup_msg={quote(msg)}#filters", status_code=303)

    @app.get("/api/senders")
    def api_senders(limit: int = 50, search: str = "") -> JSONResponse:
        return JSONResponse({"senders": get_sender_report(db, limit=limit, search=search)})

    @app.get("/api/messages")
    def api_messages(category: str | None = None, search: str = "", limit: int = 100) -> JSONResponse:
        return JSONResponse({"messages": db.get_messages_sample(category=category, search=search, limit=limit)})

    return app
