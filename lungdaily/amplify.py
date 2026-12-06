"""Share new articles on X and Telegram (LinkedIn runs after deploy: linkedin_share.run), and send a run report to your private Telegram chat.

X posting uses OAuth 2.0 user context (x_oauth2.py: X_CLIENT_ID, X_TOKEN_KEY, X_REFRESH_TOKEN) when set up,
else OAuth 1.0a (X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_SECRET; retired by X in early 2027)
(the site's own X account). Telegram: TELEGRAM_BOT_TOKEN, TELEGRAM_CHANNEL (e.g. @lungdaily),
TELEGRAM_ADMIN_CHAT_ID (your user id, for reports).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import os
import secrets
import time
import urllib.parse

import requests

import datetime as dt

from .util import DATA, POSTS, log, now, parse_date, read_json, settings, write_json

AMPLIFY_QUEUE = DATA / "amplify_queue.json"
HELD = DATA / "held.json"
TWEET_URL = "https://api.x.com/2/tweets"
NO_CREDITS = "__x_no_credits__"   # post_x result when the X account is out of pay-per-use credits
X_BACKLOG_HOURS = 48                # keep unposted articles queued this long while X is unavailable


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _oauth1_header(method: str, url: str) -> str:
    q = urllib.parse.quote
    params = {
        "oauth_consumer_key": _env("X_API_KEY"),
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": _env("X_ACCESS_TOKEN"),
        "oauth_version": "1.0",
    }
    base_params = "&".join(f"{q(k, safe='')}={q(v, safe='')}" for k, v in sorted(params.items()))
    base = "&".join([method.upper(), q(url, safe=""), q(base_params, safe="")])
    key = f"{q(_env("X_API_SECRET"), safe='')}&{q(_env("X_ACCESS_SECRET"), safe='')}"
    sig = base64.b64encode(hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    params["oauth_signature"] = sig
    return "OAuth " + ", ".join(f'{q(k, safe="")}="{q(v, safe="")}"' for k, v in sorted(params.items()))


HASHTAGS = {
    "copd": "#COPD", "asthma": "#Asthma", "lung-cancer": "#LungCancer", "screening": "#Screening",
    "bronchiectasis": "#Bronchiectasis", "ild": "#ILD", "tb": "#TB", "rehab": "#PulmonaryRehab",
    "air-pollution": "#AirPollution", "tobacco": "#Tobacco", "vaping": "#Vaping", "ai": "#AIinHealth",
    "who": "#WHO", "guidelines": "#Guidelines", "global-health": "#GlobalHealth", "ncds": "#NCDs",
    "paediatrics": "#Paediatrics", "primary-care": "#PrimaryCare",
}


def mentions_for(rec: dict, cfg: dict, site: dict) -> list[str]:
    """Accounts to tag: the source author, accounts they tagged, and followed voices named in the article."""
    import re
    from .util import load_yaml
    if not cfg.get("x_mention_authors"):
        return []
    own = (site.get("x_handle") or "").lower()
    blocked = {h.lower().lstrip("@") for h in (load_yaml("optout.yaml").get("x_handles") or [])}
    out: list[str] = []

    def add(h):
        h = (h or "").lstrip("@")
        if h and h.lower() not in blocked and h.lower() != own and h.lower() not in {x.lower() for x in out}:
            out.append(h)

    src = rec.get("source") or {}
    if src.get("source") == "x":
        add(src.get("author_handle"))
    for h in rec.get("mentions") or []:
        add(h)
    text = " ".join([rec.get("headline", ""), rec.get("body", ""), " ".join(rec.get("people") or [])])
    for v in load_yaml("voices.yaml").get("voices", []):
        if not v.get("x"):
            continue
        for name in [v.get("name", "")] + list(v.get("aliases") or []):
            if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text):
                add(v["x"])
                break
    return out[: int(cfg.get("x_max_mentions", 3))]


def x_text(rec: dict, url: str, cfg: dict, site: dict | None = None) -> str:
    """Headline, tags, hashtags and link, fitted to 280 characters (links count as 23)."""
    site = site or {}
    tags = " ".join(f"@{h}" for h in mentions_for(rec, cfg, site))
    from .awareness import hashtags_for
    hashtags = hashtags_for(rec)[:1]   # awareness day hashtag first (e.g. #WorldCOPDDay)
    for t in rec.get("tags") or []:
        if t in HASHTAGS and HASHTAGS[t] not in hashtags:
            hashtags.append(HASHTAGS[t])
    hashtags = hashtags[: int(cfg.get("x_hashtags", 2))]

    def compose(head, hs):
        parts = [head]
        if tags:
            parts.append(tags)
        if hs:
            parts.append(" ".join(hs))
        return "\n\n".join(parts) + "\n\n", "\n\n".join(parts) + "\n\n" + url

    head = rec["headline"]
    while True:
        prefix, full = compose(head, hashtags)
        if len(prefix) + 23 <= 280:
            return full
        if hashtags:
            hashtags = hashtags[:-1]
            continue
        head = head[: max(20, len(head) - (len(prefix) + 23 - 280) - 1)].rstrip() + "…"


def _oauth1_ok() -> bool:
    return all(os.environ.get(k) for k in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET"))


def x_configured() -> bool:
    from . import x_oauth2
    return x_oauth2.configured() or _oauth1_ok()


def x_auth(method: str, url: str) -> str | None:
    """Authorization header for the @LungDaily account: OAuth 2.0 user token (X_CLIENT_ID + X_TOKEN_KEY +
    refresh token) when set up, else the OAuth 1.0a keys (retired by X in early 2027)."""
    from . import x_oauth2
    if x_oauth2.configured():
        h = x_oauth2.auth_header()
        if h:
            return h
    return _oauth1_header(method, url) if _oauth1_ok() else None


def post_x(rec: dict, url: str, cfg: dict) -> str | None:
    if not x_configured():
        log.info("X posting: credentials missing, skipping")
        return None
    body = {"text": x_text(rec, url, cfg, settings()["site"])}
    if cfg["x_quote_source_tweet"] and rec["embed"].get("type") == "x" and rec["embed"].get("tweet_id"):
        body["quote_tweet_id"] = rec["embed"]["tweet_id"]
    r = requests.post(TWEET_URL, json=body, headers={"Authorization": x_auth("POST", TWEET_URL) or ""}, timeout=30)
    if r.status_code == 402:
        log.error("X posting: 402 — credits exhausted")
        return NO_CREDITS
    if r.status_code >= 400 and "quote_tweet_id" in body:
        body.pop("quote_tweet_id")  # quoted post may be protected/deleted — retry as a plain post
        r = requests.post(TWEET_URL, json=body, headers={"Authorization": x_auth("POST", TWEET_URL) or ""}, timeout=30)
    if r.status_code >= 400:
        detail = " ".join(r.text.split())[:400]
        hint = (" — check that the Access Token/Secret were generated AFTER setting the app to Read and write, "
                "and that all four X_* secrets come from the same @LungDaily app") if r.status_code in (401, 403) else ""
        log.warning("X posting failed: %s %s%s", r.status_code, detail, hint)
        return None
    return r.json().get("data", {}).get("id")


def tg_send(chat: str, text: str) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token or not chat:
        return False
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json={
        "chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": False}, timeout=30)
    if r.status_code >= 400:
        log.warning("Telegram send failed: %s", r.text[:200])
    return r.ok


def write_github_summary(done: list, stats: dict | None, base: str) -> None:
    """Run report shown on the GitHub Actions run page (Summary)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    held = read_json(HELD, [])
    lines = ["## LungDaily run report", ""]
    if stats:
        lines.append(f"Triaged **{stats.get('triaged', 0)}** · candidates **{stats.get('candidates', 0)}** · "
                     f"published **{stats.get('published', 0)}** · held **{stats.get('held', 0)}**")
        lines.append("")
    if done:
        lines.append("### Published")
        for slug in done:
            rec = read_json(POSTS / f"{slug}.json", None)
            if rec:
                lines.append(f"- [{rec['headline']}]({base}/news/{slug}/)")
        lines.append("")
    if held:
        lines.append("### Held for review")
        lines.append("Release: Actions → Pipeline → Run workflow → `release` + slug. Drop: `discard` + slug.")
        lines.append("")
        for h in held:
            issues = "; ".join(h["checker"]["issues"]) or "awaiting review"
            lines.append(f"- **{h['headline']}**  \n  slug: `{h['slug']}` — {issues}")
    sug = sorted(read_json(DATA / "suggested_voices.json", {}).values(), key=lambda e: (-e["hits"], -e.get("followers", 0)))
    if sug:
        lines += ["", "### Suggested voices (high-scoring posts, not yet followed)",
                  "Add the ones you trust to `config/voices.yaml`.", ""]
        for e in sug[:10]:
            lines.append(f"- **{e.get('name')}** @{e['handle']} — {e['hits']} strong post(s), "
                         f"{e.get('followers', 0):,} followers — {e.get('bio', '')} ([example]({e['example']}))")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def run(stats: dict | None = None) -> None:
    cfg = settings()
    acfg, base = cfg["amplify"], cfg["site"]["base_url"].rstrip("/")
    queue = read_json(AMPLIFY_QUEUE, [])
    done = []
    no_credits, x_posted, max_x = False, 0, int(acfg.get("x_max_posts_per_run", 2))
    for slug in queue:
        path = POSTS / f"{slug}.json"
        rec = read_json(path, None)
        if not rec:
            done.append(slug)
            continue
        url = f"{base}/news/{slug}/"
        shared = rec.setdefault("shared", {})
        retry = False
        if acfg["x_post"] and "x" not in shared:
            pub = parse_date(rec.get("published_at"))
            fresh = pub is None or now() - pub < dt.timedelta(hours=X_BACKLOG_HOURS)
            if no_credits or x_posted >= max_x:
                # X out of credits, or this run's posting cap reached: wait in the queue without
                # counting an attempt, so a backlog goes out a few per run once X works again
                retry = fresh
                tid = None
            else:
                tid = post_x(rec, url, acfg)
            if tid == NO_CREDITS:
                no_credits, tid, retry = True, None, fresh
            elif tid:
                shared["x"] = tid
                x_posted += 1
            elif not retry and x_configured() and not no_credits and x_posted < max_x:
                attempts = rec.get("x_attempts", 0) + 1
                rec["x_attempts"] = attempts
                retry = attempts < 4  # try again on the next runs, then give up
        channel = os.environ.get("TELEGRAM_CHANNEL") or cfg["site"].get("telegram_channel")
        if acfg["telegram_post"] and "telegram" not in shared and channel:
            msg = f"<b>{html.escape(rec['headline'])}</b>\n\n{html.escape(rec['dek'])}\n\n{url}"
            if tg_send(channel, msg):
                shared["telegram"] = True
        write_json(path, rec)
        if not retry:
            done.append(slug)
    write_json(AMPLIFY_QUEUE, [s for s in queue if s not in done])

    write_github_summary(done, stats, base)

    if acfg["telegram_admin_report"] and os.environ.get("TELEGRAM_ADMIN_CHAT_ID"):
        held = read_json(HELD, [])
        lines = ["<b>LungDaily — run report</b>"]
        if stats:
            lines.append(f"Triaged {stats.get('triaged', 0)} · candidates {stats.get('candidates', 0)} · "
                         f"published {stats.get('published', 0)} · held {stats.get('held', 0)}")
        for slug in done:
            rec = read_json(POSTS / f"{slug}.json", None)
            if rec:
                lines.append(f"✅ <a href=\"{base}/news/{slug}/\">{html.escape(rec['headline'])}</a>")
        for h in held[-10:]:
            issues = "; ".join(h["checker"]["issues"])[:200] or "awaiting review"
            lines.append(f"⏸ {html.escape(h['headline'])}\n   <code>{h['slug']}</code> — {html.escape(issues)}")
        if held:
            lines.append("Release a held article: Actions → Pipeline → Run workflow → release = slug")
        if len(lines) > 1 and (done or held or stats):
            tg_send(os.environ["TELEGRAM_ADMIN_CHAT_ID"], "\n".join(lines)[:4000])
