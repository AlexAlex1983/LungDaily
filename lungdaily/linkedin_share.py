"""Share new articles on the LungDaily LinkedIn page. Runs AFTER the site is deployed
(python -m lungdaily.run linkedin), so the share-card image is already online.

Route 1 (in use): Make.com. Secret MAKE_LINKEDIN_WEBHOOK = URL of a Make "Custom webhook".
The Make scenario downloads image_url and creates a Company Image Post with `text`.
Make holds LinkedIn's page-posting approval, so no LinkedIn developer app review is needed.

Route 2 (only if LinkedIn ever approves our own app): Posts API, organisation as author.

Needs a LinkedIn app with the Community Management API product and a token with the
`w_organization_social` scope, issued by a page admin. Secrets:

* LINKEDIN_ORG_ID          numeric id of the LungDaily company page (or amplify.linkedin_org_id in settings.yaml)
* LINKEDIN_ACCESS_TOKEN    access token (lasts 60 days), OR, preferred, all three of:
* LINKEDIN_REFRESH_TOKEN, LINKEDIN_CLIENT_ID, LINKEDIN_CLIENT_SECRET
  -> a fresh access token is fetched on every run (refresh tokens last a year).

Each post: headline, short summary, source credit, hashtags, and a link card with the
share image (uploaded from site/cards/<slug>.png).

If the article's source is itself a LinkedIn post (and amplify.linkedin_reshare_source is on),
the page reposts the original instead, with our text and article link on top. LinkedIn then
shows the original author, their photo and their own visual. If the repost is refused, it falls
back to the normal link post.
"""
from __future__ import annotations

import os
import re

import requests

from .util import ROOT, log

API = "https://api.linkedin.com/rest"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
_cached_token: str | None = None


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def org_id() -> str:
    """LungDaily page id: LINKEDIN_ORG_ID secret, else amplify.linkedin_org_id in settings.yaml."""
    if _env("LINKEDIN_ORG_ID"):
        return _env("LINKEDIN_ORG_ID")
    from .util import settings
    return str((settings().get("amplify") or {}).get("linkedin_org_id") or "").strip()


def configured() -> bool:
    has_token = _env("LINKEDIN_ACCESS_TOKEN") or all(
        _env(k) for k in ("LINKEDIN_REFRESH_TOKEN", "LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_SECRET"))
    return bool(org_id() and has_token)


def access_token() -> str | None:
    global _cached_token
    if _cached_token:
        return _cached_token
    if _env("LINKEDIN_REFRESH_TOKEN") and _env("LINKEDIN_CLIENT_ID") and _env("LINKEDIN_CLIENT_SECRET"):
        r = requests.post(TOKEN_URL, data={
            "grant_type": "refresh_token",
            "refresh_token": _env("LINKEDIN_REFRESH_TOKEN"),
            "client_id": _env("LINKEDIN_CLIENT_ID"),
            "client_secret": _env("LINKEDIN_CLIENT_SECRET"),
        }, timeout=30)
        if r.ok and r.json().get("access_token"):
            _cached_token = r.json()["access_token"]
            return _cached_token
        log.warning("LinkedIn: token refresh failed: %s %s", r.status_code, " ".join(r.text.split())[:300])
    _cached_token = _env("LINKEDIN_ACCESS_TOKEN") or None
    return _cached_token


def _headers(token: str, version: str) -> dict:
    return {"Authorization": f"Bearer {token}", "LinkedIn-Version": version,
            "X-Restli-Protocol-Version": "2.0.0", "Content-Type": "application/json"}


# LinkedIn "little text" format: these characters must be escaped in commentary.
_RESERVED = re.compile(r"([\\|{}@\[\]()<>#*_~])")


def escape(text: str) -> str:
    return _RESERVED.sub(r"\\\1", text)


def hashtag(tag: str) -> str:
    word = re.sub(r"[^0-9A-Za-z]", "", tag.lstrip("#"))
    return f"{{hashtag|\\#|{word}}}" if word else ""


def commentary(rec: dict, hashtags: list[str]) -> str:
    """Plain, professional post text for LinkedIn (no @mentions; those need member/org URNs)."""
    parts = [escape(rec["headline"])]
    if rec.get("dek"):
        parts.append(escape(rec["dek"]))
    author = (rec.get("source") or {}).get("author_name")
    if author:
        parts.append(escape(f"Source: {author}"))
    tags = " ".join(h for h in (hashtag(t) for t in hashtags) if h)
    if tags:
        parts.append(tags)
    text = "\n\n".join(parts)
    return text[:2900]


def upload_image(path, owner: str, token: str, version: str) -> str | None:
    if not path.exists():
        return None
    r = requests.post(f"{API}/images?action=initializeUpload", headers=_headers(token, version),
                      json={"initializeUploadRequest": {"owner": owner}}, timeout=30)
    if not r.ok:
        log.warning("LinkedIn: image init failed: %s %s", r.status_code, " ".join(r.text.split())[:300])
        return None
    val = r.json().get("value", {})
    up = requests.put(val["uploadUrl"], data=path.read_bytes(),
                      headers={"Authorization": f"Bearer {token}"}, timeout=60)
    if not up.ok:
        log.warning("LinkedIn: image upload failed: %s", up.status_code)
        return None
    return val.get("image")


def reshare_parent(rec: dict) -> str | None:
    """URN of the source LinkedIn post, if it can be reposted (share or ugcPost URNs only)."""
    src = rec.get("source") or {}
    if src.get("source") != "linkedin":
        return None
    urn = ((src.get("extra") or {}).get("urn") or "").strip()
    return urn if urn.startswith(("urn:li:share:", "urn:li:ugcPost:")) else None


def post(rec: dict, url: str, cfg: dict, hashtags: list[str]) -> str | None:
    """Publish one article. Returns the post URN, or None on failure / not configured."""
    if not configured():
        log.info("LinkedIn posting: credentials missing, skipping")
        return None
    token = access_token()
    if not token:
        return None
    version = str(cfg.get("linkedin_api_version") or "202610")
    owner = f"urn:li:organization:{org_id()}"
    article = {"source": url, "title": rec["headline"][:200], "description": (rec.get("dek") or "")[:250]}
    image = upload_image(ROOT / "site" / "cards" / f"{rec['slug']}.png", owner, token, version)
    if image:
        article["thumbnail"] = image
    body = {
        "author": owner,
        "commentary": commentary(rec, hashtags),
        "visibility": "PUBLIC",
        "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [], "thirdPartyDistributionChannels": []},
        "content": {"article": article},
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    parent = reshare_parent(rec) if cfg.get("linkedin_reshare_source", True) else None
    if parent:
        reshare = {k: v for k, v in body.items() if k != "content"}
        reshare["commentary"] = (body["commentary"] + "\n\n" + f"Read on LungDaily: {url}")[:2990]
        reshare["reshareContext"] = {"parent": parent}
        r = requests.post(f"{API}/posts", headers=_headers(token, version), json=reshare, timeout=30)
        if r.ok:
            return r.headers.get("x-restli-id") or r.headers.get("x-linkedin-id") or "reposted"
        log.warning("LinkedIn repost of %s refused (%s %s) — posting a link instead",
                    parent, r.status_code, " ".join(r.text.split())[:200])
    r = requests.post(f"{API}/posts", headers=_headers(token, version), json=body, timeout=30)
    if r.status_code >= 400:
        hint = {401: " — token expired or invalid: refresh LINKEDIN_* secrets",
                403: " — the app needs Community Management API and the token needs w_organization_social, "
                     "issued by an admin of the LungDaily page",
                426: " — LinkedIn-Version too old: update amplify.linkedin_api_version in settings.yaml"}.get(r.status_code, "")
        log.warning("LinkedIn posting failed: %s %s%s", r.status_code, " ".join(r.text.split())[:400], hint)
        return None
    return r.headers.get("x-restli-id") or r.headers.get("x-linkedin-id") or "posted"


# --- Make.com route + post-deploy runner ------------------------------------------------

def make_webhook() -> str:
    return _env("MAKE_LINKEDIN_WEBHOOK")


def picture_credit(rec: dict) -> str:
    """Publisher named on the post when the card is the publisher's own picture (source_pics)."""
    from .images import custom_image
    from .source_pics import picture
    slug = rec.get("slug") or ""
    if not slug or custom_image(slug):   # an editor picture wins over the publisher's picture
        return ""
    sp = picture(slug)
    return (sp or {}).get("credit") or ""


def plain_text(rec: dict, url: str, hashtags: list[str]) -> str:
    parts = [rec["headline"]]
    if rec.get("dek"):
        parts.append(rec["dek"])
    author = (rec.get("source") or {}).get("author_name")
    if author:
        parts.append(f"Source: {author}")
    parts.append(f"Read more: {url}")
    from .util import signup_line
    if signup_line("linkedin"):
        parts.append(signup_line("linkedin"))
    tags = " ".join("#" + re.sub(r"[^0-9A-Za-z]", "", t.lstrip("#")) for t in hashtags if t)
    if tags.strip("# "):
        parts.append(tags)
    return "\n\n".join(parts)[:2900]


def linkedin_mentions(rec: dict, limit: int = 3) -> list[tuple[str, str, bool]]:
    """Pages and people to tag on LinkedIn: the source author, then voices named in the article.
    Organisations need voices.yaml linkedin_id; people need linkedin_person_urn (the member id from
    LinkedIn's vanity-URL lookup, urn:li:person:...) and linkedin_name EXACTLY as on their profile
    (LinkedIn shows a mismatched name as plain text). People learned from the editor's own
    page-post tags (data/linkedin_people.json, see learn_tags) count too. People are tagged only when
    settings.yaml amplify.linkedin_tag_people is true. Returns [(name, urn, is_source)]."""
    from .util import load_yaml, settings
    people_on = bool((settings().get("amplify") or {}).get("linkedin_tag_people"))
    voices = [v for v in load_yaml("voices.yaml").get("voices", []) + (learned_voices() if people_on else [])
              if v.get("linkedin_id") or (people_on and v.get("linkedin_person_urn"))]
    opt = load_yaml("optout.yaml")
    blocked = {u.lower().rstrip("/") for u in opt.get("linkedin_urls") or []} | {n.lower() for n in opt.get("names") or []}
    src = rec.get("source") or {}
    out: list[tuple[str, str, bool]] = []

    def add(v, is_source=False):
        urn = (f"urn:li:organization:{str(v['linkedin_id']).strip()}" if v.get("linkedin_id")
               else str(v["linkedin_person_urn"]).strip())
        if (v.get("linkedin") or "").lower().rstrip("/") in blocked or v.get("name", "").lower() in blocked:
            return
        if urn not in {m[1] for m in out}:
            out.append((v.get("linkedin_name") or v["name"], urn, is_source))

    def names(v):
        return [n for n in [v.get("name", ""), v.get("linkedin_name", "")] + list(v.get("aliases") or []) if n]

    handle = (src.get("author_handle") or "").lower()
    author = (src.get("author_name") or "").lower()
    a_url = (src.get("author_url") or "").lower().rstrip("/")
    for v in voices:
        if ((handle and handle == (v.get("x") or "").lower()) or (author and author in [n.lower() for n in names(v)])
                or (a_url and a_url == (v.get("linkedin") or "").lower().rstrip("/"))):
            add(v, is_source=True)
    text = " ".join([rec.get("headline", ""), rec.get("body", ""), " ".join(rec.get("people") or [])])
    # People first (authors in paper order: first, last, then the rest), then organisations.
    # A person at a different institution from the paper's author of that name is a namesake: no tag.
    from .author_tags import match_saved, paper_authors, same_name
    authors = paper_authors(rec)
    order = authors[:1] + (authors[-1:] if len(authors) > 1 else []) + authors[1:-1]
    persons = [v for v in voices if not v.get("linkedin_id")]
    ranked = [(1, 0, v) for v in voices if v.get("linkedin_id")
              and any(re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text) for n in names(v))]
    for i, a in enumerate(order):
        v = match_saved(a["name"], a.get("affil", ""), persons)
        if v:
            ranked.append((0, i, v))
    for v in persons:       # named in the text, and not one of the authors handled above
        if any(same_name(a["name"], n) for a in order for n in names(v)):
            continue
        if any(o is not v and o.get("linkedin_person_urn") != v.get("linkedin_person_urn") and same_name(o["name"], v["name"]) for o in persons):
            continue        # two saved people with this name: not sure which one
        if (any(re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text) for n in names(v))
                or any(same_name(p, n) for p in rec.get("people") or [] for n in names(v))):
            ranked.append((0, 99, v))
    orgs = 0
    for is_org, _, v in sorted(ranked, key=lambda r: r[:2]):
        orgs += is_org
        if not is_org or orgs <= 3:     # every author, but at most 3 organisations
            add(v)
    return out[:limit]


def little_text(rec: dict, url: str, hashtags: list[str], mentions: list[tuple[str, str, bool]]) -> str:
    """Post text in LinkedIn's little-text format: escaped text, clickable organisation tags
    and clickable hashtags."""
    parts = [escape(rec["headline"])]
    if rec.get("dek"):
        parts.append(escape(rec["dek"]))
    src = rec.get("source") or {}
    author = src.get("author_name")
    tag = lambda m: f"@[{escape(m[0])}]({escape(m[1])})"   # LinkedIn escapes reserved chars (e.g. _) in URNs too
    src_mention = next((m for m in mentions if m[2]), None)
    if author:
        parts.append("Source: " + (tag(src_mention) if src_mention else escape(author)))
    others = [m for m in mentions if not m[2]]
    if others:
        parts.append("Featuring: " + " ".join(tag(m) for m in others))
    parts.append(escape("Read more: ") + url)
    from .util import signup_line
    su = signup_line("linkedin")
    if su:
        head, link = su.split("https://", 1)
        parts.append(escape(head) + "https://" + link)
    hs = " ".join(h for h in (hashtag(t) for t in hashtags) if h)
    if hs:
        parts.append(hs)
    return "\n\n".join(parts)[:2900]


def image_ready(image_url: str, tries: int = 3, wait: int = 20) -> bool:
    """True when the card image is live on the site. Make stops the whole scenario if it cannot
    download the image (GitHub Pages can lag a minute or two after deploy), so check first."""
    import time
    for i in range(tries):
        try:
            r = requests.get(image_url, timeout=20, stream=True)
            ok = r.status_code == 200 and r.headers.get("Content-Type", "").startswith("image/")
            r.close()
            if ok:
                return True
            log.info("LinkedIn: card image not live yet (%s), try %d of %d", r.status_code, i + 1, tries)
        except requests.RequestException as e:
            log.info("LinkedIn: card image check failed (%s), try %d of %d", e, i + 1, tries)
        if i + 1 < tries:
            time.sleep(wait)
    return False


def post_via_make(rec: dict, url: str, image_url: str, hashtags: list[str], max_mentions: int = 3) -> str | None:
    text = plain_text(rec, url, hashtags)
    mentions = linkedin_mentions(rec, max_mentions)
    payload = {
        "slug": rec["slug"], "url": url, "title": rec["headline"], "summary": rec.get("dek", ""),
        "text": text, "text_escaped": little_text(rec, url, hashtags, mentions),
        "image_url": image_url, "category": rec.get("category_label") or rec.get("category"),
    }
    r = requests.post(make_webhook(), json=payload, timeout=60)
    if r.status_code >= 400:
        log.warning("LinkedIn via Make failed: %s %s", r.status_code, " ".join(r.text.split())[:300])
        return None
    log.info("LinkedIn via Make: %d person tag(s)", sum(":person:" in m[1] for m in mentions))
    return "make"


def run_pending() -> int:
    """Post recently published articles that are not yet on LinkedIn. Returns number posted."""
    import datetime as dt
    from .amplify import HASHTAGS
    from .util import POSTS, now, parse_date, read_json, settings, write_json
    cfg = settings()
    acfg, base = cfg["amplify"], cfg["site"]["base_url"].rstrip("/")
    if not acfg.get("linkedin_post"):
        return 0
    use_make, use_api = bool(make_webhook()), configured()
    if not (use_make or use_api):
        log.info("LinkedIn: no MAKE_LINKEDIN_WEBHOOK or LinkedIn API credentials, skipping")
        return 0
    window = now() - dt.timedelta(hours=int(acfg.get("linkedin_window_hours", 36)))
    recs = []
    for p in POSTS.glob("*.json"):
        rec = read_json(p, {})
        if rec.get("status") == "published":
            recs.append((p, rec))
    # The cap counts posts since local midnight (same day as the slots), not a rolling 24 h:
    # with a rolling window, late-evening posts used up the next day's whole allowance.
    from zoneinfo import ZoneInfo
    _tz = ZoneInfo(cfg.get("publishing", {}).get("timezone", "Europe/Berlin"))
    day_ago = now().astimezone(_tz).replace(hour=0, minute=0, second=0, microsecond=0)
    done_24h = sum(1 for _, r in recs if (parse_date((r.get("shared") or {}).get("linkedin_at")) or window) >= day_ago)
    cap = int(acfg.get("linkedin_max_per_day", 8))
    todo = [(p, r) for p, r in recs
            if "linkedin" not in (r.get("shared") or {}) and r.get("linkedin_attempts", 0) < 4
            and (parse_date(r.get("published_at")) or window) > window]
    from .util import focus_keys, is_focus
    fk = focus_keys()
    def priority(pr):
        """LinkedIn first: focus voices, then people stories, then articles that tag an organisation
        (it gets notified and can repost), then the rest; best score first within each group."""
        r = pr[1]
        tagged = bool(linkedin_mentions(r, 1))
        person = r.get("category") == "people" or (r.get("source") or {}).get("source") == "linkedin"
        return (not is_focus(r.get("source") or {}, fk), not person, not tagged,
                -float(r.get("score") or 0), r.get("published_at", ""))
    todo.sort(key=priority)
    posted = 0
    stamp = now().strftime("%Y%m%d%H%M")
    # Fixed LinkedIn times (amplify.linkedin_slots, local time): one post per due slot, with catch-up
    # if a run was missed, but never more than one per run, so posts are spread over the day.
    li_slots = sorted(str(t) for t in (acfg.get("linkedin_slots") or []))
    slot_state, slot_room = {}, None
    if li_slots:
        from zoneinfo import ZoneInfo
        from .util import DATA, read_json as _rj
        local = now().astimezone(ZoneInfo(cfg.get("publishing", {}).get("timezone", "Europe/Berlin")))
        today, hhmm = local.date().isoformat(), local.strftime("%H:%M")
        slot_state = _rj(DATA / "linkedin_slots.json", {})
        used = slot_state.get("count", 0) if slot_state.get("date") == today else 0
        due = sum(1 for t in li_slots if t <= hhmm)
        slot_room = min(1, max(0, due - used))
        if not slot_room:
            log.info("LinkedIn: no slot due at %s (%d of %d used today)", hhmm, used, due)
            return 0
        slot_state = {"date": today, "count": used}
    for p, rec in todo:
        if slot_room is not None and posted >= slot_room:
            break
        if done_24h + posted >= cap:
            log.info("LinkedIn: daily cap of %d reached, rest wait for the next run", cap)
            break
        url = f"{base}/news/{rec['slug']}/"
        from .awareness import hashtags_for
        tags = [h[1:] for h in hashtags_for(rec)[:1]]
        tags = (tags + [HASHTAGS[t][1:] for t in rec.get("tags") or [] if t in HASHTAGS])[: int(acfg.get("linkedin_hashtags", 3))]
        if use_make:
            image_url = f"{base}/cards/{rec['slug']}.png?v={stamp}"
            if not image_ready(image_url, int(acfg.get("linkedin_image_tries", 3)),
                               int(acfg.get("linkedin_image_wait", 20))):
                # not sent, not counted as a failed attempt: the same post goes out at the next run
                log.warning("LinkedIn: card image for %s is not live yet, waiting for the next run", rec["slug"])
                break
            from . import author_tags
            most = int(acfg.get("linkedin_max_mentions", 3))
            res = author_tags.post_new_people(rec, url, image_url, tags, most)   # None = the usual way, Make
            if res == "wait":       # may already be on the page: do not post again, look at the next run
                write_json(p, rec)
                continue
            res = res or post_via_make(rec, url, image_url, tags, most)
        else:
            res = post(rec, url, acfg, tags)
        shared = rec.setdefault("shared", {})
        if res:
            shared["linkedin"] = res
            shared["linkedin_at"] = now().isoformat(timespec="seconds")
            posted += 1
            log.info("LinkedIn: shared %s", rec["slug"])
            if slot_room is not None:
                from .util import DATA, write_json as _wj
                slot_state["count"] = slot_state.get("count", 0) + 1
                _wj(DATA / "linkedin_slots.json", slot_state)
        else:
            rec["linkedin_attempts"] = rec.get("linkedin_attempts", 0) + 1
        write_json(p, rec)
    return posted


def send_test() -> bool:
    """Send the newest article to the Make webhook (so Make learns the data structure). Marks nothing."""
    from .amplify import HASHTAGS
    from .util import POSTS, now, read_json, settings
    if not make_webhook():
        log.warning("LinkedIn test: MAKE_LINKEDIN_WEBHOOK secret is not set")
        return False
    cfg = settings()
    base = cfg["site"]["base_url"].rstrip("/")
    recs = [read_json(p, {}) for p in POSTS.glob("*.json")]
    recs = sorted((r for r in recs if r.get("status") == "published"), key=lambda r: r.get("published_at", ""))
    if not recs:
        return False
    rec = recs[-1]
    tags = [HASHTAGS[t][1:] for t in rec.get("tags") or [] if t in HASHTAGS][:3]
    ok = post_via_make(rec, f"{base}/news/{rec['slug']}/",
                       f"{base}/cards/{rec['slug']}.png?v={now().strftime('%Y%m%d%H%M')}", tags)
    log.info("LinkedIn test sent to Make: %s (%s)", bool(ok), rec["slug"])
    return bool(ok)


# --- Editor-approved round-up post (manual "LinkedIn post" workflow) ----------------------------

ROUNDUPS = ROOT / "content" / "linkedin"
_PAGE_TAG = re.compile(r"@\[([^\]]+)\]")


def roundup_texts(raw: str) -> tuple[str, str]:
    """(plain text, LinkedIn little text) of a round-up file. @[Name] becomes a real page tag when
    voices.yaml or linkedin_orgs.yaml has the page id for that name, and a person tag when exactly one
    learned person (data/linkedin_people.json) has that LinkedIn name; otherwise just the name."""
    from .util import load_yaml
    opt = load_yaml("optout.yaml")
    blocked = {n.lower() for n in opt.get("names") or []}
    people: dict[str, set[str]] = {}
    for v in learned_voices():
        people.setdefault(v["linkedin_name"], set()).add(v["linkedin_person_urn"])
    urns = {n: next(iter(u)) for n, u in people.items() if len(u) == 1}
    urns.update({n: f"urn:li:organization:{i}" for n, i in (load_yaml("linkedin_orgs.yaml") or {}).items()})
    urns.update({v["name"]: f"urn:li:organization:{v['linkedin_id']}"
                 for v in load_yaml("voices.yaml").get("voices", []) if v.get("linkedin_id")})
    urns = {n: u for n, u in urns.items() if n.lower() not in blocked and match_name(n).lower() not in blocked}
    little, pos = "", 0
    for m in _PAGE_TAG.finditer(raw):
        name = m.group(1)
        little += escape(raw[pos:m.start()])
        little += f"@[{escape(name)}]({escape(urns[name])})" if name in urns else escape(name)
        pos = m.end()
    return _PAGE_TAG.sub(r"\1", raw).strip(), (little + escape(raw[pos:])).strip()


def post_roundup(name: str) -> bool:
    """Send content/linkedin/<name>.txt + .png to the page once (data/linkedin_roundups.json)."""
    import time
    from .util import DATA, now, read_json, write_json
    if not re.fullmatch(r"[0-9a-z-]+", name):
        log.warning("LinkedIn round-up: bad name")
        return False
    state_path = DATA / "linkedin_roundups.json"
    state = read_json(state_path, {})
    if name in state:
        log.warning("LinkedIn round-up %s was already sent at %s", name, state[name])
        return False
    if not make_webhook():
        log.warning("LinkedIn round-up: MAKE_LINKEDIN_WEBHOOK secret is not set")
        return False
    text, little = roundup_texts((ROUNDUPS / f"{name}.txt").read_text(encoding="utf-8"))
    if len(text) > 3000:
        log.warning("LinkedIn round-up: %d characters, LinkedIn allows 3000", len(text))
        return False
    image_url = f"https://raw.githubusercontent.com/AlexAlex1983/LungDaily/main/content/linkedin/{name}.png"
    if not image_ready(image_url):
        log.warning("LinkedIn round-up: image is not online")
        return False
    # saved before sending: after a timeout we cannot know whether Make posted, and must not post twice
    write_json(state_path, {**state, name: now().isoformat(timespec="seconds")})
    title = text.splitlines()[0]
    r = requests.post(make_webhook(), json={
        "slug": name, "url": "https://lungdaily.org/", "title": title, "summary": "",
        "text": text, "text_escaped": little, "image_url": image_url, "category": "Round-up"}, timeout=60)
    if r.status_code >= 400:
        write_json(state_path, state)
        log.warning("LinkedIn round-up: Make refused it (%s)", r.status_code)
        return False
    log.info("LinkedIn round-up accepted by Make: %s", name)
    if _env("MAKE_LINKEDIN_READ_WEBHOOK"):      # is it really on the page?
        time.sleep(60)
        try:
            seen = requests.post(_env("MAKE_LINKEDIN_READ_WEBHOOK"), json={
                "org_urn": f"urn:li:organization:{org_id()}", "posts": 5}, timeout=120).text
            # a phrase from the first bullet, so an older round-up with the same title does not count
            probe = next((ln for ln in text.splitlines() if ln.startswith("🔹")), title)[2:40]
            log.info("LinkedIn round-up found on the page: %s", probe in seen)
        except requests.RequestException:
            log.warning("LinkedIn round-up: could not read the page back")
    return True


# --- Learning people's LinkedIn ids from the editor's own "Featured: @name" tags -----------------
# LinkedIn only turns "@Name" into a real tag when the post carries the person's hidden member id
# (urn:li:person:...), and there is no public way to look that id up. But every time the editor tags
# someone by hand, LinkedIn stores that id with the text. Make's LinkedIn connection may NOT read
# comments (403, tested 7 Dec 2026), but it can read the page's own posts. So the editor adds a
# @Name tag to the post itself (e.g. "Featured: @Name") (Edit post), and the Make reader scenario
# "LungDaily tag reader (posts)" (secret MAKE_LINKEDIN_READ_WEBHOOK, answers with a Webhook response)
# returns the page's recent posts. Each person found is saved in data/linkedin_people.json, and from
# then on every article that names them tags them automatically, like the voices.yaml people.

PEOPLE_FILE = "linkedin_people.json"
_LITTLE = re.compile(r"@\[((?:\\.|[^\]\\])+)\]\((urn:li:person:(?:\\.|[^)\\])+)\)")
_UNESC = re.compile(r"\\(.)")
_TITLES = re.compile(r"^(?:(?:dr|prof|professor|mr|mrs|ms|mx|sir|dame)\.?\s+)+", re.I)


def learned_voices() -> list[dict]:
    """People learned from tagged comments, in voices.yaml shape (name for matching articles,
    linkedin_name exactly as LinkedIn showed it in the tag)."""
    from .author_tags import AFFILS, SISTER
    from .util import DATA, read_json
    extra = read_json(AFFILS, {})
    out = []
    both = {**(read_json(SISTER, {}).get("people") or {}), **read_json(DATA / PEOPLE_FILE, {})}
    for urn, p in sorted(both.items()):
        full = p.get("linkedin_name") or ""
        out.append({"name": match_name(full), "linkedin_name": full, "linkedin_person_urn": urn,
                    "aliases": [a for a in p.get("aliases") or [] if a],
                    "affils": (p.get("affils") or []) + ((extra.get(urn) or {}).get("affils") or [])})
    return out


def match_name(full: str) -> str:
    """'Prof. Jane Roe, MD, PhD' -> 'Jane Roe' (the form articles use)."""
    return _TITLES.sub("", full.split(",")[0]).strip()


def _first_person_urn(obj) -> str | None:
    if isinstance(obj, str):
        return obj if obj.startswith("urn:li:person:") else None
    vals = obj.values() if isinstance(obj, dict) else obj if isinstance(obj, list) else []
    for v in vals:
        u = _first_person_urn(v)
        if u:
            return u
    return None


def _maybe_json(s: str):
    import json
    t = s.strip()
    if t[:1] in "[{":
        try:
            return json.loads(t)
        except ValueError:
            return None
    return None


def parse_tags(obj, marker: str = "") -> list[tuple[str, str]]:
    """[(exact LinkedIn name, urn:li:person:...)] from whatever Make sends back: LinkedIn comment
    objects (message.text + attributes with start/length) or text in LinkedIn's @[Name](urn) form.
    With a `marker`, only texts that contain it count; empty = every tag in the page's posts."""
    found: list[tuple[str, str]] = []
    mk = marker.lower()

    def walk(o):
        if isinstance(o, str):
            inner = _maybe_json(o)
            if inner is not None:
                return walk(inner)
            if mk in o.lower():
                for name, urn in _LITTLE.findall(o):
                    found.append((_UNESC.sub(r"\1", name), _UNESC.sub(r"\1", urn)))
            return
        if isinstance(o, dict):
            text, attrs = o.get("text"), o.get("attributes")
            if isinstance(text, str) and isinstance(attrs, list) and mk in text.lower():
                for a in attrs:
                    if not isinstance(a, dict):
                        continue
                    urn = _first_person_urn(a.get("value"))
                    try:
                        start, length = int(a.get("start")), int(a.get("length"))
                    except (TypeError, ValueError):
                        continue
                    if urn:
                        found.append((text[start:start + length].strip(), urn))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    out, seen = [], set()
    for name, urn in found:
        name = name.lstrip("@").strip()
        # a tag shortened to one word ("@Jane") is not the exact profile name, and LinkedIn would
        # show it as plain text in our posts, so only full names are learned
        if len(match_name(name).split()) < 2 or urn in seen:
            continue
        seen.add(urn)
        out.append((name, urn))
    return out


def _tag_hash(value: str) -> str:
    """First 16 hex chars of sha256(value): lets linkedin_never_tag list someone (e.g. the owner)
    without writing their name or LinkedIn id in this public repository."""
    import hashlib
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def remember_tags(tags: list[tuple[str, str]]) -> int:
    """Save new people (skips opt-outs and amplify.linkedin_never_tag). Returns how many are new."""
    from .util import DATA, load_yaml, now, read_json, settings, write_json
    never = {str(x).strip().lower() for x in (settings().get("amplify") or {}).get("linkedin_never_tag") or []}
    opt = load_yaml("optout.yaml")
    blocked = never | {n.lower() for n in opt.get("names") or []}
    path = DATA / PEOPLE_FILE
    people = read_json(path, {})
    new = 0
    for name, urn in tags:
        keys = {urn, name, match_name(name)}
        if {k.lower() for k in keys} & blocked or {_tag_hash(k) for k in keys} & blocked:
            continue
        if urn in people:
            if people[urn].get("linkedin_name") != name:     # profile renamed: keep the newest exact name
                people[urn]["linkedin_name"] = name
            continue
        people[urn] = {"linkedin_name": name, "learned_at": now().isoformat(timespec="seconds")}
        new += 1
        log.info("LinkedIn: learned tag for %s", name)
    if tags:
        write_json(path, people)
    return new


def page_posts() -> str:
    """The page's recent posts as Make's reader returns them ("" when they cannot be read)."""
    from .util import settings
    hook = _env("MAKE_LINKEDIN_READ_WEBHOOK")
    if not hook:
        return ""
    try:
        r = requests.post(hook, json={"org_urn": f"urn:li:organization:{org_id()}",
                                      "posts": int((settings().get("amplify") or {}).get("linkedin_learn_posts", 20))}, timeout=120)
        return r.text if r.ok else ""
    except requests.RequestException:
        return ""


def learn_tags(source: str | None = None, force: bool = False) -> int:
    """Ask the Make reader scenario for recent comments (or read a saved JSON/text file) and remember
    the people tagged in page posts. Returns the number of new people."""
    from .util import settings
    acfg = settings().get("amplify") or {}
    marker = str(acfg.get("linkedin_learn_marker") or "")
    if source:
        from pathlib import Path
        raw = Path(source).read_text(encoding="utf-8")
        data = _maybe_json(raw)
        return remember_tags(parse_tags(data if data is not None else raw, marker))
    hook = _env("MAKE_LINKEDIN_READ_WEBHOOK")
    if not hook or not acfg.get("linkedin_learn_tags", True):
        return 0
    # each call costs Make credits (~4) and the pipeline runs many times a day, so only every few hours
    import datetime as dt
    from .util import DATA, now, parse_date, read_json, write_json
    state_path = DATA / "linkedin_learn.json"
    last = parse_date(read_json(state_path, {}).get("last"))
    if not force and last and now() - last < dt.timedelta(hours=float(acfg.get("linkedin_learn_every_hours", 6))):
        return 0
    write_json(state_path, {"last": now().isoformat(timespec="seconds")})
    try:
        r = requests.post(hook, json={"org_urn": f"urn:li:organization:{org_id()}",
                                      "posts": int(acfg.get("linkedin_learn_posts", 20))}, timeout=120)
    except requests.RequestException as e:
        log.warning("LinkedIn tag reader: %s", e)
        return 0
    if r.status_code >= 400:
        log.warning("LinkedIn tag reader failed: %s %s", r.status_code, " ".join(r.text.split())[:300])
        return 0
    try:
        data = r.json()
    except ValueError:
        data = r.text
    if data == "Accepted":
        log.warning("LinkedIn tag reader: Make answered 'Accepted' — the scenario needs a Webhook response module")
        return 0
    return remember_tags(parse_tags(data, marker))

