"""Opportunities in respiratory health: jobs, fellowships, grants, PhD and postdoc posts.

  python -m lungdaily.run opportunities [force]      collect new openings, make drafts, email them
  python -m lungdaily.run opportunities approve <draft id|all>   post approved drafts (X, Bluesky; LinkedIn next)
  python -m lungdaily.run opportunities reject <draft id|item id>
  python -m lungdaily.run opportunities linkedin     send approved drafts' LinkedIn posts (after git push)

Sources (config/opportunities.yaml): listing pages read directly, plus a twice-weekly web-search scout.
For every new link the ad itself is fetched; Claude copies its facts (title, employer, place, closing
date) and says whether it is a respiratory opportunity. LungDaily adds no text of its own: posts and the
/opportunities/ page show the ad's facts and link to the employer's page.

While require_approval is true, drafts are emailed to the editor and nothing is posted or listed on the
site until approved (opportunities.yml workflow, action approve). State: data/opportunities.json.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html as _html
import io
import os
import re
import urllib.parse
from itertools import zip_longest

import requests

from .util import DATA, ROOT, load_yaml, log, now, parse_date, read_json, settings, write_json

STATE = DATA / "opportunities.json"
CARDS = ROOT / "content" / "linkedin"          # LinkedIn round-up files (<name>.txt + .png), see linkedin_share
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/126.0 Safari/537.36")
KINDS = {"job": "Jobs", "faculty": "Faculty & senior posts", "fellowship": "Fellowships",
         "grant": "Grants & calls", "postdoc": "Postdoc posts", "phd": "PhD posts"}
SINGULAR = {"job": "Job", "faculty": "Senior post", "fellowship": "Fellowship", "grant": "Funding call",
            "postdoc": "Postdoc", "phd": "PhD post"}
KIND_ORDER = ["fellowship", "grant", "faculty", "job", "postdoc", "phd"]
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
MAX_TEXT = 6000
X_MAX = 280
BSKY_MAX = 300

EXTRACT_SYSTEM = """You check job and funding adverts for LungDaily, a respiratory-health news site that lists
opportunities in respiratory health. You get a link's text and the text of the advert page.
Decide and copy facts. STRICT: copy title, organisation, location and closing date EXACTLY as the advert
states them; never guess or add anything. Use "" when the page doesn't say.

relevant = true only if the opportunity itself is in respiratory or lung health: pulmonology, respiratory
or critical-care medicine, thoracic oncology/lung cancer, tuberculosis, asthma, COPD, ILD, cystic fibrosis,
sleep-disordered breathing, respiratory physiology/physiotherapy, air pollution and health, tobacco control,
or a post at a respiratory society, lung charity or TB programme. Not relevant: unrelated posts, generic
hospital staffing, and routine clinical-practice recruitment ads (e.g. a private group seeking a
pulmonologist) unless it is an academic, research, fellowship, global-health or leadership post.
kind: job | faculty (professor, head, chair, senior lecturer) | fellowship | grant (funding call) | postdoc | phd.
open: true if the advert is open now (closing date in the future, or it says applications are open);
false if it says closed/expired or the closing date has passed (today is {today}); null if unclear.
closes: closing date as YYYY-MM-DD, or "" if none is given. senior: true for director, head, lead, chair,
professor or similar posts.

Reply with JSON only: {{"relevant": true, "reason": "max 15 words", "kind": "job", "title": "...",
"org": "...", "location": "...", "closes": "YYYY-MM-DD", "open": true, "senior": false}}"""

SCOUT_SYSTEM = """You look for CURRENTLY OPEN opportunities in respiratory health for LungDaily's weekly list:
jobs, fellowships, research grants and calls, PhD and postdoc posts. Use web search. Search these
organisations' own career/funding pages and announcements:
{orgs}
Rules: only openings that are open now (today is {today}) and were posted in roughly the last 3 weeks;
give the URL of the advert itself on the organisation's own site or official recruitment system (not a
job aggregator, not a news story); skip anything in this list of known URLs. At most {max_items} items.
Reply with JSON only: {{"items": [{{"url": "https://...", "title": "...", "org": "..."}}]}}"""


# --- config / state -----------------------------------------------------------------------------

def config() -> dict:
    return load_yaml("opportunities.yaml") or {}


def load() -> dict:
    st = read_json(STATE, {})
    st.setdefault("items", {})
    st.setdefault("drafts", {})
    st.setdefault("seen", {})
    return st


def item_id(url: str) -> str:
    return hashlib.sha1(url.strip().encode("utf-8")).hexdigest()[:10]


def _today() -> dt.date:
    try:
        from zoneinfo import ZoneInfo
        return now().astimezone(ZoneInfo("Europe/Berlin")).date()
    except Exception:
        return now().date()


def _date(s) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


def fmt_date(s) -> str:
    d = _date(s)
    return f"{d.day} {d.strftime('%b %Y')}" if d else ""


# --- reading pages --------------------------------------------------------------------------------

_A = re.compile(r"""(?is)<a\b[^>]*?\bhref\s*=\s*(?:"([^"]*)"|'([^']*)')[^>]*>(.*?)</a>""")
_RAW_URL = re.compile(r"""https?://[^\s"'<>\\)]+""")


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def listing_links(page_html: str, base_url: str, link_pattern: str, title_regex: str = "") -> list[tuple[str, str]]:
    """(url, link text) of the ads on a listing page: <a> links matching link_pattern, then bare URLs in
    the page source (some boards put their list in embedded JSON). Deduplicated, in page order."""
    pat = re.compile(link_pattern)
    tre = re.compile(title_regex) if title_regex else None
    own = urllib.parse.urlparse(base_url).netloc
    out: dict[str, str] = {}
    for m in _A.finditer(page_html or ""):
        href = _html.unescape((m.group(1) or m.group(2) or "").strip())
        if not href or href.startswith(("#", "mailto:", "javascript:")):
            continue
        url = urllib.parse.urljoin(base_url, href).split("#", 1)[0]
        text = _clean(m.group(3))
        if not pat.search(url) or re.search(r"(?i)\.(jpe?g|png|gif|webp|svg|css|js)(\?|$)", url):
            continue
        if tre:
            # title filter: the link text must match (and on "any link" sources, skip the site's own nav)
            if not tre.search(text) or (link_pattern.startswith("^https?") and len(text) < 20 and
                                        urllib.parse.urlparse(url).netloc == own):
                continue
        if url == base_url.split("#", 1)[0]:
            continue
        if text and (url not in out or len(text) > len(out[url])):
            out[url] = text
        else:
            out.setdefault(url, text)
    if not tre:
        for m in _RAW_URL.finditer(page_html or ""):
            url = _html.unescape(m.group(0)).rstrip(".,;")
            if pat.search(url) and url not in out:
                out[url] = ""
    return list(out.items())


def page_text(page_html: str) -> str:
    """Readable text of an advert page (lists and tables included, not only paragraphs)."""
    t = re.search(r"(?is)<title[^>]*>(.*?)</title>", page_html or "")
    s = re.sub(r"(?is)<(script|style|noscript|svg|nav|header|footer|form)[^>]*>.*?</\1>", " ", page_html or "")
    s = re.sub(r"(?i)<(br|/p|/li|/h\d|/tr|/div)[^>]*>", "\n", s)
    lines = [_clean(x) for x in s.split("\n")]
    body = "\n".join(x for x in lines if len(x) > 2)
    head = _clean(t.group(1)) if t else ""
    return ((head + "\n") if head else "") + body[:MAX_TEXT]


def pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        log.info("Opportunities: pypdf not installed, PDF advert read from its link only")
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((p.extract_text() or "") for p in reader.pages[:4])[:MAX_TEXT]
    except Exception as e:
        log.info("Opportunities: PDF unreadable (%s)", e)
        return ""


def fetch(url: str) -> tuple[str, str]:
    """(final url, html or text). '' when the page can't be read."""
    if os.environ.get("LUNGDAILY_OFFLINE") or os.environ.get("LUNGDAILY_FAKE_LLM"):
        return url, ""
    try:
        r = requests.get(url, timeout=25, allow_redirects=True,
                         headers={"User-Agent": UA, "Accept-Language": "en"})
        r.raise_for_status()
    except requests.RequestException as e:
        log.info("Opportunities: fetch failed (%s): %s", url[:90], e)
        return url, ""
    ctype = r.headers.get("content-type", "")
    if "pdf" in ctype or r.url.lower().endswith(".pdf"):
        return r.url, pdf_text(r.content)
    return r.url, r.text


# --- extraction -----------------------------------------------------------------------------------

def extract(url: str, link_text: str, text: str, source: dict, fake=None) -> dict | None:
    """Claude copies the advert's facts. None when the call fails."""
    from .llm import LLMError, ask_json
    user = (f"Link URL: {url}\nLink text: {link_text}\nListed by: {source.get('name', '')}"
            f" (organisation: {source.get('org') or 'see advert'})\n\nAdvert page text:\n{text or '(page not readable)'}")
    try:
        out = ask_json("triage", EXTRACT_SYSTEM.format(today=_today().isoformat()), user, fake=fake)
    except LLMError as e:
        log.warning("Opportunities: extraction failed for %s: %s", url[:80], e)
        return None
    return out if isinstance(out, dict) else None


def accept(info: dict | None, text: str, link_text: str, today: dt.date) -> tuple[bool, str]:
    """Our own checks on top of Claude's answer."""
    if not info:
        return False, "no answer"
    if not info.get("relevant"):
        return False, "not respiratory: " + str(info.get("reason") or "")[:80]
    if info.get("open") is False:
        return False, "closed"
    closes = _date(info.get("closes"))
    if closes and closes < today:
        return False, "closing date passed"
    title = (info.get("title") or "").strip()
    if not title:
        return False, "no title"
    # the title must really be in the advert (or its link text), never a model paraphrase
    hay = re.sub(r"\W+", " ", f"{text} {link_text}").lower()
    words = [w for w in re.sub(r"\W+", " ", title).lower().split() if len(w) > 3]
    if words and sum(w in hay for w in words) < max(1, int(len(words) * 0.6)):
        return False, "title not found in the advert"
    return True, ""


def _featured(item: dict, source: dict, cfg: dict) -> bool:
    ind = cfg.get("individual") or {}
    return bool(source.get("featured") or item.get("kind") in (ind.get("kinds") or ["fellowship", "grant"])
                or item.get("senior"))


def consider(st: dict, url: str, link_text: str, source: dict, cfg: dict, fake=None) -> str | None:
    """Fetch, extract and store one candidate link. Returns the new item id, or None."""
    iid = item_id(url)
    if iid in st["items"] or url in st["seen"]:
        return None
    today = _today()
    final, raw = fetch(url)
    text = page_text(raw) if raw.lstrip()[:1] == "<" or "<html" in raw[:500].lower() else raw
    if not text and not link_text:
        st["seen"][url] = today.isoformat()
        return None
    info = extract(url, link_text, text, source, fake=fake)
    if info is None:
        return None          # try again next run
    ok, why = accept(info, text, link_text, today)
    if not ok:
        st["seen"][url] = today.isoformat()
        log.info("Opportunities: skipped %s (%s)", url[:90], why)
        return None
    item = {
        "id": iid, "url": url, "title": info["title"].strip()[:200],
        # a source's own organisation name (e.g. "The Union") wins: it matches voices.yaml for @tags
        "org": (source.get("org") or info.get("org") or "").strip()[:120],
        "location": (info.get("location") or "").strip()[:120],
        "kind": info.get("kind") if info.get("kind") in KINDS else "job",
        "closes": _date(info.get("closes")).isoformat() if _date(info.get("closes")) else "",
        "senior": bool(info.get("senior")), "source": source.get("name", ""),
        "found_at": now().isoformat(timespec="seconds"), "status": "new", "listed": False,
    }
    item["featured"] = _featured(item, source, cfg)
    st["items"][iid] = item
    log.info("Opportunities: new %s — %s (%s)", item["kind"], item["title"][:80], item["org"])
    return iid


def scout(st: dict, cfg: dict, fake=None) -> list[tuple[str, str, dict]]:
    """Web-search finds as (url, title, pseudo-source), on the scout days only (once a day)."""
    sc = cfg.get("scout") or {}
    if not sc.get("enabled"):
        return []
    today = _today()
    if WEEKDAYS[today.weekday()] not in [d.lower()[:3] for d in sc.get("days") or []]:
        return []
    if st.get("scout_date") == today.isoformat():
        return []
    from .llm import LLMError, ask_web
    known = [i["url"] for i in st["items"].values()][-80:]
    system = SCOUT_SYSTEM.format(orgs="\n".join(f"- {o}" for o in sc.get("orgs") or []),
                                 today=today.isoformat(), max_items=int(sc.get("max_items", 15)))
    try:
        out = ask_web(system, "Known URLs (skip):\n" + "\n".join(known), max_uses=int(sc.get("max_searches", 6)),
                      fake=fake)
    except LLMError as e:
        log.warning("Opportunities scout failed: %s", e)
        return []
    st["scout_date"] = today.isoformat()
    res = []
    for it in (out or {}).get("items") or []:
        u = str(it.get("url") or "").strip()
        if u.startswith("http"):
            res.append((u, str(it.get("title") or ""), {"name": "web search", "org": str(it.get("org") or ""),
                                                        "featured": False}))
    log.info("Opportunities scout: %d finds", len(res))
    return res


def expire(st: dict, cfg: dict) -> int:
    today, n = _today(), 0
    keep = int(cfg.get("expire_days_without_deadline", 45))
    for it in st["items"].values():
        if it["status"] in ("expired", "rejected"):
            continue
        closes = _date(it.get("closes"))
        found = parse_date(it.get("found_at"))
        if (closes and closes < today) or (not closes and found and (now() - found).days > keep):
            it["status"], n = "expired", n + 1
    cutoff = (today - dt.timedelta(days=120)).isoformat()
    st["seen"] = {u: d for u, d in st["seen"].items() if d >= cutoff}
    return n


def collect(st: dict, cfg: dict, fakes: dict | None = None) -> list[str]:
    """Read all sources; returns new item ids. fakes (tests): {listing url: html, 'extract': fn, 'scout': obj}."""
    fakes = fakes or {}
    new, budget = [], int(cfg.get("max_new_per_run", 25))
    per_source: list[list[tuple[str, str, dict]]] = []
    for src in cfg.get("sources") or []:
        html_ = fakes.get(src["url"])
        if html_ is None:
            _, html_ = fetch(src["url"])
        if not html_:
            log.info("Opportunities: %s not readable", src["name"])
            continue
        links = listing_links(html_, src["url"], src["link_pattern"], src.get("title_regex", ""))
        log.info("Opportunities: %s — %d links", src["name"], len(links))
        per_source.append([(u, t, src) for u, t in links
                           if item_id(u) not in st["items"] and u not in st["seen"]])
    per_source.append(scout(st, cfg, fake=fakes.get("scout")))
    # round-robin, so one big board (jobs.ac.uk) cannot use the whole run's budget
    cands = [c for group in zip_longest(*per_source) for c in group if c]
    for url, text, src in cands:
        if len(new) >= budget:
            break
        if item_id(url) in st["items"] or url in st["seen"]:
            continue
        iid = consider(st, url, text, src, cfg, fake=fakes.get("extract"))
        if iid:
            new.append(iid)
    return new


# --- post texts -----------------------------------------------------------------------------------

def org_handle(org: str) -> str:
    """The organisation's X handle from voices.yaml (handles there were checked on X), unless opted out."""
    if not org:
        return ""
    blocked = {h.lower() for h in (load_yaml("optout.yaml").get("x_handles") or [])}
    o = org.lower().strip()
    for v in load_yaml("voices.yaml").get("voices", []):
        names = [v.get("name", "")] + list(v.get("aliases") or [])
        if v.get("x") and any(n and n.lower() == o for n in names) and v["x"].lower() not in blocked:
            return v["x"]
    return ""


def linkedin_name(org: str) -> str:
    """Name to write as @[Name] (a page tag when voices.yaml / linkedin_orgs.yaml know the page)."""
    o = (org or "").lower().strip()
    for v in load_yaml("voices.yaml").get("voices", []):
        if v.get("linkedin_id") and any(n and n.lower() == o for n in [v.get("name", "")] + list(v.get("aliases") or [])):
            return v["name"]
    for name in (load_yaml("linkedin_orgs.yaml") or {}):
        if name.lower() == o:
            return name
    return ""


def _short(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1].rstrip(" ,;:-–") + "…"


def _facts_line(it: dict) -> str:
    return " · ".join(x for x in (it.get("org"), it.get("location")) if x)


def page_url(it: dict | None = None) -> str:
    base = settings()["site"]["base_url"].rstrip("/")
    return f"{base}/opportunities/" + (f"#o-{it['id']}" if it else "")


def x_text(d: dict, items: dict, cfg: dict) -> str:
    tags = " ".join(d.get("hashtags", cfg.get("hashtags")) or [])   # a draft can carry its own
    with_link = bool(cfg.get("x_include_link"))
    tail = page_url(None) if with_link else (cfg.get("x_cta") or "").strip()
    tail_len = 23 if with_link else len(tail)
    if d["type"] == "single":
        it = items[d["items"][0]]
        h = org_handle(it.get("org", ""))
        head = "📌 Opportunity in respiratory health"
        title = it["title"]
        while True:
            parts = [head, title, _facts_line(it)]
            if it.get("closes"):
                parts.append(f"Closes {fmt_date(it['closes'])}")
            body = "\n".join(p for p in parts if p)
            extra = [x for x in (f"@{h}" if h else "", tags) if x]
            text = body + ("\n\n" + "\n".join(extra) if extra else "") + ("\n\n" if tail else "")
            if len(text) + tail_len <= X_MAX or len(title) < 30:
                break
            title = _short(title, max(30, len(title) - (len(text) + tail_len - X_MAX) - 1))
        return text + tail
    lines = [f"• {_short(items[i]['title'], 60)}" + (f" ({_short(items[i]['org'], 30)})" if items[i].get("org") else "")
             for i in d["items"]]
    head = "Opportunities in respiratory health this week:"
    n = len(lines)
    while n:
        more = len(lines) - n
        block = "\n".join(lines[:n]) + (f"\n+ {more} more" if more else "")
        text = head + "\n\n" + block + (f"\n\n{tags}" if tags else "") + ("\n\n" if tail else "")
        if len(text) + tail_len <= X_MAX:
            return text + tail
        n -= 1
    return head + ("\n\n" + tail if tail else "")


def bsky_text(d: dict, items: dict, cfg: dict) -> str:
    tags = " ".join(d.get("hashtags", cfg.get("hashtags")) or [])   # a draft can carry its own
    if d["type"] == "single":
        it = items[d["items"][0]]
        title = it["title"]
        while True:
            parts = ["📌 Opportunity in respiratory health", title, _facts_line(it)]
            if it.get("closes"):
                parts.append(f"Closes {fmt_date(it['closes'])}")
            text = "\n".join(p for p in parts if p) + (f"\n\n{tags}" if tags else "")
            if len(text) <= BSKY_MAX or len(title) < 30:
                return text[:BSKY_MAX]
            title = _short(title, max(30, len(title) - (len(text) - BSKY_MAX) - 1))
    lines = [f"• {_short(items[i]['title'], 60)}" for i in d["items"]]
    while lines:
        text = "Opportunities in respiratory health this week:\n\n" + "\n".join(lines) + (f"\n\n{tags}" if tags else "")
        if len(text) <= BSKY_MAX:
            return text
        lines.pop()
    return "Opportunities in respiratory health this week" + (f"\n\n{tags}" if tags else "")


def linkedin_text(d: dict, items: dict, cfg: dict) -> str:
    tags = " ".join(d.get("hashtags", cfg.get("hashtags")) or [])   # a draft can carry its own

    def org_txt(it):
        n = linkedin_name(it.get("org", ""))
        return f"@[{n}]" if n else (it.get("org") or "")

    if d["type"] == "single":
        it = items[d["items"][0]]
        facts = " · ".join(x for x in (org_txt(it), it.get("location")) if x)
        out = ["Opportunity in respiratory health", "", f"🔹 {it['title']}"]
        if facts:
            out.append(facts)
        if it.get("closes"):
            out.append(f"Closes {fmt_date(it['closes'])}")
        out += ["", f"Details and how to apply (employer's page): {it['url']}",
                f"All current openings: {page_url(None)}"]
    else:
        out = ["Opportunities in respiratory health this week", ""]
        for i in d["items"]:
            it = items[i]
            bits = [x for x in (org_txt(it), it.get("location")) if x]
            closes = f" — closes {fmt_date(it['closes'])}" if it.get("closes") else ""
            out.append(f"🔹 {it['title']}" + (f" ({', '.join(bits)})" if bits else "") + closes)
        out += ["", f"Links to every advert: {page_url(None)}"]
    out += ["", "Listings link to the employer's own advert; LungDaily does not recruit or endorse.", "", tags]
    text = "\n".join(out).strip()
    if len(text) > 2900 and d["type"] == "weekly" and len(d["items"]) > 3:
        return linkedin_text({**d, "items": d["items"][:-1]}, items, cfg)
    return text


def render_card(d: dict, items: dict, out) -> None:
    from . import images
    today = _today()
    if d["type"] == "single":
        it = items[d["items"][0]]
        labels = [_short(it["title"], 48)] + [_short(x, 48) for x in (it.get("org"), it.get("location")) if x]
        if it.get("closes"):
            labels.append(f"Closes {fmt_date(it['closes'])}")
        images.render_roundup_list(f"Opportunity: {SINGULAR.get(it['kind'], 'Job')}",
                                   f"Respiratory health · {today.day} {today.strftime('%b %Y')}", labels, out)
    else:
        images.render_roundup_list("Opportunities: This week", f"Respiratory health · {today.day} {today.strftime('%b %Y')}",
                                   [_short(items[i]["title"], 48) for i in d["items"]], out)


# --- drafts ---------------------------------------------------------------------------------------

def _draft_name(d: dict) -> str:
    return f"opp-{d['id']}"


def make_drafts(st: dict, cfg: dict, force_weekly: bool = False) -> list[str]:
    today = _today()
    created = []
    ind = cfg.get("individual") or {}
    week_ago = now() - dt.timedelta(days=7)
    singles = [d for d in st["drafts"].values() if d["type"] == "single"]
    recent = [d for d in singles if (parse_date(d["created_at"]) or now()) > week_ago and d["status"] != "rejected"]
    today_n = sum(1 for d in singles if d["created_at"][:10] == now().date().isoformat())
    drafted = {i for d in singles for i in d["items"]}
    min_days = int(ind.get("min_days_left", 7))
    cands = [it for it in st["items"].values()
             if it["status"] == "new" and it.get("featured") and it["id"] not in drafted
             and (not _date(it.get("closes")) or (_date(it["closes"]) - today).days >= min_days)]
    cands.sort(key=lambda it: it["found_at"], reverse=True)
    room = min(int(ind.get("max_per_week", 3)) - len(recent), int(ind.get("max_per_day", 1)) - today_n)
    for it in cands[:max(0, room)]:
        did = "s" + it["id"]
        st["drafts"][did] = {"id": did, "type": "single", "items": [it["id"]], "status": "review",
                             "created_at": now().isoformat(timespec="seconds"), "posted": {}}
        created.append(did)

    wk = cfg.get("weekly") or {}
    wday = (wk.get("day") or "mon").lower()[:3]
    wid = f"w{today.isocalendar()[0]}{today.isocalendar()[1]:02d}"
    if (WEEKDAYS[today.weekday()] == wday or force_weekly) and wid not in st["drafts"]:
        in_weekly = {i for d in st["drafts"].values() if d["type"] == "weekly" and d["status"] != "rejected" for i in d["items"]}
        pool = [it for it in st["items"].values() if it["status"] in ("new", "listed") and it["id"] not in in_weekly]
        pool.sort(key=lambda it: (not it.get("featured"), _date(it.get("closes")) or dt.date(2100, 1, 1)))
        pool = pool[: int(wk.get("max_items", 15))]
        if len(pool) >= int(wk.get("min_items", 3)):
            st["drafts"][wid] = {"id": wid, "type": "weekly", "items": [it["id"] for it in pool], "status": "review",
                                 "created_at": now().isoformat(timespec="seconds"), "posted": {}}
            created.append(wid)
        else:
            log.info("Opportunities: only %d openings for the weekly round-up, skipped", len(pool))
    for did in created:
        save_files(st["drafts"][did], st["items"], cfg)
    return created


def save_files(d: dict, items: dict, cfg: dict) -> None:
    """LinkedIn text + card in content/linkedin (committed, so the card is online when LinkedIn posts)."""
    CARDS.mkdir(parents=True, exist_ok=True)
    name = _draft_name(d)
    (CARDS / f"{name}.txt").write_text(linkedin_text(d, items, cfg) + "\n", encoding="utf-8")
    try:
        render_card(d, items, CARDS / f"{name}.png")
    except Exception as e:     # a card must never stop the draft
        log.warning("Opportunities: card failed (%s)", e)


def live_items(d: dict, items: dict) -> list[str]:
    return [i for i in d["items"] if items.get(i, {}).get("status") in ("new", "listed")]


def review_email(st: dict, ids: list[str], cfg: dict) -> tuple[str, str]:
    items = st["items"]
    wf = "https://github.com/AlexAlex1983/LungDaily/actions/workflows/opportunities.yml"
    out = [f"{len(ids)} opportunity draft(s) waiting for your approval. Nothing is posted or listed until you approve.",
           "", f"To approve: {wf} -> Run workflow -> action: approve, id: the draft id below (or all).",
           "To drop a draft: action reject, id: the draft id. To drop one opening (also from a round-up): "
           "action reject, id: the opening's item id.", ""]
    for did in ids:
        d = st["drafts"][did]
        out += ["=" * 60, f"DRAFT {did} — {'individual post' if d['type'] == 'single' else 'weekly round-up'}", ""]
        for i in d["items"]:
            it = items[i]
            out.append(f"  [{i}] {it['title']} | {it.get('org') or '?'} | {it.get('location') or '?'} | "
                       f"closes {fmt_date(it.get('closes')) or 'not stated'} | {it['kind']}\n        {it['url']}")
        out += ["", "--- X ---", x_text(d, items, cfg), "", "--- Bluesky ---", bsky_text(d, items, cfg),
                "", "--- LinkedIn ---", linkedin_text(d, items, cfg), ""]
    out += ["Facts were copied from each advert by Claude; open the links to check title, employer and deadline."]
    subject = f"Opportunities: {len(ids)} draft(s) to approve ({_today().strftime('%a %-d %b')})"
    return subject, "\n".join(out)


def send_review(st: dict, ids: list[str], cfg: dict) -> bool:
    subject, text = review_email(st, ids, cfg)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## {subject}\n\n```\n{text}\n```\n")
    from . import featured
    all_cfg = settings()
    fe = dict(all_cfg.get("featured_email") or {})
    fe["bcc"] = ""
    if not featured.smtp_ready(fe):
        log.info("Opportunities: SMTP secrets missing — drafts in the run summary only")
        return False
    html = ("<pre style='white-space:pre-wrap;font-family:-apple-system,Segoe UI,Arial,sans-serif;font-size:15px'>"
            + _html.escape(text) + "</pre>")
    pngs = [CARDS / f"{_draft_name(st['drafts'][i])}.png" for i in ids]
    sent = featured.send(cfg.get("review_to") or fe.get("from_address", "editor@lungdaily.org"), subject, text, html, fe,
                         attachments=[p for p in pngs if p.exists()])
    log.info("Opportunities: review email sent: %s", sent)
    return sent


# --- posting --------------------------------------------------------------------------------------

def post_x(text: str) -> str | None:
    from . import amplify
    if not all(os.environ.get(k) for k in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET")):
        log.info("Opportunities: X credentials missing, X skipped")
        return None
    r = requests.post(amplify.TWEET_URL, json={"text": text}, timeout=30,
                      headers={"Authorization": amplify._oauth1_header("POST", amplify.TWEET_URL)})
    if r.status_code >= 400:
        log.warning("Opportunities: X post failed: %s %s", r.status_code, " ".join(r.text.split())[:300])
        return None
    return (r.json().get("data") or {}).get("id")


def post_bluesky(text: str, url: str, title: str, card) -> str | None:
    from . import bluesky
    session = bluesky._session()
    if not session:
        return None
    tags = re.findall(r"#\w+", text)
    facets, b, pos = [], text.encode("utf-8"), 0
    for t in tags:
        tb = t.encode("utf-8")
        i = b.find(tb, pos)
        if i >= 0:
            facets.append({"index": {"byteStart": i, "byteEnd": i + len(tb)},
                           "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": t[1:]}]})
            pos = i + len(tb)
    external = {"uri": url, "title": title, "description": "Current openings in respiratory health, linked to each advert."}
    if card and card.exists():
        from PIL import Image
        buf = io.BytesIO()
        Image.open(card).convert("RGB").save(buf, "JPEG", quality=85, optimize=True)
        r = requests.post(f"{bluesky.PDS}/xrpc/com.atproto.repo.uploadBlob", data=buf.getvalue(), timeout=60,
                          headers={"Authorization": f"Bearer {session['accessJwt']}", "Content-Type": "image/jpeg"})
        if r.ok:
            external["thumb"] = r.json().get("blob")
    record = {"$type": "app.bsky.feed.post", "text": text, "facets": facets, "langs": ["en"],
              "createdAt": now().astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
              "embed": {"$type": "app.bsky.embed.external", "external": external}}
    r = requests.post(f"{bluesky.PDS}/xrpc/com.atproto.repo.createRecord", timeout=30,
                      headers={"Authorization": f"Bearer {session['accessJwt']}"},
                      json={"repo": session["did"], "collection": "app.bsky.feed.post", "record": record})
    if r.status_code >= 400:
        log.warning("Opportunities: Bluesky post failed: %s %s", r.status_code, r.text[:300])
        return None
    return r.json().get("uri")


def approve(st: dict, which: str, cfg: dict) -> list[str]:
    """Mark drafts approved, list their openings and post on X + Bluesky. LinkedIn follows after the
    commit is pushed (linkedin_pending), because LinkedIn fetches the card from GitHub."""
    ids = [d["id"] for d in st["drafts"].values() if d["status"] == "review"] if which == "all" else [which]
    done = []
    for did in ids:
        d = st["drafts"].get(did)
        if not d:
            log.warning("Opportunities: no draft %s", did)
            continue
        if d["status"] == "rejected":
            log.warning("Opportunities: draft %s was rejected", did)
            continue
        live = live_items(d, st["items"])
        if not live:
            d["status"] = "dropped"
            log.info("Opportunities: draft %s has no open items left, dropped", did)
            continue
        d["items"] = live
        save_files(d, st["items"], cfg)        # an item may have been rejected since the email
        d["status"] = "approved"
        d.setdefault("approved_at", now().isoformat(timespec="seconds"))
        for i in live:
            st["items"][i]["status"] = "listed"
            st["items"][i]["listed"] = True
        posted = d.setdefault("posted", {})
        if "x" not in posted:
            xid = post_x(x_text(d, st["items"], cfg))
            if xid:
                posted["x"] = xid
        if "bluesky" not in posted:
            first = st["items"][live[0]]
            uri = post_bluesky(bsky_text(d, st["items"], cfg),
                               page_url(first if d["type"] == "single" else None),
                               first["title"] if d["type"] == "single" else "Opportunities in respiratory health",
                               CARDS / f"{_draft_name(d)}.png")
            if uri:
                posted["bluesky"] = uri
        done.append(did)
        log.info("Opportunities: approved %s (X: %s, Bluesky: %s)", did, bool(posted.get("x")), bool(posted.get("bluesky")))
    return done


def linkedin_pending(st: dict) -> int:
    from . import linkedin_share
    n = 0
    for d in st["drafts"].values():
        if d["status"] == "approved" and "linkedin" not in d.get("posted", {}):
            if not linkedin_share.make_webhook():
                log.info("Opportunities: MAKE_LINKEDIN_WEBHOOK not set, LinkedIn skipped")
                return 0
            ok = linkedin_share.post_roundup(_draft_name(d))
            d["posted"]["linkedin"] = now().isoformat(timespec="seconds") if ok else ""
            n += bool(ok)
    return n


def reject(st: dict, which: str) -> bool:
    if which in st["drafts"]:
        st["drafts"][which]["status"] = "rejected"
        for i in st["drafts"][which]["items"]:
            if st["drafts"][which]["type"] == "single" and st["items"].get(i, {}).get("status") == "new":
                st["items"][i]["featured"] = False      # don't draft it again; may still go in a round-up
        return True
    if which in st["items"]:
        st["items"][which]["status"] = "rejected"
        st["items"][which]["listed"] = False
        return True
    return False


# --- site -----------------------------------------------------------------------------------------

def public_groups(st: dict | None = None) -> list[dict]:
    st = st or load()
    today = _today()
    rows = [it for it in st["items"].values() if it.get("listed") and it["status"] == "listed"
            and not (_date(it.get("closes")) and _date(it["closes"]) < today)]
    groups = []
    for k in KIND_ORDER:
        sel = sorted([dict(it, closes_fmt=fmt_date(it.get("closes"))) for it in rows if it["kind"] == k],
                     key=lambda it: (it.get("closes") or "9999", it["title"]))
        if sel:
            groups.append({"slug": k, "label": KINDS[k], "rows": sel})
    return groups


# --- entry point ----------------------------------------------------------------------------------

def run(args: list[str], fakes: dict | None = None) -> int:
    cfg = config()
    if not cfg.get("enabled"):
        log.info("Opportunities: off (config/opportunities.yaml -> enabled)")
        return 0
    st = load()
    sub = args[0] if args else "collect"
    if sub == "approve" and len(args) > 1:
        done = approve(st, args[1].strip(), cfg)
        write_json(STATE, st)
        return 0 if done else 2
    if sub == "reject" and len(args) > 1:
        ok = reject(st, args[1].strip())
        write_json(STATE, st)
        log.info("Opportunities: reject %s: %s", args[1], ok)
        return 0 if ok else 2
    if sub == "linkedin":
        n = linkedin_pending(st)
        write_json(STATE, st)
        log.info("Opportunities: %d LinkedIn post(s) sent", n)
        return 0
    force = "force" in args
    expire(st, cfg)
    new = collect(st, cfg, fakes)
    created = make_drafts(st, cfg, force_weekly=force)
    log.info("Opportunities: %d new openings, %d new drafts", len(new), len(created))
    if created:
        if cfg.get("require_approval", True):
            send_review(st, created, cfg)
        else:
            for did in created:
                approve(st, did, cfg)
    write_json(STATE, st)
    return 0
