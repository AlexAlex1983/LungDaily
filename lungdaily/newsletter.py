"""Weekly newsletter "The Week in Respiratory Health", sent through Buttondown.

Picks the week's best articles (highest triage score, at least one per section where possible),
writes a Markdown email and creates it in Buttondown via its API.
settings.yaml -> newsletter.mode: "draft" (you press Send in Buttondown) or "send" (goes out at once).
Needs the secret BUTTONDOWN_API_KEY. Started by .github/workflows/newsletter.yml (Fridays).
"""
from __future__ import annotations

import datetime as dt
import json
import os

import requests

from .build import CATEGORY_LABELS
from .util import DATA, POSTS, log, now, parse_date, read_json, settings, write_json

STATE = DATA / "newsletter.json"
API = "https://api.buttondown.com/v1/emails"


def pick(days: int = 7, n: int = 8, min_score: float = 0) -> list[dict]:
    since = now() - dt.timedelta(days=days)
    recs = []
    for p in POSTS.glob("*.json"):
        r = read_json(p, {})
        d = parse_date(r.get("published_at"))
        if r.get("status") == "published" and d and d >= since:
            recs.append(r)
    good = [r for r in recs if float(r.get("score") or 0) >= min_score]
    if len(good) >= 5:   # quality bar: skip a section rather than fill it with a weak story
        recs = good
    recs.sort(key=lambda r: (-float(r.get("score") or 0), r.get("published_at", "")))
    chosen, seen_cat, seen_author = [], set(), set()
    for r in recs:                       # first pass: the best story from each section
        a = ((r.get("source") or {}).get("author_name") or "").lower()
        if r["category"] not in seen_cat and a not in seen_author:
            chosen.append(r)
            seen_cat.add(r["category"])
            seen_author.add(a)
    for r in recs:                       # then fill with the next best, max 2 per source
        if len(chosen) >= n:
            break
        a = ((r.get("source") or {}).get("author_name") or "").lower()
        if r not in chosen and sum(1 for c in chosen if ((c.get("source") or {}).get("author_name") or "").lower() == a) < 2:
            chosen.append(r)
    chosen = chosen[:n]
    for r in pinned(days):               # editor's picks (post "newsletter_include": true) always go in
        if all(c.get("slug") != r.get("slug") for c in chosen):
            chosen.append(r)
    chosen.sort(key=lambda r: -float(r.get("score") or 0))
    return chosen


def pinned(days: int = 7) -> list[dict]:
    """Published articles of the last `days` that the editor marked "newsletter_include": true."""
    since = now() - dt.timedelta(days=days)
    out = []
    for p in POSTS.glob("*.json"):
        r = read_json(p, {})
        d = parse_date(r.get("published_at"))
        if r.get("newsletter_include") and r.get("status") == "published" and d and d >= since:
            out.append(r)
    return out


def compose(recs: list[dict], site: dict, base: str) -> tuple[str, str]:
    end = now().date()
    start = end - dt.timedelta(days=6)
    rng = f"{start.day} {start.strftime('%B')} – {end.day} {end.strftime('%B %Y')}" if start.month != end.month \
        else f"{start.day}–{end.day} {end.strftime('%B %Y')}"
    subject = f"The Week in Respiratory Health: {recs[0]['headline']}" if recs else "The Week in Respiratory Health"
    lines = [f"*{rng}*", "",
             f"This week's most important stories from {site['name']} — {site['tagline']}.", ""]
    for i, r in enumerate(recs):
        url = f"{base}/news/{r['slug']}/"
        label = CATEGORY_LABELS.get(r["category"], r["category"].title())
        src = (r.get("source") or {}).get("author_name")
        if i == 0:
            lines += [f"[![]({base}/cards/{r['slug']}.png)]({url})", ""]
        lines += [f"### [{r['headline']}]({url})",
                  f"**{label}**{' · ' + src if src else ''}", "",
                  r.get("dek", ""), ""]
    lines += ["---", "",
              f"**Know someone who should read this?** Forward this email — they can subscribe free at "
              f"[{base.replace('https://', '')}/newsletter]({base}/newsletter/?utm_source=newsletter&utm_campaign=forward).", "",
              f"Every {site['name']} article links to its original source. Articles are produced with "
              f"AI-assisted tools under our [editorial standards]({base}/editorial-policy/) and checked against "
              f"the source before publication. Not medical advice.", "",
              f"Have news for us? [Send it here]({base}/submit-news/) · Follow "
              f"[@{site.get('x_handle', 'LungDaily')} on X](https://x.com/{site.get('x_handle', 'LungDaily')})"]
    return subject[:150], "\n".join(lines)


def run(force: bool = False) -> bool:
    cfg = settings()
    ncfg, site = cfg.get("newsletter") or {}, cfg["site"]
    base = site["base_url"].rstrip("/")
    if not ncfg.get("enabled"):
        log.info("Newsletter: off (settings.yaml -> newsletter.enabled)")
        return False
    week = now().strftime("%G-W%V")
    state = read_json(STATE, {})
    if state.get("last_week") == week and not force:
        log.info("Newsletter: already created for %s", week)
        return False
    recs = pick(n=int(ncfg.get("top_n", 8)), min_score=float(ncfg.get("min_score", 8)))
    if len(recs) < 3:
        log.info("Newsletter: only %d articles this week, skipping", len(recs))
        return False
    subject, body = compose(recs, site, base)
    key = os.environ.get("BUTTONDOWN_API_KEY")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## Newsletter {week}\n\n**{subject}**\n\n{body}\n")
    if not key:
        log.info("Newsletter: BUTTONDOWN_API_KEY not set — composed only (see run summary)")
        return False
    status = "about_to_send" if ncfg.get("mode") == "send" else "draft"
    langs = [l for l in ncfg.get("languages") or [] if l in LANGUAGES]
    ptag = ncfg.get("patients_tag", "patients") if ncfg.get("patients_monthly") else ""
    excl = [("not_contains", f"lang-{l}") for l in langs] + ([("not_contains", ptag)] if ptag else [])
    tag_ids = ensure_tags(key, [f"lang-{l}" for l in langs]) if excl else {}
    english_filter = _filters(excl, tag_ids) if excl else None   # patients-list subscribers get only the monthly email
    # forced rerun in the same week while still drafts: update those drafts instead of adding duplicates
    redo = force and state.get("last_week") == week and state.get("status") == "draft"
    old_ed = (state.get("editions") or {}) if redo else {}
    email_id = (redo and state.get("id") and update_email(key, state["id"], subject, body)) \
        or create_email(key, subject, body, status, english_filter)
    if not email_id:
        return False
    state.update({"last_week": week, "subject": subject, "status": status, "id": email_id,
                  "at": now().isoformat(timespec="seconds")})
    editions = {}
    for lang in langs:   # language editions: always drafts, sent only to subscribers who chose that language
        try:
            t_subject, t_body = translate(subject, body, lang)
        except Exception as e:
            log.warning("Newsletter %s edition failed: %s", lang, e)
            continue
        eid = (old_ed.get(lang) and update_email(key, old_ed[lang], t_subject, t_body)) \
            or create_email(key, t_subject, t_body, "draft", _filters([("contains", f"lang-{lang}")], tag_ids))
        if eid:
            editions[lang] = eid
            log.info("Newsletter %s edition created as draft: %s", lang, t_subject)
    state["editions"] = editions
    write_json(STATE, state)
    log.info("Newsletter %s created in Buttondown as %s: %s", week, status, subject)
    return True


# ---------------------------------------------------------------- Buttondown helpers

LANGUAGES = {"es": "Spanish", "fr": "French", "pt": "Portuguese", "ru": "Russian"}
LANG_NOTE = {
    "es": "Traducido del inglés con herramientas de IA. Los artículos enlazados están en inglés.",
    "fr": "Traduit de l'anglais à l'aide d'outils d'IA. Les articles en lien sont en anglais.",
    "pt": "Traduzido do inglês com ferramentas de IA. Os artigos com link estão em inglês.",
    "ru": "Переведено с английского с помощью инструментов ИИ. Статьи по ссылкам — на английском языке.",
}

TRANSLATE_SYSTEM = """You translate the LungDaily newsletter (respiratory health news) from English into {language}.
Rules: translate faithfully and completely, in a clear professional register for health professionals,
patient advocates and policymakers. Keep all Markdown, links (URLs unchanged), image lines, names of
people, organisations, journals, drugs and trials. Use the usual {language} medical terms (e.g. the
local abbreviation for COPD). Text inside quotation marks is a quotation: keep it in the original
language. Add nothing, drop nothing.
Return ONLY JSON: {{"subject": "...", "body": "..."}}"""


def translate(subject: str, body: str, lang: str) -> tuple[str, str]:
    from .llm import ask_json
    language = LANGUAGES[lang]
    res = ask_json("translator", TRANSLATE_SYSTEM.format(language=language),
                   json.dumps({"subject": subject, "body": body}, ensure_ascii=False),
                   fake={"subject": f"[{lang.upper()}] {subject}", "body": body})
    t_subject, t_body = (res.get("subject") or subject).strip(), (res.get("body") or "").strip()
    if not t_body or t_body.count("](") < body.count("](") - 1:   # lost links = broken translation
        raise ValueError("translation dropped links")
    return t_subject[:150], t_body + f"\n\n*{LANG_NOTE[lang]}*"


def _filters(rules: list[tuple[str, str]], ids: dict[str, str] | None = None) -> dict | None:
    """Buttondown audience filter. With `ids` (tag name -> tag ID) the values become tag IDs, as the
    API requires; a "not_contains" rule for a tag that doesn't exist is dropped (nobody has it)."""
    out = []
    for op, v in rules:
        if ids is not None:
            if v in ids:
                v = ids[v]
            elif op == "not_contains":
                continue
        out.append({"operator": op, "field": "subscriber.tags", "value": v})
    return {"predicate": "and", "groups": [], "filters": out} if out else None


def create_email(key: str, subject: str, body: str, status: str, filters: dict | None = None) -> str | None:
    payload = {"subject": subject, "body": body, "status": status}
    if filters:
        payload["filters"] = filters
    r = requests.post(API, timeout=30, headers={"Authorization": f"Token {key}"}, json=payload)
    if r.status_code >= 400 and filters:   # older plans/API versions: create without the audience, log it
        log.warning("Newsletter: Buttondown refused the audience filter (%s: %s) — created without it; "
                    "pick the audience in Buttondown before sending", r.status_code, r.text[:300])
        payload.pop("filters")
        r = requests.post(API, timeout=30, headers={"Authorization": f"Token {key}"}, json=payload)
    if r.status_code >= 400:
        log.warning("Newsletter: Buttondown refused (%s): %s", r.status_code, r.text[:400])
        return None
    return r.json().get("id") or "ok"


def update_email(key: str, email_id: str, subject: str, body: str) -> str | None:
    """Replace subject and body of an existing Buttondown draft (audience unchanged). None if refused."""
    try:
        r = requests.patch(f"{API}/{email_id}", timeout=30, headers={"Authorization": f"Token {key}"},
                           json={"subject": subject, "body": body})
    except requests.RequestException as e:
        log.warning("Newsletter: could not update draft %s: %s", email_id, e)
        return None
    if r.status_code >= 400:
        log.warning("Newsletter: Buttondown refused update of %s (%s): %s — creating a new draft",
                    email_id, r.status_code, r.text[:300])
        return None
    log.info("Newsletter: updated existing draft %s", email_id)
    return email_id


def ensure_tags(key: str, names: list[str]) -> dict[str, str]:
    """Look up Buttondown tag IDs by name, creating missing tags (best effort). Returns {name: id}.
    Buttondown's email filters match subscriber.tags by tag ID, not by name."""
    h = {"Authorization": f"Token {key}"}
    ids: dict[str, str] = {}
    try:
        url = "https://api.buttondown.com/v1/tags"
        for _ in range(20):   # follow pagination
            r = requests.get(url, headers=h, timeout=30)
            if not r.ok:
                log.warning("Newsletter: Buttondown tag list refused (%s): %s", r.status_code, r.text[:300])
                break
            data = r.json()
            ids.update({t["name"]: t["id"] for t in (data.get("results") or []) if t.get("name") and t.get("id")})
            url = data.get("next")
            if not url:
                break
        for n in names:
            if n not in ids:
                r = requests.post("https://api.buttondown.com/v1/tags", headers=h, timeout=30,
                                  json={"name": n, "color": "#0B6E73", "description": "Newsletter edition / audience"})
                if r.ok and r.json().get("id"):
                    ids[n] = r.json()["id"]
                else:
                    log.warning("Newsletter: could not create tag %s (%s): %s", n, r.status_code, r.text[:300])
    except (requests.RequestException, ValueError) as e:
        log.warning("Newsletter: could not check tags: %s", e)
    log.info("Newsletter: Buttondown tag IDs found for %s (missing: %s)", sorted(ids)[:12],
             [n for n in names if n not in ids])
    return ids


# ---------------------------------------------------------------- patients & families monthly

def patients_pick(days: int = 31, n: int = 8) -> list[dict]:
    """Last month's articles with a plain-language box (best first, max 2 per source) + any stories."""
    since = now() - dt.timedelta(days=days)
    recs = []
    for p in POSTS.glob("*.json"):
        r = read_json(p, {})
        d = parse_date(r.get("published_at"))
        if r.get("status") == "published" and d and d >= since and (r.get("for_patients") or r.get("kind") == "story"):
            recs.append(r)
    recs.sort(key=lambda r: (r.get("kind") != "story", -float(r.get("score") or 0)))
    out, per = [], {}
    for r in recs:
        a = ((r.get("source") or {}).get("author_name") or "").lower()
        if per.get(a, 0) < 2:
            out.append(r)
            per[a] = per.get(a, 0) + 1
        if len(out) >= n:
            break
    return out


def patients_compose(recs: list[dict], site: dict, base: str) -> tuple[str, str]:
    month = now().strftime("%B %Y")
    stories = [r for r in recs if r.get("kind") == "story"]
    news = [r for r in recs if r.get("kind") != "story"]
    subject = f"Living with lung conditions — {month}: {(news or recs)[0]['headline']}"
    lines = [f"*{month}*", "",
             f"The month's lung-health news that matters to patients and families, in plain words, from {site['name']}.", ""]
    for i, r in enumerate(news):
        url = f"{base}/news/{r['slug']}/?utm_source=newsletter&utm_campaign=patients"
        if i == 0:
            lines += [f"[![]({base}/cards/{r['slug']}.png)]({url})", ""]
        lines += [f"### [{r['headline']}]({url})", "", r.get("for_patients") or r.get("dek", ""), ""]
    if stories:
        lines += ["## Stories", ""]
        for r in stories:
            lines += [f"### [{r['headline']}]({base}/news/{r['slug']}/)", "", r.get("dek", ""), ""]
    lines += ["---", "",
              f"**Looking for people who understand?** Find moderated support communities run by lung health "
              f"organisations: [{base.replace('https://', '')}/living-with]({base}/living-with/#communities)", "",
              f"**Your story can help others.** [Share your story]({base}/share-your-story/) — in your own words, "
              f"only with your permission.", "",
              f"Summaries are drafted with AI-assisted tools from the original sources and checked against them "
              f"([editorial standards]({base}/editorial-policy/)). This email is not medical advice: don't change any "
              f"treatment without talking to your doctor, nurse or pharmacist. If your breathing suddenly gets much "
              f"worse, call your local emergency number."]
    return subject[:150], "\n".join(lines)


def patients_monthly(force: bool = False) -> bool:
    """First Friday of the month (called from the weekly newsletter job): a Buttondown DRAFT for
    subscribers tagged `patients` (sign-up form on /living-with/). Owner reviews and presses Send."""
    cfg = settings()
    ncfg, site = cfg.get("newsletter") or {}, cfg["site"]
    base = site["base_url"].rstrip("/")
    if not ncfg.get("patients_monthly"):
        log.info("Patients monthly: off (settings.yaml -> newsletter.patients_monthly)")
        return False
    month = now().strftime("%Y-%m")
    state = read_json(STATE, {})
    if not force and (now().day > 7 or state.get("patients_month") == month):
        log.info("Patients monthly: not due (first Friday only; last %s)", state.get("patients_month"))
        return False
    recs = patients_pick(n=int(ncfg.get("patients_top_n", 8)))
    if len(recs) < 3:
        log.info("Patients monthly: only %d plain-language stories this month, skipping", len(recs))
        return False
    subject, body = patients_compose(recs, site, base)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## Patients monthly {month}\n\n**{subject}**\n\n{body}\n")
    key = os.environ.get("BUTTONDOWN_API_KEY")
    if not key:
        log.info("Patients monthly: BUTTONDOWN_API_KEY not set — composed only (see run summary)")
        return False
    tag = ncfg.get("patients_tag", "patients")
    tag_ids = ensure_tags(key, [tag])
    eid = create_email(key, subject, body, "draft", _filters([("contains", tag)], tag_ids))
    if not eid:
        return False
    state.update({"patients_month": month, "patients_id": eid})
    write_json(STATE, state)
    log.info("Patients monthly %s created as draft: %s", month, subject)
    return True


# ---------------------------------------------------------------- congress daily

def congress_daily(force: bool = False) -> bool:
    """On each congress day (config/awareness.yaml -> congresses): a short email with the day's
    congress stories, created as a Buttondown draft (you press Send)."""
    from . import awareness
    cfg = settings()
    ncfg, site = cfg.get("newsletter") or {}, cfg["site"]
    base = site["base_url"].rstrip("/")
    if not ncfg.get("congress_daily", True):
        return False
    live = [d for d in awareness.active() if d.get("until") and d.get("is_today")]
    if not live:
        log.info("Congress daily: no congress on today")
        return False
    state = read_json(STATE, {})
    today = now().date().isoformat()
    made = False
    for day in live:
        k = f"congress:{day['slug']}:{today}"
        if state.get(k) and not force:
            continue
        since = now() - dt.timedelta(hours=26)
        recs = []
        for p in POSTS.glob("*.json"):
            r = read_json(p, {})
            d = parse_date(r.get("published_at"))
            if r.get("status") == "published" and d and d >= since and awareness.matches(day, awareness.item_text(r)):
                recs.append(r)
        recs.sort(key=lambda r: -float(r.get("score") or 0))
        if len(recs) < 2:
            log.info("Congress daily %s: only %d stories today, skipped", day["name"], len(recs))
            continue
        n = (now().date() - day["date"]).days + 1
        subject = f"{day['name']} Daily, day {n}: {recs[0]['headline']}"[:150]
        lines = [f"*{day['name']}{', ' + day['city'] if day.get('city') else ''} · day {n} · {day.get('hashtag', '')}*", "",
                 f"Today's {day['name']} stories from {site['name']}. All coverage: [{base.replace('https://', '')}/days/{day['slug']}]({base}/days/{day['slug']}/)", ""]
        for i, r in enumerate(recs[:8]):
            url = f"{base}/news/{r['slug']}/"
            if i == 0:
                lines += [f"[![]({base}/cards/{r['slug']}.png)]({url})", ""]
            src = (r.get("source") or {}).get("author_name")
            lines += [f"### [{r['headline']}]({url})", f"{r.get('dek', '')}{' — ' + src if src else ''}", ""]
        lines += ["---", "", f"Based on public abstracts, press releases and posts; every article links its source. "
                  f"Produced with AI-assisted tools under our [editorial standards]({base}/editorial-policy/). Not medical advice."]
        body = "\n".join(lines)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write(f"## {subject}\n\n{body}\n")
        key = os.environ.get("BUTTONDOWN_API_KEY")
        if not key:
            log.info("Congress daily: BUTTONDOWN_API_KEY not set — composed only")
            continue
        if create_email(key, subject, body, "draft"):
            state[k] = now().isoformat(timespec="seconds")
            made = True
            log.info("Congress daily draft created: %s", subject)
    write_json(STATE, state)
    return made
