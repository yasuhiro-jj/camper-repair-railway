from datetime import datetime, timedelta

from sales_intake import (JST, MockKnowledge, SalesIntakeService,
                          next_business_day_deadline, validate_outgoing)

FULL = {"symptom": "FFヒーターが点火しない", "vehicle": "バンコン", "year": "2019",
        "location": "岡山県", "desired_timing": "来月", "bring_in_intent": "可能"}
NOW = datetime(2026, 12, 12, 10, 0, tzinfo=JST)  # 土曜


def svc(**kw):
    return SalesIntakeService(**kw)


def test_handover_registers_case_notification_and_deadline():
    s = svc()
    r = s.handle_message("line", "u1", "t1", fields=FULL, photos=["p1"],
                         consent=True, contact="a@example.jp", now=NOW)
    assert r["status"] == "registered"
    # 土曜受付 → 翌営業日は月曜17時（日曜休み想定）
    assert r["response_due_at"].startswith("2026-12-14T17:00")
    notes = s.db.execute("SELECT kind,status FROM notifications").fetchall()
    assert [(n["kind"], n["status"]) for n in notes] == [("handover", "mock_queued")]
    assert s.pipeline_summary() == {"awaiting_reply": 1}


def test_cross_channel_dedupe_and_customer_merge():
    s = svc()
    r1 = s.handle_message("line", "u1", "t1", fields=FULL, consent=True,
                          contact="a@example.jp", now=NOW)
    r2 = s.handle_message("mail", "m1", "t1", fields=FULL, consent=True,
                          contact="a@example.jp", now=NOW)
    assert r1["case_id"] == r2["case_id"] and not r2["is_new"]
    assert s.db.execute("SELECT COUNT(*) c FROM cases").fetchone()["c"] == 1
    assert s.db.execute("SELECT COUNT(*) c FROM customers").fetchone()["c"] == 1


def test_incomplete_asks_next_question_no_handover():
    s = svc()
    r = s.handle_message("line", "u2", "t2", fields={"symptom": "異音"}, now=NOW)
    assert "車種" in r["question"]
    assert s.db.execute("SELECT COUNT(*) c FROM notifications").fetchone()["c"] == 0


def test_danger_escalates_with_immediate_mock_notification():
    s = svc()
    r = s.handle_message("line", "u3", "t3", fields={"symptom": "ガス臭がする"}, now=NOW)
    assert r["status"] == "escalated" and "中止" in r["reply"]
    kinds = [n["kind"] for n in s.db.execute("SELECT kind FROM notifications")]
    assert kinds == ["danger_escalation"]


def test_reminder_only_when_overdue_and_once_per_day():
    s = svc()
    s.handle_message("line", "u1", "t1", fields=FULL, consent=True, now=NOW)
    assert s.run_reminders(NOW + timedelta(days=1)) == []  # 期限前
    overdue = datetime(2026, 12, 15, 9, 0, tzinfo=JST)
    assert len(s.run_reminders(overdue)) == 1
    assert s.run_reminders(overdue + timedelta(hours=2)) == []  # 同日重複なし


def test_estimate_followups_and_stage_flow():
    s = svc()
    r = s.handle_message("line", "u1", "t1", fields=FULL, consent=True, now=NOW)
    s.record_estimate_sent(r["case_id"], NOW)
    assert s.due_followups(NOW + timedelta(days=2)) == []
    due = s.due_followups(NOW + timedelta(days=3))
    assert [d["kind"] for d in due] == ["followup_3d"]
    s.set_stage(r["case_id"], "won", NOW + timedelta(days=4))
    assert s.due_followups(NOW + timedelta(days=30)) == []
    assert s.pipeline_summary() == {"won": 1}


def test_scoring_and_proposal_candidates():
    s = svc()
    r = s.handle_message("line", "u1", "t1", fields=FULL, photos=["p1"],
                         consent=True, now=NOW)
    assert r["score"] >= 40  # FFヒーター30+写真10+持ち込み10
    assert any("暖房" in x for x in r["reasons"])
    cands = s.proposal_candidates(min_score=30)
    assert [c["case_id"] for c in cands] == [r["case_id"]]


def test_knowledge_and_image_enrichment_is_reference_only():
    s = svc(knowledge=MockKnowledge(entries=[{"title": "FFヒーター点検手順"}]))
    r = s.handle_message("line", "u1", "t1", fields=FULL, consent=True, now=NOW)
    e = s.enrich_with_knowledge_and_images(r["case_id"], ["photo1"])
    assert e["knowledge"] and e["images"][0]["photo_ref"] == "photo1"
    assert "担当者" in e["note"]


def test_promise_words_rejected():
    try:
        validate_outgoing("必ず直ります。50,000円です")
        assert False
    except ValueError:
        pass


def test_deadline_skips_sunday():
    sat = datetime(2026, 12, 12, 10, 0, tzinfo=JST)
    assert next_business_day_deadline(sat).weekday() == 0  # 月曜
    fri = datetime(2026, 12, 11, 10, 0, tzinfo=JST)
    assert next_business_day_deadline(fri).weekday() == 5  # 土曜


def test_mail_replies_complete_one_case_after_reopening_database():
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory:
        db_path = str(Path(directory) / "intake.db")
        turns = [
            ({"symptom": FULL["symptom"]}, ["photo"], False),
            ({k: v for k, v in FULL.items() if k != "symptom"}, [], False),
            ({}, [], True),
            ({}, [], True),
        ]
        results = []
        for index, (fields, photos, consent) in enumerate(turns):
            service = svc(db_path=db_path)
            results.append(service.handle_message(
                "mail", "sender", "thread", fields=fields, photos=photos,
                consent=consent, message_id=f"mail-{index}", now=NOW,
            ))
            assert service.db.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 1
            assert service.db.execute("SELECT photo_count FROM cases").fetchone()[0] == 1
            count = service.db.execute(
                "SELECT COUNT(*) FROM notifications WHERE kind='handover'"
            ).fetchone()[0]
            assert count == int(index >= 2)
            service.db.close()

        assert len({result["case_id"] for result in results}) == 1
        assert "車種" in results[0]["question"]
        assert "同意" in results[1]["question"]
        assert [result["status"] for result in results] == [
            "hearing", "hearing", "registered", "registered",
        ]
