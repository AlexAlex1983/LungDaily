"""Render the static site into ./site (deployed to GitHub Pages)."""
from __future__ import annotations

import html
import json
import shutil
from xml.sax.saxutils import escape

import markdown
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import awareness, images, portal, source_pics
from .util import POSTS, ROOT, iso, load_yaml, log, now, parse_date, read_json, settings, write_json

OUT = ROOT / "site"

CATEGORY_LABELS = {
    "voices": "Voices", "research": "New Paper Alert", "policy": "Policy & Air",
    "approvals": "Approvals & Trials", "people": "People", "events": "Events",
}


def load_posts() -> list[dict]:
    takedown = set(load_yaml("optout.yaml").get("takedown") or [])
    posts = []
    for p in POSTS.glob("*.json"):
        rec = read_json(p, {})
        if rec.get("status") != "published" or rec["slug"] in takedown:
            continue
        rec["date"] = parse_date(rec["published_at"])
        rec["html"] = markdown.markdown(html.escape(rec["body"], quote=False))
        rec["category_label"] = CATEGORY_LABELS.get(rec["category"], rec["category"].title())
        rec["has_picture"] = images.custom_image(rec["slug"]) is not None
        rec["picture_credit"] = images.custom_credit(rec["slug"]) if rec["has_picture"] else ""
        emb = rec.get("embed") or {}
        rec["x_embed_url"] = emb.get("url") if emb.get("type") == "x" else None
        rec["read_min"] = max(1, round(len(rec["body"].split()) / 200))
        rec["source_type"] = portal.source_type(rec)
        posts.append(rec)
    posts.sort(key=lambda r: r["date"], reverse=True)
    return posts


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build() -> int:
    cfg = settings()
    site = cfg["site"]
    base = site["base_url"].rstrip("/")
    posts = load_posts()

    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir()
    shutil.copytree(ROOT / "static", OUT / "static")
    if (ROOT / "content" / "figures").exists():
        shutil.copytree(ROOT / "content" / "figures", OUT / "figures")
    (OUT / ".nojekyll").write_text("")
    shutil.copy(ROOT / "static" / "favicon.ico", OUT / "favicon.ico")  # search engines look for /favicon.ico
    if site.get("custom_domain"):
        (OUT / "CNAME").write_text(site["custom_domain"] + "\n")

    build_id = now().strftime("%Y%m%d%H%M")
    source_pics.backfill(posts)
    for p in posts:   # the publisher's own picture (Techmeme-style) when we have one, else our own card
        sp = None if p["has_picture"] else source_pics.picture(p["slug"])
        p["source_pic"] = sp
        p["thumb"] = f"source-pics/{sp['file']}" if sp else f"thumbs/{p['slug']}.png?v={build_id}"
    if source_pics.PICS.exists():
        shutil.copytree(source_pics.PICS, OUT / "source-pics")

    env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape(["html"]))
    env.filters["datefmt"] = lambda d: d.strftime("%d %b %Y, %H:%M UTC") if d else ""
    env.filters["shortdate"] = lambda d: f"{d.day} {d.strftime('%b %Y')}" if d else ""
    env.filters["isodate"] = iso
    ctx = {"site": site, "base": base, "categories": CATEGORY_LABELS, "year": now().year,
           "build_id": build_id,
           "today": f"{now().strftime('%A')}, {now().day} {now().strftime('%B %Y')}",
           "awareness_banner": awareness.active(), "newsletter": cfg.get("newsletter") or {}}
    t10cfg = cfg.get("top10") or {}
    if t10cfg.get("enabled"):   # monthly Top 10 PDF (lead magnet): banner + /top10/ sign-up page
        from . import top10 as _t10
        ctx["top10"] = dict(t10cfg, latest=_t10.latest())
    else:
        ctx["top10"] = {}

    _write(OUT / "index.html", env.get_template("index.html").render(
        **ctx, root="./", posts=posts[:40], front=front_page(posts),
        title=f"{site['name']}: {site['tagline']}", heading=None))
    for cat, label in CATEGORY_LABELS.items():
        sel = [p for p in posts if p["category"] == cat]
        _write(OUT / cat / "index.html", env.get_template("index.html").render(
            **ctx, root="../", posts=sel[:60], title=f"{label} — {site['name']}", heading=label, active=cat))
    pics_cfg = cfg.get("pictures") or {}
    lib_index = images.library_index() if pics_cfg.get("library", True) else {}
    lib_state = read_json(images.LIBRARY_STATE, {})
    # assign library pictures oldest-first so the rotation is stable across rebuilds
    lib_pics = {}
    for p in sorted(posts, key=lambda r: r["date"]):
        if not p["has_picture"] and not p.get("source_pic"):   # the publisher's picture is used instead
            try:
                lib_pics[p["slug"]] = images.library_picture(p, lib_state, lib_index, float(pics_cfg.get("library_share", 1.0)))
            except Exception as e:
                log.warning("Library picture failed for %s: %s", p["slug"], e)
    if lib_index:
        write_json(images.LIBRARY_STATE, lib_state)
    import datetime as dt
    featured_window = dt.timedelta(days=14)
    for p in posts:
        try:
            pic = images.custom_image(p["slug"]) or lib_pics.get(p["slug"])
            sp = p.get("source_pic")
            if sp:   # the publisher's picture is also the share card (LinkedIn, X, Bluesky, link previews)
                # Alex, 11 Dec 2026: same as Metabolics Daily — the picture the article page shows, no overlay
                images.render_custom(p, source_pics.PICS / sp["file"], OUT / "cards" / f"{p['slug']}.png",
                                     p["category_label"], variant="thumb")
                images.render(p, OUT / "thumbs" / f"{p['slug']}.png", p["category_label"], variant="thumb")
            elif pic:
                images.render_custom(p, pic, OUT / "cards" / f"{p['slug']}.png", p["category_label"])
                images.render_custom(p, pic, OUT / "thumbs" / f"{p['slug']}.png", p["category_label"], variant="thumb")
            else:
                images.render(p, OUT / "cards" / f"{p['slug']}.png", p["category_label"])
                images.render(p, OUT / "thumbs" / f"{p['slug']}.png", p["category_label"], variant="thumb")
        except Exception as e:  # a broken image must never stop the site build
            log.warning("Card image failed for %s: %s", p["slug"], e)
        if now() - p["date"] <= featured_window:
            try:   # "Featured in LungDaily" version of the card, for the people/orgs we wrote about
                images.render_featured(OUT / "cards" / f"{p['slug']}.png", OUT / "cards" / "featured" / f"{p['slug']}.png")
            except Exception as e:
                log.warning("Featured card failed for %s: %s", p["slug"], e)
        related = [r for r in posts if r is not p and set(r["tags"]) & set(p["tags"])][:4]
        same_cat = [r for r in posts if r is not p and r["category"] == p["category"] and r not in related][:3]
        _write(OUT / "news" / p["slug"] / "index.html", env.get_template("article.html").render(
            **ctx, root="../../", post=p, related=related, more=same_cat,
            latest=[r for r in posts[:9] if r is not p][:8], title=f"{p['headline']} — {site['name']}", active=p["category"]))
    page_titles = {"submit-news": "Send us your news", "featured": "Featured in LungDaily",
                   "share-your-story": "Share your story",
                   "newsletter": "The Week in Respiratory Health — newsletter"}
    for page in ("about", "editorial-policy", "opt-out", "submit-news", "featured", "newsletter", "share-your-story"):
        _write(OUT / page / "index.html", env.get_template(f"{page}.html").render(
            **ctx, root="../", title=f"{page_titles.get(page, page.replace('-', ' ').title())} — {site['name']}"))

    images.render_badge(OUT / "badges" / "featured-in-lungdaily.png")
    shutil.copy(ROOT / "static" / "featured-badge.svg", OUT / "badges" / "featured-in-lungdaily.svg")

    day_slugs, day_list = [], []
    for day, sel in awareness_pages(posts):
        day_slugs.append(day["slug"])
        until = day.get("until")
        when = f"{day['date'].strftime('%A')} {day['date'].day} {day['date'].strftime('%B %Y')}"
        if until:
            when = (f"{day['date'].day} {day['date'].strftime('%B')} to {until.day} "
                    f"{until.strftime('%B %Y')}" + (f" in {day['city']}" if day.get("city") else ""))
        day["when_label"] = (f"{day['date'].day} {day['date'].strftime('%B %Y')}" if not until
                             else f"{day['date'].day}–{until.day} {until.strftime('%B %Y')}")
        upcoming = (until or day["date"]) >= now().date()
        intro = (f"{day['name']} {'runs' if until else 'is on'} {when}" if upcoming
                 else f"{day['name']} {'ran' if until else 'was on'} {when}")
        intro = (intro + (f", led by {day['organiser']}" if day.get("organiser") else "")
                 + f". Our latest coverage{' · ' + day['hashtag'] if day.get('hashtag') else ''}.")
        togo = (day["date"] - now().date()).days
        countdown = ("today" if day["date"] <= now().date() <= (until or day["date"])
                     else (f"in {togo} day{'s' if togo != 1 else ''}" if 0 < togo <= 60 else ""))
        heading = day["name"] if str(day['date'].year) in day["name"] else f"{day['name']} {day['date'].year}"
        page = f"{base}/days/{day['slug']}/"
        kit_text = (f"{heading} — {day['when_label']}" + (f": “{day['theme']}”" if day.get("theme") else "") + ".\n\n"
                    + (f"{day['facts'][0]['figure']} {day['facts'][0]['text']} ({day['facts'][0]['source']}).\n\n" if day.get("facts") else "")
                    + f"News, facts and expert voices in one place: {page}?utm_source=sharekit&utm_campaign={day['slug']}\n\n"
                    + " ".join(h for h in [day.get("hashtag"), "#LungHealth"] if h))
        kit_x = f"{heading}" + (f": “{day['theme']}”" if day.get("theme") else "") + " — news and facts via @" + site.get("x_handle", "LungDaily")
        if day.get("hashtag"):
            kit_x += f" {day['hashtag']}"
        orgs = coverage_orgs(sel)
        try:
            images.render_day(dict(day, name=heading), OUT / "cards" / "days" / f"{day['slug']}.png")
        except Exception as e:
            log.warning("Day card failed for %s: %s", day["slug"], e)
        _write(OUT / "days" / day["slug"] / "index.html", env.get_template("day.html").render(
            **ctx, root="../../", day=day, posts=sel[:60], title=f"{heading} — {site['name']}", heading=heading,
            intro=intro, when_label=day["when_label"], countdown=countdown, kit_text=kit_text, kit_x=kit_x,
            orgs=orgs, active="days"))
        day_list.append(day)
    day_list.sort(key=lambda d: (d["date"] < now().date() - dt.timedelta(days=7), d["date"]))
    _write(OUT / "days" / "index.html", env.get_template("days.html").render(
        **ctx, root="../", days=day_list, title=f"Awareness days & congresses — {site['name']}", active="days"))

    portal_slugs = build_portal(env, ctx, posts, site, base, {d["slug"]: d for d in day_list})
    if ctx["top10"]:
        try:
            eds = _t10.build_files(OUT / "top10")
            _write(OUT / "top10" / "index.html", env.get_template("top10.html").render(
                **ctx, root="../", editions=eds, active="top10",
                title=f"{t10cfg.get('title', 'Top 10')}: free monthly PDF — {site['name']}"))
            portal_slugs.append("top10/")
        except Exception as e:   # the lead magnet must never stop the site build
            log.warning("Top 10 page failed: %s", e)

    from .reports import build_reports
    reps = build_reports(posts)
    try:
        from . import tracker_data as _td
        _rows = _td.rows(posts, base)
        for r in reps:
            r["tracker"] = _td.month_rows(_rows, r["key"])
    except Exception as e:
        log.warning("Report tracker rows failed: %s", e)
    for r in reps:
        _write(OUT / "reports" / r["key"] / "index.html", env.get_template("report.html").render(
            **ctx, root="../../", r=r, title=f"{r['title']} — {site['name']}"))
    _write(OUT / "reports" / "index.html", env.get_template("reports.html").render(
        **ctx, root="../", reports=reps, title=f"Monthly reports — {site['name']}"))

    live = {p["slug"] for p in posts}
    for old, new in (load_yaml("optout.yaml").get("redirects") or {}).items():
        if new in live and old not in live:   # taken-down duplicates / renamed slugs -> the live article
            _write(OUT / "news" / old / "index.html", redirect_page(f"{base}/news/{new}/"))
        else:
            log.warning("Redirect %s -> %s skipped (target not live, or old slug still live)", old, new)

    _write(OUT / "rss.xml", rss(posts[:50], site, base))
    _write(OUT / "sitemap.xml", sitemap(posts, base, day_slugs, [r["key"] for r in reps], portal_slugs))
    _write(OUT / "news-sitemap.xml", news_sitemap(posts, site, base))
    _write(OUT / "robots.txt", f"User-agent: *\nAllow: /\n\nSitemap: {base}/sitemap.xml\nSitemap: {base}/news-sitemap.xml\n")
    _write(OUT / "site.webmanifest", json.dumps({
        "name": site["name"], "short_name": site["name"], "description": site.get("description", ""),
        "start_url": "/", "display": "browser", "theme_color": "#0B6E73", "background_color": "#ffffff",
        "icons": [{"src": f"/static/icons/icon-{s}.png", "sizes": f"{s}x{s}", "type": "image/png"} for s in (192, 512)]}, indent=1))
    log.info("Built site: %d articles -> %s", len(posts), OUT)
    return len(posts)


def build_portal(env, ctx, posts, site, base, days_by_slug) -> list[str]:
    """Topic hubs, voices, trackers, trials, today's top 5, search, caregivers, widget, corrections.
    Returns site paths (relative, with trailing slash) for the sitemap."""
    from . import trials
    name = site["name"]
    paths = []

    def page(path: str, tpl: str, title: str, depth: int, **kw):
        _write(OUT / path / "index.html", env.get_template(tpl).render(
            **ctx, root="../" * depth, title=f"{title} — {name}", **kw))
        paths.append(f"{path}/")

    trial_data = {}
    try:
        trial_data = trials.refresh()
    except Exception as e:
        log.warning("Trials refresh failed: %s", e)
    groups = [g for g in trial_data.get("groups") or [] if g.get("rows")]
    trials_by_hub = {g["slug"]: g["rows"] for g in groups}

    hub_list = portal.hub_pages(posts, days_by_slug)
    for h in hub_list:
        h["trials"] = trials_by_hub.get(h["slug"], [])
        page(f"topics/{h['slug']}", "topic.html", h["name"], 2, hub=h, active="topics")
        _write(OUT / "topics" / h["slug"] / "rss.xml", rss(h["posts"][:30], dict(site, name=f"{name} — {h['name']}"), base))
    page("topics", "topics.html", "Topics", 1, hubs=hub_list, active="topics")

    voices = portal.voice_pages(posts)
    for v in voices:
        page(f"directory/{v['slug']}", "voice.html", f"{v['name']} in {name}", 2, v=v, active="directory")
    page("directory", "voices.html", "Directory", 1, voices=voices, active="directory")

    appr = portal.approvals_rows(posts)
    page("trackers/approvals", "approvals.html", "Approvals & pipeline tracker", 2, rows=appr, active="trackers",
         regulators=sorted({r["regulator"] for r in appr if r["regulator"] != "—"}),
         stages=[s for s, _ in portal.STAGES if any(r["stage"] == s for r in appr)] + ["Update"],
         topics=[h["name"] for h in hub_list if any(h["name"] in r["topics"] for r in appr)])
    gl = [{"post": p, "topics": [h["name"] for h in hub_list if p in h["posts"]][:2]} for p in posts if portal.is_guideline(p)]
    page("trackers/guidelines", "guidelines.html", "Guidelines & statements tracker", 2, rows=gl, active="trackers",
         topics=[h["name"] for h in hub_list if any(h["name"] in r["topics"] for r in gl)])
    from . import tracker_data
    trows = tracker_data.rows(posts, base)
    pol = [r for r in trows if r["kind"] in ("policy", "air")]
    page("trackers/policy", "policy.html", "Policy & air-quality tracker", 2, rows=pol, active="trackers",
         kinds=[tracker_data.KIND_LABELS[k] for k in ("policy", "air") if any(r["kind"] == k for r in pol)],
         countries=sorted({r["country"] for r in pol if r["country"]}),
         outcomes=[o for o in tracker_data.OUTCOMES["policy"] if any(r["outcome"] == o for r in pol)])
    tcfg = settings().get("tracker") or {}
    _write(OUT / "data" / "lungdaily-tracker.csv", tracker_data.to_csv(trows))
    _write(OUT / "data" / "lungdaily-tracker.json", tracker_data.to_json(trows, site, base))
    dataset_ld = json.dumps({
        "@context": "https://schema.org", "@type": "Dataset",
        "name": f"{name} respiratory policy & regulatory tracker",
        "description": "Regulatory decisions, trial readouts, health policies and air-quality policies in respiratory "
                       "health reported by LungDaily, one row per fact-checked article.",
        "url": f"{base}/data/", "license": tcfg.get("license_url") or None, "isAccessibleForFree": True,
        "creator": {"@type": "Organization", "name": name, "url": f"{base}/"},
        "dateModified": trows[0]["published"] if trows else None,
        "keywords": ["COPD", "asthma", "lung cancer", "air pollution", "tobacco control", "drug approvals", "health policy"],
        "distribution": [{"@type": "DataDownload", "encodingFormat": "text/csv", "contentUrl": f"{base}/data/lungdaily-tracker.csv"},
                         {"@type": "DataDownload", "encodingFormat": "application/json", "contentUrl": f"{base}/data/lungdaily-tracker.json"}],
    }, ensure_ascii=False).replace("</", "<\\/")
    page("data", "data.html", "Open data", 1, rows=trows, total=len(trows), active="trackers", dataset_ld=dataset_ld,
         license_name=tcfg.get("license_name", ""), license_url=tcfg.get("license_url", ""),
         counts=[{"label": tracker_data.KIND_LABELS[k], "n": sum(r["kind"] == k for r in trows)} for k in tracker_data.KIND_LABELS])
    page("trials", "trials.html", "Recruiting trials", 1, groups=groups, active="trackers",
         fetched=parse_date(trial_data["fetched_at"]) if trial_data.get("fetched_at") else None)
    from . import opportunities
    try:
        opp_groups = opportunities.public_groups()
    except Exception as e:
        log.warning("Opportunities page failed: %s", e)
        opp_groups = []
    page("opportunities", "opportunities.html", "Opportunities in respiratory health", 1, groups=opp_groups,
         active="trackers", n=sum(len(g["rows"]) for g in opp_groups),
         reviewed=bool(opportunities.config().get("require_approval", True)))
    page("trackers", "trackers.html", "Trackers", 1, active="trackers", n_approvals=len(appr), n_guidelines=len(gl),
         n_policy=len(pol), n_data=len(trows), n_opps=sum(len(g["rows"]) for g in opp_groups),
         n_trials=sum(len(g["rows"]) for g in groups))

    top, hours = portal.top_today(posts)
    page("today", "today.html", "Today's top 5", 1, posts=top, hours=hours, active="today")

    _write(OUT / "search.json", json.dumps(portal.search_index(posts, hub_list), ensure_ascii=False, separators=(",", ":")))
    page("search", "search.html", "Search", 1, n=len(posts), active="search")
    paths.remove("search/")   # noindex page

    cg = portal.caregivers()
    if cg.get("sections"):
        page("caregivers", "caregivers.html", "For caregivers", 1, cg=cg, news=portal.caregiver_posts(posts, cg),
             checked="27 November 2026", active="caregivers")

    lw = portal.living_with()
    if lw.get("communities"):
        page("living-with", "living-with.html", "Living with a lung condition", 1, lw=lw,
             news=portal.plain_posts(posts, int(lw.get("news_limit", 12))), stories=portal.stories(posts),
             checked="29 November 2026", active="living-with")

    page("corrections", "corrections.html", "Corrections", 1,
         items=load_yaml("corrections.yaml").get("corrections") or [])
    page("widget", "widget.html", "Headlines widget", 1, hubs=hub_list)
    feeds = [("latest", "Latest", posts)] + [(h["slug"], h["name"], h["posts"]) for h in hub_list]
    for slug, label, sel in feeds:
        _write(OUT / "embed" / slug / "index.html", env.get_template("embed.html").render(
            **ctx, posts=sel[:6], label=label, slug=slug))
    return paths


def redirect_page(url: str) -> str:
    """GitHub Pages can't send 301s; an instant meta refresh + canonical is treated by Google as a permanent redirect."""
    u = html.escape(url)
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Moved</title>'
            f'<link rel="canonical" href="{u}">'
            f'<meta http-equiv="refresh" content="0; url={u}"></head>'
            f'<body><p>This article has moved: <a href="{u}">{u}</a></p></body></html>\n')


def front_page(posts: list[dict]) -> dict:
    """Split the newest posts into a newspaper-style front page.

    lead = newest article; secondary = next 3; latest = headline list; sections = up to
    4 per category that are not already shown above, in CATEGORY_LABELS order.
    """
    lead, secondary = (posts[:1] or [None])[0], posts[1:4]
    shown = {p["slug"] for p in posts[:4]}
    latest = posts[4:12]
    sections = []
    for cat, label in CATEGORY_LABELS.items():
        sel = [p for p in posts if p["category"] == cat and p["slug"] not in shown][:4]
        if sel:
            sections.append({"key": cat, "label": label, "posts": sel})
            shown.update(p["slug"] for p in sel)
    return {"lead": lead, "secondary": secondary, "latest": latest, "sections": sections}


def rss(posts, site, base) -> str:
    items = "".join(
        f"<item><title>{escape(p['headline'])}</title><link>{base}/news/{p['slug']}/</link>"
        f"<guid isPermaLink=\"true\">{base}/news/{p['slug']}/</guid>"
        f"<pubDate>{p['date'].strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>"
        f"<category>{escape(p['category_label'])}</category>"
        f"<description>{escape(p['dek'])}</description></item>"
        for p in posts)
    return ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
            f"<title>{escape(site['name'])}</title><link>{base}/</link>"
            f"<description>{escape(site.get('description') or site['tagline'])}</description><language>en</language>{items}</channel></rss>")


def coverage_orgs(sel: list[dict], limit: int = 16) -> list[str]:
    """Tracked voices (voices.yaml) whose posts/news are in the coverage; never the site's own people
    (settings follow.exclude)."""
    from .featured import source_voice
    skip = {h.lower() for h in (settings().get("follow") or {}).get("exclude") or []}
    out = []
    for p in sel:
        v = source_voice(p)
        if not v or (v.get("x") or "").lower() in skip:
            continue
        if v["name"] not in out:
            out.append(v["name"])
    return out[:limit]


def awareness_pages(posts: list[dict]) -> list[tuple[dict, list[dict]]]:
    """(day, matching posts) for each awareness day / congress: the occurrence that is current or
    next (within a year), else the most recent one that has coverage. One page per slug.

    Coverage = articles about the day published from 14 days before to 7 days after it."""
    import datetime as dt
    today = now().date()
    best: dict = {}
    for year in (today.year - 1, today.year, today.year + 1):
        for day in awareness.all_days(year):
            end = day.get("until") or day["date"]
            lo, hi = day["date"] - dt.timedelta(days=14), end + dt.timedelta(days=7)
            sel = [p for p in posts if lo <= p["date"].date() <= hi and awareness.matches(day, awareness.item_text(p))]
            current = end >= today - dt.timedelta(days=7) and day["date"] <= today + dt.timedelta(days=366)
            if not (current or sel):
                continue
            rank = (0, day["date"]) if current else (1, -day["date"].toordinal())   # nearest upcoming first
            if day["slug"] not in best or rank < best[day["slug"]][0]:
                best[day["slug"]] = (rank, day, sel)
    return [(d, sel) for _, d, sel in sorted(best.values(), key=lambda t: t[0])]


def sitemap(posts, base, day_slugs=(), report_keys=(), extra=()) -> str:
    pages = [(f"{base}/", None)] + [(f"{base}/{c}/", None) for c in CATEGORY_LABELS]
    pages += [(f"{base}/{u}", None) for u in extra]
    pages += [(f"{base}/days/{s}/", None) for s in day_slugs]
    pages += [(f"{base}/days/", None), (f"{base}/reports/", None)] + [(f"{base}/reports/{k}/", None) for k in report_keys]
    pages += [(f"{base}/{pg}/", None) for pg in ("about", "editorial-policy", "opt-out", "submit-news", "newsletter", "featured", "share-your-story")]
    pages += [(f"{base}/news/{p['slug']}/", p["date"]) for p in posts]
    if posts:
        pages[0] = (pages[0][0], posts[0]["date"])
    body = "".join(f"<url><loc>{u}</loc>" + (f"<lastmod>{iso(d)}</lastmod>" if d else "") + "</url>" for u, d in pages)
    return f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>'


def news_sitemap(posts, site, base) -> str:
    import datetime as dt
    cutoff = now() - dt.timedelta(days=2)
    body = "".join(
        f"<url><loc>{base}/news/{p['slug']}/</loc><news:news><news:publication><news:name>{escape(site['name'])}"
        f"</news:name><news:language>en</news:language></news:publication>"
        f"<news:publication_date>{iso(p['date'])}</news:publication_date><news:title>{escape(p['headline'])}"
        f"</news:title></news:news></url>"
        for p in posts if p["date"] >= cutoff)
    return ('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
            f'xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">{body}</urlset>')
