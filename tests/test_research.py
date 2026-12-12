from linkedin_growth_mcp.strategy import research, topics

GOOD = {"series": "product_breakdown", "title": "UPI Autopay: where recurring payments fail", "brief": "Why mandates fail and what to measure.",
        "facts": ["Mandates above a limit need extra authentication [https://a.example/x]", "Pre-debit notice is required [https://b.example/y]"]}


def ok(raw, existing=()):
    return research.clean_research(raw, set(existing), lambda t: False)


def test_good_idea_kept_with_facts_block():
    out = ok({"ideas": [GOOD]})
    assert len(out) == 1 and out[0]["facts"].count("https://") == 2


def test_needs_sourced_facts_and_right_series():
    assert not ok({"ideas": [{**GOOD, "facts": ["one fact [https://a.example]"]}]})
    assert not ok({"ideas": [{**GOOD, "facts": ["no source here", "none here either"]}]})
    assert not ok({"ideas": [{**GOOD, "series": "career"}]})


def test_repeat_of_an_old_title_is_dropped():
    assert not ok({"ideas": [GOOD]}, existing=["UPI Autopay: where recurring payments fail"])
    assert not ok({"ideas": [GOOD]}, existing=["Where recurring payments fail on UPI Autopay"])


def test_banned_word_dropped():
    assert not research.clean_research({"ideas": [GOOD]}, set(), lambda t: "UPI" in t)


def test_parse_json_tolerates_prose_around_it():
    assert research.parse_json('Here you go: {"ideas": []} done')["ideas"] == []
    assert research.parse_json("no json") == {}


def test_fintech_is_its_own_group_with_the_biggest_weekly_target():
    assert topics.GROUP_OF["product_breakdown"] == topics.GROUP_OF["fintech"] == "fintech"
    assert topics.TARGET["fintech"] == max(topics.TARGET.values())
    order = topics.rank_groups({}, {}, {}, {"fintech", "career", "ai", "story"})
    assert order[0] == "fintech"


def test_project_idea_cap_and_similarity():
    raw = {"ideas": [
        {"series": "story", "title": "Expense receipts classified by Gemini", "brief": "x" * 30},
        {"series": "story", "title": "Scholarship reporting in one click now", "brief": "y" * 30},
        {"series": "career", "title": "How to read a data model before building", "brief": "z" * 30}]}
    got = topics.clean_ideas(raw, {"story", "career"}, set(), lambda t: False)
    assert [i["series"] for i in got].count("story") == 1 and len(got) == 2


def test_trends_keep_only_high_reach_on_topic_posts_and_rank_them():
    cards = [{"key": "a", "author": "x", "text": "Why UPI payment success rate drops at night", "reactions": 300, "comments": 20},
             {"key": "b", "author": "y", "text": "My morning routine and coffee", "reactions": 900, "comments": 50},
             {"key": "c", "author": "z", "text": "Razorpay checkout funnel teardown", "reactions": 10, "comments": 1},
             {"key": "d", "author": "w", "text": "Product metrics that matter for lending", "reactions": 120, "comments": 40}]
    out = research.remember_trends([], cards, now=1000.0)
    assert [t["key"] for t in out] == ["a", "d"]
    again = research.remember_trends(out, [{**cards[0], "reactions": 500}], now=1000.0 + 22 * 86400)
    assert [t["key"] for t in again] == ["a"]  # older ones expire, the refreshed one stays


def test_prompt_carries_high_reach_posts_and_own_results():
    p = research.research_prompt("2026-12-11", "- (300 reactions) a post", [], own="- (500 impressions) mine")
    assert "300 reactions" in p and "500 impressions" in p and "reactions and comments" in p


def test_outside_analyst_gate_blocks_invented_personal_story():
    from linkedin_growth_mcp.strategy import gates

    bad = "I ignored notification failures until revocations exposed it.\n\n" + "Recurring debits fail at several steps. " * 25
    ok = "Recurring debits fail at several steps, and what I would track first is the notice retry. " * 12
    assert any("invented personal experience" in r for r in gates.check_general(bad, [], "x 20", outside_analyst=True))
    assert not any("invented" in r for r in gates.check_general(ok, [], "x 20", outside_analyst=True))
    assert not any("invented" in r for r in gates.check_general(bad, [], "x 20"))  # work stories keep their first person
    assert any("invented" in r for r in gates.check_general("You have permission to stop. " + ok, [], "", outside_analyst=True))
