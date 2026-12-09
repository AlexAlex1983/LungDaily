"""RSS 2.0 / RSS 1.0 (RDF) / Atom feeds (WHO, Google News queries, journals...)."""
from __future__ import annotations

import hashlib
import time
import html
import re
import xml.etree.ElementTree as ET

import requests

from ..util import iso, load_yaml, log, parse_date, settings
from . import make_item

ATOM = "{http://www.w3.org/2005/Atom}"


def _clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", html.unescape(s or ""))
    return re.sub(r"\s+", " ", s).strip()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child(e, *names: str) -> str:
    """Text of the first child whose local tag name is in names (any namespace: RSS 2.0, RSS 1.0/RDF, Atom, Dublin Core)."""
    for name in names:
        for c in e:
            if _local(c.tag) == name and (c.text or "").strip():
                return c.text
    return ""


def parse_feed(xml_text: str, feed_name: str, limit: int) -> list[dict]:
    root = ET.fromstring(xml_text)
    # RSS 2.0 <item>, RSS 1.0/RDF <rss:item> (Lancet, NEJM, Nature, Cell Press) and Atom <entry>
    entries = [e for e in root.iter() if _local(e.tag) in ("item", "entry")]
    items = []
    for e in entries[:limit]:
        title = _clean(_child(e, "title"))
        link = _child(e, "link")
        if not link:
            le = next((c for c in e if _local(c.tag) == "link" and c.get("href")), None)
            link = le.get("href", "") if le is not None else ""
        if not link:
            link = e.get("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about", "")
        desc = _clean(_child(e, "description", "summary", "content", "encoded"))
        date = parse_date(_child(e, "pubdate", "updated", "published", "date", "coverdate", "publicationdate"))
        source_el = next((c for c in e if _local(c.tag) == "source"), None)   # Google News <source>, Bing <News:Source>
        publisher = source_el.text if source_el is not None and source_el.text else feed_name
        if publisher and title.endswith(" - " + publisher):   # Google News appends " - Publisher"
            title = title[: -len(publisher) - 3].strip()
        if not title or not link:
            continue
        link = link.strip()
        nid = hashlib.sha1(link.encode()).hexdigest()[:16]
        items.append(make_item(
            "rss", nid, url=link, title=title, text=desc or title,
            author_name=publisher, published_at=iso(date), extra={"feed": feed_name},
        ))
    return items


def collect() -> list[dict]:
    lim = settings()["limits"]["rss_max_per_feed"]
    items = []
    from ..awareness import rss_feeds as awareness_feeds
    gap = float(settings()["limits"].get("google_news_gap_seconds", 6))
    last_google = 0.0
    for feed in load_yaml("topics.yaml").get("rss_feeds", []) + awareness_feeds():
        google = "news.google." in feed["url"]
        try:
            if google:   # Google News rate-limits bursts from shared runner IPs: space requests, retry a 429 once
                wait = last_google + gap - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
            r = requests.get(feed["url"], timeout=30, headers={"User-Agent": "LungDaily/1.0 (+news aggregator)"})
            if google and r.status_code == 429:
                time.sleep(float(settings()["limits"].get("google_news_retry_seconds", 45)))
                r = requests.get(feed["url"], timeout=30, headers={"User-Agent": "LungDaily/1.0 (+news aggregator)"})
            if google:
                last_google = time.monotonic()
            r.raise_for_status()
            got = parse_feed(r.text, feed["name"], lim)
            items += got
            log.info("RSS %s: %d", feed["name"], len(got))
        except (requests.RequestException, ET.ParseError) as e:
            log.warning("RSS %s failed: %s", feed["name"], e)
    return items
