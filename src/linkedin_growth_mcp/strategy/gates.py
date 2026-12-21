"""Pre-publish safety gates for unattended posting. Every check is deterministic (no LLM judgement)."""
from __future__ import annotations

import re

NUM = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")
PCT = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)\s*(?:%|per ?cent|percent|pp\b)", re.IGNORECASE)
MULT = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)\s*(?:x\b|times\b)", re.IGNORECASE)
FORBIDDEN = re.compile(
    r"\b(subscribe|avoid this|must[- ]apply|buy|sell|(?:should|must|can|could|would|to|and|or|just|then) hold|hold (?:it|this|the (?:stock|shares?|ipo)|for|on)|target price|multibagger|guaranteed|sure[- ]shot|"
    r"can't go wrong|do not miss|don't miss|best ipo|worst ipo|apply for|skip this)\b", re.IGNORECASE)
LINK_OR_MENTION = re.compile(r"https?://|www\.|\b[\w-]+\.(?:com|in|io|co|net|org)\b|(?<!\w)@\w", re.IGNORECASE)
DISCLAIMER = re.compile(r"not (an )?(investment|financial) advice", re.IGNORECASE)

_YEAR_LINE = re.compile(r"^(?P<year>(?:FY\s*)?\d{2,4}(?:\s*[-–/]\s*\d{2,4})?):\s*revenue\s+(?P<rev>-?[\d.]+|None)\s*cr",
                        re.IGNORECASE)
_METRICS = {"revenue": r"revenue\s+(-?[\d.]+)\s*cr", "ebitda": r"EBITDA\s+(-?[\d.]+)\s*cr", "pat": r"PAT\s+(-?[\d.]+)\s*cr"}


def _floats(text: str) -> list[float]:
    out = []
    for tok in NUM.findall(text):
        try:
            out.append(float(tok.replace(",", "")))
        except ValueError:
            pass
    return out


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def _near(v: float, pool: list[float], rel: float = 0.008, absolute: float = 0.51) -> bool:
    """Match allowing the rounding a writer would apply (803.629 -> 804, 21.25 -> 21.3)."""
    return any(abs(v - p) <= max(0.0051, abs(p) * rel) or (float(v).is_integer() and abs(v - p) <= absolute) for p in pool)


def yearly_metrics(facts: str) -> dict[str, dict[str, float]]:
    """{'revenue': {'FY 2024': 657.5, ...}, 'pat': {...}} parsed from the FACTS lines."""
    out: dict[str, dict[str, float]] = {k: {} for k in _METRICS}
    for line in facts.splitlines():
        m = _YEAR_LINE.match(line.strip())
        if not m:
            continue
        year = m.group("year").strip()
        for key, rx in _METRICS.items():
            mm = re.search(rx, line, re.IGNORECASE)
            if mm:
                try:
                    out[key][year] = float(mm.group(1))
                except ValueError:
                    pass
    return out


def derived_percents(facts: str) -> list[float]:
    """Percentages a writer may legitimately compute: YoY growth, total growth, CAGR and margins."""
    ym = yearly_metrics(facts)
    out: list[float] = []
    for key, series in ym.items():
        years = sorted(series, key=lambda y: re.sub(r"\D", "", y))
        vals = [series[y] for y in years]
        for a, b in zip(vals, vals[1:]):
            if a:
                out.append(100 * (b / a - 1))
        if len(vals) >= 2 and vals[0] > 0 and vals[-1] > 0:
            out.append(100 * (vals[-1] / vals[0] - 1))
            out.append(100 * ((vals[-1] / vals[0]) ** (1 / (len(vals) - 1)) - 1))
    for num in ("pat", "ebitda"):
        for y, v in ym[num].items():
            r = ym["revenue"].get(y)
            if r:
                out.append(100 * v / r)
    return [abs(x) for x in out]


def derived_multiples(facts: str) -> list[float]:
    """'N times larger' figures: any pair of revenue figures (IPO company vs its one peer)."""
    revs = [_num(m) for m in re.findall(r"revenue\s+(-?[\d.,]+)\s*cr", facts, re.IGNORECASE) if m not in ("", ".")]
    return [a / b for a in revs for b in revs if b and a != b]


def ungrounded_numbers(text: str, facts: str) -> list[float]:
    """Numbers in the post that are not in FACTS (percentages and multiples may also be computed from FACTS)."""
    base = sorted({abs(v) for v in _floats(facts)})
    pct_pool = base + derived_percents(facts)
    mult_pool = derived_multiples(facts)
    pct_vals = {_num(m) for m in PCT.findall(text)}
    mult_vals = {_num(m) for m in MULT.findall(text)}
    bad = []
    for v in _floats(text):
        if v <= 12 and float(v).is_integer():  # list numbering, 'top 3', month/day
            continue
        if 1990 <= v <= 2100 and float(v).is_integer():  # years
            continue
        if v in pct_vals:  # a percentage: stated in FACTS or computed from FACTS, to the writer's rounding
            slack = 0.51 if float(v).is_integer() else 0.06
            ok = any(abs(v - p) <= slack for p in pct_pool)
        elif v in mult_vals:
            ok = any(abs(v - p) <= 0.06 + 0.02 * v for p in mult_pool) or _near(v, base)
        else:
            ok = _near(v, base)
        if not ok:
            bad.append(v)
    return bad


HASHTAG = re.compile(r"(?<!\w)#\w+")
GENERAL_LENGTH = (350, 3000)  # characters a post may have
MAX_HASHTAGS = 3
RECENT_OPENERS = 10  # how many recent posts the repeat-opener gate compares against
LINE_RULE_ENABLED = False  # owner decision 2026-11-25: the 10-word line rule is off (reach did not improve under it)
MAX_LINE_WORDS = 10  # lint, not a gate: a line longer than this is sent back for one rewrite, then accepted as is


def lint_general(text: str) -> list[str]:
    """Soft checks for non-IPO posts. A hit earns ONE redraft with these hints; a second hit never blocks the post.

    Form only: line length (mobile readers see about ten words per row) and the closing shape (a question last,
    so the post asks for a comment)."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip() and not HASHTAG.match(ln.strip())]
    hints: list[str] = []
    long = [ln for ln in lines if len(ln.split()) > MAX_LINE_WORDS] if LINE_RULE_ENABLED else []
    if long:
        hints.append(f"{len(long)} line(s) longer than {MAX_LINE_WORDS} words: break each into lines of at most "
                     f"{MAX_LINE_WORDS} words, e.g. '{long[0][:60]}...'")
    if lines and not lines[-1].rstrip().endswith("?"):
        hints.append("the last line is not a question: end with one short punchy line, then one question the reader "
                     "can answer in under ten words")
    return hints
BARE_OPEN = re.compile(r"^[^\w₹$]{0,3}[₹$]?\s?\d")
MANY_DECIMALS = re.compile(r"(?<![\w.])\d[\d,]*\.\d{3,}")
PROCEEDS_CLAIM = re.compile(
    r"primary objective|main objective|funding (?:its |their |the )?(?:future|expansion|growth)|future operations|"
    r"working capital|repay(?:ing|ment of)? (?:its |their )?debt|general corporate purposes|"
    r"(?:proceeds|funds) (?:will|would|to) be (?:used|utili[sz]ed)", re.IGNORECASE)


_COMPUTED_FIG = re.compile(r"(\d[\d,]*\.?\d*)(?=\s*(?:%|x\b))")


def required_comparison_figures(facts: str) -> list[float]:
    """Figures from the 'Computed:' lines (growth, margins, P/E, scale) that the post must actually show."""
    out: list[float] = []
    for line in facts.splitlines():
        if line.startswith("Computed:"):
            out += [float(m.replace(",", "")) for m in _COMPUTED_FIG.findall(line)]
    return out


def comparison_shown(text: str, facts: str, need: int = 3) -> bool:
    req = required_comparison_figures(facts)
    if len(req) < need:
        return True  # not enough computed figures to demand any
    have = _floats(text)
    shown = sum(1 for r in req if any(abs(v - r) <= (0.51 if float(v).is_integer() else 0.06) for v in have))
    return shown >= need


def style_problems(text: str, facts: str) -> list[str]:
    """Readability and sourcing rules a cheap model tends to break."""
    out: list[str] = []
    first = next((ln for ln in text.strip().splitlines() if ln.strip()), "")
    if BARE_OPEN.match(first):
        out.append("opens with a bare number: start with a plain-English sentence about the business")
    if MANY_DECIMALS.search(text):
        out.append("uses numbers with 3+ decimals: round to whole crore / one decimal")
    if len(HASHTAG.findall(text)) > MAX_HASHTAGS:
        out.append(f"more than {MAX_HASHTAGS} hashtags")
    if not comparison_shown(text, facts):
        out.append("does not show the side-by-side comparison numbers: include the 'Computed:' figures "
                   "(growth, margins, P/E, scale) as short comparison lines")
    if "Offer for sale:" in facts and not re.search(r"(?i)(existing|selling) (share|stock)holders?|selling shareholder", text):
        out.append("does not say that the offer-for-sale money goes to the selling shareholders, not the company")
    if "Peer choice:" in facts and not re.search(r"(?i)closest|nearest", text):
        out.append("does not say why this peer was chosen (it is the closest in revenue among the peers the RHP lists)")
    if "Object:" not in facts and PROCEEDS_CLAIM.search(text):
        out.append("says what the IPO money will be used for, which is not in the verified facts: remove it")
    return out


def check_post(text: str, facts: str, series: str, banned_terms: list[str] | None = None) -> list[str]:
    """Return the reasons the post must not be auto-published (empty list == all gates pass)."""
    fails: list[str] = []
    bad_terms = banned_term_hits(text, banned_terms)
    if bad_terms:
        fails.append(f"mentions off-limits terms: {bad_terms[:6]}")
    fails += style_problems(text, facts)
    if "[TBD" in text:
        fails.append("contains [TBD] placeholders")
    if not GENERAL_LENGTH[0] <= len(text) <= GENERAL_LENGTH[1]:
        fails.append(f"length {len(text)} outside {GENERAL_LENGTH[0]}-{GENERAL_LENGTH[1]} characters")
    if LINK_OR_MENTION.search(text):
        fails.append("contains a link or @mention")
    hit = FORBIDDEN.search(text)
    if hit:
        fails.append(f"advice-like wording: '{hit.group(0)}'")
    if series == "ipo" and not DISCLAIMER.search(text):
        fails.append("missing 'not investment advice' disclaimer")
    if not facts.strip():
        fails.append("no verified facts attached")
    else:
        bad = ungrounded_numbers(text, facts)
        if bad:
            fails.append(f"numbers not found in verified facts: {bad[:6]}")
    return fails


def banned_term_hits(text: str, terms: list[str] | None) -> list[str]:
    """Owner's off-limits terms (employer, vendors, client names, colleagues...) found in the text.
    Case-insensitive, whole-word match; zero model calls."""
    hits: list[str] = []
    for t in terms or []:
        t = str(t).strip()
        if len(t) < 2:
            continue
        if re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", text, re.IGNORECASE):
            hits.append(t)
    return hits


OPENER_WORDS = 4  # a draft whose first words match a recent post's is a repeat opener (the feed shows the first line first)


def _opener_key(line: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", line.lower())[:OPENER_WORDS])


def repeated_opener(text: str, recent_openers: list[str]) -> str | None:
    """The recent first line this draft's first line copies (same first OPENER_WORDS words), else None."""
    first = next((ln for ln in text.strip().splitlines() if ln.strip()), "")
    key = _opener_key(first)
    if len(key.split()) < OPENER_WORDS:
        return None
    return next((o for o in recent_openers if _opener_key(o) == key), None)


# First-person experience claims. An outside-analyst post (fintech, product breakdown) has no personal story behind it, so any
# "I ignored / I used to / my team / we shipped" is an invented one.
INVENTED_EXPERIENCE = re.compile(
    r"\bI\s+(was|used to|ignored|built|worked|learned|learnt|made|had|did|saw|realized|realised|thought|spent|lost|missed|shipped|ran|"
    r"tracked|found|noticed|failed|got|joined|led|wrote|tested|once|never knew|didn't|did not|have been|ve been|'ve)\b|"
    r"\b(my|our) (team|manager|company|last (job|role|project)|first (job|project))\b|\bwe (built|shipped|saw|ran|found|launched)\b|"
    r"\byou have permission\b|\bI (ignored|admit|confess)", re.IGNORECASE)


# Recycled content. Measured on the first 39 posts: one stock sentence ("You have permission to stop ...") sat in 12 of them
# and the same two figures in 9 each, while reach from the owner's own network fell by two thirds. Followers see every post,
# so a template or a figure they have already read several times is treated as a defect, like a repeated opener.
RECYCLE_WINDOW = 15   # recent posts a draft is compared against
PHRASE_WORDS = 5      # length of the word run that counts as "the same phrase"
PHRASE_POSTS = 3      # a phrase already in this many recent posts is a template tic: hard gate
FIGURE_POSTS = 4      # a figure already in this many recent posts has been told enough for now: soft (one redraft)
FIGURE_MIN = 50       # smaller numbers are too common to mean 'the same story again'
_WORD = re.compile(r"[a-z0-9']+")
_FIGURE = re.compile(r"(?<![\w.,])\d[\d,]*(?:\.\d+)?(?![\w]|[.,]\d)")


def _phrases(text: str) -> set[str]:
    words = _WORD.findall(HASHTAG.sub(" ", text).lower())
    return {" ".join(words[i:i + PHRASE_WORDS]) for i in range(len(words) - PHRASE_WORDS + 1)}


def _figures(text: str) -> set[str]:
    """Figures worth tracking: FIGURE_MIN or more, not a calendar year. Small ones ('3 steps', '10 minutes', '24 hours')
    are ordinary writing and would only produce noise."""
    out = set()
    for tok in _FIGURE.findall(HASHTAG.sub(" ", text)):
        norm = tok.replace(",", "")
        try:
            v = float(norm)
        except ValueError:
            continue
        if v < FIGURE_MIN or (v.is_integer() and 1990 <= v <= 2100):
            continue
        out.add(norm)
    return out


def overused(recent_texts: list[str]) -> dict[str, list[str]]:
    """What the last RECYCLE_WINDOW posts have already said too often: {'phrases': [...], 'figures': [...]}, most used first."""
    recent = list(recent_texts)[-RECYCLE_WINDOW:]
    p_count: dict[str, int] = {}
    f_count: dict[str, int] = {}
    for t in recent:
        for p in _phrases(t):
            p_count[p] = p_count.get(p, 0) + 1
        for f in _figures(t):
            f_count[f] = f_count.get(f, 0) + 1
    phrases = sorted((p for p, n in p_count.items() if n >= PHRASE_POSTS), key=lambda p: (-p_count[p], p))
    figures = sorted((f for f, n in f_count.items() if n >= FIGURE_POSTS), key=lambda f: (-f_count[f], f))
    return {"phrases": phrases, "figures": figures}


def merge_phrases(phrases: list[str]) -> list[str]:
    """Overlapping word runs joined into the longest phrase they form, for showing to the model or the owner
    ('you have permission to stop' + 'have permission to stop treating' -> 'you have permission to stop treating')."""
    split = [p.split() for p in phrases]
    heads = {tuple(w[:-1]): w for w in split}   # a run, looked up by its first PHRASE_WORDS-1 words
    tails = {tuple(w[1:]) for w in split}
    out = []
    for w in split:
        if tuple(w[:-1]) in tails:               # continues another run: it is shown as part of that one
            continue
        run, seen = list(w), {tuple(w)}
        while (nxt := heads.get(tuple(run[-(PHRASE_WORDS - 1):]))) and tuple(nxt) not in seen:
            seen.add(tuple(nxt))
            run.append(nxt[-1])
        out.append(" ".join(run))
    return out or phrases[:1]


def recycled(text: str, recent_texts: list[str] | None) -> dict[str, list[str]]:
    """The overused phrases and figures this draft repeats (empty lists = fresh)."""
    if not recent_texts:
        return {"phrases": [], "figures": []}
    used = overused(recent_texts)
    mine_p, mine_f = _phrases(text), _figures(text)
    return {"phrases": [p for p in used["phrases"] if p in mine_p], "figures": [f for f in used["figures"] if f in mine_f]}


def recycled_figures_hint(text: str, recent_texts: list[str] | None) -> list[str]:
    """Soft: a figure told in FIGURE_POSTS or more recent posts earns one redraft, never a block."""
    figs = recycled(text, recent_texts)["figures"]
    if not figs:
        return []
    return [f"repeats figures readers have seen in at least {FIGURE_POSTS} recent posts ({', '.join(figs[:5])}): build the post "
            "on a different fact from FACTS, or make the point without these figures"]


def check_general(text: str, banned_terms: list[str] | None = None, facts: str = "",
                  recent_openers: list[str] | None = None, outside_analyst: bool = False,
                  recent_texts: list[str] | None = None) -> list[str]:
    """Gates for non-IPO posts: no verified-facts pack exists, so only form, safety and wording are checked."""
    fails: list[str] = []
    dup = repeated_opener(text, recent_openers or [])
    if dup:
        fails.append(f"opens like a recent post ('{dup[:40]}'): write a different first line")
    stock = merge_phrases(recycled(text, recent_texts)["phrases"])
    if stock:
        fails.append(f"reuses wording from at least {PHRASE_POSTS} recent posts ('{stock[0]}'"
                     + (f", '{stock[1]}'" if len(stock) > 1 else "") + "): say it in new words and use a different structure")
    bad_terms = banned_term_hits(text, banned_terms)
    if bad_terms:
        fails.append(f"mentions off-limits terms: {bad_terms[:6]}")
    if outside_analyst:
        inv = INVENTED_EXPERIENCE.search(text)
        if inv:
            fails.append(f"invented personal experience ('{inv.group(0)[:40]}'): this is an outside analysis, the author has no story "
                         "here. Write it as an observer: no 'I did', 'my team', 'we built'. 'What I would track' is fine")
    if "[TBD" in text:
        fails.append("contains [TBD] placeholders")
    if not GENERAL_LENGTH[0] <= len(text) <= GENERAL_LENGTH[1]:
        fails.append(f"length {len(text)} outside {GENERAL_LENGTH[0]}-{GENERAL_LENGTH[1]} characters")
    if LINK_OR_MENTION.search(text):
        fails.append("contains a link or @mention")
    hit = FORBIDDEN.search(text)
    if hit:
        fails.append(f"advice-like wording: '{hit.group(0)}'")
    first = next((ln for ln in text.strip().splitlines() if ln.strip()), "")
    if BARE_OPEN.match(first):
        # number-led opener is a tested arm for non-IPO posts: only "<count> <thing>" and only with a story bank / facts
        # attached (the numbers gate below then confirms the figure is sourced). Currency or bare figures stay banned.
        if not re.match(r"^\s*[\d,]+\s+[A-Za-z]", first) or not facts.strip():
            fails.append("opens with a bare number or currency (allowed only as '<count> <thing>' sourced from the story bank)")
    if len(HASHTAG.findall(text)) > MAX_HASHTAGS:
        fails.append(f"more than {MAX_HASHTAGS} hashtags")
    if re.search(r"[\u2013\u2014]", text):
        fails.append("contains an em or en dash")
    if facts.strip():  # owner's story bank attached: every figure must come from it
        bad = ungrounded_numbers(text, facts)
        if bad:
            fails.append(f"numbers not found in the story bank: {bad[:6]}")
    return fails
