"""Fintech and product-breakdown topic research: pure helpers (prompts, parsing, validation). No network, so they can be tested.

The model is asked, with Google Search grounding, for current topics plus the public facts behind them, each fact with its
source. Those facts become the idea's own FACTS, so the numbers gate checks every figure in the finished post against them.
"""
from __future__ import annotations

import json
import re
from typing import Any

SERIES = ("fintech", "product_breakdown")
KEYWORDS = ("fintech product analysis", "payment success rate", "UPI product", "payments analytics", "product breakdown fintech",
            "razorpay", "product analytics metrics")
MIN_FACTS = 2

GOAL = (
    "The owner is a business analyst who wants to work as a BA / product or data analyst at Indian fintech and payments "
    "companies (Razorpay, Cashfree, PhonePe, Paytm, CRED, Zerodha, Juspay, Pine Labs and similar). Posts should show that "
    "they think like a fintech analyst: which metric matters, where a payment or lending flow breaks, what to measure."
)


def trends_block(cards: list[dict[str, Any]], n: int = 10) -> str:
    """Top fintech / product-analysis posts seen on LinkedIn, as short lines for the research prompt."""
    top = sorted(cards, key=lambda c: c.get("reactions", 0) + 2 * c.get("comments", 0), reverse=True)[:n]
    return "\n".join(f"- ({c['reactions']} reactions, {c['comments']} comments) {' '.join(c['text'].split())[:220]}" for c in top) or "(none read)"


def research_prompt(today: str, trends: str, taken: list[str], n: int = 6, own: str = "(none)") -> str:
    return (
        f"Today is {today}. {GOAL}\n"
        "Using Google Search, find topics for LinkedIn posts that are current (news, launches or rule changes from roughly the last "
        "60 days, or evergreen explainers on a real product) and that this person can analyse from the outside using PUBLIC "
        "information only. Two series:\n"
        "- 'product_breakdown': take apart ONE real product or flow (for example UPI Autopay, a checkout, a payment link, "
        "a lending journey): what it does, the metric that tells you it works, where it can fail, what an analyst would measure.\n"
        "- 'fintech': a current fintech or payments development read through data (an RBI or NPCI rule, a volume or "
        "success-rate trend, a unit-economics idea), or a metric explained (payment success rate, take rate, refund rate, "
        "chargeback rate, TAT, collection efficiency).\n"
        f"Propose {n} ideas, roughly half of each series. For each give 3 to 6 FACTS you actually found on a page, each with its "
        "source URL in brackets. A fact is a concrete public statement or number. Never invent or estimate a figure; if you "
        "cannot find a number, give the fact without one. No stock tips, no buy or sell advice, no claims about a company's "
        "internal data. The author does not work at these companies.\n"
        "Below are fintech and product-analysis posts that already earned many reactions and comments on LinkedIn. Study WHICH "
        "topics and angles earned them and choose ideas on the same themes (same pain point or metric, a fresh angle); never copy "
        "a post:\n" + trends + "\n\n"
        "The owner's OWN best posts so far (impressions, reactions, comments); favour the kinds of angle that worked here:\n" + own + "\n\n"
        f"ALREADY POSTED OR QUEUED (do not repeat or rephrase): {sorted(taken)[:50]}\n"
        "Return ONLY JSON: {\"ideas\": [{\"series\": \"fintech\" | \"product_breakdown\", \"title\": str (max 100 chars), "
        "\"brief\": str (1-2 sentences: the angle and the single takeaway), \"facts\": [str]}]}. No dashes in titles."
    )


def parse_json(text: str) -> dict[str, Any]:
    m = re.search(r"\{.*\}", text or "", re.DOTALL)
    try:
        return json.loads(m.group(0)) if m else {}
    except ValueError:
        return {}


def clean_research(raw: Any, existing_titles: set[str], banned_hit, limit: int = 6) -> list[dict[str, Any]]:
    """Validated research ideas: right series, unique and not a near-repeat, at least MIN_FACTS sourced facts, no banned words.
    Each result has `facts` as one text block ready to store on the idea."""
    from .topics import too_similar

    items = raw.get("ideas") if isinstance(raw, dict) else raw
    out: list[dict[str, Any]] = []
    seen = list(existing_titles)
    for it in items or []:
        if not isinstance(it, dict):
            continue
        series = str(it.get("series", "")).strip()
        title = re.sub(r"[\u2013\u2014]", ",", " ".join(str(it.get("title", "")).split()))[:120]
        brief = re.sub(r"[\u2013\u2014]", ",", " ".join(str(it.get("brief", "")).split()))[:600]
        facts = [" ".join(str(f).split()) for f in (it.get("facts") or []) if isinstance(f, (str, int, float)) and str(f).strip()]
        sourced = [f for f in facts if re.search(r"https?://", f)]
        if series not in SERIES or len(title) < 12 or len(brief) < 20 or len(sourced) < MIN_FACTS:
            continue
        if title.lower() in {t.lower() for t in seen} or too_similar(title, seen):
            continue
        if banned_hit(title + " " + brief):
            continue
        seen.append(title)
        out.append({"series": series, "title": title, "brief": brief, "facts": "\n".join(f"- {f}" for f in facts)})
        if len(out) >= limit:
            break
    return out


TREND_MIN_REACTIONS = 40
TREND_KEEP_DAYS = 21
TREND_KEEP = 80
_ON_TOPIC = re.compile(r"payment|upi|fintech|razorpay|cashfree|phonepe|paytm|juspay|npci|rbi|checkout|lending|loan|credit|"
                       r"product|metric|funnel|a/?b test|retention|churn|unit economics|kyc|merchant|bank|insurance|wealth", re.I)


def remember_trends(store: list[dict[str, Any]], cards: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    """Add posts seen on LinkedIn that got real reach (reactions and comments) and are on fintech or product-analysis topics.
    Deduplicated by post key, refreshed counts, old ones dropped; returns the new list to store."""
    by_key = {t["key"]: t for t in store if now - t["ts"] < TREND_KEEP_DAYS * 86400}
    for c in cards:
        if c["reactions"] >= TREND_MIN_REACTIONS and _ON_TOPIC.search(c["text"][:600]):
            by_key[c["key"]] = {"key": c["key"], "author": c["author"], "text": c["text"][:400], "reactions": c["reactions"],
                                "comments": c["comments"], "ts": by_key.get(c["key"], {}).get("ts", now)}
    return sorted(by_key.values(), key=lambda t: t["reactions"] + 2 * t["comments"], reverse=True)[:TREND_KEEP]


def own_block(rows: list[Any], n: int = 5) -> str:
    """The owner's own best published posts by reach and engagement, for the research prompt."""
    top = sorted(rows, key=lambda r: r["reactions"] + 2 * r["comments"] + r["impressions"] / 100, reverse=True)[:n]
    return "\n".join(f"- ({r['impressions']} impressions, {r['reactions']} reactions, {r['comments']} comments) "
                     f"{' '.join(r['text'].split())[:160]}" for r in top) or "(none)"
