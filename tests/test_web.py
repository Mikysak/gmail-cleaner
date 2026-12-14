from __future__ import annotations

import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from mail_cleaner.config import Settings
from mail_cleaner.web import create_app


def test_web_dashboard_and_api(tmp_path: Path):
    rules_src = Path(__file__).resolve().parents[1] / "config" / "rules.yaml"
    rules_dst = tmp_path / "rules.yaml"
    shutil.copy(rules_src, rules_dst)

    settings = Settings(
        data_dir=tmp_path,
        rules_path=rules_dst,
        db_path=tmp_path / "web_test.db",
        credentials_path=tmp_path / "credentials.json",
        token_path=tmp_path / "token.json",
        ai_provider="none",
    )
    app = create_app(settings=settings, enable_scheduler=False)
    client = TestClient(app)

    r_health = client.get("/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "Mail Cleaner" in r_home.text

    r_status = client.get("/api/status")
    assert r_status.status_code == 200
    assert "stats" in r_status.json()

    r_rule = client.post(
        "/api/rules/sender",
        data={
            "target": "spam@test.cz",
            "target_type": "email",
            "category": "NEWSLETTERS",
            "action": "trash",
        },
        follow_redirects=False,
    )
    assert r_rule.status_code == 303


def test_setup_credentials_and_runtime_settings(tmp_path: Path):
    rules_src = Path(__file__).resolve().parents[1] / "config" / "rules.yaml"
    rules_dst = tmp_path / "rules.yaml"
    shutil.copy(rules_src, rules_dst)

    settings = Settings(
        data_dir=tmp_path,
        rules_path=rules_dst,
        db_path=tmp_path / "setup_test.db",
        credentials_path=tmp_path / "credentials.json",
        token_path=tmp_path / "token.json",
        ai_provider="none",
    )
    app = create_app(settings=settings, enable_scheduler=False)
    client = TestClient(app)

    # Reject invalid JSON
    bad = client.post("/api/setup/credentials", data={"credentials_json": "not-json"})
    assert bad.status_code == 400

    # Save valid web OAuth credentials
    valid_creds = '{"web":{"client_id":"cid","client_secret":"csec","redirect_uris":["http://localhost:8090/auth/callback"]}}'
    ok = client.post("/api/setup/credentials", data={"credentials_json": valid_creds})
    assert ok.status_code == 200
    assert ok.json()["saved"] is True
    assert ok.json()["warning"] == ""
    assert (tmp_path / "credentials.json").exists()

    # Save AI & scheduler settings and verify key preservation when left blank
    s1 = client.post(
        "/api/setup/settings",
        data={
            "ai_provider": "gemini",
            "ai_model": "gemini-2.5-flash",
            "gemini_api_key": "secret-123",
            "auto_sync_cron": "0 */4 * * *",
            "auto_clean_enabled": "true",
        },
    )
    assert s1.status_code == 200
    assert s1.json()["ai_enabled"] is True
    assert s1.json()["auto_clean_enabled"] is True

    # Blank key preserves previous key
    s2 = client.post(
        "/api/setup/settings",
        data={
            "ai_provider": "gemini",
            "ai_model": "gemini-2.5-flash",
            "gemini_api_key": "",
            "auto_sync_cron": "0 */4 * * *",
            "auto_clean_enabled": "false",
        },
    )
    assert s2.status_code == 200
    assert s2.json()["ai_enabled"] is True
    assert s2.json()["auto_clean_enabled"] is False
    assert (tmp_path / "runtime_config.json").exists()
