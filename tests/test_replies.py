from types import SimpleNamespace

import pytest

from linkedin_growth_mcp.autopilot import Autopilot
from linkedin_growth_mcp.linkedin import replies
from linkedin_growth_mcp.service import Service
from linkedin_growth_mcp.store.db import Store
from linkedin_growth_mcp.strategy import commenting
from test_core import make_cfg

HREF = ("https://www.linkedin.com/feed/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7533102259581169665"
        "&highlightedUpdateType=MENTIONED_YOU_IN_THIS&origin=inapp&showCommentBox=true"
        "&commentUrn=urn%3Ali%3Acomment%3A7533098843127746560&replyUrn=7533102219710136320"
        "&dashCommentUrn=urn%3Ali%3Afsd_comment%3A%287533098843127746560%2Curn%3Ali%3AugcPost%3A7533009836331044864%29")
REPLY_CARD = ("Ishwari Attarde mentioned you in a comment.\n\nAnurag Singh Which export format did you use for the B2B split?\n\n"
              "Apple Sales Analytics Dashboard I'm excited to share my latest project")
LIKE_HREF = HREF.replace("MENTIONED_YOU_IN_THIS", "REACTED_TO_YOUR_COMMENT").replace("&replyUrn=7533102219710136320", "")
LIKE_CARD = "Ishwari Attarde liked your comment.\n\nRegional sales totals often get skewed by one big order.\n\nApple Sales Analytics"


def test_parse_reply_notification():
    n = replies.parse_notification(REPLY_CARD, HREF, "Anurag Singh")
    assert n["kind"] == "reply" and n["author"] == "Ishwari Attarde"
    assert n["reply_urn"] == "7533102219710136320" and n["comment_urn"] == "7533098843127746560"
    assert n["reply_text"] == "Which export format did you use for the B2B split?"
    assert n["post_text"].startswith("Apple Sales Analytics")


def test_parse_like_card_gives_the_owners_comment_and_other_cards_are_ignored():
    n = replies.parse_notification(LIKE_CARD, LIKE_HREF, "Anurag Singh")
    assert n == {"kind": "ref", "comment_urn": "7533098843127746560", "my_comment": "Regional sales totals often get skewed by one big order."}
    assert replies.parse_notification("Mayowa viewed your profile.\n\n33m", "https://www.linkedin.com/", "x") is None
    # a reply card without a reply id (someone commenting on the owner's own post) is not a reply to a comment
    assert replies.parse_notification(REPLY_CARD, HREF.replace("&replyUrn=7533102219710136320", ""), "Anurag Singh") is None


def test_reply_problems():
    ok = "We split it by customer type first, then compared each region against its own history."
    assert replies.reply_problems(ok, [], []) == []
    assert replies.reply_problems("Great point, thanks a lot for the kind reply here.", [], [])  # generic opener
    assert replies.reply_problems("Yes", [], [])  # too short
    assert replies.reply_problems("See https://example.com for the full split by region and type.", [], [])
    assert replies.reply_problems(ok, [], [ok])  # repeats an earlier reply


@pytest.fixture
def store(tmp_path):
    return Store(make_cfg(tmp_path).db_path)


def test_store_records_each_reply_once_and_tracks_the_thread(store):
    n = replies.parse_notification(REPLY_CARD, HREF, "Anurag Singh")
    assert store.add_incoming_reply(n) is True
    assert store.add_incoming_reply(n) is False
    assert [r["status"] for r in store.replies_with_status("new")] == ["new"]
    store.update_reply(n["reply_urn"], status="answered", my_reply="We used CSV exports.", replied_at=1.0)
    assert store.replies_with_status("new") == []
    assert [r["my_reply"] for r in store.thread_replies(n["comment_urn"])] == ["We used CSV exports."]


class FakeText:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), 0

    def _json(self, prompt):
        self.calls += 1
        return self.answers.pop(0)


def _autopilot(tmp_path, monkeypatch, answers, found, sent_ok=True):
    cfg = make_cfg(tmp_path)
    store = Store(cfg.db_path)
    svc = SimpleNamespace(text=FakeText(answers), browser=object(), store=store, cfg=cfg)
    ap = Autopilot(svc)
    monkeypatch.setattr(Autopilot, "mode", lambda self: "live")
    monkeypatch.setattr(Autopilot, "_key_ready", lambda self, p: True)
    store.set_kv("profile", {"raw_text": "Anurag Singh\nBusiness Analyst"})
    sent = []

    async def fake_session(browser, owner, triage, limit, on_sent, dry_run=False):
        plan = triage(found)
        for n, text in plan[:limit]:
            sent.append((n["author"], text))
            on_sent(n, text, sent_ok)
        return {"found": len(found), "planned": len(plan), "sent": len(sent) if sent_ok else 0, "failed": 0 if sent_ok else len(sent)}

    monkeypatch.setattr(replies, "run_session", fake_session)
    return ap, store, sent


def test_a_closing_reply_is_recorded_and_not_answered(tmp_path, monkeypatch):
    n = replies.parse_notification(REPLY_CARD.replace("Which export format did you use for the B2B split?", "Thanks, that helps!"),
                                   HREF, "Anurag Singh")
    ap, store, sent = _autopilot(tmp_path, monkeypatch, [{"decisions": [{"i": 0, "action": "close", "reason": "just thanks"}]}], [n])
    ap.replies_if_due(force=True)
    row = store.thread_replies(n["comment_urn"])[0]
    assert sent == [] and row["status"] == "closed" and row["reason"] == "just thanks"


def test_a_question_is_answered_then_the_thread_continues_and_ends(tmp_path, monkeypatch):
    n = replies.parse_notification(REPLY_CARD, HREF, "Anurag Singh")
    answer = "We exported the sales table as a CSV, then split the corporate accounts from the retail ones in Power Query."
    ap, store, sent = _autopilot(tmp_path, monkeypatch, [
        {"decisions": [{"i": 0, "action": "reply", "reason": "direct question", "reply": answer}]},
        {"verdicts": [{"i": 0, "score": 9, "keep": True, "reason": "answers it"}]}], [n])
    ap.replies_if_due(force=True)
    assert sent == [("Ishwari Attarde", answer)]
    row = store.thread_replies(n["comment_urn"])[0]
    assert row["status"] == "answered" and row["my_reply"] == answer and store.usage_today("reply_sent") == 1

    # she writes again in the same thread: it is picked up, with the earlier exchange as context, and this time it ends
    second = replies.parse_notification(REPLY_CARD.replace("Which export format did you use for the B2B split?", "Perfect, that makes sense now."),
                                        HREF.replace("replyUrn=7533102219710136320", "replyUrn=7533102219710999999"), "Anurag Singh")
    ap2, store2, sent2 = _autopilot(tmp_path, monkeypatch, [{"decisions": [{"i": 0, "action": "close", "reason": "natural end"}]}], [n, second])
    ap2.replies_if_due(force=True)
    rows = store2.thread_replies(n["comment_urn"])
    assert [r["status"] for r in rows] == ["answered", "closed"] and sent2 == []
    assert rows[1]["reply_text"] == "Perfect, that makes sense now."


def test_a_thread_is_closed_after_the_turn_cap_without_asking_the_model(tmp_path, monkeypatch):
    n = replies.parse_notification(REPLY_CARD, HREF, "Anurag Singh")
    last = dict(n, reply_urn="9999999999", reply_text="and one more question about the split?")
    ap, store, sent = _autopilot(tmp_path, monkeypatch, [], [n, last])  # an empty answer list: any model call would fail
    for k in range(ap.cfg.replies_max_turns):
        m = dict(n, reply_urn=f"77000000{k:02d}", reply_text=f"follow up {k}")
        store.add_incoming_reply(m)
        store.update_reply(m["reply_urn"], status="answered", my_reply=f"answer {k}", replied_at=2.0 + k)
    store.add_incoming_reply(last)
    ap.replies_if_due(force=True)
    assert sent == [] and ap.svc.text.calls == 0
    assert store.thread_replies(n["comment_urn"])[-1]["status"] == "closed"


def test_prompts_carry_the_thread():
    p = commenting.reply_prompt([{"i": 0, "latest": "Which format?"}], "facts", "voice", ["earlier reply"])
    assert "Which format?" in p and "earlier reply" in p and "close" in p
    assert "verdicts" in commenting.reply_judge_prompt([{"i": 0, "thread": {}, "reply": "x"}])
