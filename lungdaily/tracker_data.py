"""Structured tracker data: LungDaily's own, citable dataset (/data/).

Every published Approvals & Trials or Policy & Air article gets one structured entry:
  kind      approval | readout | policy | air
  date      when the event happened, if the article states it (else the date we reported it)
  country   where it applies (or "Global")
  body      the regulator / government / organisation acting
  subject   the drug, device, trial, policy, law or standard
  condition the disease area
  outcome   one value from a fixed list per kind (no free text)
  summary   the article's fact-checked dek (no new AI text)

Claude (the cheap triage model) only READS the article and fills the fields; code then keeps a field
only if it appears in the article text, so nothing that is not in the fact-checked article reaches
the dataset. Results are cached in data/tracker.json (one entry per slug, re-done when the version
changes). Published as /data/lungdaily-tracker.csv and .json (licence in settings.yaml -> tracker).
"""
from __future__ import annotations

import csv
import io
import json
import re

from .util import DATA, POSTS, log, norm_text, now, parse_date, read_json, settings, write_json

CACHE = DATA / "tracker.json"
VERSION = 1
CATEGORIES = ("approvals", "policy")
KIND_LABELS = {"approval": "Regulatory decision", "readout": "Trial readout",
               "policy": "Health policy", "air": "Air-quality policy"}
OUTCOMES = {
    "approval": ["approved", "conditionally approved", "label expanded", "recommended for approval",
                 "filing accepted", "priority review / designation", "rejected", "withdrawn", "other"],
    "readout": ["met primary endpoint", "did not meet primary endpoint", "mixed results", "results reported",
                "trial started", "trial stopped", "other"],
    "policy": ["adopted / enacted", "announced", "proposed / consultation", "funding committed",
               "strategy / report published", "court ruling", "repealed / weakened", "other"],
}
OUTCOMES["air"] = OUTCOMES["policy"]
FIELDS = ["id", "kind", "kind_label", "date", "date_basis", "country", "body", "subject", "condition",
          "outcome", "summary", "headline", "article_url", "source_url", "published"]
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september",
          "october", "november", "december"]

SYSTEM = """You read one fact-checked news article from LungDaily (respiratory health) and fill a tracker row.
Use ONLY what the article states. Copy names exactly as written in the article. Leave a field "" if
the article does not state it. Never guess, infer or add knowledge.
Fields:
- "kind": "approval" (a regulator's decision, filing, designation or recommendation on a drug/device/vaccine),
  "readout" (results of a named clinical trial, or a trial starting/stopping),
  "policy" (a government, parliament, court, WHO/UN or health-system policy, law, strategy, programme or funding on lung health, tobacco or vaping),
  "air" (a law, standard, plan, ruling or funding on air quality / air pollution),
  or "none" (anything else: commentary, research without a policy or regulatory act, people news).
- "date": the date the event happened as YYYY-MM-DD, ONLY if the article gives the day and month; else "".
- "country": the country or territory it applies to, as written; "Global" for WHO/UN-wide acts; "" if not stated.
- "body": the regulator, government, ministry, court, agency or organisation acting (e.g. "FDA", "European Commission").
- "subject": the drug, device, vaccine, trial name, policy, law or standard (short, as written).
- "condition": the disease or area (e.g. "COPD", "asthma", "non-small cell lung cancer", "air pollution").
- "outcome": exactly one of the allowed values for the kind (given below).
Return ONLY JSON: {"kind": "...", "date": "", "country": "", "body": "", "subject": "", "condition": "", "outcome": ""}"""


def _article_text(p: dict) -> str:
    return norm_text(" ".join([p.get("headline", ""), p.get("dek", ""), p.get("body", "")]))


def _in_text(value: str, text: str) -> bool:
    v = norm_text(value)
    if not v:
        return False
    if v in text:
        return True
    # tolerate punctuation/hyphen differences ("non-small cell" vs "non small cell")
    simp = lambda s: re.sub(r"[^a-z0-9]+", " ", s).strip()
    return simp(v) in simp(text)


def _date_in_text(d: str, text: str) -> bool:
    """True if the article names that day and month ("18 November", "November 18", "Nov 18", "18 Nov")."""
    try:
        y, m, day = (int(x) for x in d.split("-"))
    except ValueError:
        return False
    if not (1 <= m <= 12):
        return False
    month, short = MONTHS[m - 1], MONTHS[m - 1][:3]
    pats = [rf"\b{day}(?:st|nd|rd|th)? (?:of )?(?:{month}|{short})\b", rf"\b(?:{month}|{short})\.? {day}(?:st|nd|rd|th)?\b"]
    return any(re.search(p, text) for p in pats) or d in text


def validate(raw: dict, p: dict) -> dict:
    """Keep only fields supported by the article; returns {'kind': 'none'} when nothing usable is left."""
    kind = str((raw or {}).get("kind") or "none").strip().lower()
    if kind not in KIND_LABELS:
        return {"kind": "none"}
    text = _article_text(p)
    out = {"kind": kind}
    for f in ("body", "subject", "condition"):
        v = str(raw.get(f) or "").strip()
        out[f] = v if _in_text(v, text) else ""
    c = str(raw.get("country") or "").strip()
    out["country"] = c if (_in_text(c, text) or (c == "Global" and kind in ("policy", "air"))) else ""
    o = str(raw.get("outcome") or "").strip().lower()
    out["outcome"] = o if o in OUTCOMES[kind] else "other"
    pub = parse_date(p.get("published_at"))
    d = str(raw.get("date") or "").strip()
    ev = parse_date(d) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) else None
    if ev and pub and ev.year >= 2000 and ev.date() <= pub.date() and (pub - ev).days <= 400 and _date_in_text(d, text):
        out["date"], out["date_basis"] = d, "event"
    else:
        out["date"], out["date_basis"] = (pub.date().isoformat() if pub else ""), "reported"
    if not (out["body"] or out["subject"]):
        return {"kind": "none"}
    return out


def _fake(p: dict) -> dict:
    """Offline test stand-in: first known regulator/agency word in the headline."""
    h = p.get("headline", "")
    for body in ("FDA", "EMA", "European Commission", "WHO", "NICE", "Ministry of Health"):
        if body.lower() in h.lower():
            kind = "approval" if body in ("FDA", "EMA", "European Commission") else "policy"
            return {"kind": kind, "date": "", "country": "", "body": body, "subject": "", "condition": "",
                    "outcome": "approved" if kind == "approval" else "announced"}
    return {"kind": "none"}


def extract(p: dict) -> dict:
    from .llm import ask_json
    allowed = "\n".join(f"- {k}: {', '.join(v)}" for k, v in OUTCOMES.items() if k != "air") + "\n- air: same as policy"
    user = (f"Allowed outcome values:\n{allowed}\n\nARTICLE\nHeadline: {p.get('headline', '')}\nDek: {p.get('dek', '')}\n"
            f"Category: {p.get('category', '')}\nPublished: {p.get('published_at', '')}\n\n{p.get('body', '')}")
    raw = ask_json("triage", SYSTEM, user, fake=lambda: _fake(p))
    return validate(raw if isinstance(raw, dict) else {}, p)


def candidates(posts: list[dict]) -> list[dict]:
    return [p for p in posts if p.get("status") == "published" and p.get("category") in CATEGORIES]


def update(max_new: int | None = None) -> int:
    """Extract rows for published tracker-category articles not yet in the cache (newest first)."""
    cfg = settings().get("tracker") or {}
    if not cfg.get("enabled", True):
        return 0
    max_new = int(max_new if max_new is not None else cfg.get("max_per_run", 12))
    cache = read_json(CACHE, {})
    posts = [read_json(f, {}) for f in POSTS.glob("*.json")]
    todo = [p for p in candidates(posts) if (cache.get(p["slug"]) or {}).get("v") != VERSION]
    todo.sort(key=lambda p: p.get("published_at", ""), reverse=True)
    done = 0
    for p in todo[:max_new]:
        try:
            row = extract(p)
        except Exception as e:   # keep going; it is retried next run
            log.warning("Tracker: extraction failed for %s: %s", p["slug"], e)
            continue
        row["v"] = VERSION
        row["at"] = now().isoformat(timespec="seconds")
        cache[p["slug"]] = row
        done += 1
    if done:
        write_json(CACHE, cache)
    left = len(todo) - done
    log.info("Tracker: %d new row(s)%s", done, f", {left} still to do" if left > 0 else "")
    return done


def rows(posts: list[dict], base: str) -> list[dict]:
    """Dataset rows for live posts (build.load_posts() output), newest event first."""
    cache = read_json(CACHE, {})
    out = []
    for p in posts:
        r = cache.get(p["slug"])
        if not r or r.get("kind") not in KIND_LABELS:
            continue
        src = p.get("source") or {}
        out.append({
            "id": _stable_id(p["slug"]),
            "kind": r["kind"], "kind_label": KIND_LABELS[r["kind"]], "date": r.get("date", ""),
            "date_basis": r.get("date_basis", "reported"), "country": r.get("country", ""), "body": r.get("body", ""),
            "subject": r.get("subject", ""), "condition": r.get("condition", ""), "outcome": r.get("outcome", ""),
            "summary": p.get("dek", ""), "headline": p.get("headline", ""),
            "article_url": f"{base}/news/{p['slug']}/", "source_url": src.get("url", ""),
            "published": p["date"].date().isoformat(), "post": p,
        })
    out.sort(key=lambda r: (r["date"], r["published"]), reverse=True)
    return out


def _stable_id(slug: str) -> str:
    """Short id that never changes for an article: LD-YYYYMMDD-xxxx (crc of the slug)."""
    import zlib
    return f"LD-{slug[:10].replace('-', '')}-{zlib.crc32(slug.encode()) % 65536:04x}"


def to_csv(rs: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FIELDS, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for r in rs:
        w.writerow(r)
    return buf.getvalue()


def to_json(rs: list[dict], site: dict, base: str) -> str:
    cfg = settings().get("tracker") or {}
    return json.dumps({
        "name": f"{site['name']} respiratory policy & regulatory tracker",
        "url": f"{base}/data/", "license": cfg.get("license_url", ""), "generated": now().isoformat(timespec="seconds"),
        "fields": FIELDS, "rows": [{k: r[k] for k in FIELDS} for r in rs],
    }, ensure_ascii=False, indent=1)


def month_rows(rs: list[dict], key: str) -> list[dict]:
    """Rows whose article was published in month 'YYYY-MM'."""
    return [r for r in rs if r["published"].startswith(key)]
