"""Topic mix: which kind of non-IPO post the day should be, plus validation of auto-generated backlog ideas.

Pure functions, no model calls. The weekly mix (5 weekdays): 3 fintech / product-breakdown posts, 1 career, 1 tools (BI or AI), a work story now and then.
Set from the first 14 posts (Nov 2026): career averaged about 400 impressions, story about 300, tools about 240.
IPO posts are chosen elsewhere (quality ranking, weekly cap, IPO_POSTS switch); this module decides among the rest.
"""
from __future__ import annotations

import re
from typing import Any

GROUP_OF = {"ipo": "ipo", "bi_features": "tools", "ai": "tools", "product": "tools", "story": "story", "career": "career",
            "fintech": "fintech", "product_breakdown": "fintech"}
TARGET = {"ipo": 0.0, "tools": 1.0, "story": 0.5, "career": 1.0, "fintech": 3.0}  # posts per 7 days; fintech is the career target (BA at fintech companies)
FLOOR_DAYS = 30  # every group is tried at least this often, whatever the results say
PERF_WEIGHT = 0.5


def rank_groups(counts_7d: dict[str, int], perf: dict[str, float], days_since: dict[str, float], allowed: set[str]) -> list[str]:
    """Allowed groups, most-deserving first. Deficit against the weekly mix leads; past results nudge (weight 0.5);
    a group not posted for FLOOR_DAYS gets a boost so a weak early result can never bury a topic."""
    groups = {GROUP_OF[s] for s in allowed if s in GROUP_OF} - {"ipo"}  # IPO posts have their own path
    if perf:
        lo, hi = min(perf.values()), max(perf.values())
    else:
        lo = hi = 0.0

    def norm(g: str) -> float:
        return 0.5 if g not in perf or hi == lo else (perf[g] - lo) / (hi - lo)

    def score(g: str) -> float:
        deficit = TARGET[g] - counts_7d.get(g, 0)
        floor = 1.0 if days_since.get(g, 999.0) >= FLOOR_DAYS else 0.0
        return deficit + PERF_WEIGHT * norm(g) + floor

    return sorted(groups, key=lambda g: (-score(g), g))


_STOP = frozenset("what that this with from your have into more than when does about over just like why how the and for are you not who".split())
# the owner's few projects: a profile full of posts about only these reads as one-note
PROJECT_RE = re.compile(r"expense|receipt|scholarship|24 hours?|10 minutes|98 ?%|98 percent|pipeline|autopilot|physicswallah|sim advisory|intellimark", re.I)
MAX_PROJECT_IDEAS = 1   # per batch of new ideas
SIMILAR_AT = 0.4        # word overlap (Jaccard) at which a new idea counts as a repeat of an old one


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in _STOP}


def too_similar(text: str, others: list[str]) -> bool:
    a = _words(text)
    return bool(a) and any(len(a & b) / len(a | b) >= SIMILAR_AT for b in map(_words, others) if b)


def clean_ideas(raw: Any, allowed: set[str], existing_titles: set[str], banned_hit, limit: int = 8) -> list[dict[str, str]]:
    """Validate model-proposed ideas: allowed series, unique and not a near-repeat title, no dashes, no banned term, sane length,
    and at most MAX_PROJECT_IDEAS per batch about the owner's own projects."""
    items = raw.get("ideas") if isinstance(raw, dict) else raw
    out: list[dict[str, str]] = []
    seen = {t.lower() for t in existing_titles}
    project_n = 0
    for it in items or []:
        if not isinstance(it, dict):
            continue
        series = str(it.get("series", "")).strip()
        title = re.sub(r"[\u2013\u2014]", ",", " ".join(str(it.get("title", "")).split()))[:120]
        brief = re.sub(r"[\u2013\u2014]", ",", " ".join(str(it.get("brief", "")).split()))[:600]
        if series not in allowed or series == "ipo" or len(title) < 12 or len(brief) < 20 or title.lower() in seen:
            continue
        if banned_hit(title + " " + brief) or re.search(r"https?://|@\w", title + brief):
            continue
        if too_similar(title, list(seen) + [o["title"] for o in out]):
            continue
        if PROJECT_RE.search(title + " " + brief):
            if project_n >= MAX_PROJECT_IDEAS:
                continue
            project_n += 1
        seen.add(title.lower())
        out.append({"series": series, "title": title, "brief": brief})
        if len(out) >= limit:
            break
    return out
