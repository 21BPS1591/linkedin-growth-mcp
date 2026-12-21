"""Prompts for the comments the autopilot leaves on other people's posts: read first, then write, then a second judge."""
from __future__ import annotations

import json
from typing import Any

RULES = (
    "Write like a working analyst leaving a useful comment, in plain simple English, first person. "
    "15 to 50 words, one to three short sentences, no line breaks. "
    "The comment must prove the post was read: build it on ONE specific detail from the post (a number, a step, a tool, "
    "a claim, a trade-off) and add something a stranger could not have written without reading it: a concrete practical "
    "example, a caveat from real practice, or ONE narrow question about that detail that the author can answer. "
    "Be warm and constructive. Never argue against the post's main point or imply the author is wrong; extend it instead. "
    "Never open with praise or thanks (no 'Great post', 'Love this', 'Insightful', 'Thanks for sharing', 'Well said'). "
    "No vague claims like 'significantly reduces time' or 'is a game changer'. "
    "No emojis, hashtags, links, mentions, dashes, or sales talk. No 'As a ...'. Do not just agree. "
    "Do not claim any personal experience, result, employer or number that is not in OWNER FACTS; if nothing there fits, "
    "write from general professional knowledge without claiming it happened to you. "
    "If the post is off topic for a business analyst working in Power BI, Looker Studio, Excel, finance, data, fintech, payments or product analytics, is a "
    "personal tragedy or news, politics, religion, an ad, a plain list or carousel with no argument to build on, "
    "or you cannot add real value, leave it out. "
    "NEVER comment on any post about jobs, internships, hiring, openings, referrals, resumes, placements, recruiting or "
    "'we are looking for' roles, even if it also mentions Power BI or data. Leave those out entirely."
)


# Each comment is assigned a different shape, so they do not all read "statement, then a do-you-X-or-Y question".
SHAPES = (
    "a short practical tip that extends the post's detail (no question)",
    "an edge case or caveat that the post's detail runs into in real work (no question)",
    "one narrow question about the post's detail, with no statement before it",
    "a concrete mini example of the post's idea on a different kind of data (no question)",
    "a one-sentence reframe of the post's point in your own words, then one small addition (no question)",
    "a short contrast: what usually goes wrong before this works, in two sentences (no question)",
    "a two-sentence 'if you also need X, try Y' suggestion that fits the post (no question)",
)


def pick_shapes(n: int, used_recently: list[str]) -> list[str]:
    """n distinct shapes, least recently used first."""
    order = sorted(range(len(SHAPES)), key=lambda i: (used_recently[::-1].index(SHAPES[i]) if SHAPES[i] in used_recently else 99), reverse=True)
    return [SHAPES[i] for i in order[:n]]


def build_prompt(cands: list[dict[str, Any]], owner_facts: str, voice: str, how_many: int,
                 shapes: list[str] | None = None, recent: list[str] | None = None) -> str:
    posts = [{"i": i, "author": c["author"], "author_headline": c["headline"], "reactions": c["reactions"],
              "comments_so_far": c["comments"], "full_post": c["text"][:2500],
              "required_shape": (shapes or [""] * len(cands))[i % max(len(shapes or [""]), 1)]} for i, c in enumerate(cands)]
    return "\n".join([
        f"You write LinkedIn comments for a business analyst. FIRST read each post fully. Pick at most {how_many} posts "
        "where you can add real value, and for each one fill the fields in this order: what the post argues, the one detail "
        "you will build on, then the comment.",
        "RULES: " + RULES,
        "Each post has a required_shape: write that shape, and make the comments clearly different from each other in length "
        "(somewhere between 15 and 50 words), first words and sentence pattern. Do not end every comment with a question.",
        "RECENT COMMENTS ALREADY POSTED (never reuse their first words, sentence pattern or closing; sound like a different "
        "moment of thought): " + json.dumps((recent or [])[-8:], ensure_ascii=False),
        "OWNER FACTS (the only personal facts you may use): " + (owner_facts[:1500] or "none"),
        "VOICE NOTES: " + (voice[:500] or "plain, specific, no hype"),
        "POSTS (JSON): " + json.dumps(posts, ensure_ascii=False),
        'Return JSON only: {"comments":[{"i":<post index>,"post_point":"<one sentence: what the post says>",'
        '"detail":"<the specific detail quoted or paraphrased from the post>","comment":"<text>"}]}. '
        'Return {"comments":[]} if none deserve a comment.',
    ])


def judge_prompt(items: list[dict[str, Any]]) -> str:
    """items: [{i, post, comment}]. A strict second reader that rejects comments a stranger could have written unread."""
    return "\n".join([
        "You are a strict editor checking LinkedIn comments before they are posted under a real person's name.",
        "For each item decide keep=true only if ALL hold: (1) it uses a specific detail that is really in the post; "
        "(2) it adds a concrete example, caveat or narrow question, not a generic statement; (3) it does not contradict or "
        "belittle the author; (4) every factual claim is true or general knowledge, with no invented personal experience; "
        "(5) it would not look like spam or AI filler to the author; (6) the author would find it genuinely useful or interesting, "
        "not obvious or filler. Give each a score from 1 to 10 for how good it is as a public comment; 8 or more only for "
        "comments you would be happy to see under your own name.",
        "ITEMS (JSON): " + json.dumps(items, ensure_ascii=False),
        'Return JSON only: {"verdicts":[{"i":<index>,"score":<1-10>,"keep":true|false,"reason":"<short>"}]}.',
    ])


# Owner decision 2026-12-21: everyone who writes gets an answer, on the owner's own posts and under the owner's comments.
# (Before that, thanks and agreement were closed without a reply: 27 of 28 incoming replies got none.)
REPLY_RULES = (
    "You answer people who wrote to the owner on LinkedIn. Each thread says `where`: 'comment on the owner's own post' "
    "(they commented on a post the owner wrote; post_excerpt is the owner's post) or 'reply under the owner's comment' "
    "(on someone else's post). EVERY real person gets an answer: use action 'reply' and set `kind`. "
    "kind 'answer' when the latest message holds a question, a disagreement, a request for detail, an example of their own "
    "or any point to build on: answer exactly that in 8 to 45 words, one to three short sentences. "
    "kind 'ack' when it is only thanks, agreement, praise or an emoji: reply in 5 to 18 words, one sentence, that picks up "
    "the specific thing they said or liked and adds one small useful detail; no question, nothing generic. "
    "Use action 'close' ONLY when: the message looks automated, is spam, sells something or is abusive (close_type "
    "'automated', 'spam', 'sales' or 'abuse'); or turns_left is 0 (close_type 'done'); or `already_answered_once` is true "
    "and the latest message is again only thanks, agreement or an emoji (close_type 'repeat_thanks': never trade "
    "thank-yous back and forth). "
    "When `must_answer` is true the owner has NOT answered this person yet. The owner's original comment or post does not "
    "count as an answer, so a first thank-you is never a repeat: it gets a kind 'ack' reply. With must_answer true, 'close' "
    "is allowed only with close_type 'automated', 'spam', 'sales' or 'abuse'. "
    "Write plain simple English, first person, warm and direct. Do not start with the person's name, praise or thanks "
    "(no 'Great point', 'Thanks for', 'Absolutely', 'Well said'). Do not repeat what the owner already said earlier in the thread. "
    "No emojis, hashtags, links, mentions, dashes or sales talk. Do not invent any personal experience, result, employer or "
    "number: use only OWNER FACTS and what is in the thread; if the honest answer is that you do not know, say so briefly. "
    "Leave out a closing question unless the conversation truly needs one more turn."
)


def reply_prompt(threads: list[dict[str, Any]], owner_facts: str, voice: str, recent: list[str]) -> str:
    """threads: [{i, author, post_excerpt, my_comment, history: [{who, text}], latest, my_replies_so_far, turns_left}]."""
    return "\n".join([
        "You write follow-up replies for a business analyst on LinkedIn. Read each thread, then decide.",
        "RULES: " + REPLY_RULES,
        "A thread with turns_left 0 must be closed. Make replies differ from each other in first words and length.",
        "RECENT REPLIES ALREADY SENT (never reuse their first words or pattern): " + json.dumps(recent[-8:], ensure_ascii=False),
        "OWNER FACTS (the only personal facts you may use): " + (owner_facts[:1500] or "none"),
        "VOICE NOTES: " + (voice[:500] or "plain, specific, no hype"),
        "THREADS (JSON): " + json.dumps(threads, ensure_ascii=False),
        'Return JSON only: {"decisions":[{"i":<thread index>,"action":"reply"|"close","kind":"answer"|"ack",'
        '"close_type":"automated"|"spam"|"sales"|"abuse"|"repeat_thanks"|"done"|"","reason":"<short>",'
        '"reply":"<text, empty when closing>"}]}.',
    ])


def reply_judge_prompt(items: list[dict[str, Any]]) -> str:
    """items: [{i, thread, reply}]. A strict second reader for replies that go out under a real person's name."""
    return "\n".join([
        "You are a strict editor checking LinkedIn replies before they are sent under a real person's name.",
        "For each item decide keep=true only if ALL hold: (1) it answers what the other person actually said; (2) it adds "
        "something useful, not filler, thanks or praise; (3) it does not invent personal experience, results or numbers; "
        "(4) it is polite and does not argue for the sake of it; (5) it does not repeat the owner's earlier lines; "
        "(6) it reads like a person, not AI filler. Score 1 to 10; 8 or more only for replies you would be happy to send yourself. "
        "An item with kind 'ack' answers a message that was only thanks or agreement: for it, rule (2) is met by one short "
        "sentence that picks up something specific the person said; it must not be a bare 'thanks' or a generic line.",
        "ITEMS (JSON): " + json.dumps(items, ensure_ascii=False),
        'Return JSON only: {"verdicts":[{"i":<index>,"score":<1-10>,"keep":true|false,"reason":"<short>"}]}.',
    ])
