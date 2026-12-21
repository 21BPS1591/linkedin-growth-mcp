import time
from types import SimpleNamespace

from linkedin_growth_mcp.autopilot import Autopilot
from linkedin_growth_mcp.linkedin import connect
from linkedin_growth_mcp.store.db import Store
from test_core import make_cfg

CARD = ("Aneesh Kumar \n • 2nd\n\nData Analyst at Stripe | ex-Razorpay | Product & Payments Analytics\n\nBengaluru, Karnataka, India\n\n"
        "Connect\n\nCurrent: Data Analyst – Payments Systems at Stripe\n\nPrithvi Anand & 3 other mutual connections")
HREF = "https://www.linkedin.com/in/aneeshkumards/?miniProfileUrn=x"


def person(name="Aneesh Kumar", key="aneeshkumards", headline="Data Analyst at Stripe", **over):
    return {"key": key, "url": f"https://www.linkedin.com/in/{key}/", "name": name, "degree": "2nd", "headline": headline,
            "location": "Bengaluru", "current": "", "can_invite": True, **over}


def test_parse_a_search_result():
    p = connect.parse_person(CARD, HREF, "Invite Aneesh Kumar to connect")
    assert p["key"] == "aneeshkumards" and p["name"] == "Aneesh Kumar" and p["degree"] == "2nd" and p["can_invite"]
    assert p["headline"].startswith("Data Analyst at Stripe") and p["location"] == "Bengaluru, Karnataka, India"
    assert p["current"] == "Data Analyst – Payments Systems at Stripe" and p["url"] == "https://www.linkedin.com/in/aneeshkumards/"
    one_line = connect.parse_person("Sagar Atre • 2nd\nProduct Analyst\nPune, Maharashtra, India\nConnect\nCurrent: Product Analyst at Michelin", HREF)
    assert one_line["name"] == "Sagar Atre" and one_line["degree"] == "2nd" and not one_line["can_invite"]
    assert connect.parse_person("x", "https://www.linkedin.com/feed/") is None


def test_only_fintech_people_with_a_connect_button_fit():
    assert connect.fit_reason(person()) is None
    assert connect.fit_reason(person(headline="Product Analyst", current="Product Analyst at CASHe")) is None   # matched on the current job
    assert connect.fit_reason(person(headline="Product Analyst at Michelin")) == "not in fintech or payments"
    assert connect.fit_reason(person(headline="Aspiring payments analyst | student")) == "student, job seeker or trainer"
    assert connect.fit_reason(person(can_invite=False)).startswith("no Connect button")
    assert connect.fit_reason(person(degree="3rd+")) == "3rd+ connection"
    assert connect.fit_reason(person(headline="Payments analyst at Acme Pay"), ["acme pay"]) == "off-limits term"
    assert connect.fit_reason(person(headline="Discarded playing cardboard seller")) == "not in fintech or payments"   # whole words only
    assert connect.fit_reason(person(headline="Visa consultant | merchant navy cards")) == "not in fintech or payments"


def test_keywords_rotate_and_each_continues_on_its_next_page():
    assert connect.keyword_for(0, {}) == (connect.KEYWORDS[0], 1)
    assert connect.keyword_for(len(connect.KEYWORDS), {connect.KEYWORDS[0]: 1}) == (connect.KEYWORDS[0], 2)
    assert connect.keyword_for(0, {connect.KEYWORDS[0]: connect.MAX_PAGE}) == (connect.KEYWORDS[0], 1)


def _autopilot(tmp_path, monkeypatch, people, limit_text=None, ok=True, **cfg_over):
    cfg = make_cfg(tmp_path, connect=True, **cfg_over)
    store = Store(cfg.db_path)
    ap = Autopilot(SimpleNamespace(browser=object(), store=store, cfg=cfg))
    monkeypatch.setattr(Autopilot, "mode", lambda self: "live")
    monkeypatch.setattr(Autopilot, "_alert", lambda self, *a: alerts.append(a))
    alerts, invited = [], []
    ap.alerts = alerts

    async def fake_session(browser, kw, page_no, pick, limit, on_sent, dry_run=False):
        res = {"keyword": kw, "page": page_no, "seen": len(people), "fit": 0, "sent": 0, "failed": 0}
        if limit_text:
            return {**res, "limit": limit_text}
        chosen = pick(people)
        res["fit"] = len(chosen)
        for p in chosen[:limit]:
            invited.append(p["name"])
            on_sent(p, ok)
            res["sent" if ok else "failed"] += 1
        return res

    monkeypatch.setattr(connect, "run_session", fake_session)
    return ap, store, invited


PEOPLE = [person("A", "a"), person("B", "b", headline="Product Analyst at Michelin"), person("C", "c", headline="Payments PM at Razorpay"),
          person("D", "d", headline="Lending analytics lead"), person("E", "e", headline="UPI product manager"),
          person("F", "f", headline="Fintech business analyst"), person("G", "g", headline="Credit risk analyst at a bank")]


def test_invitations_respect_the_caps_and_nobody_is_invited_twice(tmp_path, monkeypatch):
    ap, store, invited = _autopilot(tmp_path, monkeypatch, PEOPLE)
    res = ap.connect_if_due(force=True)
    assert invited == ["A", "C", "D"] and res["sent"] == 3            # per-session limit, the non-fintech person is skipped
    assert store.usage_today("connect_sent") == 3 and store.connection_keys() == {"a", "c", "d"}
    log = store.conn.execute("SELECT detail FROM autopilot_log WHERE action='connect_run'").fetchone()[0]
    assert "3 invited" in log and "1 not in fintech or payments" in log

    ap2, store2, invited2 = _autopilot(tmp_path, monkeypatch, PEOPLE)
    ap2.connect_if_due(force=True)
    assert invited2 == ["E", "F"] and store2.usage_today("connect_sent") == 5      # the daily cap of 5 stops the third
    ap3, _, invited3 = _autopilot(tmp_path, monkeypatch, PEOPLE)
    assert ap3.connect_if_due(force=True) is None and invited3 == []
    # people who fit are still left on both result pages, so neither keyword moves on to its next page yet
    assert not store2.get_kv("connect_kw_page")


def test_a_keyword_moves_to_its_next_page_only_when_the_page_is_used_up(tmp_path, monkeypatch):
    ap, store, invited = _autopilot(tmp_path, monkeypatch, PEOPLE[:2])   # one person fits, and is invited
    ap.connect_if_due(force=True)
    assert invited == ["A"] and store.get_kv("connect_kw_page") == {connect.KEYWORDS[0]: 1}


def test_a_linkedin_limit_pauses_everything_for_a_week(tmp_path, monkeypatch):
    ap, store, invited = _autopilot(tmp_path, monkeypatch, PEOPLE, limit_text="You've reached the weekly invitation limit")
    ap.connect_if_due(force=True)
    assert invited == [] and store.get_kv("connect_paused_until") > time.time() + 6 * 86400 and ap.alerts
    ap2, _, invited2 = _autopilot(tmp_path, monkeypatch, PEOPLE)
    assert ap2.connect_if_due(force=True) is None and invited2 == []


def test_off_by_default_and_the_weekly_cap_holds(tmp_path, monkeypatch):
    assert make_cfg(tmp_path).connect is False
    ap, store, invited = _autopilot(tmp_path, monkeypatch, PEOPLE)
    ap.cfg = ap.svc.cfg = make_cfg(tmp_path)          # CONNECT not set
    assert ap.connect_if_due() is None and invited == []
    ap, store, invited = _autopilot(tmp_path, monkeypatch, PEOPLE)
    for i in range(connect.WEEKLY_CAP):
        store.add_connection_request(person(f"P{i}", f"p{i}"), "x", True)
    store.conn.execute("UPDATE connection_requests SET sent_at=?", (time.time() - 3 * 86400,))
    store.conn.commit()
    assert ap.connect_if_due(force=True) is None and invited == []


def test_a_failed_invitation_is_recorded_and_not_counted(tmp_path, monkeypatch):
    ap, store, invited = _autopilot(tmp_path, monkeypatch, PEOPLE[:1], ok=False)
    ap.connect_if_due(force=True)
    assert invited == ["A"] and store.usage_today("connect_sent") == 0 and store.connection_keys() == {"a"}
    assert store.connections_sent_since(0) == 0
