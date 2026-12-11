from intake import IntakeStore
FULL = {"symptom": "FFヒーターが点火しない", "vehicle": "バンコン", "year": "2019",
        "location": "岡山県", "desired_timing": "来月", "bring_in_intent": "可能"}

def test_missing_fields_asked_in_order():
    s = IntakeStore(); c, _ = s.upsert("line", "t1", {"symptom": "異音"})
    assert "車種" in s.next_question(c)

def test_answered_not_reasked_and_ready():
    s = IntakeStore(); c, _ = s.upsert("web", "t2", FULL, photos=["p1"], consent=True)
    assert s.next_question(c) is None and c.status == "ready_for_handover"

def test_consent_required():
    s = IntakeStore(); c, _ = s.upsert("web", "t3", FULL)
    assert "同意" in s.next_question(c)

def test_dedupe_merges():
    s = IntakeStore()
    c1, new1 = s.upsert("line", "t4", {"symptom": "漏水", "vehicle": "キャブコン"})
    c2, new2 = s.upsert("mail", "t4", {"symptom": "漏水", "vehicle": "キャブコン", "year": "2020"})
    assert new1 and not new2 and c1.case_id == c2.case_id and c2.fields["year"] == "2020"

def test_danger_escalates():
    s = IntakeStore(); c, _ = s.upsert("line", "t5", {"symptom": "ガス臭がする"})
    q = s.next_question(c)
    assert c.status == "escalated" and "中止" in q

def test_handover_ticket_no_promises_and_mock_notify():
    s = IntakeStore(); c, _ = s.upsert("line", "t6", FULL, photos=["a", "b"], consent=True)
    s.next_question(c); t = s.handover_ticket(c)
    assert t["photo_count"] == 2 and c.status == "registered"
    assert s.notifications == [{"type": "mock_handover", "case_id": c.case_id}]

def test_handover_blocked_when_incomplete():
    s = IntakeStore(); c, _ = s.upsert("line", "t7", {"symptom": "異音"})
    try:
        s.handover_ticket(c); assert False
    except ValueError:
        pass
