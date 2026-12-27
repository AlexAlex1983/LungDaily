"""Find the people behind each article so LungDaily's LinkedIn posts can tag them.

LinkedIn needs a hidden member id (urn:li:person:...) for a person tag. Make's LinkedIn connection
may not look ids up (403 on /rest/vanityUrl, tested 22 Dec 2026), so there are two routes:

* Daily email (always): for articles shared on the page since the last email, look up the first and
  last author (or the people named in a news story), keep only profiles whose name AND institution fit,
  and email them to the editor, who tags each person once in the post.
  linkedin_share.learn_tags() then remembers them for good.
* Zernio (optional, author_tags.zernio_posts): can turn a profile link into an id, but LinkedIn ids
  are specific to each connected app (tested 22 Dec 2026), so its ids work only in posts Zernio sends.
  All authors of the paper are looked up; an article with a new, clearly matched person is posted once
  through Zernio; the tag reader then learns the id that works in Make, and Make tags them from then on.

New names are looked up with the Brave Search API (secret BRAVE_API_KEY; public search results only). Without
the key, at the monthly cap or when a search fails, posts simply go out without new tags.

This repository and its run logs are public: names, profile links and unconfirmed matches are never
logged or saved. Only confirmed people go to data/linkedin_people.json, with their affiliation.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html as _html
import os
import re
import unicodedata
from urllib.parse import quote, unquote

import requests

from .util import DATA, POSTS, load_yaml, log, now, parse_date, read_json, settings, write_json

# The daily job and the pipeline can run at the same time, so each writes only its own files
# (a git conflict could lose the pipeline's "already posted" state).
STATE = DATA / "author_tags.json"            # daily job
AFFILS = DATA / "author_affils.json"         # daily job: {urn: {"affils": [...]}} or {"checked": true}
ZPEOPLE = DATA / "zernio_people.json"       # pipeline: people already tagged through Zernio (ids valid only there)
SISTER = DATA / "author_sister.json"        # daily job: people the sister site can already tag
AUTO = DATA / "author_tags_auto.json"        # pipeline (Zernio posts)
BRAVE = "https://api.search.brave.com/res/v1/web/search"
ZERNIO = "https://zernio.com/api/v1"

_TITLES = {"dr", "prof", "professor", "mr", "mrs", "ms", "mx", "sir", "dame"}
_DEGREES = {"md", "phd", "mph", "msc", "mbbs", "mbchb", "frcp", "drph", "mba", "facp", "fccp", "ms", "mha", "rn"}
# words that say nothing about WHICH institution it is
_GENERIC = set("""university universite universitaet universitat universidad universita universidade universitario
universitaria hospital hospitals hospitalier clinic clinics clinical college school faculty institute institut instituto
istituto center centre centro department division section unit group research medical medicine medicina health healthcare
sciences science national international state foundation trust nhs general royal public academic teaching first second
third affiliated people respiratory pulmonary critical care lung chest thoracic disease diseases internal epidemiology
the of and for de la le du des di da do del der und fuer fur et at in on a an el los las inc ltd llc gmbh
united kingdom states usa america china japan germany france spain italy canada australia india brazil
netherlands sweden denmark norway switzerland austria korea south north east west new""".split())


# --- names and institutions -------------------------------------------------------------------------

def _ascii(s: str) -> str:
    s = s.replace("ß", "ss").replace("ø", "o").replace("Ø", "O").replace("ł", "l").replace("Ł", "L")
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def _fold(s: str) -> str:
    return _ascii(s).lower()


def name_parts(full: str) -> list[str]:
    """'Prof. Juan C. Celedón, MD' -> ['juan', 'c', 'celedon']."""
    w = re.findall(r"[a-z]+", _fold(full.split(",")[0]).replace("'", "").replace(".", " "))
    while w and w[0] in _TITLES:
        w.pop(0)
    while len(w) > 2 and w[-1] in _DEGREES:
        w.pop()
    return w


def _plain(parts: list[str]) -> list[str]:
    """Doenz = Dönz: one spelling for names written with ae/oe/ue or an umlaut."""
    return [re.sub(r"([aou])e", r"\1", p) if len(p) > 3 else p for p in parts]


def same_name(a: str, b: str) -> bool:
    """Same first and last name; middle names may be missing or shortened, but must not disagree.
    A first name that is only an initial never matches."""
    x, y = _plain(name_parts(a)), _plain(name_parts(b))
    if len(x) < 2 or len(y) < 2 or x[0] != y[0] or x[-1] != y[-1] or len(x[0]) < 2:
        return False
    m, n = sorted((x[1:-1], y[1:-1]), key=len)
    it = iter(n)
    return all(any(p.startswith(q) or q.startswith(p) for q in it) for p in m)


def place_words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", _fold(s)) if len(w) > 2 and w not in _GENERIC}


def initials(full: str) -> str:
    """'M Kerr', 'MJ Kerr' or 'M. J. Kerr' -> 'm'; '' when the first name is written out."""
    w = [x for x in full.split(",")[0].replace(".", " ").split() if _fold(x) not in _TITLES]
    if len(w) < 2 or not (w[0].isalpha() and w[0].isupper() and len(w[0]) <= 3):
        return ""
    return _fold(w[0])[0]


def initial_name(a: str, b: str) -> bool:
    """'M Kerr' could be 'Mark Kerr' (same surname, the full first name starts with the initial).
    Weak on its own: use only together with a matching institution."""
    i, x, y = initials(a), _plain(name_parts(a)), _plain(name_parts(b))
    return bool(i) and len(x) >= 2 and len(y) >= 2 and x[-1] == y[-1] and len(y[0]) >= 2 and y[0][0] == i


# An institution matches only by its whole name ("University of Leeds" = "Leeds University"): a shared city or
# department is not enough, and "University of Hong Kong" is not "Chinese University of Hong Kong".
_KINDS = [("univ", "university"), ("hospi", "hospital"), ("hopita", "hospital"), ("ospedal", "hospital"), ("klini", "clinic"),
          ("clinic", "clinic"), ("cliniq", "clinic"), ("institu", "institute"), ("istitut", "institute"), ("cent", "center"),
          ("zentrum", "center"), ("colleg", "college"), ("school", "school"), ("foundation", "foundation"), ("academ", "academy"),
          ("akadem", "academy"), ("laborator", "laboratory"), ("agenc", "agency"), ("ministr", "ministry"), ("council", "council"),
          ("societ", "society"), ("associat", "association"), ("organi", "organization")]
_KIND_WORDS = {k for _, k in _KINDS} | {"mc", "umc", "trust", "nhs"}
_SMALL = set("the of and for de la le du des di da do del der und fuer et at in on a an el los las".split())
_TAIL = {"nhs", "trust", "foundation", "health", "healthcare", "system", "medicine", "medical", "inc", "ltd", "llc", "plc", "gmbh"}
_FIELDS = {"medicine", "medical", "health", "public", "nursing", "pharmacy", "dentistry"}
_UNIT = {"department", "dept", "departments", "division", "section", "unit", "service", "school", "faculty", "program", "programme"}
_ROLES = set("""professor prof assistant associate senior chief lead head director deputy chair president ceo cmo founder physician
doctor dr md phd consultant pulmonologist researcher scientist fellow lecturer student candidate manager officer editor
journalist nurse specialist experience education clinical adjunct emeritus visiting former working works""".split())


def _kind(w: str) -> str:
    if w in ("central", "academic") or w.startswith(("centur", "clinical", "associate")):
        return w
    return next((k for start, k in _KINDS if w.startswith(start)), w)


def _tokens(s: str) -> list[str]:
    return [_kind(w) for w in re.findall(r"[a-z0-9]+", _fold(s.replace("'", "")))]


def _institution(seg: str) -> list[str]:
    """The institution's own name in one part of an affiliation: 'Johns Hopkins University School of Medicine'
    -> [johns, hopkins, university]; [] for a department or a place."""
    raw = _tokens(seg)
    w = [x for x in raw if x not in _SMALL]
    if not w or raw[0] in _UNIT:
        return []
    for i, x in enumerate(w):
        if i and x in _UNIT and set(w[:i]) & _KIND_WORDS:
            w = w[:i]
            break
    if w[0] == "university" and w[-2:] == ["college", "medicine"] and len(w) > 3:      # University of Cincinnati College of Medicine
        w = w[:-2]
    while len(w) > 2 and w[-1] in _TAIL and w[-2] != "school" and set(w[:-1]) & (_KIND_WORDS - _TAIL):
        w.pop()
    return w if set(w) & _KIND_WORDS and place_words(" ".join(w)) - _KIND_WORDS else []


# short names people use on their profiles instead of the full one
_ALIASES = {frozenset(full.split()): [a.split() for a in short.split(",")] for full, short in {
    "lausanne university hospital": "chuv,center hospital university vaudois", "university lausanne": "unil",
    "geneva university hospital": "hug", "university hospital zurich": "usz", "university college london": "ucl",
    "kings college london": "kcl", "london school hygiene tropical medicine": "lshtm", "university california san francisco": "ucsf",
    "university california los angeles": "ucla", "university california san diego": "ucsd", "massachusetts general hospital": "mgh",
    "massachusetts institute technology": "mit", "national institute health": "nih", "icahn school medicine mount sinai": "mount sinai",
    "university north carolina chapel hill": "unc chapel hill"}.items()}
_ACRONYM = re.compile(r"\(\s*([A-Z][A-Za-z]*[A-Z][A-Za-z]*(?:-[A-Z]+)?)\s*\)")


def _split_affil(affil: str) -> list[str]:
    """Parts of an affiliation. 'Lausanne University Hospital and University of Lausanne' are two institutions,
    'Hospital for Tuberculosis and Pulmonary Diseases' is one."""
    out = []
    for seg in re.split(r"[;,|]|\.\s|\s[-\u2013\u2014]\s", affil):
        both = re.split(r"(?i)\s+(?:and|&|et|und)\s+", seg)
        out += both if len(both) > 1 and all(_institution(x) for x in both) else [seg]
        # no comma: 'Institute of Microbiology University of Lausanne'
        for x in both:
            m = re.match(r"(?i)\s*(?:department|division|institute|school|faculty|cent(?:er|re))\s+(?:of|for)\s.*?\s(univ\w*\s+(?:of|de|di)\s.+)", x)
            if m:
                out.append(m.group(1))
    return [x for x in out if x.strip()]


def institutions(affil: str) -> list[list[str]]:
    """Every name by which one of the affiliation's institutions may appear on a profile."""
    out = _institutions(affil)
    for i in list(out):
        out += _ALIASES.get(frozenset(i), [])
        if len(i) in (3, 4) and i[-2:] == ["school", "medicine"] or len(i) == 3 and i[1:] == ["medical", "school"]:
            out.append(i[:i.index("school") if i[-1] == "medicine" else 1] + ["university"])      # Yale School of Medicine
    # a research unit given with its full, telling name: 'MRC/Wits Rural Public Health and Health Transitions Research Unit'
    for seg in re.split(r"[;,|]", re.sub(r"\([^)]*\)", " ", affil or "")):
        w = [x for x in _tokens(seg) if x not in _SMALL]
        if len(w) >= 4 and w[0] not in _UNIT and len(place_words(seg) - _KIND_WORDS) >= 3:
            out.append(w)
    if out:     # 'Swiss Institute of Technology (EPFL)', 'National Teaching Hospital (CNHU-PPC)'
        for seg in re.split(r"[;,|]", affil or ""):
            if _institution(re.sub(r"\([^)]*\)", " ", seg)):
                for a in _ACRONYM.findall(seg):
                    if len(a) > 2:
                        out += [_tokens(a)] + ([[a.split("-")[0].lower()]] if "-" in a and len(a.split("-")[0]) > 2 else [])
    return [i for n, i in enumerate(out) if i not in out[:n]]


def _institutions(affil: str) -> list[list[str]]:
    # commas inside a name: "University of California, San Francisco" is one campus
    affil = re.sub(r"(?i)(university of california)\s*,\s*", r"\1 ", re.sub(r"\([^)]*\)", " ", affil or ""))
    segs = _split_affil(affil)
    found = [(i, x) for i, x in ((_institution(x), x) for x in segs) if i]
    # 'Institute of General Practice' exists in many places: use it only when nothing better is given
    topic = lambda x: re.match(r"(?i)\s*(institute|cent(er|re)|college|clinic)\s+(of|for)\b", x)
    out = [i for i, x in found if not topic(x)] or [i for i, _ in found]
    if not out:         # a company: 'Medical Affairs, GSK, London', 'AstraZeneca', 'Novartis Pharma AG'; never a bare place
        firm = lambda x: (re.fullmatch(r"[A-Z]{3,6}|[A-Z][a-z]+[A-Z]\w+", x) and x not in ("USA", "UAE", "PRC", "ROC", "KSA")
                          or re.search(r"(?i)\s(inc|ltd|llc|plc|gmbh|ag|pharma|pharmaceuticals)\.?$", x))
        out = [w for x in segs if firm(x.strip()) for w in [[t for t in _tokens(x) if t not in _SMALL and t not in _TAIL]] if w]
    return out


def has_institution(affil: str, text: str) -> bool:
    """Does the text name one of the affiliation's institutions in full? A profile's 'Location: ...' does not count."""
    text = re.sub(r"(?i)\blocation:[^\u00b7|\n]*", " | ", text or "")
    text = re.sub(r"(?i)(university of california)\s*,\s*", r"\1 ", text)
    want = institutions(affil)
    for seg in re.split(r"[;,|:()\u00b7\n]|\.\s|\s[-\u2013\u2014]\s", text):
        raw = re.findall(r"[A-Za-z0-9]+", _ascii(seg.replace("'", "")))
        words = [(n, x, _kind(x.lower())) for n, x in enumerate(raw) if x.lower() not in _SMALL]
        for inst in want:
            for i in range(len(words) - len(inst) + 1):
                part = words[i:i + len(inst)]
                if sorted(x[2] for x in part) != sorted(inst):
                    continue
                if len(inst) == 1:       # an acronym: EPFL, GSK
                    if part[0][1].islower() or len(inst[0]) < 4 and not part[0][1].isupper():
                        continue
                    return True
                before = words[i - 1] if i else None      # 'New' York University, 'Chinese' University of ...
                turned = inst[0] in _KIND_WORDS or [x[2] for x in part] != inst      # 'Neurology Yale University' is fine
                longer = turned and before and before[0] >= part[0][0] - 1 and before[1][0].isupper() and before[2] not in _ROLES
                rest = [w.lower() for w in raw[part[-1][0] + 1:part[-1][0] + 3]]     # Hong Kong University 'of Science', not College 'of Medicine'
                other = rest[:1] == ["of"] and rest[1:] and rest[1] not in _FIELDS and part[-1][2] in _KIND_WORDS
                if not longer and not other:
                    return True
    return False


def same_institution(a: str, b: str) -> bool:
    return _fold(a) == _fold(b) or has_institution(a, b) or has_institution(b, a)


def clean_affil(s: str) -> str:
    """Affiliation without e-mail addresses, short enough to keep."""
    s = re.sub(r"(?i)electronic address:?", "", s or "")
    s = re.sub(r"\S+@\S+", "", s)
    return " ".join(s.split()).strip(" .;,")[:220]


# --- who is involved in an article ------------------------------------------------------------------

def cap_authors(authors: list[dict], most: int = 50) -> list[dict]:
    """All authors; of a very long list the first ones and the last (senior) one."""
    return authors if len(authors) <= most else authors[:most - 1] + authors[-1:]


def paper_authors(rec: dict, fetch: bool = False) -> list[dict]:
    """[{name, affil}] in paper order. Older articles have no list yet: fetch=True asks PubMed again."""
    src = rec.get("source") or {}
    ex = src.get("extra") or {}
    if ex.get("authors"):
        return ex["authors"]
    if fetch and src.get("source") == "pubmed":
        from .sources import pubmed
        pmid = str(src.get("id") or "").split(":")[-1]
        item = pubmed.fetch_one(pmid) if pmid.isdigit() else None
        return ((item or {}).get("extra") or {}).get("authors") or []
    return []


def involved(rec: dict, limit: int = 2, fetch: bool = False, everyone: bool = False) -> list[dict]:
    """People to look up: first and last author of a paper (everyone=True: all authors), else the people a story names.
    [{name, affil, evidence, lead}] — evidence is the text an institution must appear in; lead = first or last author.
    Authors without an institution on the paper are left out: nobody could be matched surely."""
    authors = paper_authors(rec, fetch)
    if authors:
        picked = authors[:1] + (authors[-1:] if len(authors) > 1 else [])
        if everyone:        # first and last author first, so they win if a limit is reached
            picked += authors[1:-1]
        lead = {id(a) for a in picked[:2]}
        return [{"name": a["name"], "affil": a["affil"], "evidence": a["affil"], "lead": id(a) in lead}
                for a in picked if place_words(a.get("affil") or "")][:limit]
    if (rec.get("source") or {}).get("source") == "pubmed":
        return []
    body = " ".join([rec.get("headline", ""), rec.get("dek", ""), rec.get("body", "")])
    return [{"name": p, "affil": "", "evidence": body, "lead": False} for p in rec.get("people") or [] if len(name_parts(p)) > 1][:limit]


def _cfg() -> dict:
    return settings().get("author_tags") or {}


def sister_sync() -> int:
    """Copy the people the sister site (author_tags.sister_repo) can tag. Both sites post through the same Make and
    Zernio connections, so the ids work on both and nobody has to be looked up twice."""
    repo = str(_cfg().get("sister_repo") or "")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return 0
    got = {}
    for name in ("linkedin_people", "author_affils", "zernio_people"):
        try:
            r = requests.get(f"https://raw.githubusercontent.com/{repo}/main/data/{name}.json", timeout=30)
            got[name] = r.json() if r.status_code == 200 else {}
        except (requests.RequestException, ValueError):
            got[name] = {}
    if not isinstance(got["linkedin_people"], dict) or not got["linkedin_people"]:
        return 0        # not reachable: keep the last copy
    people = {u: {"linkedin_name": p["linkedin_name"], "aliases": p.get("aliases") or [],
                  "affils": (p.get("affils") or []) + ((got["author_affils"].get(u) or {}).get("affils") or [])}
              for u, p in got["linkedin_people"].items() if str(u).startswith("urn:li:person:") and p.get("linkedin_name")}
    write_json(SISTER, {"people": people, "zernio": got["zernio_people"]})
    return len(people)


# --- finding a new author's public profile with the Brave Search API --------------------------------------

_near: list = []    # profiles of the last search with the right name but no sure institution
_failed = 0         # searches that failed in this run


def _brave_used(state: dict) -> tuple[int, bool]:
    """(searches made this month by both jobs, paused because the free credit ran out)."""
    month = now().strftime("%Y-%m")
    if state.get("brave_month") != month:
        state.update(brave_month=month, brave=0, brave_paused=False)
    others = [s for s in (read_json(STATE, {}), read_json(AUTO, {}))
              if s.get("brave_month") == month and s.get("role") != state.get("role")]
    return (int(state.get("brave", 0)) + sum(int(s.get("brave", 0)) for s in others),
            bool(state.get("brave_paused")) or any(s.get("brave_paused") for s in others))


def _month_part() -> float:
    """Share of the month gone by (0-1), counted in days from the 1st."""
    t = now()
    nxt = (t.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return t.day / (nxt - dt.timedelta(days=1)).day


def brave_query(person: dict) -> str:
    """Name and the shortest name of the institution, without quotes: a middle name or an accent on the profile
    must not hide it. judge() checks the results strictly."""
    w = [x for x in re.sub(r"[.\"]", " ", person["name"].split(",")[0]).split() if _fold(x) not in _TITLES | _DEGREES]
    last = " ".join(w[-2:]) if len(w) > 2 and _fold(w[-2]) in _SMALL | {"van", "von", "ter", "al"} else w[-1]      # Du Toit
    who = last if initials(person["name"]) else f"{w[0]} {last}"
    inst = min(institutions(person.get("affil") or ""), key=len, default=[])
    return " ".join(x for x in (who, " ".join(inst), "site:linkedin.com/in") if x)


def candidate(row: dict) -> dict | None:
    """A search result that is a profile: 'Jane Doe - Professor - University of Leeds | LinkedIn'."""
    plain = lambda t: _html.unescape(re.sub(r"<[^>]+>", "", str(t or "")))
    m = re.match(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/([^/?#]+)", str(row.get("url") or ""))
    parts = [x.strip() for x in re.split(r"\s+[-\u2013\u2014|\u00b7]\s+", plain(row.get("title"))) if x.strip() and x.strip().lower() != "linkedin"]
    if not m or not parts:
        return None
    text = " | ".join([plain(row.get("title")), plain(row.get("description"))] + [plain(x) for x in row.get("extra_snippets") or []])
    # only the profile's own title, experience and education count: the rest can be a post about someone else
    own = [" - ".join(parts[1:])] + re.findall(r"(?i)\b(?:experience|education|exp\u00e9rience|formation|berufserfahrung|ausbildung):([^\u00b7|\n\u2026]*)", text)
    return {"name": parts[0], "url": f"https://www.linkedin.com/in/{unquote(m.group(1))}/", "headline": " - ".join(parts[1:]),
            "org": parts[-1] if len(parts) > 1 else "", "text": text, "own": " | ".join(own)}


def _named_in(org: str, story: str) -> bool:
    """Does a news story name this organisation? 'Engineer' or 'Leeds' at the end of a profile title is none:
    it must be an institution, or a name written exactly so with two words or inner capitals (AstraZeneca, GSK)."""
    if _institution(org):
        return has_institution(org, story)
    return bool(place_words(org) - _ROLES and (" " in org or re.search(r"\w[A-Z]", org))
                and re.search(rf"(?<!\w){re.escape(org)}(?!\w)", story))


def judge(person: dict, rows: list[dict]) -> list[dict]:
    """Profiles whose name fits and whose search result names the paper's institution (for a news story: the
    organisation in the profile's title is one the article names). Initials count only for paper authors."""
    out = []
    _near.clear()
    for c in filter(None, (candidate(r) for r in rows if isinstance(r, dict))):
        full = same_name(person["name"], c["name"])
        double = person["name"].split(",")[0].split()[-1:]       # Boillat-Blanco is not Blanco
        if double and "-" in double[0] and not set(name_parts(double[0])) <= set(name_parts(c["name"])):
            full = False
        if person.get("affil"):
            ok = (full or initial_name(person["name"], c["name"])) and has_institution(person["affil"], c["own"])
        else:
            where = " ".join(re.findall(r"(?i)\blocation:([^\u00b7|\n]*)", c["text"])).lower()
            ok = full and c["org"].lower() not in where and _named_in(c["org"], person["evidence"])
        if ok and c["url"].lower() not in {o["url"].lower() for o in out}:
            out.append(c)
        elif full and not ok:
            _near.append(c)
    return out


def search(person: dict, state: dict) -> list[dict] | None:
    """Matching profiles, or None when no search was made (no key, monthly cap, credit used up, error),
    so posting simply goes on without new tags."""
    global _failed
    key = (os.environ.get("BRAVE_API_KEY") or "").strip()
    if not key or _failed >= 2:
        return None
    (used, paused), cap = _brave_used(state), int(_cfg().get("brave_max_per_month", 0))
    if paused or used >= cap:
        return None
    if not person.get("lead", True) and used >= cap * _month_part():
        return None     # others only while the month is on pace, so first and last authors never run short
    if len(name_parts(person["name"])) < 2 or (person.get("affil") and not institutions(person["affil"])):
        return []
    if initials(person["name"]) and not person.get("affil"):
        return []
    import time
    state["brave"] = int(state.get("brave", 0)) + 1
    try:
        for wait in (2, 0):
            r = requests.get(BRAVE, params={"q": brave_query(person), "count": 10}, timeout=20,
                             headers={"X-Subscription-Token": key, "Accept": "application/json"})
            if r.status_code != 429 or not wait or _credit_gone(r):
                break
            time.sleep(wait)        # more than one search a second
        if _credit_gone(r):
            state["brave_paused"] = True
            log.warning("Author tags: Brave's free credit is used up (%s), no more searches this month", r.status_code)
            return None
        if r.status_code in (401, 403):
            _failed = 2
        r.raise_for_status()
        rows = ((r.json() or {}).get("web") or {}).get("results") or []
    except (requests.RequestException, ValueError, AttributeError) as e:
        _failed += 1        # after two failures no more searches in this run
        log.warning("Author tags: Brave search failed (%s)", getattr(getattr(e, "response", None), "status_code", type(e).__name__))
        return None
    time.sleep(1.1)
    return judge(person, rows)


def _credit_gone(r) -> bool:
    return r.status_code == 402 or (r.status_code in (403, 429) and any(w in r.text.lower() for w in ("quota", "credit", "balance", "usage")))


# --- people already known ---------------------------------------------------------------------------

def _blocked() -> set[str]:
    acfg, opt = settings().get("amplify") or {}, load_yaml("optout.yaml")
    return ({str(x).strip().lower() for x in acfg.get("linkedin_never_tag") or []}
            | {n.lower() for n in opt.get("names") or []}
            | {u.lower().rstrip("/") for u in opt.get("linkedin_urls") or []})


def is_blocked(name: str, url: str = "") -> bool:
    from .linkedin_share import _tag_hash, match_name
    b = _blocked()
    return bool({name.lower(), match_name(name).lower(), url.lower().rstrip("/"), _tag_hash(name), _tag_hash(match_name(name))} & b)


def match_saved(name: str, affil: str, voices: list[dict], paper: bool = True) -> dict | None:
    """The one saved person who fits, or None (nobody, or more than one so it is not sure).
    Same full name, and the institutions agree where both are known; or initials plus the same institution."""
    names = lambda v: [n for n in [v.get("name", ""), v.get("linkedin_name", "")] + list(v.get("aliases") or []) if n]
    sure, likely = {}, {}
    for v in voices:
        full = any(same_name(name, n) for n in names(v))
        have = [a for a in v.get("affils") or [] if place_words(a)]
        if any(same_institution(a, affil) for a in have) and (full or any(initial_name(name, n) for n in names(v))):
            sure[v["linkedin_person_urn"]] = v
        elif full and (not paper or not have and place_words(affil) or "affils" not in v):
            likely[v["linkedin_person_urn"]] = v
    best = sure or likely
    return next(iter(best.values())) if len(best) == 1 else None


def known(name: str, affil: str = "") -> str:
    """'yes' = will be tagged; 'elsewhere' = same name on file but not surely this person; '' = new."""
    from .linkedin_share import learned_voices
    voices = [v for v in load_yaml("voices.yaml").get("voices", []) if v.get("linkedin_person_urn")] + learned_voices()
    if match_saved(name, affil, voices, bool(affil)):
        return "yes"
    return "elsewhere" if any(same_name(name, n) for v in voices for n in [v["name"], v.get("linkedin_name", "")] + list(v.get("aliases") or []) if n) else ""


def zernio_known(p: dict) -> tuple[str, str] | None:
    """(LinkedIn name, Zernio's id) of a person tagged through Zernio before."""
    had = {**(read_json(SISTER, {}).get("zernio") or {}), **read_json(ZPEOPLE, {})}
    v = match_saved(p["name"], p["affil"], [{**e, "name": e["linkedin_name"], "linkedin_person_urn": u} for u, e in had.items()], bool(p["affil"]))
    return (v["linkedin_name"], v["linkedin_person_urn"]) if v else None


def add_affils(recs: list[dict], limit: int = 25) -> int:
    """Give hand-tagged people the affiliation from the paper they were tagged on: the article must
    name them and be published in the 4 days before the tag was learned."""
    from .linkedin_share import PEOPLE_FILE
    people, store = read_json(DATA / PEOPLE_FILE, {}), read_json(AFFILS, {})
    done = 0
    cache: dict[str, list[dict]] = {}
    for urn, p in people.items():
        learned = parse_date(p.get("learned_at"))
        if p.get("affils") or urn in store or not learned:
            continue
        missing = False
        for rec in recs:
            pub = parse_date(rec.get("published_at"))
            if (rec.get("source") or {}).get("source") != "pubmed" or not pub or not (
                    dt.timedelta(0) <= learned - pub <= dt.timedelta(days=4)):
                continue
            if rec["slug"] not in cache:
                if len(cache) >= limit:
                    write_json(AFFILS, store)
                    return done
                cache[rec["slug"]] = paper_authors(rec, fetch=True)
            missing = missing or not cache[rec["slug"]]      # PubMed did not answer: try again tomorrow
            hit = next((a for a in cache[rec["slug"]] if a.get("affil") and same_name(a["name"], p.get("linkedin_name", ""))), None)
            if hit:
                store[urn] = {"affils": [hit["affil"]]}
                done += 1
                break
        else:
            if not missing:
                store[urn] = {"checked": True}
    if store:
        write_json(AFFILS, store)
    return done


# --- optional: first post about a new person via Zernio --------------------------------------------------------------

def _zernio(path: str, **params) -> dict:
    r = requests.get(f"{ZERNIO}{path}", params=params, timeout=60,
                     headers={"Authorization": f"Bearer {os.environ['ZERNIO_API_KEY'].strip()}"})
    r.raise_for_status()
    return r.json()


def zernio_test() -> bool:
    """Log whether the automatic route is usable (no names, ids or profile links in the log)."""
    if not (os.environ.get("ZERNIO_API_KEY") or "").strip():
        log.warning("Zernio test: secret ZERNIO_API_KEY is not set")
        return False
    post_key = (os.environ.get("ZERNIO_POST_KEY") or "").strip()
    if post_key:        # a read only: nothing is posted
        try:
            r = requests.get(f"{ZERNIO}/accounts", timeout=60, headers={"Authorization": f"Bearer {post_key}"})
            log.info("Zernio test: posting key accepted: %s (%s)", r.ok, r.status_code)
        except requests.RequestException as e:
            log.warning("Zernio test: posting key check failed (%s)", type(e).__name__)
    else:
        log.info("Zernio test: secret ZERNIO_POST_KEY is not set")
    try:
        acc = _zernio("/accounts")
    except (requests.RequestException, ValueError) as e:
        log.warning("Zernio test: account list failed (%s)", getattr(getattr(e, "response", None), "status_code", type(e).__name__))
        return False
    rows = acc.get("accounts") or acc.get("data") or [] if isinstance(acc, dict) else acc
    log.info("Zernio test: %d account(s), platforms %s, fields %s", len(rows), sorted({str(a.get("platform")) for a in rows}),
             sorted({k for a in rows for k in a})[:40])
    for v in [v for v in load_yaml("voices.yaml").get("voices", []) if v.get("linkedin_person_urn") and "/in/" in (v.get("linkedin") or "")]:
        for a in [a for a in rows if str(a.get("platform", "")).lower() == "linkedin"]:
            try:
                d = _zernio(f"/accounts/{a.get('_id') or a.get('id')}/linkedin-mentions", url=v["linkedin"])
                log.info("Zernio test: known person: id matches %s, name matches %s, warning %s", d.get("urn") == v["linkedin_person_urn"],
                         d.get("displayName") == v.get("linkedin_name"), bool(d.get("warning")))
            except (requests.RequestException, ValueError) as e:
                r = getattr(e, "response", None)
                code = ""
                try:
                    code = str(r.json().get("code") or "")[:60] if r is not None else ""
                except ValueError:
                    pass
                log.info("Zernio test: known person: lookup failed (%s %s)", getattr(r, "status_code", type(e).__name__), code)
    return True


def _account() -> str | None:
    """Zernio's id for the connected LungDaily LinkedIn page."""
    acc = _zernio("/accounts")
    rows = acc.get("accounts") or acc.get("data") or [] if isinstance(acc, dict) else acc
    return next((a.get("_id") or a.get("id") for a in rows if str(a.get("platform", "")).lower() == "linkedin"), None)


def zernio_mention(account: str, url: str, expect: str) -> tuple | None:
    """(exact LinkedIn name, Zernio's id) for a profile; () = no tag possible; None = no answer.
    Only valid in posts sent by Zernio."""
    try:
        d = _zernio(f"/accounts/{account}/linkedin-mentions", url=url)
    except (requests.RequestException, ValueError):
        return None
    urn, name = str(d.get("urn") or ""), str(d.get("displayName") or "")
    if not urn.startswith("urn:li:person:") or d.get("warning") or not same_name(name, expect):
        return ()
    return name, urn


def _key(rec: dict, name: str) -> str:
    return hashlib.sha256(f"{rec['slug']}|{_fold(name)}".encode()).hexdigest()[:16]


def _missed(p: dict) -> str:
    """Anonymous mark for 'searched, no sure profile' (this repository is public)."""
    return hashlib.sha256(f"v2|{_fold(p['name'])}|{' '.join(sorted(place_words(p['affil'])))}".encode()).hexdigest()[:16]


def _missed_lately(p: dict, state: dict) -> bool:
    """Searched lately without a sure profile, by this job or the other one (so no name is searched twice)."""
    marks = [parse_date((s.get("missed") or {}).get(_missed(p))) for s in (state, read_json(STATE, {}), read_json(AUTO, {}))]
    return any(d and now() - d < dt.timedelta(days=float(_cfg().get("search_again_days", 90))) for d in marks)


def _mark_missed(p: dict, state: dict) -> None:
    state["missed"] = dict(list({**(state.get("missed") or {}), _missed(p): now().isoformat(timespec="seconds")}.items())[-5000:])


def remember_zernio(pl: dict) -> None:
    """After the post is out: keep Zernio's ids of the people tagged in it, so they are not searched again."""
    store = read_json(ZPEOPLE, {})
    for name, urn, affil in pl["people"]:
        e = store.setdefault(urn, {"linkedin_name": name, "affils": []})
        if affil and affil not in e["affils"]:
            e["affils"] = (e["affils"] + [affil])[-5:]
    write_json(ZPEOPLE, store)


def plan(rec: dict, url: str, hashtags: list[str], limit: int, state: dict) -> dict | None:
    """The post Zernio should publish because it can tag someone new, or None (then Make posts as usual).
    All authors who are not saved are looked up. Zernio needs its own id even for people Make can tag; with
    author_tags.search_saved_people they are looked up once for it, when the paper has someone new to tag.
    If Zernio could not tag more people than Make, Make posts."""
    from .linkedin_share import learned_voices, linkedin_mentions, plain_text
    people = [p for p in involved(rec, int(_cfg().get("zernio_people_per_article", 50)), fetch=True, everyone=True)
              if not is_blocked(p["name"])]
    fresh = [p for p in people if known(p["name"], p["affil"]) != "yes"]
    if not [p for p in fresh if _key(rec, p["name"]) not in state.get("tried", []) and not _missed_lately(p, state)]:
        return None
    account = _account()
    if not account:
        return None
    by_make = linkedin_mentions(rec, limit)
    links = [v for v in load_yaml("voices.yaml").get("voices", []) + learned_voices()
             if v.get("linkedin_person_urn") and "/in/" in (v.get("linkedin") or "")]
    new, missed, got = [], [], {}
    n_search, n_found = int(state.get("brave", 0)), 0
    for p in fresh + [p for p in people if p not in fresh]:
        is_new = p in fresh
        v = None if is_new else match_saved(p["name"], p["affil"], links, bool(p["affil"]))
        prof = {"name": p["name"], "url": v["linkedin"], "headline": ""} if v else None
        m = zernio_known(p)
        if m:
            prof = {"name": m[0], "url": "", "headline": "tagged before"}
        elif not prof and not _missed_lately(p, state) and (is_new or new and _cfg().get("search_saved_people")):
            found = search(p, state)
            state["tried"] = (state.get("tried", []) + [_key(rec, p["name"])])[-1000:]
            if found and len(found) == 1 and not is_blocked(found[0]["name"], found[0]["url"]):
                prof = found[0]
                n_found += 1
            elif found is not None:
                _mark_missed(p, state)
        if prof and not m:
            m = zernio_mention(account, prof["url"], prof["name"])
            if m == () and is_new:        # LinkedIn gives no tag for this profile: do not search it again next time
                _mark_missed(p, state)
        if m and not is_blocked(m[0]) and m[1] not in {x[1] for x in got.values()}:
            got[people.index(p)] = (*m, p["affil"])
            if is_new:
                new.append((*m, prof, p))
        else:
            missed.append(p["name"])
    tagged = [got[i] for i in sorted(got)][:limit]       # paper order: first and last author first
    tags = [(n, u) for n, u, _ in tagged]
    log.info("Author tags: %d people on this article, %d saved before, %d searches, %d sure profiles found, %d can be tagged via Zernio",
             len(people), len(people) - len(fresh), max(0, int(state.get("brave", 0)) - n_search), n_found, len(tags))
    if not new or len(tags) <= sum(":person:" in m[1] for m in by_make):
        remember_zernio({"people": tagged})     # surely matched, just not tagged this time: no second search
        return None
    tags += [(n, u) for n, u, _ in by_make if ":organization:" in u]
    parts = plain_text(rec, url, hashtags).split("\n\n")
    at = next((i for i, x in enumerate(parts) if x.startswith("Read more: ")), len(parts))
    parts.insert(at, "Featuring: " + " ".join(f"@[{n}]({u})" for n, u in tags[:limit]))
    text = "\n\n".join(parts)
    if len(text) > 2900:        # never cut a tag in half
        return None
    return {"account": account, "text": text, "new": new, "missed": missed, "people": tagged}


def publish(pl: dict, image_url: str) -> str:
    """'sent' | 'refused' (certainly not on LinkedIn) | 'unclear' (time-out, still processing)."""
    org = str((settings().get("amplify") or {}).get("linkedin_org_id") or "")
    try:
        r = requests.post(f"{ZERNIO}/posts", timeout=120, headers={"Authorization": f"Bearer {os.environ['ZERNIO_POST_KEY'].strip()}"},
                          json={"content": pl["text"], "publishNow": True, "mediaItems": [{"type": "image", "url": image_url}],
                                "platforms": [{"platform": "linkedin", "accountId": pl["account"],
                                               "platformSpecificData": {"organizationUrn": f"urn:li:organization:{org}"}}]})
    except requests.ConnectTimeout:
        return "refused"
    except requests.RequestException:
        return "unclear"
    if 400 <= r.status_code < 500 and r.status_code not in (408, 409):
        code = ""
        try:
            code = str(r.json().get("code") or "")[:60]
        except (ValueError, AttributeError):
            pass
        log.warning("Zernio refused the post (%s %s)", r.status_code, code)
        return "refused"
    try:
        d = r.json()
        one = ((d.get("post") or d).get("platforms") or [{}])[0]
        status = str(one.get("status") or "").lower()
        if r.ok and status == "published":
            return "sent"
        if r.ok and status == "failed":
            log.warning("Zernio: LinkedIn did not accept the post")
            return "refused"
    except (ValueError, AttributeError, IndexError, TypeError):
        pass
    return "unclear"


def on_page(rec: dict) -> bool | None:
    """Is this article among the page's latest posts? None when the page could not be read."""
    from .linkedin_share import page_posts
    raw = page_posts()
    if not raw or "commentary" not in raw:
        return None
    flat = lambda t: re.sub(r"[^a-z0-9]+", "", _fold(t.replace("\\u2019", "").replace("\\n", " ")))
    return flat(rec["headline"])[:60] in flat(raw)


def post_new_people(rec: dict, url: str, image_url: str, hashtags: list[str], limit: int) -> str | None:
    """'zernio' = posted there; 'wait' = unclear, look again next run; None = Make should post.
    One post per person is enough: the tag reader then learns the id Make can use."""
    if not (_cfg().get("enabled") and _cfg().get("zernio_posts") and (os.environ.get("ZERNIO_API_KEY") or "").strip()
            and (os.environ.get("ZERNIO_POST_KEY") or "").strip()):
        return None
    if rec.get("zernio_unclear"):
        res = "unclear"
    else:
        state = {**read_json(AUTO, {}), "role": "auto"}
        try:
            pl = plan(rec, url, hashtags, limit, state)
        except Exception as e:      # nothing sent yet, so Make can safely post
            log.warning("Author tags: no Zernio post (%s)", type(e).__name__)
            pl = None
        write_json(AUTO, state)
        if not pl:
            return None
        res = publish(pl, image_url)
        log.info("Author tags: Zernio post with %d person tag(s), %d of them new: %s", len(pl["people"]), len(pl["new"]), res)
        if res == "sent":
            remember_zernio(pl)
        if res == "unclear":
            import time
            time.sleep(60)
    if res == "unclear":
        seen = on_page(rec)
        rec["zernio_unclear"] = rec.get("zernio_unclear", 0) + 1
        # the page could not be read: never risk a second post, give up after a few runs
        res = "sent" if seen or (seen is None and rec["zernio_unclear"] >= 4) else "wait" if seen is None else "refused"
        if res != "wait":
            rec.pop("zernio_unclear")
    return {"sent": "zernio", "wait": "wait"}.get(res)


# --- one supervised test post ---------------------------------------------------------------------------

def _digest(slug: str, text: str) -> str:
    return hashlib.sha256(f"{slug}|{text}".encode()).hexdigest()[:20]


def _test_plan(rec: dict, cfg_all: dict) -> tuple[dict | None, str]:
    from .amplify import HASHTAGS
    base, acfg = cfg_all["site"]["base_url"].rstrip("/"), cfg_all["amplify"]
    tags = [HASHTAGS[t][1:] for t in rec.get("tags") or [] if t in HASHTAGS][: int(acfg.get("linkedin_hashtags", 3))]
    state = {**read_json(AUTO, {}), "role": "auto", "tried": []}
    pl = plan(rec, f"{base}/news/{rec['slug']}/", tags, int(acfg.get("linkedin_max_mentions", 5)), state)
    write_json(AUTO, {**state, "tried": (read_json(AUTO, {}).get("tried") or [])})
    return pl, f"{base}/cards/{rec['slug']}.png"


def test_prepare(slug: str = "", tries: int = 8) -> bool:
    """Find a paper that was never shared on LinkedIn and has a new author with one clear profile;
    email the exact post to the editor. Nothing is published. The log shows only its approval code."""
    from . import featured
    cfg_all = settings()
    recs = [r for r in (read_json(p, {}) for p in POSTS.glob("*.json")) if r.get("status") == "published"
            and "linkedin" not in (r.get("shared") or {}) and (r.get("source") or {}).get("source") == "pubmed"
            and (parse_date(r.get("published_at")) or now()) < now() - dt.timedelta(hours=40)]
    recs.sort(key=lambda r: r.get("published_at", ""), reverse=True)
    log.info("Zernio test post: %d papers never shared on LinkedIn", len(recs))
    if slug:
        recs = [r for r in recs if r["slug"] == slug]
    for rec in recs[:tries]:
        pl, image = _test_plan(rec, cfg_all)
        if not pl:
            continue
        code = _digest(rec["slug"], pl["text"])
        who = "\n".join(f"- {p['name']} ({p['affil']}) -> {c['name']} | {c['headline']} | {c['url']}" for _, _, c, p in pl["new"])
        body = f"TEST POST FOR APPROVAL. Nothing has been published.\n\nArticle: {rec['slug']}\nCode: {code}\nPicture: {image}\n\nNew people:\n{who}\n\nNo single sure profile:\n{chr(10).join('- ' + n for n in pl['missed']) or '- none'}\n\n===== POST =====\n{pl['text']}\n===== END ====="
        fe = {**(cfg_all.get("featured_email") or {}), "bcc": ""}
        ok = featured.smtp_ready(fe) and featured.send(fe.get("from_address", "editor@lungdaily.org"), "LungDaily: LinkedIn test post for approval",
                                                      body, "<pre style='white-space:pre-wrap'>" + _html.escape(body) + "</pre>", fe)
        log.info("Zernio test post: %s, %d new tag(s), %d without a sure profile, code %s, email sent: %s", rec["slug"], len(pl["new"]), len(pl["missed"]), code, ok)
        return bool(ok)
    log.info("Zernio test post: no suitable article found")
    return False


def test_send(slug: str, code: str) -> bool:
    """Publish the approved test post, only if it is still word for word what was approved."""
    import time
    from .linkedin_share import image_ready, learn_tags
    path = POSTS / f"{slug}.json"
    rec = read_json(path, {}) if re.fullmatch(r"[0-9a-z-]+", slug) else {}
    if not rec or "linkedin" in (rec.get("shared") or {}):
        log.warning("Zernio test post: article not found or already shared")
        return False
    if not (os.environ.get("ZERNIO_POST_KEY") or "").strip():
        log.warning("Zernio test post: secret ZERNIO_POST_KEY is not set")
        return False
    # A repeated search can return other profiles, so the approved post itself is used when it is on file.
    ok = read_json(DATA / "zernio_approved.json", {})
    if ok.get("slug") == slug and _digest(slug, ok.get("text", "")) == code:
        base = settings()["site"]["base_url"].rstrip("/")
        pl = {"account": _account(), "text": ok["text"], "people": ok["people"], "new": [(n, "", {}, {}) for n in ok["new"]]}
        image = f"{base}/cards/{slug}.png"
    else:
        pl, image = _test_plan(rec, settings())
    if not pl or not pl["account"] or _digest(slug, pl["text"]) != code:
        log.warning("Zernio test post: the text is not the approved one any more, not sent")
        return False
    if not image_ready(image):
        return False
    before = {u for u in read_json(DATA / "linkedin_people.json", {})}
    res = publish(pl, image)
    time.sleep(60)
    seen = on_page(rec)
    log.info("Zernio test post: %s, seen on the page: %s", res, seen)
    if res == "refused":
        return False
    rec.setdefault("shared", {}).update({"linkedin": "zernio", "linkedin_at": now().isoformat(timespec="seconds")})
    write_json(path, rec)
    remember_zernio(pl)
    learn_tags(force=True)
    people = read_json(DATA / "linkedin_people.json", {})
    got = [n for n, _, _, _ in pl["new"] if any(same_name(n, p.get("linkedin_name", "")) for u, p in people.items() if u not in before)]
    log.info("Zernio test post: Make learned %d of %d new people", len(got), len(pl["new"]))
    return True


# --- the daily email --------------------------------------------------------------------------------

def check(slug: str) -> bool:
    """Look up all authors of one article again and email the result to the editor. Nothing is posted; the log
    shows counts only."""
    from . import featured
    rec = read_json(POSTS / f"{slug}.json", {}) if re.fullmatch(r"[0-9a-z-]+", slug or "") else {}
    if not rec:
        log.warning("Author check: article not found")
        return False
    state = {**read_json(STATE, {}), "role": "daily"}
    before, rows, n = int(state.get("brave", 0)), [], {"sure": 0, "several": 0, "name only": 0, "nobody": 0, "saved": 0, "not searched": 0}
    account, tags = _account(), 0
    for p in involved(rec, int(_cfg().get("zernio_people_per_article", 50)), fetch=True, everyone=True):
        if is_blocked(p["name"]):
            continue
        if known(p["name"], p["affil"]) == "yes" or zernio_known(p):
            n["saved"] += 1
            continue
        _near.clear()
        found = search(dict(p, lead=True), state)
        kind = ("not searched" if found is None else "sure" if len(found) == 1 else "several" if found else "name only" if _near else "nobody")
        n[kind] += 1
        tags += bool(kind == "sure" and account and zernio_mention(account, found[0]["url"], found[0]["name"]))
        rows.append(f"[{kind}] {p['name']} ({p['affil']})\n" + "".join(
            f"    {mark} {c['name']} | {c['headline']} | {c['url']}\n        {c['text'][:300]}\n"
            for mark, cs in (("FITS", found or []), ("name fits, institution not confirmed:", _near)) for c in cs))
    write_json(STATE, state)
    log.info("Author check: %s, %d can be tagged, %d searches", ", ".join(f"{k} {v}" for k, v in n.items()), tags, int(state.get("brave", 0)) - before)
    fe = {**(settings().get("featured_email") or {}), "bcc": ""}
    body = f"Author check: {rec['headline']}\nNothing was posted or tagged.\n\n" + "\n".join(rows)
    ok = featured.smtp_ready(fe) and featured.send(_cfg().get("to") or fe.get("from_address", "editor@lungdaily.org"), f"LinkedIn author check: {n['sure']} sure",
                                                  body, "<pre style='white-space:pre-wrap'>" + _html.escape(body) + "</pre>", fe)
    log.info("Author check: email sent: %s", ok)
    return bool(ok)


def run(force: bool = False) -> bool:
    cfg_all, cfg = settings(), _cfg()
    if not cfg.get("enabled"):
        return False
    state = {**read_json(STATE, {}), "role": "daily"}
    recs = [r for r in (read_json(p, {}) for p in POSTS.glob("*.json")) if r.get("status") == "published"]
    log.info("Author tags: %d people from the sister site", sister_sync())
    log.info("Author tags: affiliation added for %d known people", add_affils(recs))
    since = max(parse_date(state.get("last_at")) or now() - dt.timedelta(hours=26), now() - dt.timedelta(hours=72))
    if force:
        since = now() - dt.timedelta(hours=26)
    shared = [r for r in recs if (parse_date((r.get("shared") or {}).get("linkedin_at")) or since) > since]
    # papers first: their affiliations make the match reliable
    shared.sort(key=lambda r: (not paper_authors(r) and (r.get("source") or {}).get("source") != "pubmed", -float(r.get("score") or 0)))
    room = int(cfg.get("max_searches_per_day", 12))
    blocks, n_found, n_people = [], 0, 0
    for rec in shared:
        rows = []
        for p in involved(rec, int(cfg.get("people_per_article", 2)), fetch=True):
            k = known(p["name"], p["affil"])
            if k == "yes" or is_blocked(p["name"]) or _missed_lately(p, state) or zernio_known(p):
                continue
            found = None
            if room > 0:
                room -= 1
                found = search(p, state)
                if found is not None and len(found) != 1:
                    _mark_missed(p, state)
            found = [c for c in found or [] if not is_blocked(c["name"], c["url"])]
            if not found and not p["affil"]:
                continue        # a name from a news story with no fitting profile: nothing useful to say
            rows.append((p, found, k))
            n_people += 1
            n_found += bool(found)
        if rows:
            blocks.append((rec, rows))
    log.info("Author tags: %d article(s) shared, %d new people, %d with a fitting profile, %d searches this month",
             len(shared), n_people, n_found, _brave_used(state)[0])
    sent = False
    if blocks:
        from . import featured
        fe = {**(cfg_all.get("featured_email") or {}), "bcc": ""}
        if featured.smtp_ready(fe):
            text, html = compose(blocks, cfg_all)
            subject = f"LinkedIn tags: {n_found} author profile{'s' if n_found != 1 else ''} found ({now().strftime('%a %-d %b')})"
            sent = featured.send(cfg.get("to") or fe.get("from_address", "editor@lungdaily.org"), subject, text, html, fe)
            log.info("Author tags: email sent: %s", sent)
        else:
            log.info("Author tags: SMTP secrets missing, no email")
    if sent or not blocks:
        state["last_at"] = now().isoformat(timespec="seconds")
    write_json(STATE, state)
    return sent


def compose(blocks: list, cfg_all: dict) -> tuple[str, str]:
    base = cfg_all["site"]["base_url"].rstrip("/")
    page = f"https://www.linkedin.com/company/{(cfg_all.get('amplify') or {}).get('linkedin_org_id', '')}/admin/page-posts/published/"
    how = ("Open the post on the LungDaily page, choose Edit, type @ and the name, and pick the person from LinkedIn's list. "
           "Use the full name. Once is enough: later articles naming them are tagged automatically.")
    e = _html.escape
    t = [how, f"Page posts: {page}", ""]
    h = [f"<p>{e(how)}</p><p><a href='{e(page)}'>Open the LungDaily page posts</a></p>"]
    for rec, rows in blocks:
        url = f"{base}/news/{rec['slug']}/"
        t += [rec["headline"], url]
        h.append(f"<h3 style='margin:22px 0 6px;font-size:16px'><a href='{e(url)}'>{e(rec['headline'])}</a></h3><ul>")
        for p, found, k in rows:
            t.append(f"- {p['name']}" + (f" ({p['affil']})" if p["affil"] else ""))
            h.append(f"<li><b>{e(p['name'])}</b>" + (f"<br><span style='color:#555'>{e(p['affil'])}</span>" if p["affil"] else ""))
            if k == "elsewhere":
                note = "Someone with this name is on file at another institution, so no automatic tag. Tag by hand if it is the same person."
                t.append(f"    {note}")
                h.append(f"<br>{e(note)}")
            for c in found:
                t.append(f"    Likely: {c['name']} — {c['headline']} — {c['url']}")
                h.append(f"<br>Likely: <a href='{e(c['url'])}'>{e(c['name'])}</a> — {e(c['headline'])}")
            if not found:
                s = f"https://www.linkedin.com/search/results/people/?keywords={quote(p['name'])}"
                t.append(f"    No sure match. Search: {s}")
                h.append(f"<br>No sure match. <a href='{e(s)}'>Search LinkedIn</a>")
            h.append("</li>")
        t.append("")
        h.append("</ul>")
    return "\n".join(t), "<div style='font-family:-apple-system,Segoe UI,Arial,sans-serif;font-size:15px;line-height:1.45'>" + "".join(h) + "</div>"
