"""Find well-performing posts in the owner's niche and comment on them (fully automatic, capped per day).

All LinkedIn page knowledge lives here, so breakage is easy to fix. Selection and the comment checks are plain functions
with no browser, so they can be tested. The comment text itself comes from the caller (Gemini on the insights key).
"""
from __future__ import annotations

import asyncio
import hashlib
import random
import re
import unicodedata
from collections import Counter
from typing import Any, Callable
from urllib.parse import quote

from patchright.async_api import async_playwright

from .browser import LinkedInBrowser, LoginExpired
from .publish import strip_dashes

# Searches rotate by day so the comments are spread over the owner's whole domain. Every session starts with one search
# from the fintech list (the owner's target field) and fills up from the core list.
CORE_KEYWORDS = (
    "power bi dashboard", "looker studio", "financial modelling excel", "data analyst career",
    "business analyst", "excel dashboard", "dax power bi", "sql for analysts", "ai for data analysts",
    "fresher data analyst", "kpi dashboard", "financial analysis", "data analytics", "business analysis",
)
FINTECH_KEYWORDS = (
    "payment success rate", "fintech product analytics", "upi payments", "razorpay", "payments analytics",
    "product analytics metrics", "fintech india", "digital payments", "payment gateway", "digital lending", "product analyst",
)
KEYWORDS = CORE_KEYWORDS + FINTECH_KEYWORDS
FINTECH_BOOST = 1.5      # a post found through a fintech search ranks this much higher: that is the audience the owner wants
KEYWORD_REST_HOURS = 8   # a search that had nothing new to comment on is not repeated for this long (results change slowly)
MAX_FAILS_PER_SESSION = 3  # posts whose comment box would not open before a session gives up
TARGET_CARDS = 30       # posts to load per search; LinkedIn shows about 6 and loads more as the list is scrolled
MAX_SCROLLS = 10
from pathlib import Path

DEBUG_SHOT = Path(__file__).resolve().parents[3] / "data" / "engage_fail.png"
SEARCH = "https://www.linkedin.com/search/results/content/?keywords={q}&datePosted=%22past-week%22&sortBy=%22relevance%22"

MIN_REACTIONS = 20      # "getting great impressions": reactions are the visible proxy for reach
MAX_COMMENTS = 60       # a post with a big thread buries a new comment
MAX_AGE_HOURS = 96      # a comment on an old post is read by nobody
MIN_BODY_CHARS = 200
MAX_WORDS, MIN_WORDS = 60, 8
MIN_JUDGE_SCORE = 8     # the editor pass must rate a comment at least this (1 to 10) or it is not posted
MAX_QUESTION_STREAK = 1  # after this many question-ending comments in a row, the next must not end with one
AUTHOR_COOLDOWN_DAYS = 7

_AGE = re.compile(r"^(\d+)\s*(m|h|d|w|mo|yr)\b", re.IGNORECASE)
_DEGREE = re.compile(r"•\s*(1st|2nd|3rd\+?)")
_SKIP_POST = re.compile(
    r"\b(hiring|hire|we'?re looking for|we are looking for|looking for (a|an|our|talented|passionate|motivated)|"
    r"interns?\b|internships?|fresher jobs?|freshers? (hiring|opening|role|drive)|"
    # a bare "job" or "jobs" used to skip any post that talked about work at all; only job-ad and job-seeker wording does now
    r"job (alert|opening|opportunit|post|update|search|fair|drive|seeker)|jobs? (alert|opening|update|vacanc)|(latest|new|urgent|remote) jobs|"
    r"open to work|notice period|immediate joiner|"
    r"vacanc|openings?|open (roles?|positions?)|positions? (open|available)|walk-?in|referrals?|refer (me|someone|a friend)|"
    r"(send|share|drop|email|mail|dm) (me )?(your |ur )?(cv|resume|resumes|profile)|"
    r"apply (now|here|via|at|on|through|below|using|today|by)|applications? (are )?(open|close|invited)|"
    r"stipend|ctc|lpa|careers? (page|portal|opportunit)|join (our|my) team|"
    r"giveaway|webinar|register (now|here)|"
    r"comment (below )?to (get|receive)|dm me|link in (the )?comments?|(?<!of )course|bootcamp|rest in peace|(?-i:RIP\b)|passed away|"
    r"condolence|layoff|laid off|election|politic|religio)\w*", re.IGNORECASE)
# whole words only. (The old pattern held two stray control characters around "hr", so HR authors were never skipped.)
_SKIP_AUTHOR = re.compile(r"\b(recruit\w*|talent acquisition|hr|human resources?|hiring|staffing|headhunt\w*|career coach\w*|placements?)\b",
                          re.IGNORECASE)
_COMMON = frozenset("which where would could should about their there these those other using often always never really helps works great while still every because before after between through across within without often usually simple clear better easier faster matter things thing makes check build"              .split())
_GENERIC_OPEN = re.compile(r"^\W*(great|nice|good|awesome|amazing|love this|insightful|thanks for sharing|well said|congrat)", re.IGNORECASE)
_LINKS = re.compile(r"https?://|www\.|@\w|#\w")
_EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿]")


def keywords_for(day_ordinal: int, run: int = 0, n: int = 3, skip: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """The searches for one session: one fintech keyword first, then core keywords, rotating by day and by session.
    Keywords in `skip` (searched recently with nothing new to comment on) are passed over while others are left."""
    f0 = (day_ordinal * 3 + run) % len(FINTECH_KEYWORDS)
    c0 = (day_ordinal * 5 + run * (n - 1)) % len(CORE_KEYWORDS)
    fin = [FINTECH_KEYWORDS[(f0 + k) % len(FINTECH_KEYWORDS)] for k in range(len(FINTECH_KEYWORDS))]
    core = [CORE_KEYWORDS[(c0 + k) % len(CORE_KEYWORDS)] for k in range(len(CORE_KEYWORDS))]
    fin = [k for k in fin if k not in skip] or fin
    core = [k for k in core if k not in skip] or core
    return (fin[:1] + core[:n - 1])[:n]


def _norm(text: str) -> str:
    """Styled Unicode letters (bold or italic 'We are Hiring') folded to plain ones, so the skip rules can read them."""
    return unicodedata.normalize("NFKC", text)


def card_key(author: str, body: str) -> str:
    return hashlib.sha1(f"{author.strip().lower()}|{' '.join(body.split())[:120].lower()}".encode()).hexdigest()[:16]


def _age_hours(token: str) -> float | None:
    m = _AGE.match(token.strip())
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    return n * {"m": 1 / 60, "h": 1, "d": 24, "w": 168, "mo": 720, "yr": 8760}[unit]


def parse_card(text: str, reactions: int, comments: int, reposts: int) -> dict[str, Any] | None:
    """One 'Feed post' block (its visible text plus the three counts read from its buttons) -> a candidate, or None."""
    lines = [ln.strip() for ln in text.replace("​", "").splitlines()]
    lines = [ln for ln in lines if ln]
    if lines and lines[0] == "Feed post":
        lines = lines[1:]
    age_i = next((i for i, ln in enumerate(lines[:10]) if _age_hours(ln) is not None and "•" in ln), None)
    if age_i is None or not lines:
        return None
    author = lines[0]
    head = " ".join(lines[1:age_i])
    body = "\n".join(ln for ln in lines[age_i + 1:] if ln not in ("Follow", "…more", "… more", "Subscribe"))
    body = re.sub(r"(\n\d+)+\s*$", "", body).strip()
    return {
        "key": card_key(author, body), "author": author, "headline": head[:160], "is_person": bool(_DEGREE.search(head)),
        "age_h": _age_hours(lines[age_i]), "text": body[:3000], "reactions": reactions, "comments": comments, "reposts": reposts,
    }


def reject_reason(c: dict[str, Any], *, owner: str, done_keys: set[str], recent_authors: set[str], banned: list[str]) -> str | None:
    """Why this post is not commented on, as a short label for the log; None when it fits."""
    from ..strategy import gates

    if not c["is_person"]:
        return "company page"
    if c["key"] in done_keys:
        return "already handled"
    a = c["author"].strip().lower()
    if a == owner.strip().lower():
        return "own post"
    if a in recent_authors:
        return "author commented on this week"
    if _SKIP_AUTHOR.search(_norm(c["headline"])):
        return "recruiter or HR author"
    if c["age_h"] is None or c["age_h"] > MAX_AGE_HOURS:
        return "too old"
    if c["reactions"] < MIN_REACTIONS:
        return "too few reactions"
    if c["comments"] > MAX_COMMENTS:
        return "thread too crowded"
    if len(c["text"]) < MIN_BODY_CHARS:
        return "too little text"
    if _SKIP_POST.search(_norm(c["text"])):
        return "job ad, promotion or sensitive topic"
    if gates.banned_term_hits(c["text"], banned):
        return "off-limits term"
    return None


def funnel(cards: list[dict[str, Any]], **who: Any) -> Counter:
    """How many of the posts seen were turned down, by reason (each post once)."""
    seen: set[str] = set()
    out: Counter = Counter()
    for c in cards:
        if c and c["key"] not in seen:
            seen.add(c["key"])
            out[reject_reason(c, **who) or "fit"] += 1
    return out


def pick_candidates(cards: list[dict[str, Any]], *, owner: str, done_keys: set[str], recent_authors: set[str],
                    banned: list[str], limit: int = 6) -> list[dict[str, Any]]:
    """Posts worth a comment: a person's recent, original, text-rich post that already has traction. Best first."""
    out = []
    seen: set[str] = set()
    for c in cards:
        if not c or c["key"] in seen:
            continue
        if reject_reason(c, owner=owner, done_keys=done_keys, recent_authors=recent_authors, banned=banned):
            continue
        seen.add(c["key"])
        out.append(c)

    def rank(c: dict[str, Any]) -> float:
        # traction first, discounted by age and by how crowded the thread already is; fintech searches get a lift
        base = (c["reactions"] + 2 * c["comments"]) / ((c["age_h"] or 1) + 6) ** 0.5 / (1 + c["comments"] / 80)
        return base * (FINTECH_BOOST if c.get("kw") in FINTECH_KEYWORDS else 1.0)

    out.sort(key=rank, reverse=True)
    return out[:limit]


def comment_problems(text: str, banned: list[str], recent: list[str], post: str | None = None) -> list[str]:
    """Why a drafted comment must not be posted. Empty list = fine."""
    from ..strategy import aitells, gates

    t = text.strip()
    why: list[str] = []
    n = len(t.split())
    if n < MIN_WORDS or n > MAX_WORDS:
        why.append(f"{n} words (need {MIN_WORDS} to {MAX_WORDS})")
    if _GENERIC_OPEN.search(t):
        why.append("generic opener")
    if _LINKS.search(t) or _EMOJI.search(t):
        why.append("link, mention, hashtag or emoji")
    if gates.banned_term_hits(t, banned):
        why.append("banned term")
    tells = aitells.lint_ai_tells(t)
    if [f for f in tells["flags"] if f != "no_closing_question"]:
        why.append("AI tells: " + ", ".join(f for f in tells["flags"] if f != "no_closing_question")[:80])
    if post is not None:  # grounding: it must visibly come from THIS post, and must not bring in figures the post never gave
        # compared by word stem ("dashboards" and "dashboard" are the same word) and with styled letters made plain
        words_c = {_stem(w) for w in re.findall(r"[a-z]{5,}", t.lower()) if w not in _COMMON}
        words_p = {_stem(w) for w in re.findall(r"[a-z]{5,}", _norm(post).lower())}
        if len(words_c & words_p) < 2:
            why.append("not grounded in the post (shares fewer than 2 distinctive words with it)")
        # "1,000" in the post and "1000" in the comment are the same figure
        post_nums = set(re.findall(r"\d+(?:\.\d+)?", _norm(post).replace(",", "")))
        extra = [n for n in re.findall(r"\d+(?:\.\d+)?", t.replace(",", "")) if n not in post_nums]
        if extra:
            why.append("figure not in the post: " + ", ".join(extra[:3]))
    opener = " ".join(re.findall(r"[a-z']+", t.lower())[:3])
    if opener and any(" ".join(re.findall(r"[a-z']+", r.lower())[:3]) == opener for r in recent[-12:]):
        why.append("same opening words as a recent comment")
    tail = [r.strip().endswith("?") for r in recent[-MAX_QUESTION_STREAK:]]
    if t.endswith("?") and len(tail) == MAX_QUESTION_STREAK and all(tail):
        why.append("too many question endings in a row")
    words = set(re.findall(r"[a-z']+", t.lower()))
    for r in recent:
        rw = set(re.findall(r"[a-z']+", r.lower()))
        if rw and len(words & rw) / len(words | rw) > 0.5:
            why.append("too similar to an earlier comment")
            break
    return why


def _stem(word: str) -> str:
    for suf in ("ing", "es", "ed", "s"):
        if word.endswith(suf) and len(word) - len(suf) >= 4:
            return word[: -len(suf)]
    return word


def tidy_comment(text: str) -> str:
    return " ".join(strip_dashes(text).split())


_CARDS_JS = """()=>[...document.querySelectorAll('div[role=listitem]')].filter(e=>(e.innerText||'').startsWith('Feed post')).map((e,i)=>{e.setAttribute('data-eng',String(i));
  const n=(label)=>{const b=[...e.querySelectorAll('button')].find(b=>(b.getAttribute('aria-label')||'').startsWith(label));
    const t=b?(b.innerText||'').replace(/[^0-9KkMm.,]/g,''):'';return t};
  return {idx:i, text:e.innerText, reactions:n('Reaction button state'), comments:n('Comment'), reposts:n('Repost')}})"""


# bring the last result into view (that is what makes LinkedIn load the next batch); returns how many results are loaded
_MORE_JS = """()=>{const l=[...document.querySelectorAll('div[role=listitem]')];
  if(l.length){l[l.length-1].scrollIntoView({block:'end'}); window.scrollBy(0,600);} return l.length}"""
# what the foot of a post card says, for the log, when its comment box does not open
_CARD_FOOT_JS = """e=>{const t=(e.innerText||'').trim(); const b=[...e.querySelectorAll('button')].map(b=>(b.getAttribute('aria-label')||b.innerText||'').trim()).filter(Boolean);
  return {foot:t.slice(-220), buttons:b.slice(-7), height:Math.round(e.getBoundingClientRect().height)}}"""


class CommentBoxMissing(RuntimeError):
    """The post's comment box did not open. In practice the author has limited who may comment; it is not a page fault."""


def _num(s: str) -> int:
    from .analytics import _to_int

    return _to_int(s) if s else 0


async def _cards(page) -> list[dict[str, Any]]:
    raw = await page.evaluate(_CARDS_JS)
    cards = [parse_card(r["text"], _num(r["reactions"]), _num(r["comments"]), _num(r["reposts"])) for r in raw]
    for c, r in zip(cards, raw):
        if c:
            c["idx"] = r["idx"]
    return [c for c in cards if c]


async def _search(page, kw: str) -> None:
    await page.goto(SEARCH.format(q=quote(kw)), wait_until="domcontentloaded")
    await asyncio.sleep(random.uniform(4, 6))
    if "/login" in page.url or "/checkpoint" in page.url or "authwall" in page.url:
        raise LoginExpired("LinkedIn session is not logged in (or hit a checkpoint). Run `--login` again.")
    # LinkedIn renders about 6 results and loads more only as the END of the list comes into view. Wheel-scrolling from the
    # page corner (the old way) stopped at about 10 posts; bringing the last result into view loads 25 to 40.
    await page.mouse.move(random.randint(300, 500), random.randint(400, 600))
    for _ in range(3):
        await page.mouse.wheel(0, random.randint(700, 1000))
        await asyncio.sleep(random.uniform(1.0, 2.0))
    loaded, stale = 0, 0
    for _ in range(MAX_SCROLLS):
        n = await page.evaluate(_MORE_JS)
        await asyncio.sleep(random.uniform(1.3, 2.2))
        stale = stale + 1 if n <= loaded else 0
        loaded = max(loaded, n)
        if loaded >= TARGET_CARDS or stale >= 2:
            break
    # the feed shows only the start of a long post: expand every "...more" so the whole post is read, not a fragment
    await page.evaluate(r"""()=>{document.querySelectorAll('div[role=listitem] button').forEach(b=>{
      const t=(b.innerText||'').trim(); if(/^(…|\.\.\.)\s*more$/i.test(t)) b.click();});}""")
    await asyncio.sleep(random.uniform(1.5, 2.5))


async def _post_comment(page, c: dict[str, Any], text: str) -> bool:
    """Type the comment into this post's own box and submit. True only when the text is then visible in the post."""
    fresh = next((x for x in await _cards(page) if x["key"] == c["key"]), None)  # re-tag: the page may have reloaded
    if fresh is None:
        return False
    card = page.locator(f'div[role=listitem][data-eng="{fresh["idx"]}"]')
    await card.scroll_into_view_if_needed()
    await asyncio.sleep(random.uniform(1.0, 2.5))
    editor = card.locator(
        ".tiptap.ProseMirror, [aria-label='Text editor for creating comment'], div[role=textbox][contenteditable=true]"
    ).first
    for attempt in range(3):  # the box sometimes needs a second click, or the first click lands before the page is ready
        if await editor.count() == 0:
            btn = card.locator("button[aria-label='Comment'], button[aria-label^='Comment'], button[aria-label*='comment' i]").first
            if await btn.count() == 0:
                btn = card.get_by_role("button", name=re.compile(r"^Comment\b")).first
            # very tall posts put the action bar at the card's bottom edge: bring the button itself into view
            await btn.scroll_into_view_if_needed()
            await asyncio.sleep(random.uniform(0.5, 1.2))
            try:
                await btn.click(timeout=5_000)
            except Exception:
                await btn.evaluate("b=>b.click()")  # covered by the sticky Messaging bar or similar
        try:
            await editor.wait_for(timeout=8_000)
            break
        except Exception:
            if attempt == 2:
                # Checked live on 2026-12-21: the box opens on the first click for ordinary posts of every height, with
                # video, images or a document. A box that never opens belongs to a post whose author limits who may
                # comment. Say so, with what the card showed, so the session moves on to its next post.
                foot: dict[str, Any] = {}
                try:  # leave evidence of what the page looked like
                    foot = await card.evaluate(_CARD_FOOT_JS)
                    await page.screenshot(path=str(DEBUG_SHOT))
                    DEBUG_SHOT.with_suffix(".txt").write_text(
                        f"{c['author']} | {c['reactions']} reactions, {c['comments']} comments\n{foot}\n", encoding="utf-8")
                except Exception:
                    pass
                raise CommentBoxMissing(f"comment box did not open (comments are probably limited by the author); "
                                        f"buttons: {foot.get('buttons')}") from None
            await asyncio.sleep(random.uniform(1.5, 3.0))
    await editor.click()
    await page.keyboard.type(text, delay=random.randint(25, 70))
    await asyncio.sleep(random.uniform(1.5, 3.0))
    # after typing, the submit button is the one with no aria-label whose text is exactly "Comment"
    submit = card.locator("button:not([aria-label])").filter(has_text=re.compile(r"^\s*Comment\s*$")).last
    await submit.click()
    await asyncio.sleep(random.uniform(3.0, 5.0))
    # posted = the text now shows in the thread and is no longer sitting unsent in the box
    still_typed = [t for t in await card.locator(".tiptap.ProseMirror").all_inner_texts() if text[:40] in t]
    return text[:40] in (await card.inner_text()) and not still_typed


async def run_session(browser: LinkedInBrowser, keywords: list[str], choose: Callable[[list[dict[str, Any]]], list[tuple[dict[str, Any], str]]],
                      owner: str, done_keys: set[str], recent_authors: set[str], banned: list[str], limit: int,
                      on_posted: Callable[[dict[str, Any], str, bool], None], dry_run: bool = False,
                      on_seen: Callable[[list[dict[str, Any]]], None] | None = None) -> dict[str, Any]:
    """One browser session: search each keyword until enough posts fit, let `choose` draft comments, then post at most
    `limit` of them with human-paced gaps."""
    async with browser._lock:
        async with async_playwright() as pw:
            ctx = await browser._context(pw, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                cards: list[dict[str, Any]] = []
                cands: list[dict[str, Any]] = []
                searched: list[str] = []
                for kw in keywords:
                    await _search(page, kw)
                    searched.append(kw)
                    got = await _cards(page)
                    for g in got:
                        g["kw"] = kw
                    cards += got
                    cands = pick_candidates(cards, owner=owner, done_keys=done_keys, recent_authors=recent_authors, banned=banned)
                    if len(cands) >= 5:
                        break
                    await asyncio.sleep(random.uniform(3, 6))
                if on_seen:  # every search already loads these posts: hand them over so topic research can learn from what got reach
                    try:
                        on_seen(cards)
                    except Exception:
                        pass
                who = {"owner": owner, "done_keys": done_keys, "recent_authors": recent_authors, "banned": banned}
                fit_all = pick_candidates(cards, limit=10_000, **who)
                plan = choose(cands) if cands else []
                res: dict[str, Any] = {"keyword": ", ".join(keywords), "seen": len(cards), "candidates": len(cands), "planned": len(plan),
                                       "posted": 0, "failed": 0, "plan": [(c["author"], c["reactions"], t) for c, t in plan],
                                       # per search: how many posts fit (0 = nothing new there, the caller rests that keyword)
                                       "by_kw": {kw: sum(1 for c in fit_all if c.get("kw") == kw) for kw in searched},
                                       "funnel": dict(funnel(cards, **who))}
                if dry_run:
                    return res
                on = searched[-1] if searched else None  # the page currently open
                # Every planned comment is a candidate: when one post's box will not open, the next one is tried in the same
                # session (the old code stopped after the first, so one closed post cost the whole session).
                for i, (c, text) in enumerate(plan):
                    try:
                        if c.get("kw") != on:
                            await _search(page, c["kw"])
                            on = c["kw"]
                        ok = await _post_comment(page, c, text)
                    except Exception as e:  # one broken post must not stop the rest
                        ok = False
                        res["error"] = str(e)[:160]
                    on_posted(c, text, ok)
                    res["posted" if ok else "failed"] += 1
                    if res["posted"] >= limit or res["failed"] >= MAX_FAILS_PER_SESSION or i == len(plan) - 1:
                        break
                    # the long human-like pause belongs BETWEEN two comments. After the last one it only kept the browser
                    # (and with it the hourly analytics read) locked for up to 150 s. After a failure nothing was posted,
                    # so a short pause is enough before the next post is tried.
                    await asyncio.sleep(random.uniform(60, 150) if ok else random.uniform(4, 9))
                await asyncio.sleep(random.uniform(3, 6))  # let the last comment settle before the browser closes
                return res
            finally:
                await ctx.close()


async def scan_posts(browser: LinkedInBrowser, keywords: list[str], per_keyword: int = 12) -> list[dict[str, Any]]:
    """Read-only: search each keyword and return the posts seen (author, text, counts). Used to learn which fintech and
    product-analysis topics are getting reach. Nothing is posted."""
    seen: dict[str, dict[str, Any]] = {}
    async with browser._lock:
        async with async_playwright() as pw:
            ctx = await browser._context(pw, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                for kw in keywords:
                    await _search(page, kw)
                    for c in (await _cards(page))[:per_keyword]:
                        seen.setdefault(c["key"], {**c, "kw": kw})
                    await asyncio.sleep(random.uniform(3, 6))
            finally:
                await ctx.close()
    return list(seen.values())
