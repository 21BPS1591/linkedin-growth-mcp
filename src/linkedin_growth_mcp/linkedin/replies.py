"""Replies other people leave under the owner's comments on THEIR posts: read them from LinkedIn notifications, answer them.

All LinkedIn page knowledge for this feature lives here. A notification card is a clickable overlay link whose href carries
the ids (commentUrn = the owner's comment, replyUrn = the other person's reply) and whose parent's text is
"<Name> mentioned you in a comment." / "<Name> replied to your comment." followed by the reply and then the post.
Parsing and the reply checks are plain functions with no browser, so they can be tested.
"""
from __future__ import annotations

import asyncio
import random
import re
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from patchright.async_api import async_playwright

from .browser import LinkedInBrowser, LoginExpired
from .engage import _GENERIC_OPEN, _LINKS, _EMOJI
from .publish import strip_dashes

NOTIFICATIONS = "https://www.linkedin.com/notifications/"
MIN_WORDS, MAX_WORDS = 4, 55

_REPLY_HEAD = re.compile(r"^(?P<who>.+?)\s+(?:replied to your comment|replied to a comment you|mentioned you in a comment|"
                         r"replied to your reply|commented on your comment)\b", re.IGNORECASE)
_LIKED_HEAD = re.compile(r"liked your comment\.?$|^Your comment has gained", re.IGNORECASE)

_CARDS_JS = """()=>[...document.querySelectorAll('main a')].filter(a=>!(a.innerText||'').trim()&&a.parentElement)
  .map(a=>({href:a.href, text:(a.parentElement.innerText||'').trim()})).filter(x=>x.text)"""

# marks the Reply button that belongs to the reply whose text starts with `snip` (the lowest ancestor holding both)
_MARK_JS = """(snip)=>{
  const w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT); let n;
  while(n=w.nextNode()){
    if(!n.textContent.includes(snip)) continue;
    let e=n.parentElement;
    for(let k=0;k<12&&e;k++){
      const b=[...e.querySelectorAll('button')].find(b=>(b.getAttribute('aria-label')||'').startsWith('Reply'));
      if(b){ b.setAttribute('data-rp','1'); return true; }
      e=e.parentElement; }
  } return false;}"""


def _id(urn: str) -> str:
    m = re.search(r"(\d{8,})", urn or "")
    return m.group(1) if m else ""


def parse_notification(text: str, href: str, owner: str = "") -> dict[str, Any] | None:
    """One notification card -> {"kind": "reply", ...} for a reply under the owner's comment,
    {"kind": "ref", "comment_urn", "my_comment"} for a like / impressions card that quotes the owner's comment, or None."""
    q = parse_qs(urlparse(href).query)
    comment_urn = _id((q.get("commentUrn") or [""])[0])
    reply_urn = _id((q.get("replyUrn") or [""])[0])
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text.replace("​", "")) if b.strip()]
    if not blocks or not comment_urn:
        return None
    head = blocks[0]
    if _LIKED_HEAD.search(head):
        return {"kind": "ref", "comment_urn": comment_urn, "my_comment": blocks[1] if len(blocks) > 1 else ""}
    m = _REPLY_HEAD.match(head)
    if not m or not reply_urn or len(blocks) < 2:
        return None
    reply = blocks[1]
    first = owner.strip()
    if first and reply.lower().startswith(first.lower()):  # LinkedIn tags the owner at the start of a reply
        reply = reply[len(first):].lstrip(" ,:-")
    return {"kind": "reply", "reply_urn": reply_urn, "comment_urn": comment_urn, "author": m.group("who").strip(),
            "reply_text": reply.strip(), "post_text": "\n\n".join(blocks[2:])[:3000], "href": href}


def reply_problems(text: str, banned: list[str], recent: list[str]) -> list[str]:
    """Why a drafted reply must not be sent. Empty list = fine. Looser than a top-level comment: it answers a person."""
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
    flags = [f for f in aitells.lint_ai_tells(t)["flags"] if f != "no_closing_question"]
    if flags:
        why.append("AI tells: " + ", ".join(flags)[:80])
    words = set(re.findall(r"[a-z']+", t.lower()))
    for r in recent[-12:]:
        rw = set(re.findall(r"[a-z']+", r.lower()))
        if rw and words and len(words & rw) / len(words | rw) > 0.6:
            why.append("too similar to an earlier reply")
            break
    return why


def tidy_reply(text: str) -> str:
    return " ".join(strip_dashes(text).split())


async def read_notifications(page, owner: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Open the notifications page and return (replies to the owner's comments, {comment id: the owner's comment text})."""
    await page.goto(NOTIFICATIONS, wait_until="domcontentloaded")
    await asyncio.sleep(random.uniform(4, 6))
    if "/login" in page.url or "/checkpoint" in page.url or "authwall" in page.url:
        raise LoginExpired("LinkedIn session is not logged in (or hit a checkpoint). Run `--login` again.")
    for _ in range(4):
        await page.mouse.wheel(0, random.randint(700, 1000))
        await asyncio.sleep(random.uniform(1.0, 2.0))
    replies: dict[str, dict[str, Any]] = {}
    refs: dict[str, str] = {}
    for raw in await page.evaluate(_CARDS_JS):
        n = parse_notification(raw["text"], raw["href"], owner)
        if not n:
            continue
        if n["kind"] == "ref":
            if n["my_comment"]:
                refs.setdefault(n["comment_urn"], n["my_comment"])
        else:
            replies.setdefault(n["reply_urn"], n)
    out = list(replies.values())
    for r in out:
        r["my_comment"] = refs.get(r["comment_urn"], "")
    return out, refs


async def send_reply(page, n: dict[str, Any], text: str) -> bool:
    """Open the notification's thread, reply under the person's reply. True only when the text is then visible and no longer
    sitting unsent in the box."""
    await page.goto(n["href"], wait_until="domcontentloaded")
    await asyncio.sleep(random.uniform(6, 9))
    if "/login" in page.url or "/checkpoint" in page.url or "authwall" in page.url:
        raise LoginExpired("LinkedIn session is not logged in (or hit a checkpoint). Run `--login` again.")
    snip = " ".join(n["reply_text"].split())[:36]
    if not snip or not await page.evaluate(_MARK_JS, snip):
        return False  # the reply is no longer on the page (deleted, or the page did not open the thread)
    btn = page.locator("button[data-rp='1']").first
    await btn.scroll_into_view_if_needed()
    await asyncio.sleep(random.uniform(0.8, 1.6))
    try:
        await btn.click(timeout=5_000)
    except Exception:
        await btn.evaluate("b=>b.click()")
    editor = page.locator(".tiptap.ProseMirror-focused, [aria-label='Text editor for creating comment']").last
    await editor.wait_for(timeout=8_000)
    await editor.click()
    await page.keyboard.press("Control+End")  # keep the tag LinkedIn put in the box, write after it
    await page.keyboard.type(" " + text, delay=random.randint(25, 70))
    await asyncio.sleep(random.uniform(1.5, 3.0))
    submit = page.locator("button:not([aria-label])").filter(has_text=re.compile(r"^\s*Reply\s*$")).last
    await submit.click()
    await asyncio.sleep(random.uniform(3.0, 5.0))
    still_typed = [t for t in await page.locator(".tiptap.ProseMirror").all_inner_texts() if text[:40] in t]
    return text[:40] in (await page.inner_text("body")) and not still_typed


async def run_session(browser: LinkedInBrowser, owner: str, triage: Callable[[list[dict[str, Any]]], list[tuple[dict[str, Any], str]]],
                      limit: int, on_sent: Callable[[dict[str, Any], str, bool], None], dry_run: bool = False) -> dict[str, Any]:
    """One browser session: read the notifications, let `triage` record them and decide which to answer, send up to `limit`."""
    async with browser._lock:
        async with async_playwright() as pw:
            ctx = await browser._context(pw, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                found, _ = await read_notifications(page, owner)
                plan = triage(found)
                res: dict[str, Any] = {"found": len(found), "planned": len(plan), "sent": 0, "failed": 0,
                                       "plan": [(n["author"], t) for n, t in plan]}
                if dry_run:
                    return res
                todo = plan[:limit]
                for i, (n, text) in enumerate(todo):
                    try:
                        ok = await send_reply(page, n, text)
                    except LoginExpired:
                        raise
                    except Exception as e:  # one broken thread must not stop the rest
                        ok = False
                        res["error"] = str(e)[:160]
                    on_sent(n, text, ok)
                    res["sent" if ok else "failed"] += 1
                    if res["failed"] >= 2:
                        break
                    # long pause only between two replies; after the last one it just held the browser lock
                    await asyncio.sleep(random.uniform(40, 90) if i < len(todo) - 1 else random.uniform(3, 6))
                return res
            finally:
                await ctx.close()
