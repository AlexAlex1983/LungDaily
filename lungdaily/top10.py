"""Monthly "Top 10" lead magnet: the month's ten most important studies as a free two-page PDF.

How it runs (.github/workflows/top10.yml, 1st of each month, or by hand):
  1. create  — pick(): last month's published research and approvals articles, best score first,
               at most `max_per_source` per source and `max_per_tag` per topic; articles the editor
               marked "top10_include": true always go in. notes(): one Claude call writes a short
               summary and a "why it matters" line for each, from our own fact-checked article only;
               a code check swaps any summary whose numbers are not in the article for the article's dek.
               Saved as content/top10/YYYY-MM.json with status "review" (or "published" when
               top10.require_review is false). The PDF preview is attached to the workflow run.
  2. review  — the reviewer reads the PDF; small fixes are made by editing the JSON on GitHub.
  3. approve — status "published" + reviewed_by; the site rebuilds. On approval a newsletter
               draft "Your Top 10 for <month>" is made (Buttondown draft, or an editor copy by email).

Build (called from build.py): every published edition becomes /top10/YYYY-MM.pdf, the newest also
/top10/latest.pdf (the stable link for the newsletter's welcome email), and /top10/ is the sign-up page.
"""
from __future__ import annotations

import datetime as dt
import os
import re
from pathlib import Path

from .util import POSTS, ROOT, log, now, parse_date, read_json, settings, write_json

EDITIONS = ROOT / "content" / "top10"
FONTS = ROOT / "static" / "fonts" / "pdf"
LOGO = ROOT / "static" / "icons" / "logo-512.png"


def cfg() -> dict:
    return settings().get("top10") or {}


def month_key(d: dt.date | dt.datetime | None = None) -> str:
    """The month a run on date d is about: the previous calendar month."""
    d = d or now()
    first = dt.date(d.year, d.month, 1)
    prev = first - dt.timedelta(days=1)
    return prev.strftime("%Y-%m")


def month_label(key: str) -> str:
    y, m = key.split("-")
    return dt.date(int(y), int(m), 1).strftime("%B %Y")


# ---------------------------------------------------------------- picking

def source_label(r: dict) -> str:
    """Journal for PubMed items, else the publisher / author."""
    src = r.get("source") or {}
    extra = src.get("extra") if isinstance(src.get("extra"), dict) else {}
    journal = (extra or {}).get("journal")
    if journal:   # PubMed gives "American journal of respiratory and critical care medicine"
        journal = re.sub(r"\s*\([^)]*\)\s*$", "", journal.split(" : ")[0]).strip()   # "Hepatology (Baltimore, Md.)"
        small = {"and", "of", "the", "in", "for", "on", "a", "an", "to"}
        return " ".join(w if (i and w.lower() in small) or w.isupper() else w[:1].upper() + w[1:]
                        for i, w in enumerate(journal.split()))
    return (src.get("author_name") or "").strip()


def pick(key: str, n: int | None = None) -> list[dict]:
    c = cfg()
    n = n or int(c.get("n", 10))
    cats = set(c.get("categories") or ["research", "approvals"])
    max_src, max_tag = int(c.get("max_per_source", 2)), int(c.get("max_per_tag", 3))
    min_words = int(c.get("min_body_words", 170))   # thin items ("the post gave no details") make a weak PDF
    never = {x.lower().lstrip("@") for x in c.get("exclude_authors") or []}   # e.g. the editor's own posts
    recs, pins = [], []
    for p in POSTS.glob("*.json"):
        r = read_json(p, {})
        d = parse_date(r.get("published_at"))
        if r.get("status") != "published" or not d or d.strftime("%Y-%m") != key:
            continue
        if r.get("top10_include"):
            pins.append(r)
        elif r.get("category") in cats and not r.get("top10_exclude") \
                and not ({(r.get("source") or {}).get("author_handle", "").lower(),
                          (r.get("source") or {}).get("author_name", "").lower()} & never) \
                and len((r.get("body") or "").split()) >= min_words:
            recs.append(r)
    recs.sort(key=lambda r: (-float(r.get("score") or 0), r.get("published_at", "")))
    chosen = list(pins)[:n]

    def words(r: dict) -> set[str]:
        return {w for w in re.findall(r"[a-z0-9]+", (r.get("headline") or "").lower()) if len(w) > 3}

    def same_story(r: dict) -> bool:   # two outlets covering the same news: keep the better one
        w = words(r)
        return any(len(w & words(c_)) >= 4 and len(w & words(c_)) / max(1, min(len(w), len(words(c_)))) >= 0.5
                   for c_ in chosen)

    def fits(r: dict) -> bool:
        if same_story(r):
            return False
        s = source_label(r).lower()
        if s and sum(1 for c_ in chosen if source_label(c_).lower() == s) >= max_src:
            return False
        tag = (r.get("tags") or [""])[0]
        return not tag or sum(1 for c_ in chosen if (c_.get("tags") or [""])[0] == tag) < max_tag

    for r in recs:
        if len(chosen) >= n:
            break
        if fits(r):
            chosen.append(r)
    for r in recs:   # not enough variety: fill with the next best anyway
        if len(chosen) >= n:
            break
        if r not in chosen and not same_story(r):
            chosen.append(r)
    chosen.sort(key=lambda r: -float(r.get("score") or 0))
    return chosen


# ---------------------------------------------------------------- writing the notes

SYSTEM = """You prepare "{title}", a free monthly two-page PDF from {site} for clinicians, researchers
and policymakers. For each numbered article write:
- "summary": two or three plain sentences, at most 45 words: what was studied or decided, and the main
  result with its key numbers.
- "why": one sentence, at most 25 words, on why it matters for practice, patients or policy. Be cautious
  ("may", "adds to", "supports"); never tell clinicians to change treatment.
Use ONLY facts in that article's text. No numbers, names, dates or claims that are not in it. No hype.
Return ONLY JSON: {{"items": [{{"n": 1, "summary": "...", "why": "..."}}]}}"""

NUM = re.compile(r"\d+(?:[.,]\d+)?")


def _numbers_ok(text: str, source: str) -> bool:
    src = source.replace(",", "")
    return all(x.replace(",", "") in src for x in NUM.findall(text))


def _article_text(r: dict) -> str:
    return "\n".join([r.get("headline", ""), r.get("dek", ""), r.get("body", "")])


def notes(recs: list[dict], key: str) -> tuple[list[dict], list[str]]:
    """Summary + why-it-matters for each record. Returns (items, issues for the reviewer)."""
    from .llm import LLMError, ask_json
    site = settings()["site"]
    c = cfg()
    user = "\n\n".join(f"### Article {i}\n{_article_text(r)}" for i, r in enumerate(recs, 1))

    def fake():
        return {"items": [{"n": i, "summary": r.get("dek", ""), "why": ""} for i, r in enumerate(recs, 1)]}

    try:
        out = ask_json("writer", SYSTEM.format(title=c.get("title", "Top 10"), site=site["name"]), user, fake=fake)
        got = {int(x.get("n", 0)): x for x in (out or {}).get("items", []) if isinstance(x, dict)}
    except (LLMError, ValueError, TypeError) as e:
        log.warning("Top 10: notes not written (%s) — using each article's own summary", e)
        got = {}
    base = site["base_url"].rstrip("/")
    items, issues = [], []
    for i, r in enumerate(recs, 1):
        g = got.get(i) or {}
        art = _article_text(r)
        summary = (g.get("summary") or "").strip()
        why = (g.get("why") or "").strip()
        if not summary or not _numbers_ok(summary, art):
            if summary:
                issues.append(f"{i}. summary had a number not in the article — replaced by the article's summary")
            summary = r.get("dek", "")
        if why and not _numbers_ok(why, art):
            issues.append(f"{i}. 'why it matters' had a number not in the article — left out")
            why = ""
        if not why:
            issues.append(f"{i}. no 'why it matters' line — add one when reviewing, or leave it out")
        d = parse_date(r.get("published_at"))
        items.append({"n": i, "slug": r["slug"], "headline": r["headline"], "summary": summary, "why": why,
                      "source": source_label(r), "source_url": (r.get("source") or {}).get("url", ""),
                      "category": r.get("category", ""), "date": d.strftime("%Y-%m-%d") if d else "",
                      "url": f"{base}/news/{r['slug']}/"})
    return items, issues


# ---------------------------------------------------------------- editions

def edition_path(key: str) -> Path:
    return EDITIONS / f"{key}.json"


def editions(status: str | None = "published") -> list[dict]:
    out = []
    if EDITIONS.exists():
        for p in sorted(EDITIONS.glob("*.json"), reverse=True):
            e = read_json(p, {})
            if e and (status is None or e.get("status") == status):
                out.append(e)
    return out


def latest() -> dict | None:
    eds = editions()
    return eds[0] if eds else None


def create(key: str | None = None, force: bool = False) -> dict | None:
    c = cfg()
    if not c.get("enabled"):
        log.info("Top 10: off (settings.yaml -> top10.enabled)")
        return None
    key = key or month_key()
    path = edition_path(key)
    old = read_json(path, {})
    if old and not force:
        log.info("Top 10 %s already exists (status %s) — use force to remake it", key, old.get("status"))
        return old
    if old.get("status") == "published" and force:
        log.info("Top 10 %s: remaking a published edition (it goes back to review)", key)
    recs = pick(key)
    if len(recs) < int(c.get("min_items", 6)):
        log.info("Top 10 %s: only %d eligible articles, skipping", key, len(recs))
        return None
    items, issues = notes(recs, key)
    review = c.get("require_review", True)
    ed = {"month": key, "label": month_label(key), "title": c.get("title", "Top 10"),
          "status": "review" if review else "published", "created_at": now().isoformat(timespec="seconds"),
          "reviewed_by": "" if review else (c.get("reviewer") or ""), "issues": issues, "items": items}
    EDITIONS.mkdir(parents=True, exist_ok=True)
    write_json(path, ed)
    log.info("Top 10 %s created (%s): %d items, %d notes for the reviewer", key, ed["status"], len(items), len(issues))
    _summary(ed)
    return ed


def approve(key: str | None = None, reviewer: str = "") -> dict | None:
    eds = editions("review")
    if key:
        eds = [e for e in eds if e["month"] == key]
    if not eds:
        log.info("Top 10: nothing waiting for review%s", f" for {key}" if key else "")
        return None
    ed = eds[0]
    ed.update({"status": "published", "approved_at": now().isoformat(timespec="seconds"),
               "reviewed_by": reviewer or ed.get("reviewed_by") or cfg().get("reviewer") or ""})
    write_json(edition_path(ed["month"]), ed)
    log.info("Top 10 %s approved%s", ed["month"], f" (reviewed by {ed['reviewed_by']})" if ed["reviewed_by"] else "")
    announce(ed)
    return ed


def _summary(ed: dict) -> None:
    s = os.environ.get("GITHUB_STEP_SUMMARY")
    if not s:
        return
    lines = [f"## {ed['title']} — {ed['label']} ({ed['status']})", ""]
    if ed["status"] == "review":
        lines += ["Download the PDF preview under **Artifacts** below. To fix a line, edit "
                  f"`content/top10/{ed['month']}.json` on GitHub. Then run this workflow with **approve**.", ""]
    for it in ed["items"]:
        lines += [f"**{it['n']}. {it['headline']}** — {it['source']}", it["summary"],
                  f"*Why it matters:* {it['why']}" if it["why"] else "", ""]
    if ed.get("issues"):
        lines += ["### For the reviewer", *[f"- {x}" for x in ed["issues"]]]
    with open(s, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------- telling subscribers

def announce(ed: dict) -> None:
    """Newsletter draft for all subscribers: Buttondown draft (LungDaily) or an editor copy by email
    to paste into beehiiv (Metabolics Daily). Never sends on its own."""
    if not cfg().get("email_draft", True):
        return
    site = settings()["site"]
    n = settings().get("newsletter") or {}
    base = site["base_url"].rstrip("/")
    pdf = f"{base}/top10/{ed['month']}.pdf"
    subject = f"Your {ed['title']}: {ed['label']}"
    body = "\n".join([f"The ten studies of {ed['label']} we think you should not miss, in two pages.", "",
                      f"**[Download the PDF]({pdf})**", ""]
                     + [f"{it['n']}. [{it['headline']}]({it['url']})" for it in ed["items"]]
                     + ["", f"Know someone who would like it? They can get it free at {base}/top10/"])
    key = os.environ.get("BUTTONDOWN_API_KEY")
    if n.get("buttondown_username") and key:
        try:
            from .newsletter import create_email
            if create_email(key, subject, body, "draft"):
                log.info("Top 10: Buttondown draft created: %s", subject)
        except Exception as e:
            log.warning("Top 10: Buttondown draft failed: %s", e)
        return
    try:
        from . import featured
        import markdown
        fe = settings().get("featured_email") or {}
        to = n.get("editor_copy_to") or fe.get("from_address") or site.get("contact_email")
        if featured.smtp_ready(fe) and to:
            note = "<p style='background:#f4f4f4;padding:10px'><b>Ready to send.</b> Paste everything below the line into a new newsletter post.</p><hr>"
            featured.send(to, f"[Newsletter draft] {subject}", body, note + markdown.markdown(body), dict(fe, bcc=""))
            log.info("Top 10: newsletter copy emailed to %s", to)
        else:
            log.info("Top 10: no Buttondown key or SMTP secrets — announcement text is in the run summary")
    except Exception as e:
        log.warning("Top 10: editor copy failed: %s", e)
    s = os.environ.get("GITHUB_STEP_SUMMARY")
    if s:
        with open(s, "a", encoding="utf-8") as f:
            f.write(f"\n## Newsletter text\n\n**{subject}**\n\n{body}\n")


# ---------------------------------------------------------------- PDF

def _fonts() -> tuple[str, str, str]:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    try:
        for w in ("Regular", "SemiBold", "Bold"):
            if f"Inter-{w}" not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(f"Inter-{w}", str(FONTS / f"Inter-{w}.ttf")))
        return "Inter-Regular", "Inter-SemiBold", "Inter-Bold"
    except Exception as e:
        log.warning("Top 10 PDF: Inter fonts not found (%s) — using Helvetica", e)
        return "Helvetica", "Helvetica-Bold", "Helvetica-Bold"


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_pdf(ed: dict, out: Path, preview: bool = False) -> Path:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle)

    c = cfg()
    site = settings()["site"]
    domain = site["base_url"].split("://", 1)[-1].rstrip("/")
    reg, semi, bold = _fonts()
    brand = colors.HexColor(c.get("brand_color", "#0b6e73"))
    accent = colors.HexColor(c.get("accent_color", "#e4572e"))
    ink, muted = colors.HexColor("#10242b"), colors.HexColor("#5d7178")
    tint = colors.HexColor(c.get("tint_color", "#f4f8f8"))

    st = {
        "head": ParagraphStyle("h", fontName=bold, fontSize=11, leading=13.6, textColor=ink, spaceAfter=1.5),
        "meta": ParagraphStyle("m", fontName=reg, fontSize=7.4, leading=9.4, textColor=muted, spaceAfter=2.5),
        "body": ParagraphStyle("b", fontName=reg, fontSize=8.9, leading=12, textColor=ink, alignment=TA_LEFT),
        "why": ParagraphStyle("w", fontName=reg, fontSize=8.9, leading=12, textColor=ink, spaceBefore=2.5),
        "num": ParagraphStyle("n", fontName=bold, fontSize=17, leading=19, textColor=accent),
        "intro": ParagraphStyle("i", fontName=reg, fontSize=9.2, leading=12.6, textColor=ink),
    }
    L, R, T, B = 16 * mm, 16 * mm, 14 * mm, 17 * mm
    W, H = A4
    head_h = 30 * mm
    reviewer = ed.get("reviewed_by") or ""

    def decorate(canvas, doc):
        canvas.saveState()
        if doc.page == 1:
            canvas.setFillColor(brand)
            canvas.rect(0, H - head_h, W, head_h, stroke=0, fill=1)
            if LOGO.exists():
                s = 19 * mm
                canvas.setFillColor(colors.white)
                canvas.circle(L + s / 2, H - head_h / 2, s / 2 + 1.2 * mm, stroke=0, fill=1)
                canvas.drawImage(str(LOGO), L, H - head_h / 2 - s / 2, s, s, mask="auto")
            x = L + 25 * mm
            canvas.setFillColor(colors.white)
            canvas.setFont(semi, 9)
            canvas.drawString(x, H - 10.5 * mm, site["name"].upper() + "  ·  " + ed["label"].upper())
            canvas.setFont(bold, 19)
            canvas.drawString(x, H - 19 * mm, ed["title"])
            canvas.setFont(reg, 8.6)
            canvas.drawString(x, H - 24.8 * mm, f"The month's ten most important studies and decisions, in two pages  ·  {domain}")
        else:
            canvas.setFillColor(brand)
            canvas.rect(0, H - 4 * mm, W, 4 * mm, stroke=0, fill=1)
            canvas.setFillColor(muted)
            canvas.setFont(semi, 7.4)
            canvas.drawString(L, H - 10 * mm, f"{site['name']}  ·  {ed['title']}  ·  {ed['label']}")
        canvas.setStrokeColor(colors.HexColor("#e3e9eb"))
        canvas.line(L, B - 5 * mm, W - R, B - 5 * mm)
        canvas.setFillColor(muted)
        canvas.setFont(reg, 6.6)
        who = f"Reviewed by {reviewer}. " if reviewer else ""
        canvas.drawString(L, B - 9 * mm, f"Selected by {site['name']} editors from our fact-checked articles; summaries drafted with AI "
                                         f"and checked against them. {who}For information only, not medical advice.")
        canvas.drawString(L, B - 12.4 * mm, f"Every item links to the full article and its original source.  "
                                            f"Get next month's edition free: {domain}/top10")
        canvas.drawRightString(W - R, B - 12.4 * mm, f"{doc.page}")
        if preview:
            canvas.setFillColor(colors.Color(0.89, 0.34, 0.18, alpha=0.12))
            canvas.setFont(bold, 70)
            canvas.translate(W / 2, H / 2)
            canvas.rotate(35)
            canvas.drawCentredString(0, 0, "FOR REVIEW")
        canvas.restoreState()

    frame_top = T + (head_h - 6 * mm)
    doc = SimpleDocTemplate(str(out), pagesize=A4, leftMargin=L, rightMargin=R, topMargin=T, bottomMargin=B,
                            title=f"{ed['title']} — {ed['label']}", author=site["name"],
                            subject=f"{site['name']} monthly Top 10")

    story = []
    first_page_gap = frame_top - T
    story.append(Spacer(1, first_page_gap))
    hexb = c.get("brand_color", "#0b6e73")
    for it in ed["items"]:
        meta = " · ".join(x for x in [_esc(it.get("source", "")),
                                      dt.date.fromisoformat(it["date"]).strftime("%-d %b %Y") if it.get("date") else ""] if x)
        link = f'<a href="{it["url"]}" color="{hexb}">Read the article</a>'
        if it.get("source_url"):
            link += f' · <a href="{_esc(it["source_url"])}" color="{hexb}">Original source</a>'
        cell = [Paragraph(f'<a href="{it["url"]}" color="#10242b">{_esc(it["headline"])}</a>', st["head"]),
                Paragraph(f"{meta}  ·  {link}" if meta else link, st["meta"]),
                Paragraph(_esc(it["summary"]), st["body"])]
        if it.get("why"):
            cell.append(Paragraph(f'<font name="{bold}" color="{hexb}">Why it matters: </font>{_esc(it["why"])}', st["why"]))
        t = Table([[Paragraph(str(it["n"]), st["num"]), cell]], colWidths=[11 * mm, W - L - R - 11 * mm])
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                               ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
        story.append(KeepTogether([t, Spacer(1, 3.2 * mm)]))
        line = Table([[""]], colWidths=[W - L - R], rowHeights=[0.1])
        line.setStyle(TableStyle([("LINEABOVE", (0, 0), (-1, -1), 0.4, colors.HexColor("#e3e9eb"))]))
        story += [line, Spacer(1, 3.2 * mm)]
    story = story[:-2]
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.build(story, onFirstPage=decorate, onLaterPages=decorate)
    return out


def build_files(out_dir: Path) -> list[dict]:
    """Called by build.py: PDFs for every published edition + latest.pdf. Returns the editions."""
    eds = editions()
    for i, ed in enumerate(eds):
        try:
            pdf = render_pdf(ed, out_dir / f"{ed['month']}.pdf")
            if i == 0:
                (out_dir / "latest.pdf").write_bytes(pdf.read_bytes())
        except Exception as e:   # a broken PDF must never stop the site build
            log.warning("Top 10 PDF %s failed: %s", ed.get("month"), e)
    return eds


def preview(key: str | None, out_dir: Path) -> list[Path]:
    """PDFs of editions waiting for review (marked FOR REVIEW), for the workflow run's artifacts."""
    out = []
    for ed in editions("review"):
        if key and ed["month"] != key:
            continue
        out.append(render_pdf(ed, out_dir / f"{ed['month']}-for-review.pdf", preview=True))
    return out
