"""Fixes from the 2026-12-21 review: repeated content, idea bookkeeping, checkpoints at the right age, scoring by topic,
a retry for a failed day, the scheduler's tolerance for a late run, and hashtag matching."""
import time

import pytest

from linkedin_growth_mcp.service import Service
from linkedin_growth_mcp.store.db import Store
from linkedin_growth_mcp.strategy import gates, topics
from linkedin_growth_mcp.strategy.hashtags import pick_hashtags
from test_core import make_cfg

def _body(n) -> str:
    """Filler long enough for the length gate, sharing no phrase with any other filler."""
    return " ".join(f"word{n}x{i}" for i in range(60)) + "."


@pytest.fixture
def svc(tmp_path):
    cfg = make_cfg(tmp_path)
    return Service(cfg, Store(cfg.db_path))


def _post(svc, text, series=None, title=None, age_h=1.0, style="story", hook="number"):
    """A published post, optionally drafted from a backlog idea, published `age_h` hours ago."""
    d = svc.store.add_draft(style, hook, text, None)
    if series:
        iid = svc.store.add_idea(series, title or f"Idea for draft {d}", "a brief that is long enough")
        svc.store.update_idea(iid, status="drafted", draft_id=d)
    pid = svc.store.add_post(d, f"urn:li:share:{d}", f"https://example.test/{d}")
    svc.store.mark_idea_published(d)
    svc.store.conn.execute("UPDATE posts SET published_at=? WHERE id=?", (time.time() - age_h * 3600, pid))
    svc.store.conn.commit()
    return pid


# ---- repeated wording and figures
def test_a_stock_phrase_used_in_three_recent_posts_is_a_hard_fail():
    stock = "You have permission to stop treating dashboards as the goal."
    recent = [f"Opening line {n} about something.\n\n{stock}\n\n{_body(n)}" for n in range(3)]
    draft = f"A completely new first line here.\n\n{stock}\n\n{_body(9)}\n\nWhat would you drop first?"
    fails = gates.check_general(draft, recent_texts=recent)
    assert any(f.startswith("reuses wording") and "'you have permission to stop treating dashboards as the goal'" in f for f in fails)
    fresh = f"A completely new first line here.\n\nYou can safely let go of one habit.\n\n{_body(9)}\n\nWhat would you drop first?"
    assert not any(f.startswith("reuses wording") for f in gates.check_general(fresh, recent_texts=recent))
    # two earlier uses are not yet a template, and no history means no check
    assert not any(f.startswith("reuses wording") for f in gates.check_general(draft, recent_texts=recent[:2]))
    assert not any(f.startswith("reuses wording") for f in gates.check_general(draft))


def test_only_the_recent_window_counts_and_hashtags_are_ignored():
    stock = "the turning point came when we looked closer"
    old = [f"Old opening {n}.\n\n{stock}\n\n{_body(n)}" for n in range(3)]
    newer = [f"Newer opening {n}.\n\n{_body(100 + n)}\n\n#DataAnalytics #PowerBI #CareerGrowth" for n in range(gates.RECYCLE_WINDOW)]
    assert gates.overused(old)["phrases"] and not gates.overused(old + newer)["phrases"]
    assert not gates.overused(newer)["phrases"]  # the same three hashtags on every post are not a repeated phrase


def test_a_figure_told_four_times_earns_a_soft_hint_only():
    recent = [f"Opening {n}.\n\nAbout 1,000 entries a month, 98 percent need no check, 3 steps, in 2026.\n\n{_body(n)}" for n in range(4)]
    used = gates.overused(recent)["figures"]
    assert "1000" in used and "98" in used and "3" not in used and "2026" not in used
    draft = f"New opening line.\n\nThe app handles 1,000 entries.\n\n{_body(9)}"
    assert gates.recycled_figures_hint(draft, recent) and "1000" in gates.recycled_figures_hint(draft, recent)[0]
    assert not any("figures" in f for f in gates.check_general(draft, recent_texts=recent))  # never a block
    assert gates.recycled_figures_hint(f"New opening.\n\nThe queue held 640 items.\n\n{_body(9)}", recent) == []


# ---- repeated topics
def test_repeat_of_catches_a_reworded_title_and_keeps_new_angles():
    posted = ["Why business context beats dashboard skills every time", "Pipeline from 24 hours to 10 minutes",
              "Payment success rate hides two very different failures"]
    assert topics.repeat_of("Why business context matters more than your Power BI skills", posted) == posted[0]
    assert topics.repeat_of("The 24-hour to 10-minute pipeline optimization", posted) == posted[1]
    assert topics.repeat_of("pipeline from 24 hours to 10 minutes", posted) == posted[1]
    for new in ("Using Power BI bookmarks for executive reviews", "The anatomy of a failed UPI transaction",
                "How to talk to stakeholders who do not speak data"):
        assert topics.repeat_of(new, posted) is None


def test_an_idea_that_repeats_a_recent_post_waits_in_the_backlog(svc):
    _post(svc, "Text one.\n\n" + _body(1), "career", "Why business context beats dashboard skills every time", age_h=48)
    twin = svc.store.add_idea("career", "Why business context matters more than dashboard skills", "the same point again, reworded")
    other = svc.store.add_idea("career", "How to read a job description like an analyst", "a different angle entirely")
    ids = {i["id"] for i in svc.autopilot.fresh_backlog({"career"})}
    assert other in ids and twin not in ids
    assert svc.store.get_idea(twin)["status"] == "backlog"  # kept, not deleted or dropped
    # once the original post is older than the window the idea may run again
    svc.store.conn.execute("UPDATE posts SET published_at=?", (time.time() - (topics.REPEAT_DAYS + 1) * 86400,))
    svc.store.conn.commit()
    assert twin in {i["id"] for i in svc.autopilot.fresh_backlog({"career"})}


# ---- idea bookkeeping
def test_a_published_idea_is_marked_published_and_old_rows_are_repaired(svc, tmp_path):
    st = svc.store
    d = st.add_draft("story", "number", "Some text.\n\n" + _body(1), None)
    iid = st.add_idea("story", "A story idea title", "a brief that is long enough")
    st.update_idea(iid, status="drafted", draft_id=d)
    st.add_post(d, "urn:li:share:1", None)           # the state every posted idea was left in before the fix
    waiting = st.add_draft("story", "number", "Waiting text.\n\n" + _body(2), None)
    wid = st.add_idea("story", "An idea still waiting for approval", "a brief that is long enough")
    st.update_idea(wid, status="drafted", draft_id=waiting)
    assert st.get_idea(iid)["status"] == "drafted"
    again = Store(svc.cfg.db_path)                    # opening the database repairs it
    assert again.get_idea(iid)["status"] == "published" and again.get_idea(wid)["status"] == "drafted"
    assert again.posted_idea_titles() == ["A story idea title"]


def test_approve_and_publish_marks_the_idea(svc, monkeypatch):
    import inspect

    assert "mark_idea_published" in inspect.getsource(Service.approve_and_publish)
    pid = _post(svc, "Text.\n\n" + _body(3), "career", "A career idea title")
    row = svc.store.conn.execute("SELECT i.status FROM ideas i JOIN posts p ON p.draft_id=i.draft_id WHERE p.id=?", (pid,)).fetchone()
    assert row["status"] == "published"


# ---- checkpoints at the right age
def test_checkpoint_is_filled_from_the_reading_taken_at_the_right_age(svc):
    st = svc.store
    late = _post(svc, "Late text.\n\n" + _body(1), age_h=37)       # the 24h job runs 13 hours late
    gone = _post(svc, "Deleted text.\n\n" + _body(2), age_h=30)    # deleted on LinkedIn: its page can no longer be read
    bare = _post(svc, "No readings.\n\n" + _body(3), age_h=30)     # PC was off around the 24h mark
    st.set_kv("ignored_posts", [gone])
    now = time.time()
    for pid, age_h, hours_ago, imp in ((late, 37, 13.5, 200), (late, 37, 1, 260), (gone, 30, 6.5, 605), (bare, 30, 15, 90)):
        st.log_metrics(pid, "hourly", None, imp, 2, 0, 0)
        st.conn.execute("UPDATE metrics_log SET captured_at=? WHERE id=(SELECT MAX(id) FROM metrics_log)", (now - hours_ago * 3600,))
    st.conn.commit()
    n_log = st.conn.execute("SELECT COUNT(*) FROM metrics_log").fetchone()[0]
    filled = {(f["post_id"], f["checkpoint"]): f["impressions"] for f in svc.fill_checkpoints_from_log()}
    assert filled == {(late, "24h"): 200, (gone, "24h"): 605}       # not the 260 read at 36 h; nothing invented for `bare`
    assert st.conn.execute("SELECT COUNT(*) FROM metrics_log").fetchone()[0] == n_log   # nothing logged twice
    cap = st.conn.execute("SELECT captured_at FROM metrics WHERE post_id=? AND checkpoint='24h'", (late,)).fetchone()[0]
    assert abs(cap - (now - 13.5 * 3600)) < 5                        # the checkpoint keeps the time the reading was taken
    assert (bare, "24h") in {(p, c) for p, c, _ in svc.due_checkpoints()}   # still read from the page
    assert svc.fill_checkpoints_from_log() == []                     # and it is safe to run again


# ---- scoring against the post's own topic
def test_style_is_scored_against_the_topic_average(svc):
    for n in range(4):   # career posts run far above fintech posts, whatever the style
        c = _post(svc, f"Career {n}.\n\n" + _body(n), "career", f"Career title number {n} alpha", age_h=100, style="listicle")
        f = _post(svc, f"Fintech {n}.\n\n" + _body(50 + n), "fintech", f"Fintech title number {n} beta", age_h=100, style="how_to")
        svc.store.save_metrics(c, "72h", 400, 1, 0, 0)
        svc.store.save_metrics(f, "72h", 200, 1, 0, 0)
    _, scored, baseline = svc._history_scores()
    by_style: dict[str, list[float]] = {}
    for style, _, s in scored:
        by_style.setdefault(style, []).append(s)
    assert baseline == 300
    # each post is exactly average for its topic, so neither style gets credit for the topic it happened to be used on
    assert sum(by_style["listicle"]) / 4 == pytest.approx(sum(by_style["how_to"]) / 4)


# ---- the weekly mix can be re-weighted without touching the code
def test_topic_mix_override(svc):
    assert topics.targets(None) == topics.TARGET and topics.targets({"career": "x", "nope": 3, "ipo": 2}) == topics.TARGET
    got = svc.set_topic_mix({"career": 2, "fintech": 2})["mix"]
    assert got["career"] == 2 and got["fintech"] == 2 and got["tools"] == topics.TARGET["tools"]
    with pytest.raises(RuntimeError):
        svc.set_topic_mix({"cooking": 1})
    allowed = {"career", "fintech", "bi_features", "story"}
    assert topics.rank_groups({}, {}, {}, allowed, target={"career": 3.0, "fintech": 1.0, "tools": 1.0, "story": 0.5})[0] == "career"
    assert topics.rank_groups({}, {}, {}, allowed)[0] == "fintech"   # the default still leads with fintech
    assert svc.set_topic_mix(None)["mix"] == topics.TARGET


# ---- a failed day is tried again
def _live(svc, monkeypatch):
    monkeypatch.setattr(svc.autopilot, "mode", lambda: "live")
    monkeypatch.setattr(svc.autopilot, "post_hour", lambda: 0)
    monkeypatch.setattr(svc.autopilot, "token_ready", lambda: True)
    monkeypatch.setattr(svc.autopilot, "research_fintech_if_due", lambda: 0)
    monkeypatch.setattr(svc.autopilot, "autofill_ideas_if_due", lambda: 0)


def test_a_gemini_outage_does_not_cost_the_day(svc, monkeypatch):
    from linkedin_growth_mcp import autopilot as ap_mod

    _live(svc, monkeypatch)
    calls = []

    def down(idea_id=None, arm=None, arms=None, hints=None):
        calls.append(idea_id)
        raise RuntimeError("503 UNAVAILABLE. The model is overloaded.")

    monkeypatch.setattr(svc, "propose_post", down)
    ap = svc.autopilot
    for n in range(1, ap_mod.PILLAR_TRIES_PER_DAY):
        res = ap.pillar_draft_if_due()
        assert res["action"] == "retry" and svc.store.get_kv("pillar_drafted", "") == ""
    with pytest.raises(RuntimeError):                 # the last allowed try: the day is given up, loudly
        ap.pillar_draft_if_due()
    assert ap.pillar_draft_if_due() is None and len(calls) == ap_mod.PILLAR_TRIES_PER_DAY
    assert svc.store.get_idea(calls[0])["status"] == "backlog"   # the idea was not used up by the failures


def test_a_real_error_is_not_retried(svc, monkeypatch):
    _live(svc, monkeypatch)

    def broken(idea_id=None, arm=None, arms=None, hints=None):
        raise ValueError("unexpected response shape")

    monkeypatch.setattr(svc, "propose_post", broken)
    with pytest.raises(ValueError):
        svc.autopilot.pillar_draft_if_due()
    assert svc.autopilot.pillar_draft_if_due() is None


def test_a_recycled_phrase_is_redrafted_but_never_costs_the_post(svc, monkeypatch):
    from dataclasses import replace

    _live(svc, monkeypatch)
    svc.cfg = svc.autopilot.cfg = replace(svc.cfg, editor_gate=False)
    stock = "You have permission to stop treating dashboards as the goal."
    for n in range(3):
        _post(svc, f"Earlier opening {n} about work.\n\n{stock}\n\n{_body(n)}", age_h=30 + 24 * n)
    svc.store.set_kv("pillar_drafted", "")
    drafts = iter([f"First try opening.\n\n{stock}\n\n{_body(11)}\n\nWhat would you drop?",
                   f"Second try opening.\n\nLet go of one habit that no longer earns its time.\n\n{_body(12)}\n\nWhat would you drop?"])
    seen_hints = []

    def fake_propose(idea_id=None, arm=None, arms=None, hints=None):
        seen_hints.append(hints)
        d = svc.store.add_draft("listicle", "bold_claim", next(drafts), None)
        svc.store.update_idea(idea_id, status="drafted", draft_id=d)
        return {"draft_id": d, "text": svc.store.get_draft(d)["text"]}

    published = []
    monkeypatch.setattr(svc, "propose_post", fake_propose)
    monkeypatch.setattr(svc, "approve_and_publish", lambda did, confirm: published.append(did) or {"post_id": 9, "url": "u"})
    monkeypatch.setattr(svc.autopilot, "_alert", lambda *a, **k: None)
    res = svc.autopilot.pillar_draft_if_due()
    assert res["action"] == "published" and len(published) == 1
    assert seen_hints[0] is None and any("reuses wording" in h for h in seen_hints[1])
    assert stock not in svc.store.get_draft(published[0])["text"]


def test_a_blocked_idea_returns_to_the_backlog_one_step_lower(svc, monkeypatch):
    _live(svc, monkeypatch)

    def bad(idea_id=None, arm=None, arms=None, hints=None):
        d = svc.store.add_draft("story", "number", "Too short to pass.", None)
        svc.store.update_idea(idea_id, status="drafted", draft_id=d)
        return {"draft_id": d, "text": "Too short to pass."}

    monkeypatch.setattr(svc, "propose_post", bad)
    monkeypatch.setattr(svc.autopilot, "_alert", lambda *a, **k: None)
    first = sorted(svc.autopilot.fresh_backlog(), key=lambda i: (i["priority"], i["id"]))
    res = svc.autopilot.pillar_draft_if_due()
    assert res["action"] == "blocked"
    stranded = svc.store.conn.execute("SELECT COUNT(*) FROM ideas WHERE status='drafted'").fetchone()[0]
    assert stranded == 0 and len(svc.autopilot.fresh_backlog()) == len(first)


# ---- the weekly IPO allowance counts IPO posts only
def test_work_posts_do_not_use_up_the_ipo_allowance(svc):
    from dataclasses import replace
    from datetime import date

    from test_core import _verified_ipo

    ap = svc.autopilot
    svc.cfg = ap.cfg = replace(svc.cfg, ipo_min_quality=0.0, ipo_max_per_week=1)
    ipo = _verified_ipo(svc, "Acme Ltd", "2026-10-27", "2026-10-30")
    svc.store.add_log("shadow_pass", "a weekday work post", step="pillar")      # no ipo_id: not an IPO post
    svc.store.conn.execute("UPDATE autopilot_log SET ts=?", (time.time() - 2 * 86400,))
    svc.store.conn.commit()
    cand = ap.next_candidate(date(2026, 10, 28))
    assert cand is not None and cand[0]["id"] == ipo


# ---- new posts are watched closely in their first hours
def test_comments_are_checked_every_cycle_while_a_post_is_new(svc, monkeypatch):
    from linkedin_growth_mcp import autopilot as ap_mod

    ap = svc.autopilot
    monkeypatch.setattr(ap, "_key_ready", lambda purpose: True)
    checked = []

    async def fake_check(post_id, force=False):
        checked.append(post_id)
        return {"post_id": post_id, "analysed": False}

    monkeypatch.setattr(svc, "check_comments", fake_check)
    assert svc.cfg.comment_check_minutes * 60 > ap_mod.HOURLY_GATE_S
    new = _post(svc, "New post.\n\n" + _body(1), age_h=1.5)
    svc.store.set_kv(f"comments_checked_{new}", time.time() - 3500)   # checked at the previous cycle
    assert ap.watch_comments() is not None and checked == [new]
    svc.store.conn.execute("UPDATE posts SET published_at=?", (time.time() - 10 * 3600,))   # the same post, ten hours old
    svc.store.conn.commit()
    svc.store.set_kv(f"comments_checked_{new}", time.time() - 3500)
    assert ap.watch_comments() is None and checked == [new]


# ---- scheduler
def test_a_late_scheduler_run_is_still_carried_out():
    import inspect

    from linkedin_growth_mcp import server

    assert server.SCHEDULER_JOB_DEFAULTS["misfire_grace_time"] >= 600 and server.SCHEDULER_JOB_DEFAULTS["coalesce"]
    src = inspect.getsource(server._serve_http)
    assert "job_defaults=SCHEDULER_JOB_DEFAULTS" in src and '"cron", minute=0, id="autopilot"' in src
    assert "hour=cfg.post_hour" not in src   # the posting hour comes from the trial (kv post_hours), not from .env


# ---- hashtags
def test_hashtag_keywords_match_whole_word_starts_only():
    tags = pick_hashtags("The history of async jobs was misleading until 56,149 leads showed the real pattern in the data.")
    assert "#Leadership" not in tags and "#DataStorytelling" not in tags
    assert "#Leadership" in pick_hashtags("My manager and the stakeholders wanted one number. Being a team lead means choosing it.")
    fin = pick_hashtags("UPI autopay and merchant settlement: where the payment funnel breaks and the drop-off an analyst would measure.")
    assert "#Payments" in fin
