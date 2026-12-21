"""Connection requests to people who work in fintech and payments: a few a day, sent without a note from LinkedIn's
people search (2nd-degree connections in India), so the owner's posts start reaching the readers they are written for.

All LinkedIn page knowledge for this feature lives here (checked live 2026-12-21). A search result is a
`div[role=listitem]` whose text reads "<Name> | • 2nd | <headline> | <location> | Connect | Current: <job> | <mutuals>"
and whose button carries aria-label "Invite <Name> to connect". Clicking it opens a <dialog> with "Add a note" and
"Send without a note". Parsing and the fit rules are plain functions with no browser, so they can be tested.

This is the riskiest automation in the project (LinkedIn limits invitations and people searches), so it is off unless
CONNECT=true, small by design, and it pauses itself for a week the moment LinkedIn shows any limit.
"""
from __future__ import annotations

import asyncio
import random
import re
from typing import Any, Callable
from urllib.parse import quote

from patchright.async_api import async_playwright

from .browser import LinkedInBrowser, LoginExpired
from .engage import DEBUG_SHOT

# People searches, most specific first. One search per session; each keyword remembers which result page comes next.
KEYWORDS = (
    "payments analyst", "fintech product analyst", "payments product manager", "fintech business analyst",
    "razorpay analyst", "payments data analyst", "lending analytics", "upi product", "fintech analytics manager",
    "payments risk analyst", "payment operations analyst", "fintech strategy analyst",
)
INDIA = "102713980"   # LinkedIn's location id for India
SEARCH = ("https://www.linkedin.com/search/results/people/?keywords={kw}&network=%5B%22S%22%5D"
          "&geoUrn=%5B%22" + INDIA + "%22%5D&origin=FACETED_SEARCH&page={page}")
WEEKLY_CAP = 25            # invitations in any 7 days (LinkedIn's own limit is about 100; staying far below it)
MAX_SEARCHES_PER_DAY = 3   # people searches count towards LinkedIn's monthly search limit on a free account
MAX_PAGE = 8               # after this many result pages a keyword starts again from page 1
PAUSE_DAYS = 7             # how long everything stops after LinkedIn shows a limit

# The person works in (or on) payments, lending or another fintech line: matched on the headline and the "Current:" job.
_FINTECH = re.compile(
    r"\b(fintech|payments?|upi|lending|loans?|credit|nbfc|neobank|banking|bank|wallet|remittance|forex|insurtech|wealthtech|"
    r"bnpl|checkout|merchant acquiring|credit cards?|debit cards?|underwriting|kyc|fraud|reconciliation|settlement|"
    r"razorpay|paytm|phonepe|stripe|cashfree|payu|juspay|billdesk|pine labs|bharatpe|mobikwik|cred|"
    r"groww|zerodha|upstox|kreditbee|cashe|lendingkart|moneyview|freecharge|paypal|mastercard|npci|"
    r"american express|amex|easebuzz|instamojo|ccavenue|setu|m2p|perfios|simpl|lazypay|uni cards|onecard|fi money)\b",
    re.IGNORECASE)
# Not the readers this is for: people still looking for a first job, and people selling training or services.
_SKIP = re.compile(
    r"\b(student|intern|internship|aspiring|fresher|seeking|looking for|open to work|actively looking|job seeker|"
    r"trainer|coach|mentor|freelanc\w*|consultant for hire|influencer|creator|ghostwrit\w*|course|bootcamp|"
    r"career break|unemployed)\b", re.IGNORECASE)
_DEGREE = re.compile(r"^•?\s*(1st|2nd|3rd\+?)$")
_LIMIT = re.compile(r"weekly invitation limit|reached the (weekly|monthly) limit|invitation limit|too many (invitations|requests)|"
                    r"commercial use limit|monthly limit for (profile )?search|out of (free )?search", re.IGNORECASE)
_NEEDS_EMAIL = re.compile(r"enter their email|email address to connect|how do you know", re.IGNORECASE)

_PEOPLE_JS = """()=>[...document.querySelectorAll('div[role=listitem]')].map(e=>{
  const a=e.querySelector('a[href*="/in/"]'); const b=e.querySelector("button[aria-label^='Invite '][aria-label$=' to connect']");
  return {text:(e.innerText||'').trim(), href:a?a.href:'', invite:b?b.getAttribute('aria-label'):''}}).filter(x=>x.href)"""
_DIALOG_JS = """()=>[...document.querySelectorAll('dialog,[role=dialog],[role=alertdialog]')].map(d=>(d.innerText||'').trim()).filter(Boolean).join(' || ')"""


class InviteLimit(RuntimeError):
    """LinkedIn showed an invitation or search limit. Everything stops for PAUSE_DAYS."""


class ConnectStep(RuntimeError):
    """An invitation could not be sent; the message names the step that failed."""


def profile_key(href: str) -> str:
    """The stable part of a profile link: 'linkedin.com/in/<slug>' -> '<slug>'."""
    m = re.search(r"/in/([^/?#]+)", href or "")
    return m.group(1).lower() if m else ""


def parse_person(text: str, href: str, invite: str = "") -> dict[str, Any] | None:
    """One search result -> {key, url, name, degree, headline, location, current, can_invite}, or None."""
    key = profile_key(href)
    lines = [ln.strip() for ln in text.replace("\u200b", "").splitlines() if ln.strip()]
    if not key or not lines:
        return None
    name = re.split(r"\s+•", lines[0])[0].strip()
    m = re.match(r"^Invite (.+) to connect$", invite or "")
    if m:
        name = m.group(1).strip()
    degree = next((d.group(1) for ln in lines[:3] for d in [_DEGREE.match(ln) or re.search(r"•\s*(1st|2nd|3rd\+?)$", ln)] if d), "")
    body = [ln for ln in lines[1:] if not _DEGREE.match(ln) and ln.lower() not in ("connect", "follow", "message", "pending")]
    current = next((ln.split(":", 1)[1].strip() for ln in body if ln.lower().startswith(("current:", "past:"))), "")
    plain = [ln for ln in body if not re.match(r"^(current|past|summary|skills):", ln, re.IGNORECASE)
             and "mutual connection" not in ln.lower() and "followers" not in ln.lower()]
    return {"key": key, "url": href.split("?")[0], "name": name, "degree": degree,
            "headline": plain[0] if plain else "", "location": plain[1] if len(plain) > 1 else "",
            "current": current, "can_invite": bool(invite)}


def fit_reason(p: dict[str, Any], banned: list[str] | None = None) -> str | None:
    """Why this person is NOT invited, or None when they fit."""
    about = f"{p.get('headline', '')} | {p.get('current', '')}"
    if not p.get("can_invite"):
        return "no Connect button (already connected, pending, or follow only)"
    if p.get("degree") and p["degree"] != "2nd":
        return f"{p['degree']} connection"   # 2nd-degree only: a shared connection makes an accept far more likely
    if not _FINTECH.search(about):
        return "not in fintech or payments"
    if _SKIP.search(p.get("headline", "")):
        return "student, job seeker or trainer"
    if any(b and b.lower() in about.lower() for b in (banned or [])):
        return "off-limits term"
    return None


def keyword_for(run: int, pages: dict[str, int]) -> tuple[str, int]:
    """The search for this session and the result page to open: keywords rotate, each one continues where it stopped."""
    kw = KEYWORDS[run % len(KEYWORDS)]
    page = int(pages.get(kw, 0)) % MAX_PAGE + 1
    return kw, page


async def _check_login(page) -> None:
    if "/login" in page.url or "/checkpoint" in page.url or "authwall" in page.url:
        raise LoginExpired("LinkedIn session is not logged in (or hit a checkpoint). Run `--login` again.")


async def search(page, kw: str, page_no: int) -> list[dict[str, Any]]:
    await page.goto(SEARCH.format(kw=quote(kw), page=page_no), wait_until="domcontentloaded")
    await asyncio.sleep(random.uniform(5, 8))
    await _check_login(page)
    if _LIMIT.search((await page.inner_text("body"))[:6000]):
        raise InviteLimit("LinkedIn shows a search limit on the people search page")
    for _ in range(4):
        await page.mouse.wheel(0, random.randint(600, 900))
        await asyncio.sleep(random.uniform(1.0, 2.0))
    seen: dict[str, dict[str, Any]] = {}
    for raw in await page.evaluate(_PEOPLE_JS):
        p = parse_person(raw["text"], raw["href"], raw["invite"])
        if p:
            seen.setdefault(p["key"], p)
    return list(seen.values())


async def invite(page, p: dict[str, Any]) -> bool:
    """Send one invitation, without a note, from the search results that are open. True only when LinkedIn then shows
    the invitation as sent. Raises InviteLimit when LinkedIn shows a limit, ConnectStep for any other failed step."""
    card = page.locator("div[role=listitem]").filter(has=page.locator(f'a[href*="/in/{p["key"]}"]')).first
    btn = card.locator("button[aria-label^='Invite '][aria-label$=' to connect']").first
    if not await btn.count():
        raise ConnectStep("the Connect button is gone")
    await btn.scroll_into_view_if_needed(timeout=8_000)
    await asyncio.sleep(random.uniform(1.0, 2.5))
    await btn.click(timeout=5_000)
    await asyncio.sleep(random.uniform(2.0, 3.5))
    shown = await page.evaluate(_DIALOG_JS)
    if _LIMIT.search(shown):
        raise InviteLimit(shown[:200])
    if _NEEDS_EMAIL.search(shown):
        await page.keyboard.press("Escape")
        raise ConnectStep("LinkedIn asks for the person's email address")
    send = page.locator("dialog button, [role=dialog] button").filter(has_text=re.compile(r"^\s*Send without a note\s*$")).first
    if await send.count():
        await send.click()
        await asyncio.sleep(random.uniform(2.5, 4.0))
    shown = await page.evaluate(_DIALOG_JS)
    if _LIMIT.search(shown):
        raise InviteLimit(shown[:200])
    if "Send without a note" in shown or "Add a note" in shown:
        await page.keyboard.press("Escape")
        raise ConnectStep("the invitation dialog stayed open")
    if await btn.count():   # the card still offers Connect: nothing was sent
        raise ConnectStep("the card still shows Connect after sending")
    return True


async def _note_failure(page, who: str, why: str) -> None:
    try:
        folder = DEBUG_SHOT.parent
        await page.screenshot(path=str(folder / "connect_fail.png"))
        (folder / "connect_fail.txt").write_text(f"{why}\nto: {who}\nurl: {page.url}\n", encoding="utf-8")
    except Exception:
        pass


async def run_session(browser: LinkedInBrowser, kw: str, page_no: int,
                      pick: Callable[[list[dict[str, Any]]], list[dict[str, Any]]], limit: int,
                      on_sent: Callable[[dict[str, Any], bool], None], dry_run: bool = False) -> dict[str, Any]:
    """One browser session: one people search, `pick` chooses who fits, up to `limit` invitations are sent."""
    async with browser._lock:
        async with async_playwright() as pw:
            ctx = await browser._context(pw, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                res: dict[str, Any] = {"keyword": kw, "page": page_no, "seen": 0, "fit": 0, "sent": 0, "failed": 0}
                try:
                    people = await search(page, kw, page_no)
                except InviteLimit as e:
                    res["limit"] = str(e)[:200]
                    return res
                chosen = pick(people)
                res.update(seen=len(people), fit=len(chosen), people=[(p["name"], p["headline"][:80]) for p in chosen])
                if dry_run:
                    return res
                todo = chosen[:limit]
                for i, p in enumerate(todo):
                    try:
                        ok = await invite(page, p)
                    except LoginExpired:
                        raise
                    except InviteLimit as e:
                        res["limit"] = str(e)[:200]
                        await _note_failure(page, p["name"], res["limit"])
                        break
                    except Exception as e:   # one person that cannot be invited must not stop the rest
                        ok = False
                        res["error"] = str(e).splitlines()[0][:160]
                        await _note_failure(page, p["name"], res["error"])
                    on_sent(p, ok)
                    res["sent" if ok else "failed"] += 1
                    if res["failed"] >= 2:
                        break
                    await asyncio.sleep(random.uniform(25, 60) if i < len(todo) - 1 else random.uniform(3, 6))
                return res
            finally:
                await ctx.close()
