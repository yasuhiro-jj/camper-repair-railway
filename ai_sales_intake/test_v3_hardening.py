"""v3堅牢化テスト: 冪等性・stage遷移ガード（隔離・本番未接続）。"""
from datetime import datetime, timedelta, timezone

from sales_intake import SalesIntakeService

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 12, 10, 0, tzinfo=JST)
FIELDS = {"symptom": "FFヒーターが点火しない", "vehicle": "キャブコン",
          "year": "2018", "location": "静岡", "desired_timing": "1月",
          "bring_in_intent": "可能"}


def _ready(s, message_id=""):
    return s.handle_message("line", "u1", "t1", fields=FIELDS, consent=True,
                            contact="a@example.jp", now=NOW, message_id=message_id)


def test_duplicate_delivery_not_reprocessed():
    s = SalesIntakeService()
    r1 = _ready(s, "msg-1")
    r2 = _ready(s, "msg-1")
    assert r2["duplicate_delivery"] is True and r2["case_id"] == r1["case_id"]
    n = s.db.execute("SELECT COUNT(*) c FROM notifications").fetchone()["c"]
    assert n == 1  # 通知が二重に積まれない


def test_different_message_id_processed():
    s = SalesIntakeService()
    _ready(s, "msg-1")
    r = _ready(s, "msg-2")
    assert not r.get("duplicate_delivery")


def test_estimate_sent_idempotent():
    s = SalesIntakeService()
    r = _ready(s)
    s.record_estimate_sent(r["case_id"], NOW)
    s.record_estimate_sent(r["case_id"], NOW + timedelta(hours=1))
    n = s.db.execute("SELECT COUNT(*) c FROM followups").fetchone()["c"]
    assert n == 2  # +3日/+7日のみ、重複なし


def test_stage_reverse_transition_rejected():
    s = SalesIntakeService()
    r = _ready(s)
    s.record_estimate_sent(r["case_id"], NOW)
    try:
        s.set_stage(r["case_id"], "awaiting_reply", NOW)
        raise AssertionError("逆行が通った")
    except ValueError:
        pass


def test_stage_skip_and_unknown_rejected():
    s = SalesIntakeService()
    r = _ready(s)
    for bad in ("won", "unknown_stage"):
        try:
            s.set_stage(r["case_id"], bad, NOW)
            raise AssertionError(f"{bad} が通った")
        except ValueError:
            pass


def test_missing_case_rejected():
    s = SalesIntakeService()
    for fn in (lambda: s.set_stage("nope", "lost", NOW),
               lambda: s.record_estimate_sent("nope", NOW)):
        try:
            fn()
            raise AssertionError("存在しない案件が通った")
        except ValueError:
            pass


def test_concurrent_duplicate_delivery_not_double_registered():
    """同じLINEメッセージが同時に届いても案件・通知・顧客が二重登録されない。"""
    import os
    import tempfile
    import threading

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        SalesIntakeService(path)  # スキーマ作成
        barrier = threading.Barrier(8)
        results, errors = [], []

        def worker():
            try:
                s = SalesIntakeService(path)
                barrier.wait()
                results.append(_ready(s, "msg-concurrent"))
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, errors
        assert len(results) == 8
        assert len({r["case_id"] for r in results}) == 1
        assert sum(1 for r in results if r.get("duplicate_delivery")) == 7
        s = SalesIntakeService(path)
        for table in ("cases", "notifications", "customers", "processed_messages"):
            n = s.db.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
            assert n == 1, (table, n)
    finally:
        os.unlink(path)
