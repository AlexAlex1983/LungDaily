"""Shared helpers: paths, config, JSON state, dates, slugs."""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import unicodedata
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
DATA = ROOT / "data"
POSTS = ROOT / "content" / "posts"

logging.basicConfig(level=os.environ.get("LUNGDAILY_LOG", "INFO"), format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("lungdaily")


def load_yaml(name: str) -> dict:
    with open(CONFIG / name, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def settings() -> dict:
    return load_yaml("settings.yaml")


def read_json(path: Path, default):
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, default=str)
    tmp.replace(path)


def now() -> dt.datetime:
    fixed = os.environ.get("LUNGDAILY_NOW")  # for tests
    if fixed:
        return parse_date(fixed)
    return dt.datetime.now(dt.timezone.utc)


def parse_date(value) -> dt.datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = value / 1000 if value > 1e11 else value
        return dt.datetime.fromtimestamp(ts, dt.timezone.utc)
    s = str(value).strip()
    if s.isdigit():
        return parse_date(int(s))
    s = s.replace("Z", "+00:00")
    for fn in (dt.datetime.fromisoformat,):
        try:
            d = fn(s)
            return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            pass
    from email.utils import parsedate_to_datetime
    try:
        d = parsedate_to_datetime(s)
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        pass
    for fmt in ("%Y %b %d", "%Y %b", "%Y/%m/%d", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt).replace(tzinfo=dt.timezone.utc)
        except ValueError:
            pass
    return None


def iso(d: dt.datetime | None) -> str:
    return d.astimezone(dt.timezone.utc).isoformat(timespec="seconds") if d else ""


def slugify(text: str, maxlen: int = 70) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:maxlen].rstrip("-") or "item"


def norm_text(s: str) -> str:
    """Normalise text for verbatim-quote checks."""
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", s).strip()


def word_count(s: str) -> int:
    return len(re.findall(r"\w+", s or ""))


def focus_keys(flag: str = "focus") -> set[str]:
    """X handles, LinkedIn URLs and names of voices marked `<flag>: true` in voices.yaml
    (focus = owner priority; lived_experience = patient advocates / people living with a lung condition)."""
    keys = set()
    for v in load_yaml("voices.yaml").get("voices", []):
        if v.get(flag):
            for k in [v.get("x"), (v.get("linkedin") or "").rstrip("/"), v.get("name")] + list(v.get("aliases") or []):
                if k:
                    keys.add(k.lower())
    return keys


def is_focus(src: dict, keys: set[str] | None = None, flag: str = "focus") -> bool:
    """True if an item / article source comes from a focus voice (or another voices.yaml flag)."""
    keys = focus_keys(flag) if keys is None else keys
    vals = [src.get("author_handle"), (src.get("author_url") or "").rstrip("/"), src.get("author_name")]
    return any(v and v.lower().lstrip("@") in keys for v in vals)


def top10_live(cfg: dict | None = None) -> bool:
    """True when social posts should invite to the free monthly Top 10 PDF (settings top10.social_cta)
    and at least one edition is out."""
    t = (cfg or settings()).get("top10") or {}
    if not (t.get("enabled") and t.get("social_cta")):
        return False
    from .top10 import latest
    return latest() is not None


def signup_label() -> str:
    return "Free monthly Top 10 studies (PDF)" if top10_live() else "Free weekly digest"


def signup_url(source: str) -> str:
    """Newsletter sign-up page tagged with utm_source (x / linkedin / bluesky), so sign-ups can be counted by source.
    The /top10/ page once a Top 10 edition is out (top10.social_cta). "" when the newsletter or
    settings newsletter.social_signup is off."""
    cfg = settings()
    n = cfg.get("newsletter") or {}
    if not (n.get("enabled") and n.get("social_signup") and n.get("buttondown_username")):
        return ""
    base = cfg["site"]["base_url"].rstrip("/")
    if top10_live(cfg):
        return f"{base}/top10/?utm_source={source}&utm_medium=social"
    return f"{base}/newsletter/?utm_source={source}&utm_medium=social"


def signup_line(source: str) -> str:
    """"Free weekly digest: <link>" for social posts ("" when off)."""
    url = signup_url(source)
    return f"{signup_label()}: {url}" if url else ""
