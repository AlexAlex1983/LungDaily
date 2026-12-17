"""X (Twitter) recent search, API v2. Needs X_BEARER_TOKEN.

Two kinds of query:
  * voices:   (from:a OR from:b ...) -is:retweet           — everything tracked people post
  * keywords: (COPD OR asthma ...) lang:en -is:retweet -is:reply — topic discovery
since_id is stored per query so each run only pays for new posts.
"""
from __future__ import annotations

import os

import requests

from ..util import DATA, iso, load_yaml, log, parse_date, read_json, settings, write_json
from ..reshares import _since_id_ok
from . import make_item

SEARCH_URL = "https://api.x.com/2/tweets/search/recent"
STATE = DATA / "x_state.json"
MAX_QUERY = 500  # stay under 512-char limit


def _chunks(prefix_terms: list[str], suffix: str) -> list[str]:
    queries, cur = [], []
    for t in prefix_terms:
        trial = "(" + " OR ".join(cur + [t]) + ") " + suffix
        if len(trial) > MAX_QUERY and cur:
            queries.append("(" + " OR ".join(cur) + ") " + suffix)
            cur = [t]
        else:
            cur.append(t)
    if cur:
        queries.append("(" + " OR ".join(cur) + ") " + suffix)
    return queries


def build_queries() -> list[tuple[str, str]]:
    voices = [v["x"] for v in load_yaml("voices.yaml").get("voices", []) if v.get("x")]
    keywords = load_yaml("topics.yaml").get("keywords", [])
    out = [("voices", q) for q in _chunks([f"from:{h}" for h in voices], "-is:retweet")]
    from ..awareness import x_queries
    out += [("awareness", q) for q in x_queries()]   # e.g. #WorldCOPDDay in the days around it
    out += [("keywords", q) for q in _chunks(keywords, "lang:en -is:retweet -is:reply")]
    people_q = (load_yaml("topics.yaml").get("people_query") or "").strip()
    if people_q:   # appointments, awards, obituaries — feeds the People section
        out.append(("people", f"{people_q} lang:en -is:retweet -is:reply"))
    return out


def collect(kinds: set[str] | None = None) -> list[dict]:
    """kinds: only run these query kinds (e.g. {"voices"}); None = all."""
    token = (os.environ.get("X_BEARER_TOKEN") or "").strip()
    if not token:
        log.info("X: no X_BEARER_TOKEN, skipping")
        return []
    lim = settings()["limits"]
    state = read_json(STATE, {})
    items: list[dict] = []
    headers = {"Authorization": f"Bearer {token}"}
    queries = [(k, q) for k, q in build_queries() if kinds is None or k in kinds]
    for kind, q in queries[: lim["x_max_queries_per_run"]]:
        params = {
            "query": q,
            "max_results": max(10, min(100, int((lim.get("x_max_results_by_kind") or {}).get(
                kind, lim["x_max_results_per_query"])))),
            "tweet.fields": "created_at,public_metrics,author_id,lang,note_tweet,entities",
            "expansions": "author_id",
            "user.fields": "name,username,description,verified,public_metrics",
        }
        # A query with no new posts for a week keeps an old since_id; X answers 400 to those, the state
        # would never advance and the query would fail on every run. Start afresh instead.
        if state.get(q) and _since_id_ok(state[q]):
            params["since_id"] = state[q]
        try:
            r = requests.get(SEARCH_URL, headers=headers, params=params, timeout=30)
            if r.status_code == 402:
                log.error("X: 402 — pay-per-use credits exhausted. Refill credits for the app's account.")
                break
            if r.status_code == 429:
                log.warning("X: rate limited, stopping X collection this run")
                break
            r.raise_for_status()
        except requests.RequestException as e:
            log.warning("X query failed (%s): %s", kind, e)
            continue
        data = r.json()
        users = {u["id"]: u for u in data.get("includes", {}).get("users", [])}
        try:
            from ..follow import note_candidates
            note_candidates(list(users.values()))
        except Exception as e:  # never let follow bookkeeping break collection
            log.warning("follow candidates: %s", e)
        newest = data.get("meta", {}).get("newest_id")
        if newest:
            state[q] = newest
        for t in data.get("data", []):
            u = users.get(t.get("author_id"), {})
            text = (t.get("note_tweet") or {}).get("text") or t.get("text", "")
            m = t.get("public_metrics", {})
            links = [e.get("expanded_url") for e in (t.get("entities") or {}).get("urls", []) if e.get("expanded_url")]
            items.append(
                make_item(
                    "x",
                    t["id"],
                    url=f"https://x.com/{u.get('username', 'i')}/status/{t['id']}",
                    text=text,
                    author_name=u.get("name", ""),
                    author_handle=u.get("username", ""),
                    author_url=f"https://x.com/{u.get('username')}" if u.get("username") else "",
                    author_headline=u.get("description", ""),
                    published_at=iso(parse_date(t.get("created_at"))),
                    metrics={
                        "likes": m.get("like_count", 0),
                        "reposts": m.get("retweet_count", 0) + m.get("quote_count", 0),
                        "comments": m.get("reply_count", 0),
                    },
                    extra={
                        "tweet_id": t["id"],
                        "query_kind": kind,
                        "links": links,
                        "author_followers": (u.get("public_metrics") or {}).get("followers_count", 0),
                        "author_id": t.get("author_id"),
                    },
                )
            )
        log.info("X %s query: %d posts", kind, len(data.get("data", [])))
    write_json(STATE, state)
    return items


def lookup_handles(handles: list[str]) -> list[str]:
    """Verify X handles: returns 'handle | name | followers | bio' lines (or 'handle | NOT FOUND')."""
    import re
    token = (os.environ.get("X_BEARER_TOKEN") or "").strip()
    out = [f"{h} | INVALID HANDLE" for h in handles if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", h)]
    handles = [h for h in handles if re.fullmatch(r"[A-Za-z0-9_]{1,15}", h)]
    for start in range(0, len(handles), 100):
        chunk = handles[start:start + 100]
        r = requests.get("https://api.x.com/2/users/by", headers={"Authorization": f"Bearer {token}"},
                         params={"usernames": ",".join(chunk), "user.fields": "name,description,public_metrics"},
                         timeout=30)
        if not r.ok:
            out.append(f"lookup failed: {r.status_code} {r.text[:200]}")
            continue
        js = r.json()
        found = {u["username"].lower(): u for u in js.get("data", [])}
        for h in chunk:
            u = found.get(h.lower())
            if u:
                bio = " ".join((u.get("description") or "").split())[:160]
                out.append(f"{u['username']} | {u['name']} | {u['public_metrics']['followers_count']} | {bio}")
            else:
                out.append(f"{h} | NOT FOUND")
    return out
