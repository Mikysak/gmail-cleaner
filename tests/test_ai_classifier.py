from __future__ import annotations

import json
from pathlib import Path

from mail_cleaner.ai_classifier import AIClassifier, _extract_json_array
from mail_cleaner.config import Settings


def test_extract_json_array_with_fences():
    raw = '```json\n[{"id": "1", "category": "FINANCE", "confidence": 0.92, "reason": "Faktura"}]\n```'
    parsed = _extract_json_array(raw)
    assert len(parsed) == 1
    assert parsed[0]["category"] == "FINANCE"


def test_ai_classifier_gemini_mocked(monkeypatch, tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        db_path=tmp_path / "test.db",
        ai_provider="gemini",
        gemini_api_key="fake-key",
    )
    clf = AIClassifier(settings)
    assert clf.is_enabled()

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        [
                                            {
                                                "id": "m1",
                                                "category": "NEWSLETTERS",
                                                "confidence": 0.96,
                                                "reason": "Reklamní newsletter",
                                            },
                                            {
                                                "id": "m2",
                                                "category": "INVALID_CAT",
                                                "confidence": 0.5,
                                                "reason": "ignored",
                                            },
                                        ]
                                    )
                                }
                            ]
                        }
                    }
                ]
            }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            return FakeResp()

    monkeypatch.setattr("mail_cleaner.ai_classifier.httpx.Client", FakeClient)

    res = clf.classify_batch(
        [
            {"id": "m1", "sender_email": "news@shop.cz", "subject": "Akce", "snippet": "..."},
            {"id": "m2", "sender_email": "x@y.cz", "subject": "Test", "snippet": "..."},
        ]
    )
    assert "m1" in res
    assert res["m1"]["category"] == "NEWSLETTERS"
    assert res["m1"]["confidence"] == 0.96
    assert "m2" not in res


def test_extract_json_array_salvages_truncated_output():
    raw = '[{"id": "1", "category": "FINANCE", "confidence": 0.9, "reason": "faktura"},\n{"id": "2", "category": "ORD'
    parsed = _extract_json_array(raw)
    assert [p["id"] for p in parsed] == ["1"]


def test_openai_batch_splits_on_400_and_maps_short_ids(monkeypatch, tmp_path: Path):
    import httpx

    settings = Settings(
        data_dir=tmp_path,
        db_path=tmp_path / "test.db",
        ai_provider="openai",
        openai_api_key="local",
        openai_base_url="http://llm/v1",
        ai_model="mistral-7b",
    )
    clf = AIClassifier(settings)
    calls: list[int] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            items = __import__("json").loads(json["messages"][1]["content"].split("\n", 1)[1])
            calls.append(len(items))
            request = httpx.Request("POST", url)
            if len(items) > 2:  # pretend the prompt is over the context window
                return httpx.Response(400, request=request, json={"error": "too long"})
            answer = [{"id": it["id"], "category": "NEWSLETTERS", "confidence": 0.9, "reason": "promo"} for it in items]
            return httpx.Response(
                200, request=request, json={"choices": [{"message": {"content": __import__("json").dumps(answer)}}]}
            )

    monkeypatch.setattr("mail_cleaner.ai_classifier.httpx.Client", FakeClient)
    msgs = [{"id": f"gmail{i}", "sender_email": "a@b.cz", "subject": "s", "snippet": ""} for i in range(5)]
    res = clf.classify_batch(msgs)

    assert set(res) == {f"gmail{i}" for i in range(5)}
    assert calls[0] == 5 and max(calls[1:]) <= 3


def test_parse_compact_answer_also_when_truncated():
    from mail_cleaner.ai_classifier import _parse_answer

    parsed = _parse_answer('{"1": ["NEWSLETTERS", 0.95], "2": ["FINANCE", 0.8], "3": ["ORD')
    assert [(p["id"], p["category"], p["confidence"]) for p in parsed] == [
        ("1", "NEWSLETTERS", 0.95),
        ("2", "FINANCE", 0.8),
    ]
