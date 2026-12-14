from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from mail_cleaner.config import Settings

logger = logging.getLogger(__name__)

VALID_CATEGORIES = {
    "PERSONAL_WORK",
    "FINANCE",
    "ORDERS",
    "NOTIFICATIONS",
    "NEWSLETTERS",
}

SYSTEM_PROMPT = """Jsi přesný klasifikátor e-mailů. Roztřiď každý e-mail do PRÁVĚ JEDNÉ kategorie:
- PERSONAL_WORK: Osobní zprávy od lidí, kolegů, rodiny, zákaznická podpora konkrétního dotazu, pracovní komunikace.
- FINANCE: Faktury, bankovní výpisy, účtenky, daně, potvrzení plateb, pojištění, splátky.
- ORDERS: Potvrzení objednávek z e-shopů, sledování zásilek, informace o doručení (Zásilkovna, PPL, Alza apod.).
- NOTIFICATIONS: Automatická upozornění ze služeb, sociálních sítí, GitHub, přihlášení k účtu, kalendář, systémové alerty.
- NEWSLETTERS: Marketingové newslettery, slevy, promoakce, výprodeje, hromadné reklamní rozesílky.

Rozhoduj hlavně podle PŘEDMĚTU a úryvku, ne podle odesílatele: stejný e-shop posílá důležité
zprávy o objednávce i reklamu. Příklady:
- "Vaše objednávka byla odeslána", "Zásilka je připravena k vyzvednutí" -> ORDERS
- "Nabídka pracovních pozic", "Nové pozice pro vás", job alert -> NEWSLETTERS
- "Sleva 30 % jen dnes" od téhož e-shopu -> NEWSLETTERS
Jiné kategorie než těchto 5 NEPOUŽÍVEJ.
Vrať VÝHRADNĚ jeden JSON objekt, kde klíč je id e-mailu a hodnota je [KATEGORIE, jistota 0-1], bez vysvětlení:
{"1": ["NEWSLETTERS", 0.95], "2": ["PERSONAL_WORK", 0.6]}
Pokud si nejsi jistý u osobního mailu vs. reklamy, upřednostni PERSONAL_WORK s nižší jistotou."""

# Output tokens budgeted per e-mail in the compact answer ("12": ["NEWSLETTERS", 0.95])
OUTPUT_TOKENS_PER_ITEM = 20
_COMPACT_PAIR = re.compile(r'"([^"\s]+)"\s*:\s*\[\s*"([A-Za-z_]+)"\s*(?:,\s*([0-9]*\.?[0-9]+))?\s*\]')


def _parse_answer(text: str) -> list[dict[str, Any]]:
    """Accept the compact {"id": [CAT, conf]} map (also when truncated) or a list of objects."""
    pairs = _COMPACT_PAIR.findall(text)
    if pairs:
        return [
            {"id": mid, "category": cat, "confidence": float(conf) if conf else 0.75, "reason": ""}
            for mid, cat, conf in pairs
        ]
    return _extract_json_array(text)


def _extract_json_array(text: str) -> list[dict[str, Any]]:
    cleaned = text.strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start != -1 and end != -1 and end > start:
        candidate = cleaned[start : end + 1]
    else:
        candidate = cleaned
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        # Local models sometimes truncate or break the array: salvage every complete flat object.
        salvaged: list[dict[str, Any]] = []
        for obj_text in re.findall(r"\{[^{}]*\}", cleaned):
            try:
                obj = json.loads(obj_text)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                salvaged.append(obj)
        if not salvaged:
            raise
        return salvaged
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise ValueError("AI response is not a JSON list")
    return [item for item in data if isinstance(item, dict)]


class AIClassifier:
    """Batched LLM email classifier supporting Gemini, OpenAI, and local Ollama."""

    def __init__(self, settings: Settings) -> None:
        self.provider = settings.ai_provider.strip().lower()
        self.model = settings.ai_model.strip()
        self.gemini_api_key = settings.gemini_api_key.strip()
        self.openai_api_key = settings.openai_api_key.strip()
        self.openai_base_url = settings.openai_base_url.rstrip("/")
        self.ollama_base_url = settings.ollama_base_url.rstrip("/")

    def is_enabled(self) -> bool:
        if self.provider == "none" or not self.provider:
            return False
        if self.provider == "gemini":
            return bool(self.gemini_api_key)
        if self.provider == "openai":
            return bool(self.openai_api_key)
        if self.provider == "ollama":
            return bool(self.ollama_base_url)
        return False

    def classify_batch(self, messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Classify a batch of message metadata dicts. Returns {msg_id: {category, confidence, reason}}.

        If the model rejects the request (e.g. prompt over the context window -> HTTP 400) or
        returns unusable JSON, the batch is split in half and retried, down to single e-mails.
        """
        if not messages or not self.is_enabled():
            return {}
        try:
            return self._classify_once(messages)
        except (httpx.HTTPStatusError, ValueError) as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            if isinstance(exc, httpx.HTTPStatusError) and status != 400:
                raise
            if len(messages) == 1:
                logger.warning("AI nezvládla zařadit e-mail %s: %s", messages[0].get("id"), exc)
                return {}
            mid = len(messages) // 2
            logger.info("AI dávka %d e-mailů selhala (%s), dělím na poloviny.", len(messages), exc)
            results = self.classify_batch(messages[:mid])
            results.update(self.classify_batch(messages[mid:]))
            return results

    def _classify_once(self, messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        # Short numeric ids save tokens and stop the model from mangling 16-char Gmail ids.
        id_map = {str(i + 1): m["id"] for i, m in enumerate(messages)}
        compact_items = [
            {
                "id": str(i + 1),
                "from": (m.get("from_raw") or m.get("sender_email", ""))[:100],
                "subject": (m.get("subject") or "")[:150],
                "snippet": (m.get("snippet") or "")[:160],
                "unsubscribe": bool(m.get("has_unsubscribe")),
            }
            for i, m in enumerate(messages)
        ]
        user_prompt = (
            f"Klasifikuj následujících {len(messages)} e-mailů:\n"
            + json.dumps(compact_items, ensure_ascii=False)
        )

        raw_text = self._call_provider(user_prompt, max_tokens=OUTPUT_TOKENS_PER_ITEM * len(messages) + 50)
        parsed = _parse_answer(raw_text)

        results: dict[str, dict[str, Any]] = {}
        for item in parsed:
            short_id = str(item.get("id", "")).strip()
            msg_id = id_map.get(short_id, short_id if short_id in id_map.values() else "")
            cat = str(item.get("category", "")).strip().upper()
            if not msg_id or cat not in VALID_CATEGORIES:
                continue
            try:
                conf = float(item.get("confidence", 0.75))
            except (TypeError, ValueError):
                conf = 0.75
            conf = max(0.0, min(1.0, conf))
            results[msg_id] = {
                "category": cat,
                "confidence": conf,
                "reason": str(item.get("reason", ""))[:200],
            }
        return results

    def _call_provider(self, user_prompt: str, max_tokens: int = 1500) -> str:
        if self.provider == "gemini":
            return self._call_gemini(user_prompt)
        if self.provider == "openai":
            return self._call_openai(user_prompt, max_tokens=max_tokens)
        if self.provider == "ollama":
            return self._call_ollama(user_prompt)
        raise ValueError(f"Unsupported AI provider: {self.provider}")

    def _call_gemini(self, user_prompt: str) -> str:
        model = self.model or "gemini-2.5-flash"
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            f"?key={self.gemini_api_key}"
        )
        payload = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
        candidates = data.get("candidates", [])
        if not candidates:
            return "[]"
        parts = candidates[0].get("content", {}).get("parts", [])
        return "".join(str(p.get("text", "")) for p in parts)

    def _call_openai(self, user_prompt: str, max_tokens: int = 1500) -> str:
        model = self.model or "gpt-4o-mini"
        url = f"{self.openai_base_url}/chat/completions"
        headers = {"Authorization": f"Bearer {self.openai_api_key}"}
        payload = {
            "model": model,
            "temperature": 0.1,
            "max_tokens": max_tokens,
            # Forces pure JSON (vLLM guided decoding / OpenAI JSON mode): no "Based on the email..."
            # preamble that eats the token budget and breaks parsing.
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        # Local GPU models answer slowly under parallel load; allow up to 3 minutes per batch.
        with httpx.Client(timeout=180.0) as client:
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        choices = data.get("choices", [])
        if not choices:
            return "[]"
        return str(choices[0].get("message", {}).get("content", "[]"))

    def _call_ollama(self, user_prompt: str) -> str:
        model = self.model or "llama3.1:8b"
        url = f"{self.ollama_base_url}/api/chat"
        payload = {
            "model": model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.1},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        with httpx.Client(timeout=120.0) as client:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
        return str(data.get("message", {}).get("content", "[]"))
