"""Source pictures, the way Techmeme does it: the picture the original publisher chose for its own
story (og:image / twitter:image) shown at card size as a credited picture that links back to the source.

- Taken only from the article's own source page, never from image search.
- Skipped when the picture is credited to a photo agency (Getty, Reuters, AP, AFP, Shutterstock,
  Alamy, ...): checked in the picture's address, its captions/credits on the page and the
  copyright/credit fields inside the image file. Agencies license their photos and do pursue claims.
- Saved at full card size (cover-cropped to 1200x630, JPEG) in content/source-pics/<slug>.jpg with a credit line
  naming the publisher. The share card (og:image of our page, LinkedIn/Bluesky posts, newsletter) uses the
  same picture as it is, exactly as on the article page; the credit line stays on
  the article page only; LinkedIn posts carry no "Picture:" line (Alex, 11 Dec 2026).
- Skipped for PubMed, X and LinkedIn sources, generic logos, tiny pictures and any domain in
  settings source_pictures.never_domains (publishers who ask us not to use their pictures).
- No picture -> the plain branded card, as before.

Fetched during the site build for newly published articles (a few per run); each article is tried
once and the result recorded in data/source_pics.json.
"""
from __future__ import annotations

import html
import io
import os
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from PIL import Image

from .sources.page import UA, real_url
from .util import ROOT, log, now, read_json, settings, write_json

PICS = ROOT / "content" / "source-pics"
STATE = ROOT / "data" / "source_pics.json"
SIZE = (1200, 630)           # same size as our cards (9 Dec 2026: not small)
MIN_W, MIN_H = 400, 200
VERSION = 1                  # bump to re-check every article (e.g. after changing the rules)
SKIP_SOURCES = {"pubmed", "x", "linkedin", "qa", "story"}
SKIP_HOSTS = ("pubmed.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov", "news.google.com", "doi.org", "x.com",
              "twitter.com", "linkedin.com", "youtube.com", "youtu.be")
GENERIC = re.compile(r"(?i)(logo|favicon|default[-_]?(share|og|image)|placeholder|site[-_]?image|"
                     r"apple-touch|sprite|blank|spacer|brand)")


# Photo agencies and stock libraries (credit lines, image hosts). settings source_pictures.agencies adds more.
AGENCIES = ["getty images", "gettyimages", "getty", "reuters", "associated press", "ap photo", "apimages", "ap images",
            "afp", "agence france-presse", "shutterstock", "alamy", "istock", "istockphoto", "epa", "epa-efe",
            "bloomberg", "corbis", "adobe stock", "stock.adobe", "dreamstime", "123rf", "depositphotos", "pa images",
            "pa wire", "press association", "zuma", "sipa", "anadolu", "xinhua", "imago", "dpa", "picture alliance",
            "picture-alliance", "science photo library", "sciencephoto", "bridgeman", "sopa images", "nurphoto",
            "abaca", "polaris", "redux", "the image bank", "westend61", "keystone", "newscom", "aap"]
CREDIT_BLOCKS = re.compile(
    r"(?is)<(figcaption|small|span|p|div|cite)\b[^>]*(?:class|id|itemprop)\s*=\s*[\"'][^\"']*"
    r"(?:credit|caption|copyright|byline|attribution|source|courtesy)[^\"']*[\"'][^>]*>(.{0,400}?)</\1>")


def _agency_in(text: str, extra: list[str] | None = None) -> str:
    t = " " + re.sub(r"[^a-z0-9.\-]+", " ", (text or "").lower()) + " "
    for a in AGENCIES + [x.lower() for x in (extra or [])]:
        if re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", t):
            return a
    return ""


def agency_credit(page_html: str, img_url: str, img: Image.Image | None = None, extra: list[str] | None = None) -> str:
    """Name of the photo agency the preview picture is credited to, or "" if none is found."""
    hit = _agency_in(urlparse(img_url).netloc + " " + urlparse(img_url).path.replace("/", " ").replace("_", " "), extra)
    if hit:
        return hit
    texts = [m.group(2) for m in CREDIT_BLOCKS.finditer(page_html or "")]
    texts += re.findall(r'(?is)<meta\b[^>]*(?:og:image:alt|twitter:image:alt)[^>]*content\s*=\s*["\']([^"\']+)', page_html or "")
    texts += re.findall(r'(?is)"(?:creditText|copyrightHolder|copyrightNotice|creator|author)"\s*:\s*(?:\{[^}]*?"name"\s*:\s*)?"([^"]{1,200})"', page_html or "")
    for t in texts:
        hit = _agency_in(re.sub(r"<[^>]+>", " ", html.unescape(t)), extra)
        if hit:
            return hit
    if img is not None:      # credit/copyright written into the file itself (EXIF, IPTC)
        fields = []
        try:
            ex = img.getexif()
            fields += [str(ex.get(k, "")) for k in (0x8298, 0x013B, 0x010E)]   # Copyright, Artist, ImageDescription
        except Exception:   # noqa: BLE001
            pass
        try:
            from PIL import IptcImagePlugin
            info = IptcImagePlugin.getiptcinfo(img) or {}
            for k in ((2, 80), (2, 110), (2, 115), (2, 116), (2, 120)):   # by-line, credit, source, copyright, caption
                v = info.get(k)
                v = b" ".join(v) if isinstance(v, list) else v
                if v:
                    fields.append(v.decode("utf-8", "ignore") if isinstance(v, bytes) else str(v))
        except Exception:   # noqa: BLE001
            pass
        hit = _agency_in(" ".join(fields), extra)
        if hit:
            return hit
    return ""


def cfg() -> dict:
    return settings().get("source_pictures") or {}


def _host(url: str) -> str:
    return urlparse(url or "").netloc.lower().split(":")[0].removeprefix("www.")


def blocked(url: str, c: dict | None = None) -> bool:
    c = cfg() if c is None else c
    host = _host(url)
    for d in list(SKIP_HOSTS) + list(c.get("never_domains") or []):
        d = d.lower().removeprefix("www.")
        if host == d or host.endswith("." + d):
            return True
    return False


def find_image(page_html: str, base_url: str) -> str:
    """The publisher's own preview picture: og:image, then twitter:image ("" if none)."""
    for prop in ("og:image:secure_url", "og:image", "og:image:url", "twitter:image", "twitter:image:src"):
        for m in re.finditer(r"(?is)<meta\b[^>]*>", page_html):
            tag = m.group(0)
            if re.search(rf'(?i)(property|name)\s*=\s*["\']{re.escape(prop)}["\']', tag):
                c = re.search(r'(?is)content\s*=\s*["\']([^"\']+)["\']', tag)
                if c:
                    src = urljoin(base_url, html.unescape(c.group(1).strip()))
                    if src.startswith("http") and not src.lower().split("?")[0].endswith(".svg") \
                            and not GENERIC.search(urlparse(src).path):
                        return src
    return ""


def credit_for(rec: dict, page_url: str) -> str:
    from .images import source_label
    name = source_label(rec)
    return name if name and name != "LungDaily" else _host(page_url)


def save(img: Image.Image, out: Path) -> None:
    img = img.convert("RGB")
    tw, th = SIZE
    scale = max(tw / img.width, th / img.height)
    img = img.resize((max(tw, round(img.width * scale)), max(th, round(img.height * scale))), Image.LANCZOS)
    left, top = (img.width - tw) // 2, (img.height - th) // 2
    img = img.crop((left, top, left + tw, top + th))
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, "JPEG", quality=80, optimize=True, progressive=True)


def grab(rec: dict, fetch=None, download=None) -> dict | None:
    """Fetch and save the source picture for one published article. Returns {file, credit, url} or None."""
    src = rec.get("source") or {}
    if rec.get("kind") in SKIP_SOURCES or src.get("source") in SKIP_SOURCES:
        return None
    url = real_url(src.get("url") or "")
    if not url.startswith("http") or blocked(url):
        return None
    fetch = fetch or (lambda u: requests.get(u, timeout=20, headers={"User-Agent": UA, "Accept-Language": "en"}))
    r = fetch(url)
    if not getattr(r, "ok", False) or "html" not in r.headers.get("content-type", "html"):
        return None
    page_url = getattr(r, "url", url) or url
    if blocked(page_url):
        return None
    img_url = find_image(r.text, page_url)
    if not img_url:
        return None
    extra = cfg().get("agencies") or []
    if agency_credit(r.text, img_url, extra=extra):
        log.info("Source picture skipped (agency photo) for %s", rec["slug"])
        return None
    download = download or (lambda u: requests.get(u, timeout=30, headers={"User-Agent": UA, "Referer": page_url}).content)
    data = download(img_url)
    img = Image.open(io.BytesIO(data))
    img.load()
    if agency_credit("", img_url, img, extra):
        log.info("Source picture skipped (agency credit in file) for %s", rec["slug"])
        return None
    if img.width < MIN_W or img.height < MIN_H or img.width / max(img.height, 1) < 1.2:
        return None      # tiny, or square/portrait (logos, headshots; cropping would cut them badly)
    out = PICS / f"{rec['slug']}.jpg"
    save(img, out)
    return {"file": out.name, "credit": credit_for(rec, page_url), "url": page_url}


def picture(slug: str) -> dict | None:
    """Saved source picture for an article: {file, credit, url} or None."""
    info = (read_json(STATE, {}).get(slug) or {})
    if info.get("file") and (PICS / info["file"]).exists():
        return info
    return None


def backfill(posts: list[dict], limit: int | None = None) -> int:
    """Try the newest articles that have not been tried yet. Never raises."""
    c = cfg()
    if not c.get("enabled", True) or os.environ.get("LUNGDAILY_OFFLINE") or os.environ.get("LUNGDAILY_FAKE_LLM"):
        return 0
    limit = int(c.get("per_build", 8) if limit is None else limit)
    state = read_json(STATE, {})
    done = 0
    for p in posts:
        if done >= limit:
            break
        if (state.get(p["slug"]) or {}).get("v", 0) >= VERSION:   # never tried = 0
            continue
        try:
            got = grab(p)
        except Exception as e:   # noqa: BLE001 - a picture is a bonus, never a reason to fail the build
            log.info("Source picture skipped for %s: %s", p["slug"], e)
            got = None
        old = PICS / ((state.get(p["slug"]) or {}).get("file") or "-")
        if not got and old.is_file():
            old.unlink()     # an earlier picture that fails the current rules (e.g. an agency photo)
        state[p["slug"]] = dict(got or {}, tried=now().isoformat(timespec="seconds"), v=VERSION)
        done += 1
    if done:
        write_json(STATE, state)
        log.info("Source pictures: tried %d articles", done)
    return done
