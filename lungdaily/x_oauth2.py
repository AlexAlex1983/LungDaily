"""X (Twitter) OAuth 2.0 user-context tokens for posting from @LungDaily.

X apps created on or after 1 Dec 2026 cannot use OAuth 1.0a (and OAuth 1.0a is retired for all
apps in early 2027), so posting uses OAuth 2.0 with a refresh token:

* X_CLIENT_ID      OAuth 2.0 Client ID of the "LungDaily" app (Native app = public client)
* X_REFRESH_TOKEN  refresh token from the one-time authorisation (scopes tweet.read tweet.write
                   users.read follows.read follows.write offline.access). Only used the very first time, or after a re-authorisation.
* X_TOKEN_KEY      any long random phrase; encrypts the token file below

Access tokens last 2 hours and every refresh returns a NEW refresh token (the old one stops working).
The current tokens are therefore kept, encrypted with X_TOKEN_KEY, in data/x_oauth.enc, which the
workflow commits after every run (the repo is public, the file is unreadable without the key).
If that file is lost or stale, re-authorise and put the new refresh token in X_REFRESH_TOKEN.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time

import requests

from .util import DATA, log

TOKEN_URL = "https://api.x.com/2/oauth2/token"
STATE = DATA / "x_oauth.enc"
_cached: dict | None = None


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def configured() -> bool:
    return bool(_env("X_CLIENT_ID") and _env("X_TOKEN_KEY") and (_env("X_REFRESH_TOKEN") or STATE.exists()))


def _fernet():
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(hashlib.sha256(_env("X_TOKEN_KEY").encode()).digest())
    return Fernet(key)


def _load() -> dict:
    if not STATE.exists():
        return {}
    try:
        return json.loads(_fernet().decrypt(STATE.read_bytes()))
    except Exception as e:  # wrong key or damaged file
        log.warning("X OAuth2: cannot read %s (%s)", STATE.name, type(e).__name__)
        return {}


def _save(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_bytes(_fernet().encrypt(json.dumps(state).encode()))


def _refresh(refresh_token: str) -> dict | None:
    r = requests.post(TOKEN_URL, data={"grant_type": "refresh_token", "refresh_token": refresh_token,
                                       "client_id": _env("X_CLIENT_ID")}, timeout=30)
    if not r.ok:
        log.warning("X OAuth2: refresh failed: %s %s", r.status_code, " ".join(r.text.split())[:200])
        return None
    j = r.json()
    state = {"access_token": j["access_token"], "refresh_token": j.get("refresh_token") or refresh_token,
             "expires_at": int(time.time()) + int(j.get("expires_in", 7200)),
             "seed": hashlib.sha256(_env("X_REFRESH_TOKEN").encode()).hexdigest()[:16]}
    _save(state)   # save at once: the old refresh token no longer works
    return state


def access_token() -> str | None:
    """A valid user access token, refreshing (and saving the rotated refresh token) when needed."""
    global _cached
    if not configured():
        return None
    state = _cached or _load()
    if state.get("access_token") and state.get("expires_at", 0) > time.time() + 300:
        _cached = state
        return state["access_token"]
    seed = _env("X_REFRESH_TOKEN")
    seed_id = hashlib.sha256(seed.encode()).hexdigest()[:16] if seed else ""
    candidates = []
    if seed and state.get("seed") != seed_id:
        candidates.append(seed)          # a new authorisation was put into the secret: use it first
    if state.get("refresh_token"):
        candidates.append(state["refresh_token"])
    if seed and seed not in candidates:
        candidates.append(seed)
    for rt in candidates:
        new = _refresh(rt)
        if new:
            _cached = new
            return new["access_token"]
    log.error("X OAuth2: no working refresh token — re-authorise the app and update X_REFRESH_TOKEN")
    return None


def auth_header() -> str | None:
    tok = access_token()
    return f"Bearer {tok}" if tok else None
