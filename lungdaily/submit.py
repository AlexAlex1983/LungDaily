"""Articles from things people send us.

from_url(url)  — a press release / announcement link (e.g. sent to editor@): the page is read,
                 triaged, written and fact-checked like any other item, then put at the front of
                 the ready queue (next publishing slot). Failing the fact-check -> held, as always.
qa(path)       — an email Q&A (content/qa/<name>.md): answers are published as given, no AI rewriting.
"""
from __future__ import annotations

import hashlib
import html
import re
from urllib.parse import urlparse

import requests
import yaml

from . import process
from .sources import make_item
from .sources.page import UA, extract_text, real_url
from .util import ROOT, log, now, read_json, settings, slugify, write_json

CATEGORIES = ("voices", "research", "policy", "approvals", "people", "events")


def _meta(page: str, *names: str) -> str:
    for n in names:
        m = re.search(rf'<meta[^>]+(?:property|name)=["\']{re.escape(n)}["\'][^>]+content=["\']([^"\']+)', page, re.I) \
            or re.search(rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(n)}["\']', page, re.I)
        if m:
            return html.unescape(m.group(1)).strip()
    return ""


def item_from_text(url: str, raw: str) -> dict | None:
    """Source text the editor pasted (e.g. a paywalled journal editorial they have access to),
    for a page our fetcher cannot read. `url` is the real source link, cited in the article.
    Optional front matter (YAML between --- lines): title, publisher, published_at.
    The text is used verbatim, then triaged, written and fact-checked like any other item.
    Passed as a workflow input, never committed, so publisher text is not republished in the repo."""
    url, raw = url.strip(), raw.strip()
    meta, text = {}, raw
    m = re.match(r"(?s)---\n(.*?)\n---\n(.*)", raw)
    if m:
        meta, text = yaml.safe_load(m.group(1)) or {}, m.group(2).strip()
    if not url.startswith("http") or len(text.split()) < 40:
        log.error("From URL: pasted text needs the source url and at least 40 words (%d)", len(text.split()))
        return None
    return make_item("rss", "submitted-" + hashlib.sha1(url.encode()).hexdigest()[:16], url=url,
                     title=str(meta.get("title") or ""), text=text,
                     author_name=str(meta.get("publisher") or urlparse(url).netloc.replace("www.", "")),
                     published_at=str(meta.get("published_at") or now().isoformat()),
                     extra={"feed": "Submitted", "submitted": True, "page_fetched": True})


def item_from_url(url: str) -> dict | None:
    url = real_url(url.strip())
    pm = re.match(r"https?://(?:www\.)?pubmed\.ncbi\.nlm\.nih\.gov/(\d+)", url)
    if pm:   # PubMed pages show bots a browser check: read the record (abstract) via E-utilities
        from .sources.pubmed import fetch_one
        item = fetch_one(pm.group(1))
        if not item:
            log.error("From URL: PubMed record %s could not be read", pm.group(1))
            return None
        item.setdefault("extra", {}).update({"feed": "Submitted", "submitted": True})
        return item
    try:
        r = requests.get(url, timeout=30, headers={"User-Agent": UA, "Accept-Language": "en"})
        r.raise_for_status()
    except requests.RequestException as e:
        log.error("From URL: could not read %s: %s", url, e)
        return None
    page = r.text
    text = extract_text(page)
    if len(text.split()) < 40:
        log.error("From URL: too little readable text on %s (%d words)", url, len(text.split()))
        return None
    title = _meta(page, "og:title", "twitter:title") or html.unescape(
        (re.search(r"(?is)<title[^>]*>(.*?)</title>", page) or [None, ""])[1]).strip()
    site = _meta(page, "og:site_name") or urlparse(r.url).netloc.replace("www.", "")
    published = _meta(page, "article:published_time", "date", "dc.date") or now().isoformat()
    return make_item("rss", "submitted-" + hashlib.sha1(r.url.encode()).hexdigest()[:16], url=r.url, title=title,
                     text=text, author_name=site, published_at=published,
                     extra={"feed": "Submitted", "submitted": True, "page_fetched": True})


def from_url(url: str, category: str = "", text: str = "") -> str | None:
    """Write one article from a URL straight into the ready queue. Returns the slug (or None).
    With `text`, that pasted source text is used instead of fetching the page."""
    item = item_from_text(url, text) if text.strip() else item_from_url(url)
    if not item:
        return None
    process.triage([item])
    t = item.get("triage") or {"score": 7, "category": "voices", "duplicate": False, "reason": "triage failed"}
    if category in CATEGORIES:
        t["category"] = category
    t["score"] = max(float(t.get("score") or 0), 9.5)   # editor's pick: goes out at the next slot
    t["duplicate"] = False
    item["triage"] = t
    log.info("From URL: %s → %s (%s)", item["title"][:90], t["category"], t.get("reason", ""))
    held = read_json(process.HELD, [])
    stats = {"published": 0, "held": 0, "failed": 0}
    slug = process.produce(item, held, stats)
    if slug == "skip":
        log.warning("From URL: the page had too little substance for an article — nothing written")
        slug = None
    write_json(process.HELD, held)
    log.info("From URL result: %s", stats)
    return slug or None


def qa(path: str) -> str | None:
    """content/qa/<name>.md -> a ready Q&A article.

    Front matter (YAML between --- lines): name, role, organisation, headline, dek, tags,
    link (their page), consent: yes (they agreed to publication), optional x (handle).
    Body: an intro paragraph, then '## Question' headings each followed by the answer."""
    p = (ROOT / path) if not path.startswith("/") else __import__("pathlib").Path(path)
    raw = p.read_text(encoding="utf-8")
    m = re.match(r"(?s)---\n(.*?)\n---\n(.*)", raw)
    if not m:
        log.error("Q&A: %s has no front matter", path)
        return None
    meta, body = yaml.safe_load(m.group(1)) or {}, m.group(2).strip()
    if str(meta.get("consent", "")).lower() not in ("yes", "true"):
        log.error("Q&A: %s — consent is not 'yes'; not publishing", path)
        return None
    body = re.sub(r"(?m)^## (.+)$", r"**\1**", body)   # questions in bold, answers as plain paragraphs
    if str(meta.get("kind", "")).lower() == "story":
        return _story(p, meta, body)
    name = meta["name"]
    rec = {
        "slug": process._unique_slug(f"{now().date().isoformat()}-{slugify(meta.get('headline') or 'qa-' + name)}"),
        "headline": meta.get("headline") or f"Q&A: {name}",
        "dek": meta.get("dek", ""),
        "body": body,
        "key_quote": meta.get("key_quote", ""),
        "tags": [str(t).lower() for t in meta.get("tags") or []][:5],
        "people": [name],
        "category": "voices",
        "kind": "qa",
        "score": 9.0,
        "created_at": now().isoformat(timespec="seconds"),
        "checker": {"pass": True, "issues": [], "note": "Q&A answers published as given"},
        "embed": {},
        "mentions": [meta["x"].lstrip("@")] if meta.get("x") else [],
        "source": {"id": f"qa:{p.stem}", "source": "qa", "url": meta.get("link", ""),
                   "title": f"{name}, {meta.get('role', '')}{', ' + meta['organisation'] if meta.get('organisation') else ''}".strip(", "),
                   "author_name": name, "author_handle": (meta.get("x") or "").lstrip("@"), "author_url": meta.get("link", ""),
                   "published_at": now().isoformat(timespec="seconds"), "extra": {"feed": "Q&A"}},
    }
    process.save_ready(rec)
    log.info("Q&A ready for the next slot: %s", rec["headline"])
    return rec["slug"]


def _story(p, meta: dict, body: str) -> str | None:
    """A first-person story from someone living with a lung condition (content/qa/_STORY_TEMPLATE.md).
    Published as given, under the name they chose (display_name, e.g. "Maria" or "Anonymous");
    never tagged, never linked to a profile, no 'people' entry (no directory page)."""
    shown = (meta.get("display_name") or "").strip() or "Anonymous"
    if not str(meta.get("approved_final_text", "")).lower() in ("yes", "true"):
        log.error("Story: %s — approved_final_text is not 'yes'; not publishing", p)
        return None
    base = settings()["site"]["base_url"].rstrip("/")
    rec = {
        "slug": process._unique_slug(f"{now().date().isoformat()}-{slugify(meta.get('headline') or 'story')}"),
        "headline": meta.get("headline") or f"My story: {shown}",
        "dek": meta.get("dek", ""),
        "body": body,
        "key_quote": meta.get("key_quote", ""),
        "tags": [str(t).lower() for t in meta.get("tags") or []][:5],
        "people": [],
        "category": "voices",
        "kind": "story",
        "score": 8.0,
        "created_at": now().isoformat(timespec="seconds"),
        "checker": {"pass": True, "issues": [], "note": "Story published as given, with written consent"},
        "embed": {},
        "mentions": [],
        "source": {"id": f"story:{p.stem}", "source": "story", "url": f"{base}/share-your-story/",
                   "title": f"{shown}{', ' + meta['about'] if meta.get('about') else ''}",
                   "author_name": shown, "author_handle": "", "author_url": "",
                   "published_at": now().isoformat(timespec="seconds"), "extra": {"feed": "Story"}},
    }
    process.save_ready(rec)
    log.info("Story ready for the next slot: %s", rec["headline"])
    return rec["slug"]
