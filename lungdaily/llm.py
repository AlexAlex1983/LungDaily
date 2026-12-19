"""Minimal Claude Messages API client returning parsed JSON.

Set ANTHROPIC_API_KEY. For offline tests set LUNGDAILY_FAKE_LLM=1 (deterministic stub output).
"""
from __future__ import annotations

import json
import os
import re
import time

import requests

from .util import log, settings

API_URL = "https://api.anthropic.com/v1/messages"


class LLMError(RuntimeError):
    pass


def _check(r, role: str) -> None:
    """Raise LLMError with the API's own error message (400 bodies say what is wrong:
    low credit, unknown model, bad request). Non-retryable 4xx raise LLMFatal."""
    if r.status_code in (429, 500, 502, 503, 529):
        raise LLMError(f"HTTP {r.status_code}: {r.text[:300]}")
    if r.status_code >= 400:
        msg = f"HTTP {r.status_code} ({role}, model {getattr(r, '_ld_model', '?')}): {r.text[:500]}"
        raise LLMFatal(msg)


class LLMFatal(LLMError):
    """A request the API rejects outright (4xx other than 429): retrying will not help."""


def _extract_json(text: str):
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    elif text.startswith("```"):          # opening fence without a closing one
        text = re.sub(r"^```(?:json)?\s*", "", text)
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    raise LLMError(f"No JSON in model output: {text[:200]}")


def ask_json(role: str, system: str, user: str, fake=None):
    """role: triage | writer | checker | translator (selects model from settings; unknown -> writer)."""
    if os.environ.get("LUNGDAILY_FAKE_LLM") == "1":
        if fake is None:
            raise LLMError("fake LLM requested but no fake output given")
        return fake() if callable(fake) else fake

    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise LLMError("ANTHROPIC_API_KEY is not set")
    cfg = settings()["models"]
    body = {
        "model": cfg.get(role) or cfg["writer"],
        "max_tokens": int(cfg.get(f"{role}_max_tokens") or (8000 if role == "triage" else cfg.get("max_tokens", 1500))),
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    last = None
    for attempt in range(4):
        try:
            r = requests.post(API_URL, headers=headers, json=body, timeout=120)
            r._ld_model = body["model"]
            _check(r, role)
            data = r.json()
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
            if data.get("stop_reason") == "max_tokens":
                log.warning("LLM %s reply hit max_tokens (%s) — raise models.%s in settings.yaml",
                            role, body["max_tokens"], "triage_max_tokens" if role == "triage" else "max_tokens")
            return _extract_json(text)
        except LLMFatal as e:
            log.error("LLM %s request rejected: %s", role, e)
            raise
        except (requests.RequestException, LLMError, ValueError) as e:
            last = e
            wait = 5 * (attempt + 1)
            log.warning("LLM %s attempt %d failed: %s — retrying in %ss", role, attempt + 1, e, wait)
            time.sleep(wait)
    raise LLMError(f"LLM {role} failed after retries: {last}")


def ask_web(system: str, user: str, max_uses: int = 8, role: str = "scout", fake=None):
    """Like ask_json, but Claude may use Anthropic's server-side web search tool first."""
    if os.environ.get("LUNGDAILY_FAKE_LLM") == "1":
        if fake is None:
            raise LLMError("fake LLM requested but no fake output given")
        return fake() if callable(fake) else fake
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise LLMError("ANTHROPIC_API_KEY is not set")
    cfg = settings()["models"]
    messages = [{"role": "user", "content": user}]
    body = {
        "model": cfg.get(role) or cfg["writer"],
        "max_tokens": int(cfg.get(f"{role}_max_tokens") or 6000),
        "system": system,
        "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": max_uses}],
        "messages": messages,
    }
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    text, last = "", None
    for attempt in range(6):
        try:
            r = requests.post(API_URL, headers=headers, json=body, timeout=300)
            r._ld_model = body["model"]
            _check(r, role)
            data = r.json()
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
            if data.get("stop_reason") == "pause_turn":   # long search turn: let it continue
                messages.append({"role": "assistant", "content": data["content"]})
                continue
            return _extract_json(text)
        except LLMFatal as e:
            log.error("LLM %s web request rejected: %s", role, e)
            raise
        except (requests.RequestException, LLMError, ValueError) as e:
            last = e
            log.warning("LLM %s web attempt %d failed: %s", role, attempt + 1, e)
            time.sleep(5 * (attempt + 1))
    raise LLMError(f"LLM {role} web search failed: {last}")
