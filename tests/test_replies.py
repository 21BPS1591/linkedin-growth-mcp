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

    async def fake_session(browser, owner, triage, limit, on_sent, dry_run=False, own_posts=None):
        asked.extend(own_posts or [])
        plan = triage(found)
        for n, text in plan[:limit]:
            sent.append((n["author"], text))
            on_sent(n, text, sent_ok)
        return {"found": len(found), "planned": len(plan), "sent": len(sent) if sent_ok else 0, "failed": 0 if sent_ok else len(sent),
                "own_posts_read": [p["post_id"] for p in own_posts or []]}

    asked = []
    ap.asked_posts = asked

    monkeypatch.setattr(replies, "run_session", fake_session)
    return ap, store, sent


def test_a_message_the_model_closes_is_recorded_and_not_answered(tmp_path, monkeypatch):
    n = replies.parse_notification(REPLY_CARD.replace("Which export format did you use for the B2B split?", "DM me for a paid course"),
                                   HREF, "Anurag Singh")
    ap, store, sent = _autopilot(tmp_path, monkeypatch, [{"decisions": [{"i": 0, "action": "close", "close_type": "sales", "reason": "sales message"}]}], [n])
    ap.replies_if_due(force=True)
    row = store.thread_replies(n["comment_urn"])[0]
    assert sent == [] and row["status"] == "closed" and row["reason"] == "sales message"


def test_a_first_thanks_the_model_wrongly_closes_stays_open_and_is_asked_again(tmp_path, monkeypatch):
    n = replies.parse_notification(REPLY_CARD.replace("Which export format did you use for the B2B split?", "Thanks, that helps!"),
                                   HREF, "Anurag Singh")
    wrong = {"decisions": [{"i": 0, "action": "close", "close_type": "repeat_thanks", "reason": "circular thank-yous"}]}
    ap, store, sent = _autopilot(tmp_path, monkeypatch, [wrong], [n])
    ap.replies_if_due(force=True)
    row = store.thread_replies(n["comment_urn"])[0]
    assert sent == [] and row["status"] == "new" and row["attempts"] == 1
    assert "must_answer" in commenting.REPLY_RULES


def test_plain_text_match_ignores_quotes_and_spacing():
    assert replies._plain("I\u2019d check the  date\xa0first.") == replies._plain("I'd check the date first")


def test_thanks_gets_one_short_answer_and_a_second_thanks_does_not(tmp_path, monkeypatch):
    thanks = replies.parse_notification(REPLY_CARD.replace("Which export format did you use for the B2B split?", "Thanks, that helps!"),
                                        HREF, "Anurag Singh")
    ack = "Glad the customer type split was useful for your regional view."
    ap, store, sent = _autopilot(tmp_path, monkeypatch, [
        {"decisions": [{"i": 0, "action": "reply", "kind": "ack", "reason": "thanks", "reply": ack}]},
        {"verdicts": [{"i": 0, "score": 8, "keep": True, "reason": "specific"}]}], [thanks])
    ap.replies_if_due(force=True)
    row = store.thread_replies(thanks["comment_urn"])[0]
    assert sent == [("Ishwari Attarde", ack)] and row["status"] == "answered" and row["reason"] == "ack"

    # she thanks again: even if the model wants another acknowledgement, none is sent
    again = dict(thanks, reply_urn="7533102219710888888", reply_text="Thank you so much!")
    ap2, store2, sent2 = _autopilot(tmp_path, monkeypatch, [
        {"decisions": [{"i": 0, "action": "reply", "kind": "ack", "reason": "thanks", "reply": "Happy to help with the next one as well."}]}],
        [thanks, again])
    ap2.replies_if_due(force=True)
    rows = store2.thread_replies(thanks["comment_urn"])
    assert sent2 == [] and [r["status"] for r in rows] == ["answered", "closed"]
    assert rows[1]["reason"] == "only thanks again after your reply"


OWN_KEY = "replaceableComment_urn:li:comment:(activity:7531594032687431682,%s)"
SUMIN = ("Sumin Hong  1st\nSumin Hong • 1st\n\nFounder of Larkune\n\n2d\n\nHow do you match a card line to a claim "
         "when the amounts differ by a few rupees?\n\nLike\n\nReply")
MINE = "Anurag Singh  Author\nAnurag Singh • You\n\nBusiness Analyst\n\n1d\n\nI match on date and merchant first.\n\nLike\n\nReply"
POST = {"post_id": 1, "url": "https://www.linkedin.com/feed/update/urn:li:share:1/", "text": "Month-end card reconciliation in Excel."}


def test_a_comment_on_the_owners_post_is_read_from_the_page():
    c = replies.parse_post_comment(OWN_KEY % "7532063773449146368", SUMIN, "Anurag Singh")
    assert c["id"] == "7532063773449146368" and c["author"] == "Sumin Hong" and not c["is_owner"] and c["age_days"] == 2
    assert c["text"] == "How do you match a card line to a claim when the amounts differ by a few rupees?"
    assert replies.parse_post_comment(OWN_KEY % "7532063773449146999", MINE, "Anurag Singh")["is_owner"]
    assert replies.parse_post_comment("nothing", "Sumin Hong", "Anurag Singh") is None


def test_own_post_items_skip_what_is_already_answered_and_keep_the_thread():
    later = SUMIN.replace("2d", "3h").replace("How do you match a card line to a claim when the amounts differ by a few rupees?",
                                              "And when the merchant name is spelled differently?")
    old = SUMIN.replace("Sumin Hong", "Oleg T").replace("2d", "3w")
    raw = [{"key": OWN_KEY % "7532063773449146368", "text": SUMIN}, {"key": OWN_KEY % "7532063773449146999", "text": MINE},
           {"key": OWN_KEY % "7532063773449147777", "text": later}, {"key": OWN_KEY % "7532063773449148888", "text": old}]
    items = replies.own_post_items(raw, "Anurag Singh", POST)
    assert [(i["author"], i["answered"], i["too_old"]) for i in items] == [
        ("Sumin Hong", True, False), ("Sumin Hong", False, False), ("Oleg T", False, True)]
    assert items[1]["comment_urn"] == items[0]["reply_urn"]          # her follow-up belongs to the thread she started
    assert items[2]["comment_urn"] == items[2]["reply_urn"] and all(i["origin"] == "own_post" for i in items)
    assert items[0]["href"] == POST["url"] and items[0]["post_text"] == POST["text"]
    # the owner's comment under ANOTHER post on the same page does not count as an answer
    other = [raw[0], {"key": "replaceableComment_urn:li:comment:(activity:7999999999999999999,7532063773449146999)", "text": MINE}]
    assert replies.own_post_items(other, "Anurag Singh", POST)[0]["answered"] is False


def test_parse_a_comment_on_your_post_notification():
    href = ("https://www.linkedin.com/feed/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7531594032687431682&origin=inapp"
            "&commentUrn=urn%3Ali%3Acomment%3A%28activity%3A7531594032687431682%2C7532063773449146368%29")
    n = replies.parse_notification("Sumin Hong commented on your post.\n\nHow do you match a card line?\n\nMonth-end card work", href, "Anurag Singh")
    assert n["origin"] == "own_post" and n["author"] == "Sumin Hong" and n["reply_text"] == "How do you match a card line?"
    assert n["reply_urn"] == n["comment_urn"] == "7532063773449146368"


def _own_post(store, comments):
    pid = store.add_post(store.add_draft("story", "hook", POST["text"], None), "urn:li:share:1", POST["url"])
    store.log_metrics(pid, "snapshot", None, 300, 4, comments, 0)
    return pid


def test_comments_on_the_owners_posts_are_answered_once_and_the_post_is_not_reopened(tmp_path, monkeypatch):
    raw = [{"key": OWN_KEY % "7532063773449146368", "text": SUMIN}]
    item = replies.own_post_items(raw, "Anurag Singh", POST)[0]
    answer = "I match on date and merchant first, then allow a small difference on the amount and flag those rows."
    model = [{"decisions": [{"i": 0, "action": "reply", "kind": "answer", "reason": "question", "reply": answer}]},
             {"verdicts": [{"i": 0, "score": 9, "keep": True, "reason": "answers it"}]}]
    ap, store, sent = _autopilot(tmp_path, monkeypatch, model, [item])
    pid = _own_post(store, 1)
    ap.replies_if_due(force=True)
    assert [p["post_id"] for p in ap.asked_posts] == [pid] and sent == [("Sumin Hong", answer)]
    row = store.thread_replies(item["comment_urn"])[0]
    assert row["origin"] == "own_post" and row["status"] == "answered"
    assert "commented on your post" in store.conn.execute("SELECT detail FROM autopilot_log WHERE action='reply_received'").fetchone()[0]

    # same comment count: the post page is not opened again; a new comment count opens it again
    ap2, store2, _ = _autopilot(tmp_path, monkeypatch, [], [])
    ap2.replies_if_due(force=True)
    assert ap2.asked_posts == []
    store2.log_metrics(pid, "snapshot", None, 320, 4, 2, 0)
    ap3, _, _ = _autopilot(tmp_path, monkeypatch, [], [])
    ap3.replies_if_due(force=True)
    assert [p["comments"] for p in ap3.asked_posts] == [2]


def test_a_comment_the_owner_already_answered_is_recorded_but_never_answered(tmp_path, monkeypatch):
    raw = [{"key": OWN_KEY % "7532063773449146368", "text": SUMIN}, {"key": OWN_KEY % "7532063773449146999", "text": MINE}]
    items = replies.own_post_items(raw, "Anurag Singh", POST)
    ap, store, sent = _autopilot(tmp_path, monkeypatch, [], items)   # empty answer list: any model call would fail
    _own_post(store, 2)
    ap.replies_if_due(force=True)
    row = store.thread_replies(items[0]["comment_urn"])[0]
    assert sent == [] and ap.svc.text.calls == 0 and row["status"] == "closed" and row["reason"] == "already answered on the post"


def test_own_post_replies_can_be_switched_off(tmp_path, monkeypatch):
    import dataclasses
    item = replies.own_post_items([{"key": OWN_KEY % "7532063773449146368", "text": SUMIN}], "Anurag Singh", POST)[0]
    ap, store, sent = _autopilot(tmp_path, monkeypatch, [], [item])
    _own_post(store, 1)
    ap.cfg = ap.svc.cfg = dataclasses.replace(ap.cfg, reply_own_posts=False)
    ap.replies_if_due(force=True)
    assert ap.asked_posts == [] and sent == [] and store.thread_replies(item["comment_urn"]) == []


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
