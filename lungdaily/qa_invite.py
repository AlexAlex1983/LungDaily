"""Weekly Q&A invitation draft ("5 questions"), emailed to the editor — nothing goes to the expert.

Once a week (settings.yaml -> qa_invite.day, run by the LinkedIn-digest workflow) this picks up to
N people who have been in LungDaily's recent coverage — preferring people who spoke themselves (their
own post or quote was the source) and owner focus voices — and emails editor@ one ready-to-send
invitation per person: why them (their recent articles), where to reach them (X / LinkedIn / their
post), the invitation text with their name and a reply-by date, and the five standard questions with
the second adapted to the topic they were covered for. You decide, send it yourself, and when the
answers come back they are published with the existing `qa` action (answers as given, with consent).

Never suggested: the site's own people (settings follow.exclude, and names used on their posts),
anyone with a published Q&A (content/qa/*.md), anyone suggested within reinvite_after_days.
State: data/qa_invites.json.
"""
from __future__ import annotations

import datetime as dt
import html as _html
import os
import re

import yaml

from .util import DATA, POSTS, ROOT, load_yaml, log, norm_text, now, parse_date, read_json, settings, write_json

STATE = DATA / "qa_invites.json"
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
TOPIC_WORDS = [  # (tag, phrase used in the adapted question)
    ("copd", "COPD"), ("asthma", "asthma"), ("lung-cancer", "lung cancer"), ("tb", "tuberculosis"),
    ("air-pollution", "air pollution and lung health"), ("tobacco", "tobacco control"), ("vaping", "vaping"),
    ("ild", "ILD and pulmonary fibrosis"), ("bronchiectasis", "bronchiectasis"), ("policy", "respiratory health policy"),
]
QUESTIONS = [
    "What is the biggest unmet need in your field right now?",
    "Which recent study or guideline will change practice in {topic} most, and why?",
    "What should health systems or policymakers do first?",
    "What are patients telling you that clinicians should hear?",
    "What are you watching or working on next?",
]


ORG_RX = re.compile(r"\b(society|association|foundation|organi[sz]ation|initiative|institute|university|ministry|"
                    r"council|agency|alliance|union|network|trust|group|inc|ltd|llc|department|cent(?:re|er)|"
                    r"commission|coalition|federation|forum|college|hospital|clinic|journal|lancet|who|fda|nhs|"
                    r"programme|program|company|pharma\w*|therapeutics|biosciences|partners|team)\b", re.I)


def is_person(name: str, kinds: dict | None = None) -> bool:
    """Full personal names only: two+ words, no organisation words, not an organisation in voices.yaml."""
    if kinds is not None and kinds.get(name) == "organisation":
        return False
    return len(name.split()) >= 2 and not ORG_RX.search(name) and not name.isupper()


def _key(name: str) -> str:
    return re.sub(r"[^a-z]", "", norm_text(name))


def _published() -> list[dict]:
    out = []
    for f in POSTS.glob("*.json"):
        p = read_json(f, {})
        if p.get("status") == "published":
            p["date"] = parse_date(p.get("published_at"))
            out.append(p)
    return out


def excluded_keys(posts: list[dict]) -> set[str]:
    """Names never to suggest: excluded handles' display names, existing Q&A names."""
    handles = {h.lower() for h in (settings().get("follow") or {}).get("exclude") or []}
    keys = set()
    for p in posts:
        src = p.get("source") or {}
        if (src.get("author_handle") or "").lower() in handles and src.get("author_name"):
            keys.add(_key(src["author_name"]))
    for f in (ROOT / "content" / "qa").glob("*.md"):
        if f.name.startswith("_"):
            continue
        m = re.match(r"(?s)---\n(.*?)\n---", f.read_text(encoding="utf-8"))
        if m:
            meta = yaml.safe_load(m.group(1)) or {}
            if meta.get("name"):
                keys.add(_key(str(meta["name"])))
    return keys


def _voices_by_key() -> dict:
    out = {}
    for v in load_yaml("voices.yaml").get("voices", []):
        for n in [v.get("name")] + list(v.get("aliases") or []):
            if n:
                out[_key(n)] = v
    return out


def candidates(posts: list[dict], state: dict, cfg: dict) -> list[dict]:
    lookback = now() - dt.timedelta(days=int(cfg.get("lookback_days", 45)))
    recent_cut = now() - dt.timedelta(days=int(cfg.get("reinvite_after_days", 180)))
    skip = excluded_keys(posts)
    skip |= {k for k, at in (state.get("suggested") or {}).items() if (parse_date(at) or now()) >= recent_cut}
    voices = _voices_by_key()
    from .portal import _voice_kinds
    kinds = _voice_kinds()
    people: dict = {}
    for p in posts:
        if not p["date"] or p["date"] < lookback:
            continue
        src = p.get("source") or {}
        speaker = src.get("author_name") or ""
        for name in p.get("people") or []:
            k = _key(name)
            if not k or k in skip or not is_person(name, kinds):   # people only, full names
                continue
            e = people.setdefault(k, {"name": name, "score": 0.0, "posts": [], "links": set(), "voice": voices.get(k)})
            spoke = _key(speaker) == k
            e["score"] += (2.0 if spoke else 1.0) + float(p.get("score") or 0) / 10
            e["posts"].append(p)
            if spoke and src.get("author_url"):
                e["links"].add(src["author_url"])
    for e in people.values():
        v = e["voice"] or {}
        if v.get("focus"):
            e["score"] += 3
        if v.get("x"):
            e["links"].add(f"https://x.com/{v['x']}")
        if v.get("linkedin"):
            e["links"].add(v["linkedin"])
    handles = {h.lower() for h in (settings().get("follow") or {}).get("exclude") or []}

    def own(e: dict) -> bool:   # the site's own people, by any X link or handle on file
        hs = {u.rstrip("/").rsplit("/", 1)[-1].lower() for u in e["links"] if "x.com/" in u or "twitter.com/" in u}
        hs |= {(p.get("source") or {}).get("author_handle", "").lower() for p in e["posts"]
               if _key((p.get("source") or {}).get("author_name") or "") == _key(e["name"])}
        hs.add(((e["voice"] or {}).get("x") or "").lower())
        return bool(hs & handles)

    for e in people.values():
        e["links"] = {u.rstrip("/") for u in e["links"]}
    ranked = sorted((e for e in people.values() if not own(e)), key=lambda e: (-e["score"], e["name"]))
    return ranked[: int(cfg.get("candidates", 3))]


def topic(e: dict) -> str:
    tags = [t for p in e["posts"] for t in (p.get("tags") or [])]
    for tag, phrase in TOPIC_WORDS:
        if tag in tags:
            return phrase
    return "respiratory health"


def compose(cands: list[dict], base: str, reply_by: dt.date) -> str:
    by = f"{reply_by.day} {reply_by.strftime('%B %Y')}"
    parts = ["Q&A invitations for this week — pick one (or none), check the details, and send it yourself "
             "from editor@lungdaily.org. When answers arrive, save them as content/qa/<surname>-<topic>.md "
             "with consent: yes and run the qa action.\n"]
    for i, e in enumerate(cands, 1):
        t = topic(e)
        surname = e["name"].split()[-1]
        arts = "\n".join(f"   - {p['date'].strftime('%d %b')}: {p['headline']} — {base}/news/{p['slug']}/"
                         for p in sorted(e["posts"], key=lambda p: p["date"], reverse=True)[:4])
        links = "\n".join(f"   - {u}" for u in sorted(e["links"])) or "   - (no profile on file: find their institutional email)"
        qs = "\n".join(f"{n}. {q.format(topic=t)}" for n, q in enumerate(QUESTIONS, 1))
        parts.append(
            f"===== {i}. {e['name']} =====\n"
            f"Why: in {len(e['posts'])} recent LungDaily article(s) on {t}:\n{arts}\n"
            f"Reach them via:\n{links}\n\n"
            f"--- invitation (copy from here) ---\n"
            f"Subject: Five questions for LungDaily?\n\n"
            f"Dear {e['name']},\n\n"
            f"LungDaily (lungdaily.org) is a daily news site on respiratory health. We publish a short email Q&A "
            f"each week with people shaping lung health, and given your work on {t} we would be glad to feature you.\n\n"
            f"It is five short questions (below); 80–150 words per answer is plenty. We publish your answers exactly "
            f"as written, with a link to your profile, and you see the final text before it goes live. "
            f"Would you be willing? A reply by {by} would be ideal.\n\n{qs}\n\n"
            f"With thanks,\nLungDaily — The Pulse of Respiratory Health\n"
            f"--- to here ---\n"
            f"(Save as content/qa/{re.sub(r'[^a-z]+', '-', surname.lower())}-{re.sub(r'[^a-z]+', '-', t.split()[0].lower())}.md)\n")
    return "\n".join(parts)


def run(force: bool = False) -> bool:
    cfg_all = settings()
    cfg = cfg_all.get("qa_invite") or {}
    if not cfg.get("enabled"):
        log.info("Q&A invite: off (settings.yaml -> qa_invite.enabled)")
        return False
    try:
        from zoneinfo import ZoneInfo
        today = now().astimezone(ZoneInfo("Europe/Berlin")).date()
    except Exception:
        today = now().date()
    if WEEKDAYS[today.weekday()] != str(cfg.get("day", "tue")).lower()[:3] and not force:
        log.info("Q&A invite: not the invitation day")
        return False
    state = read_json(STATE, {})
    week = f"{today.isocalendar()[0]}-W{today.isocalendar()[1]:02d}"
    if state.get("last_week") == week and not force:
        log.info("Q&A invite: already sent this week")
        return False
    cands = candidates(_published(), state, cfg)
    if not cands:
        log.info("Q&A invite: no suitable people in recent coverage")
        return False
    base = cfg_all["site"]["base_url"].rstrip("/")
    text = compose(cands, base, today + dt.timedelta(days=int(cfg.get("reply_days", 10))))
    subject = f"Q&A invitations: {', '.join(e['name'] for e in cands)} ({week})"
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## {subject}\n\n```\n{text}\n```\n")
    from . import featured
    fe = dict(cfg_all.get("featured_email") or {})
    fe["bcc"] = ""
    to = cfg.get("to") or fe.get("from_address", "editor@lungdaily.org")
    sent = False
    if featured.smtp_ready(fe):
        html = ("<pre style='white-space:pre-wrap;font-family:-apple-system,Segoe UI,Arial,sans-serif;font-size:15px'>"
                + _html.escape(text) + "</pre>")
        sent = featured.send(to, subject, text, html, fe)
        log.info("Q&A invite emailed to %s: %s", to, sent)
    else:
        log.info("Q&A invite: SMTP secrets missing — composed only (see run summary)")
        print(text)
    if sent:
        sug = state.setdefault("suggested", {})
        for e in cands:
            sug[_key(e["name"])] = now().isoformat(timespec="seconds")
        state["last_week"] = week
        write_json(STATE, state)
    return sent
