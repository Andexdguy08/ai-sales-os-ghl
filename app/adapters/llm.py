"""LLM adapter. Gemini when GEMINI_API_KEY is set, otherwise a deterministic rule-based fallback that says so.

The fallback returns None from the judging methods, which tells callers to keep their own rule-based result.
"""
from __future__ import annotations

import json
import os

import httpx

from .. import config

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class RuleBasedLLM:
    mode = "fallback"
    label = "rule-based v1 (no LLM configured)"

    def score_free_text(self, text: str) -> dict | None:
        return None

    def draft_reply(self, context: dict) -> dict | None:
        return None

    def health(self) -> dict:
        return {"ok": True, "detail": "Deterministic keyword rules. Set GEMINI_API_KEY to use Gemini."}


class GeminiLLM:
    mode = "live"

    def __init__(self, key: str):
        self._key = key
        self.model = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")
        self.label = f"gemini:{self.model}"
        self.last_error: str | None = None

    def _generate(self, prompt: str) -> dict | None:
        try:
            response = httpx.post(
                GEMINI_URL.format(model=self.model), headers={"x-goog-api-key": self._key}, timeout=20,
                json={"contents": [{"parts": [{"text": prompt}]}],
                      "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}})
            response.raise_for_status()
            text = response.json()["candidates"][0]["content"]["parts"][0]["text"]
            self.last_error = None
            return json.loads(text)
        except Exception as exc:  # noqa: BLE001 - any failure falls back to rules, visibly
            self.last_error = f"{type(exc).__name__}"
            return None

    def score_free_text(self, text: str) -> dict | None:
        data = self._generate(
            "You score a sales application's free-text answers for buying intent. Return JSON "
            '{"score": 0-100, "reason": "one sentence quoting the applicant"}. Be strict; vague answers score low.\n'
            f"Answers: {text[:1500]}")
        if not data or not isinstance(data.get("score"), (int, float)):
            return None
        return {"score": max(0.0, min(100.0, float(data["score"]))), "reason": str(data.get("reason", ""))[:400],
                "model": self.label}

    def draft_reply(self, context: dict) -> dict | None:
        data = self._generate(
            "You are a sales coach drafting ONE reply for a human closer to review. Never promise results, never "
            "discount. Acknowledge, isolate the objection, reframe on value, end with one clear next step. "
            'Return JSON {"text": "...", "rationale": "..."}.\n' + json.dumps(context)[:4000])
        if not data or not data.get("text"):
            return None
        return {"text": str(data["text"])[:900], "rationale": str(data.get("rationale", ""))[:400], "model": self.label}

    def health(self) -> dict:
        return {"ok": self.last_error is None,
                "detail": f"Gemini model {self.model}." + (f" Last call failed ({self.last_error}); rules were used."
                                                           if self.last_error else "")}


_instance = None


def get():
    global _instance
    key = config.gemini_key()
    wanted = GeminiLLM if key and os.environ.get("LLM_MODE", "auto") != "fallback" else RuleBasedLLM
    if not isinstance(_instance, wanted):
        _instance = GeminiLLM(key) if wanted is GeminiLLM else RuleBasedLLM()
    return _instance
