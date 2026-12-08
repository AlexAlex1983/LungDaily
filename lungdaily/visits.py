"""Website visitor counts from GoatCounter, saved to data/visits.json.

Needs the secret GOATCOUNTER_API_KEY (GoatCounter -> Settings -> API -> new key with
"Read statistics" permission). Without it this does nothing. Never stops a run.

data/visits.json:
  updated_at, site, today, last_7_days, last_30_days,
  days: {"YYYY-MM-DD": visitors}  (last 30 days, Europe/Berlin is not applied: GoatCounter's own days)
  top_pages_7d: [{path, title, visitors}]  (top 10)
"""
from __future__ import annotations

import datetime as dt
import os

import requests

from .util import DATA, iso, log, now, read_json, settings, write_json

VISITS = DATA / "visits.json"


def _get(base: str, key: str, path: str, params: dict) -> dict:
    r = requests.get(f"{base}{path}", params=params, timeout=30,
                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    r.raise_for_status()
    return r.json()


def update() -> dict | None:
    key = os.environ.get("GOATCOUNTER_API_KEY", "").strip()
    code = (settings().get("site") or {}).get("goatcounter", "")
    if not key or not code:
        log.info("Visits: no GOATCOUNTER_API_KEY or site.goatcounter, skipped")
        return None
    base = f"https://{code}.goatcounter.com/api/v0"
    today = now().date()
    start30, start7 = today - dt.timedelta(days=29), today - dt.timedelta(days=6)
    try:
        tot = _get(base, key, "/stats/total", {"start": start30.isoformat(), "end": today.isoformat()})
        days = {}
        for s in tot.get("stats") or []:
            day = str(s.get("day", ""))[:10]
            if day:
                days[day] = int(s.get("daily") or 0)
        hits = _get(base, key, "/stats/hits", {"start": start7.isoformat(), "end": today.isoformat(), "limit": 10})
        top = [{"path": h.get("path", ""), "title": h.get("title", ""), "visitors": int(h.get("count") or 0)}
               for h in (hits.get("hits") or [])][:10]
    except (requests.RequestException, ValueError, TypeError, AttributeError) as e:
        log.error("Visits: GoatCounter API failed: %s", e)
        return None
    last7 = sum(v for d, v in days.items() if d >= start7.isoformat())
    out = {
        "updated_at": iso(now()),
        "site": f"https://{code}.goatcounter.com",
        "today": days.get(today.isoformat(), 0),
        "last_7_days": last7,
        "last_30_days": int(tot.get("total") or sum(days.values())),
        "days": dict(sorted(days.items())),
        "top_pages_7d": top,
    }
    if out != {**read_json(VISITS, {}), "updated_at": out["updated_at"]}:
        write_json(VISITS, out)
    log.info("Visits: today %d, last 7 days %d, last 30 days %d", out["today"], last7, out["last_30_days"])
    return out


def safe_update() -> None:
    try:
        update()
    except Exception as e:   # never stop the pipeline over stats
        log.error("Visits update failed: %s", e)
