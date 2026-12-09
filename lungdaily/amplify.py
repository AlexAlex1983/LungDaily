"""Share new articles on X and Telegram (LinkedIn runs after deploy: linkedin_share.run), and send a run report to your private Telegram chat.

X posting uses OAuth 1.0a user context: X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_SECRET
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
X_SLOTS = DATA / "x_slots.json"
HELD = DATA / "held.json"
TWEET_URL = "https://api.x.com/2/tweets"
NO_CREDITS = "__x_no_credits__"   # post_x result when the X account is out of pay-per-use credits
X_BACKLOG_HOURS = 36                # default for amplify.x_max_age_hours: unposted articles older than this are not posted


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

    # X charges ~13x more for a post that contains a link, so the link is optional (amplify.x_include_link)
    with_link = bool(cfg.get("x_include_link", True))
    cta = (cfg.get("x_cta") or "").strip()
    link_len = 23 if with_link else 0
    from .util import signup_line
    # The sign-up line is a second link, so only when links are on; the article link stays last (it makes the card)
    signup = signup_line("x") if with_link else ""

    def compose(head, hs, su):
        parts = [head]
        if tags:
            parts.append(tags)
        if hs:
            parts.append(" ".join(hs))
        if not with_link:
            if cta:
                parts.append(cta)
            return "\n\n".join(parts), "\n\n".join(parts)
        text = "\n\n".join(parts) + "\n\n"
        if su:   # X counts every link as 23 characters
            label = su.split("https://", 1)[0]
            return text + label + "x" * 23 + "\n\n", text + su + "\n\n" + url
        return text, text + url

    head = rec["headline"]
    while True:
        prefix, full = compose(head, hashtags, signup)
        if len(prefix) + link_len <= 280:
            return full
        if hashtags:
            hashtags = hashtags[:-1]
            continue
        if signup:      # never cut the headline for the sign-up line: drop the line instead
            signup = ""
            continue
        head = head[: max(20, len(head) - (len(prefix) + link_len - 280) - 1)].rstrip() + "…"


def post_x(rec: dict, url: str, cfg: dict) -> str | None:
    if not all(os.environ.get(k) for k in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET")):
        log.info("X posting: credentials missing, skipping")
        return None
    body = {"text": x_text(rec, url, cfg, settings()["site"])}
    if cfg["x_quote_source_tweet"] and rec["embed"].get("type") == "x" and rec["embed"].get("tweet_id"):
        body["quote_tweet_id"] = rec["embed"]["tweet_id"]
    r = requests.post(TWEET_URL, json=body, headers={"Authorization": _oauth1_header("POST", TWEET_URL)}, timeout=30)
    if r.status_code == 402:
        log.error("X posting: 402 — credits exhausted")
        return NO_CREDITS
    if r.status_code >= 400 and "quote_tweet_id" in body:
        body.pop("quote_tweet_id")  # quoted post may be protected/deleted — retry as a plain post
        r = requests.post(TWEET_URL, json=body, headers={"Authorization": _oauth1_header("POST", TWEET_URL)}, timeout=30)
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


def _x_room(acfg: dict, cfg: dict) -> tuple[int, dict]:
    """How many X posts this run may make. With amplify.x_slots (local times) it is one per due,
    unused slot (so at most len(x_slots) a day, spread out); without slots, x_max_posts_per_run."""
    slots = sorted(str(t) for t in (acfg.get("x_slots") or []))
    if not slots:
        return int(acfg.get("x_max_posts_per_run", 2)), {}
    from zoneinfo import ZoneInfo
    local = now().astimezone(ZoneInfo(cfg.get("publishing", {}).get("timezone", "Europe/Berlin")))
    today, hhmm = local.date().isoformat(), local.strftime("%H:%M")
    st = read_json(X_SLOTS, {})
    used = st.get("count", 0) if st.get("date") == today else 0
    due = sum(1 for t in slots if t <= hhmm)
    return min(1, max(0, due - used)), {"date": today, "count": used}


def run(stats: dict | None = None) -> None:
    cfg = settings()
    acfg, base = cfg["amplify"], cfg["site"]["base_url"].rstrip("/")
    queue = read_json(AMPLIFY_QUEUE, [])
    max_age = dt.timedelta(hours=float(acfg.get("x_max_age_hours", X_BACKLOG_HOURS)))
    done, recs, cands = [], {}, []
    for slug in queue:
        path = POSTS / f"{slug}.json"
        rec = read_json(path, None)
        if not rec:
            done.append(slug)
            continue
        recs[slug] = rec
        url = f"{base}/news/{slug}/"
        shared = rec.setdefault("shared", {})
        channel = os.environ.get("TELEGRAM_CHANNEL") or cfg["site"].get("telegram_channel")
        if acfg["telegram_post"] and "telegram" not in shared and channel:
            msg = f"<b>{html.escape(rec['headline'])}</b>\n\n{html.escape(rec['dek'])}\n\n{url}"
            if tg_send(channel, msg):
                shared["telegram"] = True
        pub = parse_date(rec.get("published_at"))
        if acfg["x_post"] and "x" not in shared and (pub is None or now() - pub < max_age):
            cands.append(slug)       # waits in the queue until posted, or too old
        else:
            done.append(slug)

    # X: best article first (score, then newest); X charges per post, so only the best go out
    cands.sort(key=lambda s: recs[s].get("published_at") or "", reverse=True)
    cands.sort(key=lambda s: -float(recs[s].get("score") or 0))
    room, slot_state = _x_room(acfg, cfg)
    failures = 0
    for slug in cands:
        if room <= 0 or failures >= 2:
            break
        rec = recs[slug]
        tid = post_x(rec, f"{base}/news/{slug}/", acfg)
        if tid == NO_CREDITS:
            break                    # everything stays queued; no attempt counted
        if tid:
            rec["shared"]["x"] = tid
            done.append(slug)
            room -= 1
            if slot_state:
                slot_state["count"] += 1
                write_json(X_SLOTS, slot_state)
        elif os.environ.get("X_ACCESS_TOKEN"):
            failures += 1
            rec["x_attempts"] = rec.get("x_attempts", 0) + 1
            if rec["x_attempts"] >= 4:   # give up on this one
                done.append(slug)
    for slug, rec in recs.items():
        write_json(POSTS / f"{slug}.json", rec)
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
