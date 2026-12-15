"""24時間AI営業受付 v2（隔離実装・本番未接続）。

次工程1〜7: 既存チャットボット統合層 / LINE・メール共通の顧客・案件DB(SQLite) /
担当者通知(モック)と翌日回答期限 / 未対応リマインダー / 見積り後追客・営業進捗 /
高単価・潜在需要検知の基盤 / Notion知識・画像認識の連携インターフェース(モック)。

原則: AIは修理可否・原因・価格・工期を約束しない。危険案件は人間へ。
LINE/本番/実顧客への通知には接続しない。通知はモックキューのみ。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional, Protocol

from intake import DANGER, PROMISE_WORDS, REQUIRED, Case, IntakeStore

JST = timezone(timedelta(hours=9))

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers(
  id INTEGER PRIMARY KEY, channel TEXT, external_id TEXT, name TEXT,
  contact TEXT, consent INTEGER DEFAULT 0, created_at TEXT,
  UNIQUE(channel, external_id));
CREATE TABLE IF NOT EXISTS cases(
  id TEXT PRIMARY KEY, customer_id INTEGER, channel TEXT, talk_id TEXT,
  status TEXT, stage TEXT DEFAULT 'intake', fields_json TEXT,
  photo_count INTEGER DEFAULT 0, dedupe_key TEXT UNIQUE, assignee TEXT,
  response_due_at TEXT, estimate_sent_at TEXT, last_contact_at TEXT,
  score INTEGER DEFAULT 0, score_reasons TEXT DEFAULT '[]',
  created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, case_id TEXT, type TEXT, detail_json TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS notifications(
  id INTEGER PRIMARY KEY, case_id TEXT, kind TEXT, recipient TEXT,
  payload_json TEXT, status TEXT DEFAULT 'mock_queued', due_at TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS followups(
  id INTEGER PRIMARY KEY, case_id TEXT, kind TEXT, due_at TEXT,
  status TEXT DEFAULT 'pending', note TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS mail_conversations(
  external_id TEXT, talk_id TEXT, case_id TEXT, photos_json TEXT, consent INTEGER,
  PRIMARY KEY(external_id, talk_id));
CREATE TABLE IF NOT EXISTS processed_messages(
  channel TEXT, message_id TEXT, result_json TEXT, processed_at TEXT,
  PRIMARY KEY(channel, message_id));
"""

# 営業stageの許可遷移（逆行・飛び越しを防ぐ）
STAGE_TRANSITIONS = {
    "intake": {"awaiting_reply", "lost"},
    "awaiting_reply": {"quoted", "lost"},
    "quoted": {"negotiating", "won", "lost"},
    "negotiating": {"won", "lost"},
    "won": set(),
    "lost": set(),
}

# 高単価・潜在需要の検知ルール（基盤。価格提示はしない）
HIGH_VALUE_RULES = [
    ("FFヒーター", 30, "暖房系の高単価修理・交換の可能性"),
    ("エアコン", 30, "空調系の高単価修理・交換の可能性"),
    ("ソーラー", 25, "電源系増設の潜在需要"),
    ("リチウム", 25, "電源系増設の潜在需要"),
    ("雨漏り", 25, "防水・内装復旧の複合案件の可能性"),
    ("漏水", 20, "防水・内装復旧の複合案件の可能性"),
    ("全塗装", 30, "外装の高単価案件の可能性"),
    ("車検", 15, "車検と合わせた整備提案の可能性"),
    ("冷蔵庫", 15, "電装交換の可能性"),
    ("発電機", 20, "電源系の高単価案件の可能性"),
]
LATENT_RULES = [
    ("点火しない", "暖房点検・燃焼系メンテナンスの提案余地"),
    ("異音", "駆動・足回り点検の提案余地"),
    ("バッテリー", "電源容量見直し（増設）の提案余地"),
    ("カビ", "防水点検・換気改善の提案余地"),
]


def _iso(dt: datetime) -> str:
    return dt.astimezone(JST).isoformat()


def next_business_day_deadline(now: datetime, hour: int = 17) -> datetime:
    """翌営業日（日曜休み想定・設定で変更可）の回答期限。"""
    d = now.astimezone(JST) + timedelta(days=1)
    while d.weekday() == 6:  # Sunday
        d += timedelta(days=1)
    return d.replace(hour=hour, minute=0, second=0, microsecond=0)


def validate_outgoing(text: str) -> str:
    """約束表現を含む顧客向け文面を拒否する。"""
    hit = [w for w in PROMISE_WORDS if w in text]
    if hit:
        raise ValueError(f"約束表現が含まれています: {hit}")
    return text


# ---- 連携インターフェース（工程1・7。本番接続は別途承認） ----

class ChatbotAdapter(Protocol):
    """既存チャットボット（gpt-4o-mini / Railway）への統合口。"""
    def extract_fields(self, text: str) -> dict: ...
    def draft_reply(self, context: dict) -> str: ...


class KnowledgeProvider(Protocol):
    """Notion専門知識の参照口（読み取り専用想定）。"""
    def search(self, query: str) -> list[dict]: ...


class ImageAnalyzer(Protocol):
    """写真の画像認識口。結果は担当者確認前提の参考情報のみ。"""
    def analyze(self, photo_ref: str) -> dict: ...


@dataclass
class MockChatbot:
    """隔離検証用モック。実モデル・実APIには接続しない。"""
    model: str = "gpt-4o-mini (mock)"
    canned_fields: dict = field(default_factory=dict)

    def extract_fields(self, text: str) -> dict:
        return dict(self.canned_fields)

    def draft_reply(self, context: dict) -> str:
        if context.get("danger"):
            return "安全のため、まず使用を中止してください。専門担当へ引き継ぎます。"
        if context.get("question"):
            return context["question"]
        return "ありがとうございます。担当者へ引き継ぎ、回答予定日をご連絡します。"


@dataclass
class MockKnowledge:
    entries: list = field(default_factory=list)

    def search(self, query: str) -> list[dict]:
        return [e for e in self.entries if query in e.get("title", "")]


@dataclass
class MockImageAnalyzer:
    def analyze(self, photo_ref: str) -> dict:
        return {"photo_ref": photo_ref, "labels": [], "note": "担当者確認前提の参考情報"}


# ---- 本体 ----

class SalesIntakeService:
    def __init__(self, db_path: str = ":memory:", chatbot=None, knowledge=None,
                 image_analyzer=None, assignee: str = "担当者"):
        self.db = sqlite3.connect(db_path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(SCHEMA)
        self.store = IntakeStore()
        self.chatbot = chatbot or MockChatbot()
        self.knowledge = knowledge or MockKnowledge()
        self.images = image_analyzer or MockImageAnalyzer()
        self.assignee = assignee

    # -- 内部ヘルパー --
    def _event(self, case_id, type_, detail, now):
        self.db.execute("INSERT INTO events(case_id,type,detail_json,at) VALUES(?,?,?,?)",
                        (case_id, type_, json.dumps(detail, ensure_ascii=False), _iso(now)))

    def _notify(self, case_id, kind, payload, now, due=None):
        self.db.execute(
            "INSERT INTO notifications(case_id,kind,recipient,payload_json,due_at,created_at)"
            " VALUES(?,?,?,?,?,?)",
            (case_id, kind, self.assignee, json.dumps(payload, ensure_ascii=False),
             _iso(due) if due else None, _iso(now)))

    def _customer(self, channel, external_id, contact, consent, now):
        row = self.db.execute("SELECT * FROM customers WHERE channel=? AND external_id=?",
                              (channel, external_id)).fetchone()
        if row is None and contact:  # 媒体をまたぐ同一顧客の統合
            row = self.db.execute("SELECT * FROM customers WHERE contact=? AND contact<>''",
                                  (contact,)).fetchone()
        if row is None:
            cur = self.db.execute(
                "INSERT INTO customers(channel,external_id,contact,consent,created_at)"
                " VALUES(?,?,?,?,?)", (channel, external_id, contact or "", int(consent), _iso(now)))
            cid = cur.lastrowid
        else:
            cid = row["id"]
            self.db.execute("UPDATE customers SET consent=MAX(consent,?),"
                            " contact=CASE WHEN contact='' THEN ? ELSE contact END WHERE id=?",
                            (int(consent), contact or "", cid))
        return cid

    @staticmethod
    def score_case(fields: dict, photo_count: int) -> tuple[int, list[str]]:
        text = " ".join(str(v) for v in fields.values())
        score, reasons = 0, []
        for kw, pts, why in HIGH_VALUE_RULES:
            if kw in text:
                score += pts; reasons.append(why)
        for kw, why in LATENT_RULES:
            if kw in text:
                reasons.append(why)
        if photo_count:
            score += 10; reasons.append("写真あり（状態確認が進めやすい）")
        if str(fields.get("bring_in_intent", "")).startswith("可能"):
            score += 10; reasons.append("岡山持ち込み可能")
        return score, reasons

    # -- 工程1・2・3: 受付→統合→DB→通知/期限 --
    def handle_message(self, channel: str, external_id: str, talk_id: str,
                       text: str = "", fields: Optional[dict] = None,
                       photos: Optional[list] = None, consent: bool = False,
                       contact: str = "", now: Optional[datetime] = None,
                       message_id: str = "") -> dict:
        now = now or datetime.now(JST)
        # 同時到着でも案件・通知を二重登録しない: 冪等チェックから
        # processed_messages記録までを単一の書込みトランザクションで行う
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if message_id:  # webhook再送等の冪等性: 同一メッセージは再処理しない
                seen = self.db.execute(
                    "SELECT result_json FROM processed_messages"
                    " WHERE channel=? AND message_id=?", (channel, message_id)).fetchone()
                if seen:
                    result = json.loads(seen["result_json"])
                    result["duplicate_delivery"] = True
                    return result
            merged = dict(self.chatbot.extract_fields(text)) if text else {}
            merged.update({k: v for k, v in (fields or {}).items() if v})
            if text and not merged.get("symptom"):
                merged["symptom"] = text
            conversation = None
            if channel == "mail" and talk_id:
                conversation = self.db.execute(
                    "SELECT c.*, m.photos_json, m.consent FROM mail_conversations m"
                    " JOIN cases c ON c.id=m.case_id WHERE m.external_id=? AND m.talk_id=?",
                    (external_id, talk_id),
                ).fetchone()
            if conversation is not None:
                saved_fields = json.loads(conversation["fields_json"])
                for key, value in merged.items():
                    if value and not saved_fields.get(key):
                        saved_fields[key] = value
                saved_photos = list(dict.fromkeys(json.loads(conversation["photos_json"]) + (photos or [])))
                case = Case(conversation["id"], channel, talk_id, saved_fields,
                            saved_photos, bool(conversation["consent"]) or consent,
                            conversation["status"], conversation["dedupe_key"])
                is_new = False
            elif channel == "mail" and talk_id:
                key = self.store._dedupe(talk_id, merged)
                matching_case = self.db.execute(
                    "SELECT id, channel FROM cases WHERE dedupe_key=?", (key,),
                ).fetchone()
                if matching_case is None or matching_case["channel"] == "mail":
                    key = hashlib.sha256(json.dumps([channel, external_id, talk_id]).encode()).hexdigest()[:16]
                case_id = matching_case["id"] if matching_case and matching_case["channel"] != "mail" else "CASE-" + key[:8].upper()
                case = Case(case_id, channel, talk_id, merged, list(photos or []), consent,
                            dedupe_key=key)
                is_new = matching_case is None or matching_case["channel"] == "mail"
            else:
                case, is_new = self.store.upsert(channel, talk_id, merged, photos, consent)
            question = self.store.next_question(case)
            danger = case.status == "escalated"
            customer_id = self._customer(channel, external_id, contact, consent, now)
            score, reasons = self.score_case(case.fields, len(case.photos))
            due = next_business_day_deadline(now)
            existing = self.db.execute("SELECT * FROM cases WHERE dedupe_key=?",
                                       (case.dedupe_key,)).fetchone()
            if existing is None:
                self.db.execute(
                    "INSERT INTO cases(id,customer_id,channel,talk_id,status,fields_json,"
                    "photo_count,dedupe_key,assignee,response_due_at,last_contact_at,score,"
                    "score_reasons,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (case.case_id, customer_id, channel, talk_id, case.status,
                     json.dumps(case.fields, ensure_ascii=False), len(case.photos),
                     case.dedupe_key, self.assignee, _iso(due), _iso(now), score,
                     json.dumps(reasons, ensure_ascii=False), _iso(now), _iso(now)))
                self._event(case.case_id, "created", {"channel": channel}, now)
            else:
                self.db.execute(
                    "UPDATE cases SET fields_json=?,photo_count=?,score=?,score_reasons=?,"
                    "last_contact_at=?,updated_at=? WHERE id=?",
                    (json.dumps(case.fields, ensure_ascii=False), len(case.photos), score,
                     json.dumps(reasons, ensure_ascii=False), _iso(now), _iso(now), case.case_id))
                self._event(case.case_id, "merged_duplicate", {"channel": channel}, now)
            if existing is None or (conversation is not None and existing["status"] == "hearing"):
                if danger:
                    self._notify(case.case_id, "danger_escalation",
                                 {"fields": case.fields}, now, due=now)
                elif case.status == "ready_for_handover":
                    ticket = self.store.handover_ticket(case)
                    self.db.execute("UPDATE cases SET status='registered',stage='awaiting_reply'"
                                    " WHERE id=?", (case.case_id,))
                    self._notify(case.case_id, "handover",
                                 {"ticket": ticket, "score": score, "reasons": reasons},
                                 now, due=due)
                    self._event(case.case_id, "handover", {"due": _iso(due)}, now)
                if danger:
                    self.db.execute("UPDATE cases SET status='escalated' WHERE id=?", (case.case_id,))
            elif conversation is not None:
                case.status = existing["status"]
            if channel == "mail" and talk_id:
                self.db.execute(
                    "INSERT INTO mail_conversations VALUES(?,?,?,?,?)"
                    " ON CONFLICT(external_id,talk_id) DO UPDATE SET"
                    " photos_json=excluded.photos_json, consent=excluded.consent",
                    (external_id, talk_id, case.case_id, json.dumps(case.photos), int(case.consent)),
                )
            reply = validate_outgoing(self.chatbot.draft_reply(
                {"danger": danger, "question": question, "case_id": case.case_id}))
            result = {"case_id": case.case_id, "is_new": is_new, "status": case.status,
                      "question": question, "reply": reply, "score": score,
                      "reasons": reasons, "response_due_at": _iso(due)}
            if message_id:
                self.db.execute(
                    "INSERT OR IGNORE INTO processed_messages VALUES(?,?,?,?)",
                    (channel, message_id, json.dumps(result, ensure_ascii=False), _iso(now)))
            return result

        except BaseException:
            self.db.rollback()
            raise
        finally:
            if self.db.in_transaction:
                self.db.commit()

    # -- 工程4: 未対応リマインダー --
    def run_reminders(self, now: Optional[datetime] = None) -> list[dict]:
        now = now or datetime.now(JST)
        rows = self.db.execute(
            "SELECT * FROM cases WHERE stage='awaiting_reply' AND response_due_at<?",
            (_iso(now),)).fetchall()
        sent = []
        for r in rows:
            tag = f"reminder:{r['id']}:{now.date().isoformat()}"
            dup = self.db.execute(
                "SELECT 1 FROM notifications WHERE kind='reminder' AND payload_json LIKE ?",
                (f"%{tag}%",)).fetchone()
            if dup:
                continue
            self._notify(r["id"], "reminder",
                         {"tag": tag, "response_due_at": r["response_due_at"]}, now)
            self._event(r["id"], "reminder", {"tag": tag}, now)
            sent.append({"case_id": r["id"], "response_due_at": r["response_due_at"]})
        self.db.commit()
        return sent

    # -- 工程5: 見積り後追客・営業進捗 --
    def record_estimate_sent(self, case_id: str, now: Optional[datetime] = None):
        now = now or datetime.now(JST)
        row = self.db.execute("SELECT stage,estimate_sent_at FROM cases WHERE id=?",
                              (case_id,)).fetchone()
        if row is None:
            raise ValueError(f"案件がありません: {case_id}")
        if row["estimate_sent_at"]:  # 二重記録で追客が重複しない
            return
        if "quoted" not in STAGE_TRANSITIONS.get(row["stage"], set()):
            raise ValueError(f"stage遷移不可: {row['stage']} -> quoted")
        self.db.execute("UPDATE cases SET stage='quoted',estimate_sent_at=?,updated_at=?"
                        " WHERE id=?", (_iso(now), _iso(now), case_id))
        for days, kind in ((3, "followup_3d"), (7, "followup_7d")):
            self.db.execute("INSERT INTO followups(case_id,kind,due_at,created_at)"
                            " VALUES(?,?,?,?)",
                            (case_id, kind, _iso(now + timedelta(days=days)), _iso(now)))
        self._event(case_id, "estimate_sent", {}, now)
        self.db.commit()

    def set_stage(self, case_id: str, stage: str, now: Optional[datetime] = None):
        if stage not in STAGE_TRANSITIONS:
            raise ValueError(f"未知のstage: {stage}")
        row = self.db.execute("SELECT stage FROM cases WHERE id=?",
                              (case_id,)).fetchone()
        if row is None:
            raise ValueError(f"案件がありません: {case_id}")
        if stage != row["stage"] and stage not in STAGE_TRANSITIONS[row["stage"]]:
            raise ValueError(f"stage遷移不可: {row['stage']} -> {stage}")
        now = now or datetime.now(JST)
        self.db.execute("UPDATE cases SET stage=?,updated_at=? WHERE id=?",
                        (stage, _iso(now), case_id))
        if stage in ("won", "lost"):
            self.db.execute("UPDATE followups SET status='done' WHERE case_id=?", (case_id,))
        self._event(case_id, "stage", {"stage": stage}, now)
        self.db.commit()

    def due_followups(self, now: Optional[datetime] = None) -> list[dict]:
        now = now or datetime.now(JST)
        rows = self.db.execute(
            "SELECT f.*,c.stage FROM followups f JOIN cases c ON c.id=f.case_id"
            " WHERE f.status='pending' AND f.due_at<=? AND c.stage IN ('quoted','negotiating')",
            (_iso(now),)).fetchall()
        return [dict(r) for r in rows]

    # -- 工程6・7: 提案営業の基盤 / 知識・画像連携準備 --
    def proposal_candidates(self, min_score: int = 30) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM cases WHERE score>=? AND stage NOT IN ('won','lost')"
            " ORDER BY score DESC", (min_score,)).fetchall()
        return [{"case_id": r["id"], "score": r["score"],
                 "reasons": json.loads(r["score_reasons"]), "stage": r["stage"]}
                for r in rows]

    def enrich_with_knowledge_and_images(self, case_id: str, photos: list) -> dict:
        row = self.db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
        fields = json.loads(row["fields_json"]) if row else {}
        symptom = str(fields.get("symptom", ""))
        knowledge = []
        for kw, _pts, _why in HIGH_VALUE_RULES:
            if kw in symptom:
                knowledge.extend(self.knowledge.search(kw))
        return {"case_id": case_id, "knowledge": knowledge,
                "images": [self.images.analyze(p) for p in photos],
                "note": "参考情報のみ。可否・原因・価格・工期の判断は担当者が行う"}

    def pipeline_summary(self) -> dict:
        rows = self.db.execute(
            "SELECT stage,COUNT(*) n FROM cases GROUP BY stage").fetchall()
        return {r["stage"]: r["n"] for r in rows}
