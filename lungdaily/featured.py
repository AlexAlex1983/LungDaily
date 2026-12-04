"""'You've been featured' notes to an organisation's press office.

After deploy, each article published in the last `window_hours` whose SOURCE is an organisation
in voices.yaml with a `press_email` gets one short note: the link, the share card and one-click
share links. At most one note per address every `per_address_days` days (default 7), never to
opted-out addresses or organisations.

settings.yaml -> featured_email.send: false = preview only (the notes are listed in the run report).
Sending uses Brevo (settings smtp_host/smtp_port) with the SMTP_USER / SMTP_PASSWORD secrets.
"""
from __future__ import annotations

import datetime as dt
import os
import smtplib
import ssl
import urllib.parse
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from .util import DATA, POSTS, load_yaml, log, now, parse_date, read_json, settings, write_json

STATE = DATA / "featured.json"

SOURCE_WORDS = {"x": "post on X", "linkedin": "LinkedIn post", "pubmed": "paper", "rss": "news release"}


def source_voice(rec: dict) -> dict | None:
    """The voices.yaml organisation this article is based on (matched by X handle, LinkedIn URL or name)."""
    src = rec.get("source") or {}
    handle = (src.get("author_handle") or "").lower().lstrip("@")
    author = (src.get("author_name") or "").strip().lower()
    url = (src.get("author_url") or "").lower().rstrip("/")
    for v in load_yaml("voices.yaml").get("voices", []):
        names = [n.lower() for n in [v.get("name", ""), v.get("linkedin_name", "")] + list(v.get("aliases") or []) if n]
        if ((handle and handle == (v.get("x") or "").lower())
                or (url and url == (v.get("linkedin") or "").lower().rstrip("/"))
                or (author and author in names)):
            return v
    return None


def blocked(v: dict, email: str) -> bool:
    opt = load_yaml("optout.yaml")
    emails = {e.lower() for e in opt.get("emails") or []}
    names = {n.lower() for n in opt.get("names") or []}
    handles = {h.lower().lstrip("@") for h in opt.get("x_handles") or []}
    return (email.lower() in emails or v.get("name", "").lower() in names
            or (v.get("x") or "").lower() in handles)


def tracked(url: str, source: str) -> str:
    """Article link that shows up under GoatCounter -> Campaigns -> featured."""
    return f"{url}?utm_source={source}&utm_medium=social&utm_campaign=featured"


def share_kit(rec: dict, v: dict, base: str, site: dict) -> dict:
    """Everything a featured organisation needs to share the article in one click."""
    from .amplify import HASHTAGS
    from .awareness import hashtags_for
    url = f"{base}/news/{rec['slug']}/"
    tags = list(dict.fromkeys(hashtags_for(rec)[:1] + [HASHTAGS[t] for t in rec.get("tags") or [] if t in HASHTAGS]))[:3]
    li_url, x_url = tracked(url, "linkedin"), tracked(url, "x")
    kind = SOURCE_WORDS.get((rec.get("source") or {}).get("source"), "update")
    li_text = (f"Our {kind} was featured in {site['name']}, the daily news site on respiratory health:\n\n"
               f"“{rec['headline']}”\n\n{li_url}\n\n" + " ".join(tags + ["#LungHealth"])).strip()
    x_text = f"Featured in @{site.get('x_handle', 'LungDaily')}: {rec['headline']}"
    if len(x_text) > 230:
        x_text = x_text[:227].rstrip() + "…"
    q = urllib.parse.quote
    return {
        "url": url, "li_url": li_url, "x_url": x_url,
        "card": f"{base}/cards/{rec['slug']}.png",
        "featured_card": f"{base}/cards/featured/{rec['slug']}.png",
        "badge_page": f"{base}/featured/?utm_source=featured-email&utm_campaign=featured",
        "newsletter": f"{base}/newsletter/?utm_source=featured-email&utm_campaign=featured",
        "linkedin_page": site.get("linkedin_url") or "",
        "li_text": li_text,
        "li_share": f"https://www.linkedin.com/sharing/share-offsite/?url={q(li_url)}",
        "x_share": f"https://x.com/intent/post?text={q(x_text)}&url={q(x_url)}",
    }


def compose(rec: dict, v: dict, base: str, site: dict) -> tuple[str, str, str]:
    """(subject, plain text, html) — short, factual, no hard sell, with a ready-to-post sharing kit."""
    k = share_kit(rec, v, base, site)
    kind = SOURCE_WORDS.get((rec.get("source") or {}).get("source"), "update")
    name = v.get("press_name") or v.get("linkedin_name") or v["name"]
    host = base.replace("https://", "")
    subject = f"{site['name']} featured your {kind}: {rec['headline']}"[:150]
    li_tag = " Our LinkedIn post tags your page — a repost helps it reach your followers." if v.get("linkedin_id") else ""
    text = f"""Hello {name} team,

{site['name']} ({host}), a daily news site on respiratory health, has published a short article based on your recent {kind}:

{rec['headline']}
{k['url']}

READY TO POST ON LINKEDIN (copy, paste, and tag @{site['name']} if you like):
---
{k['li_text']}
---
Image to attach ("Featured in {site['name']}" card): {k['featured_card']}
Or share in one click — LinkedIn: {k['li_share']} · X: {k['x_share']}
{li_tag.strip()}

A "Featured in {site['name']}" badge for your website or press page: {k['badge_page']}

If anything in the article needs correcting, just reply to this email and we will fix it promptly.

Our free weekly email, The Week in Respiratory Health: {k['newsletter']}

We send at most one note like this a week. Reply "stop" and we will not send more.

{site['name']} — {site['tagline']}
{host} · @{site.get('x_handle', 'LungDaily')}
"""
    esc = lambda s: (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    li_html = esc(k["li_text"]).replace("\n", "<br>")
    btn = ("display:inline-block;padding:9px 16px;border-radius:4px;background:#0b6e73;color:#ffffff;"
           "text-decoration:none;font-weight:bold;margin:0 6px 6px 0")
    html = f"""<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#10242b;max-width:600px">
<p>Hello {esc(name)} team,</p>
<p><a href="{base}">{esc(site['name'])}</a>, a daily news site on respiratory health, has published a short article based on your recent {kind}:</p>
<p style="font-size:17px"><strong><a href="{k['url']}" style="color:#0b6e73">{esc(rec['headline'])}</a></strong></p>
<p><a href="{k['url']}"><img src="{k['featured_card']}" alt="Featured in {esc(site['name'])}: {esc(rec['headline'])}" width="560" style="max-width:100%;border:0;border-radius:6px"></a></p>
<p style="margin:18px 0 6px"><strong>Ready to post on LinkedIn</strong> — copy, paste, attach the image above{' and tag @' + esc(site['name']) if site.get('name') else ''}:</p>
<div style="background:#eef6f6;border-left:3px solid #0b6e73;padding:12px 14px;font-size:14px">{li_html}</div>
<p style="margin-top:14px"><a href="{k['li_share']}" style="{btn}">Share on LinkedIn</a><a href="{k['x_share']}" style="{btn}">Share on X</a><a href="{k['featured_card']}" style="{btn};background:#ffffff;color:#0b6e73;border:1px solid #0b6e73">Download the image</a></p>
{f'<p style="font-size:14px">{esc(li_tag.strip())}</p>' if li_tag else ''}
<p style="font-size:14px">A <a href="{k['badge_page']}">“Featured in {esc(site['name'])}” badge</a> is available for your website or press page.</p>
<p>If anything in the article needs correcting, just reply to this email and we will fix it promptly.</p>
<p style="font-size:14px;background:#f6f8f8;padding:10px 12px">Our free weekly email, <strong>The Week in Respiratory Health</strong>: <a href="{k['newsletter']}">subscribe here</a>.</p>
<p style="color:#5d7178;font-size:13px">We send at most one note like this a week. Reply "stop" and we will not send more.<br>
{esc(site['name'])} — {esc(site['tagline'])} · <a href="{base}">{host}</a></p>
</div>"""
    return subject, text, html


def smtp_ready(cfg: dict | None = None) -> bool:
    cfg = cfg or {}
    return bool((os.environ.get("SMTP_HOST") or cfg.get("smtp_host"))
                and os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD"))


def send(to: str, subject: str, text: str, html: str, cfg: dict, attachments=None) -> bool:
    msg = EmailMessage()
    msg["From"] = formataddr((cfg.get("from_name", "LungDaily"), cfg.get("from_address", "editor@lungdaily.org")))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Reply-To"] = cfg.get("reply_to") or cfg.get("from_address", "editor@lungdaily.org")
    msg["Message-ID"] = make_msgid(domain="lungdaily.org")
    if cfg.get("bcc"):
        msg["Bcc"] = cfg["bcc"]
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    for a in attachments or []:   # PNG cards (LinkedIn round-up)
        msg.add_attachment(open(a, "rb").read(), maintype="image", subtype="png", filename=os.path.basename(str(a)))
    host = os.environ.get("SMTP_HOST") or cfg.get("smtp_host")
    port = int(os.environ.get("SMTP_PORT") or cfg.get("smtp_port") or 587)
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            server.starttls(context=ssl.create_default_context())
        with server:
            server.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
            server.send_message(msg)
        return True
    except (smtplib.SMTPException, OSError) as e:
        log.warning("Featured email to %s failed: %s", to, e)
        return False


def run() -> list[dict]:
    """Returns the notes sent or previewed in this run: [{to, org, slug, subject, sent}]."""
    cfg_all = settings()
    cfg = cfg_all.get("featured_email") or {}
    if not cfg.get("enabled"):
        return []
    site, base = cfg_all["site"], cfg_all["site"]["base_url"].rstrip("/")
    live = bool(cfg.get("send")) and smtp_ready(cfg)
    if cfg.get("send") and not live:
        log.info("Featured emails: send is on but SMTP secrets are missing — preview only")
    gap = dt.timedelta(days=float(cfg.get("per_address_days", 7)))
    window = dt.timedelta(hours=float(cfg.get("window_hours", 36)))
    state = read_json(STATE, {})
    out = []
    recs = []
    for p in POSTS.glob("*.json"):
        rec = read_json(p, {})
        if rec.get("status") == "published" and now() - (parse_date(rec.get("published_at")) or now()) <= window:
            recs.append((p, rec))
    recs.sort(key=lambda pr: -float(pr[1].get("score") or 0))   # best article first if an org has two
    for path, rec in recs:
        shared = rec.setdefault("shared", {})
        if "featured_email" in shared or (not live and "featured_preview" in shared):
            continue
        v = source_voice(rec)
        email = (v or {}).get("press_email")
        if not v or not email or blocked(v, email):
            continue
        last = parse_date(state.get(email.lower()))
        if last and now() - last < gap:
            continue
        subject, text, html = compose(rec, v, base, site)
        entry = {"to": email, "org": v["name"], "slug": rec["slug"], "subject": subject, "sent": False}
        if live:
            if send(email, subject, text, html, cfg):
                entry["sent"] = True
                shared["featured_email"] = {"to": email, "at": now().isoformat(timespec="seconds")}
                try:
                    from .reshares import note_featured
                    note_featured(rec["slug"], v["name"], email)
                except Exception as e:
                    log.warning("Reshare bookkeeping: %s", e)
                state[email.lower()] = now().isoformat(timespec="seconds")
                log.info("Featured email sent to %s (%s)", email, rec["slug"])
        else:
            shared["featured_preview"] = {"to": email, "at": now().isoformat(timespec="seconds")}
            state[email.lower()] = now().isoformat(timespec="seconds")   # keep previews to the same weekly rhythm
            log.info("Featured email (preview) to %s: %s", email, subject)
        write_json(path, rec)
        out.append(entry)
    write_json(STATE, state)
    return out


def summary(entries: list[dict]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path or not entries:
        return
    lines = ["", "### \"You've been featured\" emails", ""]
    for e in entries:
        lines.append(f"- {'Sent' if e['sent'] else 'Preview (not sent)'} → {e['org']} <{e['to']}>: {e['subject']}")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def send_test() -> bool:
    """Send ONE sample note to the editor inbox only (never to an organisation)."""
    cfg_all = settings()
    cfg = dict(cfg_all.get("featured_email") or {})
    site, base = cfg_all["site"], cfg_all["site"]["base_url"].rstrip("/")
    if not smtp_ready(cfg):
        log.warning("Featured test: SMTP_USER / SMTP_PASSWORD secrets missing")
        return False
    recs = sorted((read_json(p, {}) for p in POSTS.glob("*.json")), key=lambda r: r.get("published_at") or "", reverse=True)
    for rec in recs:
        v = source_voice(rec) if rec.get("status") == "published" else None
        if v and v.get("press_email"):
            subject, text, html = compose(rec, v, base, site)
            to = cfg.get("from_address", "editor@lungdaily.org")
            cfg["bcc"] = ""
            note = f"[TEST — would go to {v['press_email']}]\n\n"
            ok = send(to, "[TEST] " + subject, note + text, f"<p style='color:#e4572e'><b>TEST</b> — would go to {v['press_email']}</p>" + html, cfg)
            log.info("Featured test email to %s: %s (%s)", to, ok, rec["slug"])
            return ok
    log.warning("Featured test: no published article from an organisation with a press_email")
    return False
