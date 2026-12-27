"""Collect from all enabled sources -> dedupe, filter opt-outs and old items -> data/inbox.json."""
from __future__ import annotations

import datetime as dt

from .sources import digest, linkedin, pubmed, rss, websearch, x
from .util import DATA, load_yaml, log, now, parse_date, read_json, settings, write_json

INBOX = DATA / "inbox.json"
SEEN = DATA / "seen.json"


def _opted_out(item: dict, opt: dict) -> bool:
    handles = {h.lower().lstrip("@") for h in opt.get("x_handles") or []}
    urls = {u.lower().rstrip("/") for u in opt.get("linkedin_urls") or []}
    names = {n.lower() for n in opt.get("names") or []}
    return (
        (item.get("author_handle") or "").lower() in handles
        or (item.get("author_url") or "").lower().rstrip("/") in urls
        or (item.get("author_name") or "").lower() in names
    )


def _quiet_day(cfg: dict) -> bool:
    """Quiet day: the ready queue is (nearly) empty, so slots would go unfilled."""
    below = int((cfg.get("selection") or {}).get("digest_quiet_ready_below", 0))
    if below <= 0:
        return False
    from .util import POSTS
    ready = sum(1 for p in POSTS.glob("*.json") if read_json(p, {}).get("status") == "ready")
    return ready < below


def add_items(new: list[dict]) -> int:
    cfg = settings()
    opt = load_yaml("optout.yaml")
    seen: dict = read_json(SEEN, {})
    inbox: list = read_json(INBOX, [])
    seen_urls = {i["url"] for i in inbox}
    cutoff = now() - dt.timedelta(hours=cfg["limits"]["max_item_age_hours"])
    # Editor's digest picks (hand-chosen catch-up items) may be older on quiet days (27 Dec 2026 decision)
    digest_cutoff = cutoff
    quiet_hours = float((cfg.get("selection") or {}).get("digest_quiet_max_age_hours", 0))
    if quiet_hours and any((i.get("extra") or {}).get("feed") == "Editor digest" for i in new) and _quiet_day(cfg):
        digest_cutoff = now() - dt.timedelta(hours=quiet_hours)
        log.info("Quiet day: digest picks accepted up to %.0f h old", quiet_hours)
    added = 0
    for it in new:
        if it["id"] in seen or it["url"] in seen_urls or _opted_out(it, opt):
            continue
        pub = parse_date(it.get("published_at"))
        lim_cut = digest_cutoff if (it.get("extra") or {}).get("feed") == "Editor digest" else cutoff
        if pub and pub < lim_cut and it["source"] != "pubmed":
            continue
        it["collected_at"] = now().isoformat(timespec="seconds")
        inbox.append(it)
        seen[it["id"]] = it["collected_at"]
        seen_urls.add(it["url"])
        added += 1
    # forget ids older than 30 days to keep the file small
    old = (now() - dt.timedelta(days=30)).isoformat()
    seen = {k: v for k, v in seen.items() if v >= old}
    write_json(SEEN, seen)
    write_json(INBOX, inbox)
    return added


def _x_due(src: dict) -> bool:
    """X reads cost credits: only at sources.x_hours (local time); every write run if unset."""
    hours = src.get("x_hours")
    if not hours:
        return True
    tz = settings().get("publishing", {}).get("timezone", "Europe/Berlin")
    try:
        from zoneinfo import ZoneInfo
        hour = now().astimezone(ZoneInfo(tz)).hour
    except Exception:
        hour = now().hour
    if hour in [int(h) for h in hours]:
        return True
    log.info("X: voices only this run (keyword/People searches only at %s local)", hours)
    return False


def run() -> int:
    enabled = settings()["sources"]
    collected: list[dict] = []
    if enabled.get("x"):
        # Voices are read at every write run: since_id means each new post is paid for once,
        # so this costs about the same per day and keeps voices' posts fresh. Keyword / People /
        # awareness searches (always a full page of results) stay limited to sources.x_hours.
        collected += x.collect() if _x_due(enabled) else x.collect(kinds={"voices"})
    if enabled.get("linkedin_profiles") or enabled.get("linkedin_search"):
        collected += linkedin.collect()
    if enabled.get("pubmed"):
        collected += pubmed.collect()
    if enabled.get("rss"):
        collected += rss.collect()
    if enabled.get("digest"):
        collected += digest.collect()
    if enabled.get("web_search"):
        collected += websearch.collect()
    added = add_items(collected)
    log.info("Collected %d, new in inbox: %d", len(collected), added)
    return added
