from linkedin_growth_mcp.linkedin import engage

POST = ("Feed post\n\nAsha Rao\n\n \u2022 2nd\n\nSenior Analyst at Acme | Power BI\n\n5h \u2022 \n\nFollow\n\n"
        + "I rebuilt our month end report in Power BI and cut the refresh from 40 minutes to 4. " * 3 + "\n\u2026 more\n\n120\n14\n3")


def card(**kw):
    c = engage.parse_card(POST, 120, 14, 3)
    c.update(kw)
    return c


def pick(cards, **kw):
    args = dict(owner="Me Myself", done_keys=set(), recent_authors=set(), banned=[])
    args.update(kw)
    return engage.pick_candidates(cards, **args)


def test_parse_card_reads_author_age_body_and_counts():
    c = engage.parse_card(POST, 120, 14, 3)
    assert c["author"] == "Asha Rao" and c["is_person"] and c["age_h"] == 5
    assert c["text"].startswith("I rebuilt our month end report") and "\u2026 more" not in c["text"] and not c["text"].endswith("3")
    assert (c["reactions"], c["comments"], c["reposts"]) == (120, 14, 3)


def test_company_pages_and_junk_are_not_cards():
    assert engage.parse_card("Feed post\n\nZoomCharts\n\nsome text", 5, 0, 0) is None
    co = engage.parse_card(POST.replace(" \u2022 2nd", ""), 120, 14, 3)
    assert co is not None and not co["is_person"] and pick([co]) == []


def test_pick_filters():
    good = card()
    assert pick([good]) == [good]
    assert pick([good], owner="asha rao") == []                         # never the owner
    assert pick([good], done_keys={good["key"]}) == []                  # never twice
    assert pick([good], recent_authors={"asha rao"}) == []              # one comment per author per week
    assert pick([card(reactions=10)]) == []                             # no traction
    assert pick([card(comments=90)]) == []                             # thread too crowded
    assert pick([card(age_h=300)]) == []                                # too old
    assert pick([card(text="We are hiring analysts. " * 12)]) == []     # job ad
    assert pick([card(headline="Senior Talent Acquisition Partner")]) == []
    assert pick([good], banned=["Month End"]) == []


def test_pick_ranks_traction_first():
    a, b = card(key="a", reactions=40, author="A"), card(key="b", reactions=600, author="B")
    assert [c["key"] for c in pick([a, b])] == ["b", "a"]


def test_comment_problems():
    ok = "The refresh time drop is the real win here. Did you move the heavy joins into Power Query or keep them in DAX?"
    assert engage.comment_problems(ok, [], []) == []
    assert engage.comment_problems("Great post, thanks for sharing this with everyone today my friend.", [], [])
    assert engage.comment_problems("Nice.", [], [])
    assert engage.comment_problems(ok + " #powerbi", [], [])
    assert engage.comment_problems(ok, ["Power Query"], [])
    assert engage.comment_problems(ok, [], [ok])                        # repeats an earlier comment


def test_tidy_comment_removes_dashes_and_newlines():
    assert "\u2014" not in engage.tidy_comment("One idea \u2014 two\nlines")


def test_keywords_rotate_and_differ_per_run():
    assert len(set(engage.keywords_for(100, 0))) == 3
    assert engage.keywords_for(100, 0) != engage.keywords_for(100, 1)


def test_prompts_require_reading_and_judging():
    from linkedin_growth_mcp.strategy import commenting
    pr = commenting.build_prompt([card()], "facts", "voice", 2)
    assert "FIRST read each post fully" in pr and "post_point" in pr and "full_post" in pr
    assert "contradict" in commenting.judge_prompt([{"i": 0, "post": "p", "comment": "c"}])


def test_variety_rules():
    from linkedin_growth_mcp.strategy import commenting
    a = "The refresh time drop is the real win here. Which step gave you most of it, joins or the data model design?"
    b = "The refresh time gain looks big. Did you test it on the full history load or on a sample?"
    assert any("same opening" in w for w in engage.comment_problems(a, [], [a.replace("here", "there")]))
    assert any("question endings" in w for w in engage.comment_problems(b, [], ["Some earlier comment that ends with a question?"]))
    assert not any("question" in w for w in engage.comment_problems("Partitioning by month keeps incremental refresh fast, and it also makes backfills much safer for finance teams.", [], [a]))
    shapes = commenting.pick_shapes(3, [commenting.SHAPES[0], commenting.SHAPES[1]])
    assert len(set(shapes)) == 3 and commenting.SHAPES[0] not in shapes and commenting.SHAPES[1] not in shapes
    assert "required_shape" in commenting.build_prompt([card()], "f", "v", 1, shapes, [a])


def test_grounding_checks():
    post = "I rebuilt our month end report in Power BI and cut the refresh from 40 minutes to 4 using incremental refresh."
    good = "Incremental refresh is what makes month end reports in Power BI manageable. Did you partition by month?"
    assert engage.comment_problems(good, [], [], post) == []
    assert any("not grounded" in w for w in engage.comment_problems("Dashboards help teams decide faster when numbers stay consistent everyday.", [], [], post))
    assert any("figure not in the post" in w for w in engage.comment_problems(good + " We saw 73 percent savings.", [], [], post))


# ---- fixes from the 2026-12-21 review of the comment bot
def test_hr_authors_are_skipped_and_ordinary_headlines_are_not():
    for head in ("HR Manager at Acme", "Human Resources Executive", "Technical Recruiter | Hiring analysts", "Campus Placements Lead"):
        assert pick([card(headline=head)]) == [], head
    for head in ("Chartered Accountant | FP&A", "Three years in analytics | Power BI", "Senior Analyst at Acme"):
        assert len(pick([card(headline=head)])) == 1, head


def test_posts_about_work_are_kept_but_job_ads_in_any_lettering_are_not():
    body = "I rebuilt the month end report in Power BI and cut the refresh from 40 minutes to 4. " * 3
    keep = ("Many data analyst jobs go by different titles. " + body, "Of course the first version was slow. " + body,
            "Ripple effects of one bad join showed up in every report. " + body)
    for text in keep:
        assert len(pick([card(text=text)])) == 1, text[:40]
    bold_hiring = "\U0001d5ea\U0001d5f2'\U0001d5ff\U0001d5f2 \U0001d5db\U0001d5f6\U0001d5ff\U0001d5f6\U0001d5fb\U0001d5f4"  # "We're Hiring" in bold letters
    drop = (bold_hiring + " a Business Analyst. " + body, "Job alert for freshers. " + body, "Open to work, notice period 30 days. " + body,
            "RIP to a great mentor. " + body, "Join my course on DAX. " + body)
    for text in drop:
        assert pick([card(text=text)]) == [], text[:40]


def test_every_session_starts_with_a_fintech_search_and_rests_empty_ones():
    for day in range(700, 712):
        for run in range(6):
            kws = engage.keywords_for(day, run)
            assert len(set(kws)) == 3 and kws[0] in engage.FINTECH_KEYWORDS and all(k in engage.CORE_KEYWORDS for k in kws[1:])
    first = engage.keywords_for(700, 0)
    again = engage.keywords_for(700, 0, skip=set(first))
    assert not set(first) & set(again) and again[0] in engage.FINTECH_KEYWORDS
    assert len(engage.keywords_for(700, 0, skip=set(engage.KEYWORDS))) == 3   # everything resting: still searches something


def test_fintech_posts_rank_higher_and_the_log_says_why_posts_were_skipped():
    a = card(key="a", reactions=100, author="A", kw="excel dashboard")
    b = card(key="b", reactions=80, author="B", kw="upi payments")
    assert [c["key"] for c in pick([a, b])] == ["b", "a"]
    seen = [a, b, card(key="c", reactions=3, author="C"), card(key="d", age_h=400, author="D"), card(key="a")]
    f = engage.funnel(seen, owner="Me", done_keys={"b"}, recent_authors=set(), banned=[])
    assert f == {"fit": 1, "already handled": 1, "too few reactions": 1, "too old": 1}


def test_grounding_accepts_plurals_and_figures_written_with_commas():
    post = "We process 1,000 invoices a month and the dashboards refresh nightly, so reconciliation errors surface the next morning."
    good = "Nightly refresh on a dashboard like this hides intraday errors, so a reconciliation check on the 1000 invoices helps."
    assert engage.comment_problems(good, [], [], post) == []
    assert any("figure not in the post" in w for w in engage.comment_problems(good + " We saw 73 here.", [], [], post))


def _fake_browser(monkeypatch, cards_by_kw, closed_authors=()):
    """run_session with the LinkedIn page replaced: cards per search, and posts whose comment box will not open."""
    import asyncio

    class Ctx:
        pages = [object()]

        async def close(self):
            pass

    class Browser:
        def __init__(self):
            self._lock = asyncio.Lock()

        async def _context(self, pw, headless):
            return Ctx()

    class PW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    state = {"on": None, "searches": [], "posted": []}

    async def search(page, kw):
        state["on"] = kw
        state["searches"].append(kw)

    async def cards(page):
        return [dict(c) for c in cards_by_kw.get(state["on"], [])]

    async def post(page, c, text):
        if c["author"] in closed_authors:
            raise engage.CommentBoxMissing("comment box did not open")
        state["posted"].append(c["author"])
        return True

    async def no_sleep(*a, **k):
        return None

    monkeypatch.setattr(engage, "async_playwright", lambda: PW())
    monkeypatch.setattr(engage, "_search", search)
    monkeypatch.setattr(engage, "_cards", cards)
    monkeypatch.setattr(engage, "_post_comment", post)
    monkeypatch.setattr(engage.asyncio, "sleep", no_sleep)
    return Browser(), state


def test_a_closed_comment_box_does_not_cost_the_session(monkeypatch):
    import asyncio

    real_run = asyncio.run
    closed = card(key="closed", author="Closed Author", reactions=500)
    open_ = card(key="open", author="Open Author", reactions=60)
    browser, state = _fake_browser(monkeypatch, {"upi payments": [closed, open_], "excel dashboard": []}, closed_authors={"Closed Author"})
    results = []
    res = real_run(engage.run_session(
        browser, ["upi payments", "excel dashboard"], lambda cands: [(c, f"comment for {c['author']}") for c in cands],
        "Me", set(), set(), [], 1, lambda c, text, ok: results.append((c["author"], ok))))
    assert results == [("Closed Author", False), ("Open Author", True)] and state["posted"] == ["Open Author"]
    assert res["posted"] == 1 and res["failed"] == 1 and "did not open" in res["error"]
    assert res["by_kw"] == {"upi payments": 2, "excel dashboard": 0}        # the empty search is reported so it can rest
    assert res["funnel"] == {"fit": 2}


def test_a_session_stops_at_its_limit(monkeypatch):
    import asyncio

    real_run = asyncio.run
    cards_ = [card(key=f"k{i}", author=f"Author {i}", reactions=100 - i) for i in range(4)]
    browser, state = _fake_browser(monkeypatch, {"upi payments": cards_})
    res = real_run(engage.run_session(browser, ["upi payments"], lambda cands: [(c, "text") for c in cands], "Me", set(), set(), [], 1,
                                      lambda c, text, ok: None))
    assert res["posted"] == 1 and state["posted"] == ["Author 0"]


def test_empty_searches_rest_and_turned_down_posts_are_left_alone(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from linkedin_growth_mcp.autopilot import Autopilot
    from linkedin_growth_mcp.store.db import Store
    from test_core import make_cfg

    cfg = make_cfg(tmp_path)
    store = Store(cfg.db_path)
    weak = card(key="weak", author="Weak Comment Target")

    class Text:
        def _json(self, prompt):   # the model keeps writing a comment the rules reject (a generic opener)
            return {"comments": [{"i": 0, "comment": "Great post, thanks for sharing this with everyone today my friend."}]}

    svc = SimpleNamespace(text=Text(), browser=object(), store=store, cfg=cfg)
    ap = Autopilot(svc)
    monkeypatch.setattr(Autopilot, "_key_ready", lambda self, p: True)
    store.set_kv("profile", {"raw_text": "Me Myself\nAnalyst"})
    calls = []

    async def fake_session(browser, keywords, choose, owner, done_keys, recent_authors, banned, limit, on_posted, dry_run=False, on_seen=None):
        cands = [] if "weak" in done_keys else [weak]
        plan = choose(cands) if cands else []
        calls.append({"keywords": list(keywords), "cands": len(cands), "plan": len(plan)})
        return {"keyword": ", ".join(keywords), "seen": 9, "candidates": len(cands), "planned": len(plan), "posted": 0, "failed": 0,
                "by_kw": {kw: 0 for kw in keywords}, "funnel": {"too few reactions": 8, "fit": len(cands)}}

    monkeypatch.setattr(engage, "run_session", fake_session)
    for _ in range(3):
        ap.engage_if_due(force=True)
    assert not set(calls[0]["keywords"]) & set(calls[1]["keywords"])              # the empty searches were rested
    assert [c["cands"] for c in calls] == [1, 1, 0]                                # turned down twice, then left alone
    last = store.conn.execute("SELECT detail FROM autopilot_log WHERE action='engage_run' ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert "not used: 8 too few reactions" in last
