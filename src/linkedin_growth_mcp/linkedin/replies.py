"""Everyone who writes to the owner gets an answer: comments on the owner's OWN posts (read from the post page) and replies
under the owner's comments on other people's posts (read from the LinkedIn notifications).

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
# "<Name> commented on your post." (also update, article, video, photo, document): a new comment on one of the owner's posts
_OWN_POST_HEAD = re.compile(r"^(?P<who>.+?)\s+commented on your (?:post|update|article|video|photo|document|newsletter)\b", re.IGNORECASE)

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
    own = _OWN_POST_HEAD.match(head)
    if own and len(blocks) >= 2:  # the comment itself is the message to answer, and it starts its own thread
        raw_urn = (q.get("commentUrn") or [""])[0]   # "urn:li:comment:<id>" or "urn:li:comment:(activity:<post>,<id>)"
        comment_urn = _id(raw_urn.rsplit(",", 1)[-1]) or comment_urn
        return {"kind": "reply", "origin": "own_post", "reply_urn": comment_urn, "comment_urn": comment_urn,
                "author": own.group("who").strip(), "reply_text": blocks[1].strip(), "my_comment": "",
                "post_text": "\n\n".join(blocks[2:])[:3000], "href": href}
    m = _REPLY_HEAD.match(head)
    if not m or not reply_urn or len(blocks) < 2:
        return None
    reply = blocks[1]
    first = owner.strip()
    if first and reply.lower().startswith(first.lower()):  # LinkedIn tags the owner at the start of a reply
        reply = reply[len(first):].lstrip(" ,:-")
    return {"kind": "reply", "reply_urn": reply_urn, "comment_urn": comment_urn, "author": m.group("who").strip(),
            "reply_text": reply.strip(), "post_text": "\n\n".join(blocks[2:])[:3000], "href": href}


# ---- comments on the owner's own posts (read from the post page) ----
# Each comment on a post page sits in an element whose componentkey ends with ",<comment id>)". Checked live 2026-12-21.
_COMMENT_SEL = '[componentkey^="replaceableComment_"]'
_POST_COMMENTS_JS = """()=>{const els=[...document.querySelectorAll('[componentkey^="replaceableComment_"]')];
  [...document.querySelectorAll('main button')].forEach(b=>{const t=(b.innerText||'').trim();
    if(/^(…|[.]{3})[ ]*more$/i.test(t) || /(previous|more|earlier) repl|^(see|load|view|show) .*repl|^[0-9]+ repl/i.test(t)) b.click();});
  return els.map(e=>({key:e.getAttribute('componentkey'), text:(e.innerText||'').trim()}))}"""
_AGE_LINE = re.compile(r"^(?P<n>\d+)\s*(?P<u>s|m|h|d|w|mo|yr)\b", re.IGNORECASE)
_CHROME_LINES = {"… more", "...more", "… see more", "like", "reply", "author", "see translation"}
MAX_COMMENT_AGE_DAYS = 14   # an older comment is left to the owner: a bot answer weeks later looks odd
MAX_OWN_POSTS_PER_SESSION = 3


def parse_post_comment(key: str, text: str, owner: str = "") -> dict[str, Any] | None:
    """One comment element of a post page -> {id, author, is_owner, age_days, text}, or None when it cannot be read."""
    cid = _id((key or "").rsplit(",", 1)[-1])
    lines = [ln.strip() for ln in text.replace("\u200b", "").splitlines() if ln.strip()]
    age_i = next((i for i, ln in enumerate(lines[:8]) if _AGE_LINE.match(ln)), None)
    if not cid or age_i is None or age_i == 0:
        return None
    head = lines[0]
    author = re.split(r"\s{2,}|\s+•", head)[0].strip()
    is_owner = bool(owner) and author.lower() == owner.strip().lower() or any("• You" in ln or ln.endswith(" You") for ln in lines[:2])
    m = _AGE_LINE.match(lines[age_i])
    days = int(m.group("n")) * {"s": 0, "m": 0, "h": 1 / 24, "d": 1, "w": 7, "mo": 30, "yr": 365}[m.group("u").lower()]
    body = [ln for ln in lines[age_i + 1:] if ln.lower() not in _CHROME_LINES and not ln.isdigit()]
    if not author or not body:
        return None
    return {"id": cid, "author": author, "is_owner": is_owner, "age_days": days, "text": " ".join(body)[:1500],
            "post": (key or "").rsplit(",", 1)[0]}   # the post it sits under: a feed page shows comments of several posts


def own_post_items(raw: list[dict[str, str]], owner: str, post: dict[str, Any]) -> list[dict[str, Any]]:
    """Comments by other people on one of the owner's posts, as items for the reply queue.

    LinkedIn lists a reply directly after the comment it answers, so a comment followed by one of the owner's is marked
    `answered` (the owner, or an earlier run, already replied) and is only recorded, never answered twice."""
    comments = [c for c in (parse_post_comment(r["key"], r["text"], owner) for r in raw) if c]
    out: list[dict[str, Any]] = []
    thread_of: dict[str, str] = {}   # author -> the thread (their first comment) their later replies belong to
    for i, c in enumerate(comments):
        if c["is_owner"]:
            continue
        after_owner = i > 0 and comments[i - 1]["is_owner"] and comments[i - 1]["post"] == c["post"]
        thread = thread_of.get(c["author"].lower(), c["id"]) if after_owner else c["id"]
        thread_of[c["author"].lower()] = thread
        out.append({"kind": "reply", "origin": "own_post", "reply_urn": c["id"], "comment_urn": thread, "author": c["author"],
                    "reply_text": c["text"], "my_comment": "", "post_text": (post.get("text") or "")[:3000], "href": post["url"],
                    "answered": i + 1 < len(comments) and comments[i + 1]["is_owner"] and comments[i + 1]["post"] == c["post"],
                    "too_old": c["age_days"] > MAX_COMMENT_AGE_DAYS})
    return out


async def read_post_comments(page, post: dict[str, Any], owner: str) -> list[dict[str, Any]]:
    """Open one of the owner's posts and return the comments other people left on it."""
    await page.goto(post["url"], wait_until="domcontentloaded")
    await asyncio.sleep(random.uniform(5, 7))
    if "/login" in page.url or "/checkpoint" in page.url or "authwall" in page.url:
        raise LoginExpired("LinkedIn session is not logged in (or hit a checkpoint). Run `--login` again.")
    for _ in range(3):
        await page.mouse.wheel(0, random.randint(700, 1000))
        await asyncio.sleep(random.uniform(1.0, 1.8))
    await page.evaluate(_POST_COMMENTS_JS)          # first pass opens every "... more" and every folded list of replies
    await asyncio.sleep(random.uniform(1.5, 2.5))
    return own_post_items(await page.evaluate(_POST_COMMENTS_JS), owner, post)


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


class ReplyStep(RuntimeError):
    """A reply could not be sent; the message names the step that failed (it ends up in the log)."""


class AlreadyAnswered(RuntimeError):
    """The owner answered this message by hand after it was read: it must not be answered a second time."""


def _plain(text: str) -> str:
    """Letters and digits only, so a changed quote mark, space or line break on the page does not hide a match."""
    return re.sub(r"[^a-z0-9]+", "", text.lower())


async def send_reply(page, n: dict[str, Any], text: str, owner: str = "") -> bool:
    """Open the thread (the notification's link, or the owner's post), reply under the person's message. True only when the
    text is then visible and no longer sitting unsent in the box. Raises ReplyStep naming the step that failed."""
    await page.goto(n["href"], wait_until="domcontentloaded")
    await asyncio.sleep(random.uniform(6, 9))
    if "/login" in page.url or "/checkpoint" in page.url or "authwall" in page.url:
        raise LoginExpired("LinkedIn session is not logged in (or hit a checkpoint). Run `--login` again.")
    # The message's own element carries its id (checked live 2026-12-21, for comments and for replies), so its Reply button
    # is found without guessing from the text. The text search stays as the fallback.
    box = page.locator(f'{_COMMENT_SEL}[componentkey$=",{_id(n["reply_urn"])})"]').first
    try:
        await box.wait_for(state="attached", timeout=12_000)   # a slow page: the thread is drawn after the first paint
    except Exception:
        pass
    if await box.count():
        await page.evaluate(_POST_COMMENTS_JS)
        await asyncio.sleep(random.uniform(1.0, 1.8))
        now = own_post_items(await page.evaluate(_POST_COMMENTS_JS), owner, {"url": n["href"]})
        if any(c["reply_urn"] == n["reply_urn"] and c["answered"] for c in now):
            raise AlreadyAnswered(n["reply_urn"])
        btn = box.locator("button[aria-label^='Reply']").first
        if not await btn.count():
            raise ReplyStep("the message has no Reply button (replies may be switched off)")
    else:
        snip = " ".join(n["reply_text"].split())[:36]
        if not snip or not await page.evaluate(_MARK_JS, snip):
            raise ReplyStep("the message is not on the page (deleted, or the thread did not open)")
        btn = page.locator("button[data-rp='1']").first
    await btn.scroll_into_view_if_needed(timeout=8_000)
    await asyncio.sleep(random.uniform(0.8, 1.6))
    try:
        await btn.click(timeout=5_000)
    except Exception:
        await btn.evaluate("b=>b.click()")
    editor = page.locator(".tiptap.ProseMirror-focused, [aria-label='Text editor for creating comment']").last
    try:
        await editor.wait_for(timeout=8_000)
    except Exception:
        raise ReplyStep("the reply box did not open") from None
    await editor.click()
    await page.keyboard.press("Control+End")  # keep the tag LinkedIn put in the box, write after it
    await page.keyboard.type(" " + text, delay=random.randint(25, 70))
    await asyncio.sleep(random.uniform(1.5, 3.0))
    want = _plain(text)[:30]
    if want not in _plain(" ".join(await page.locator(".tiptap.ProseMirror").all_inner_texts())):
        raise ReplyStep("the text did not go into the reply box")
    submit = page.locator("button:not([aria-label])").filter(has_text=re.compile(r"^\s*Reply\s*$")).last
    if not await submit.count():
        raise ReplyStep("no Reply (send) button next to the box")
    await submit.click()
    await asyncio.sleep(random.uniform(3.0, 5.0))
    if any(want in _plain(t) for t in await page.locator(".tiptap.ProseMirror").all_inner_texts()):
        raise ReplyStep("the text stayed in the box after Reply was pressed (not sent)")
    if want not in _plain(await page.inner_text("body")):
        raise ReplyStep("the reply is not visible on the page after sending")
    return True


async def _note_failure(page, n: dict[str, Any], why: str) -> None:
    """Keep what the page looked like when a reply failed (data/reply_fail.png and .txt), like the comment bot does."""
    try:
        from .engage import DEBUG_SHOT
        folder = DEBUG_SHOT.parent
        await page.screenshot(path=str(folder / "reply_fail.png"))
        (folder / "reply_fail.txt").write_text(f"{why}\nto: {n.get('author')}\nurl: {page.url}\n", encoding="utf-8")
    except Exception:
        pass


async def run_session(browser: LinkedInBrowser, owner: str, triage: Callable[[list[dict[str, Any]]], list[tuple[dict[str, Any], str]]],
                      limit: int, on_sent: Callable[[dict[str, Any], str, bool], None], dry_run: bool = False,
                      own_posts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """One browser session: read the notifications and the comments on `own_posts` (the owner's posts that have new
    comments), let `triage` record them and decide which to answer, send up to `limit`."""
    async with browser._lock:
        async with async_playwright() as pw:
            ctx = await browser._context(pw, headless=True)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                found, _ = await read_notifications(page, owner)
                scanned: list[int] = []
                for post in (own_posts or [])[:MAX_OWN_POSTS_PER_SESSION]:
                    try:
                        mine = await read_post_comments(page, post, owner)
                    except LoginExpired:
                        raise
                    except Exception:   # one post that will not load must not stop the rest
                        continue
                    scanned.append(post["post_id"])
                    known = {n["reply_urn"] for n in found}
                    found += [n for n in mine if n["reply_urn"] not in known]
                plan = triage(found)
                res: dict[str, Any] = {"found": len(found), "planned": len(plan), "sent": 0, "failed": 0,
                                       "plan": [(n["author"], t) for n, t in plan], "own_posts_read": scanned}
                if dry_run:
                    return res
                todo = plan[:limit]
                for i, (n, text) in enumerate(todo):
                    try:
                        ok = await send_reply(page, n, text, owner)
                    except LoginExpired:
                        raise
                    except AlreadyAnswered:
                        on_sent(n, text, None)   # answered by hand in the meantime: closed, not a failure
                        res["skipped"] = res.get("skipped", 0) + 1
                        continue
                    except Exception as e:  # one broken thread must not stop the rest
                        ok = False
                        res["error"] = str(e).splitlines()[0][:160]
                        await _note_failure(page, n, res["error"])
                    on_sent(n, text, ok)
                    res["sent" if ok else "failed"] += 1
                    if res["failed"] >= 2:
                        break
                    # long pause only between two replies; after the last one it just held the browser lock
                    await asyncio.sleep(random.uniform(40, 90) if i < len(todo) - 1 else random.uniform(3, 6))
                return res
            finally:
                await ctx.close()
