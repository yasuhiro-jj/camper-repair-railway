"""24時間AI営業受付の隔離プロトタイプ（本番未接続）。

根拠: 受注率改善レポート分析（2026-12-08）のAI受付設計。
原則: AIは修理可否・原因・価格・工期を約束しない。危険案件は人間へ。
LINE/本番/外部送信には接続しない。通知はモックのみ。
"""
from dataclasses import dataclass, field, asdict
import hashlib, re

REQUIRED = ["symptom", "vehicle", "year", "location", "desired_timing", "bring_in_intent"]
DANGER = ["火災", "煙", "ガス漏れ", "ガス臭", "ショート", "発火", "焦げ臭"]
PROMISE_WORDS = ["必ず直ります", "修理できます", "円です", "日で完了", "確実に"]

@dataclass
class Case:
    case_id: str
    channel: str
    talk_id: str
    fields: dict = field(default_factory=dict)
    photos: list = field(default_factory=list)
    consent: bool = False
    status: str = "hearing"  # hearing|ready_for_handover|escalated|registered
    dedupe_key: str = ""

class IntakeStore:
    """メモリ内ストア（重複防止付き登録の検証用）。"""
    def __init__(self):
        self.cases = {}
        self._by_dedupe = {}
        self.notifications = []  # モック通知ログ（外部送信なし）

    def _dedupe(self, talk_id, fields):
        raw = talk_id + "|" + "|".join(str(fields.get(k, "")) for k in ("vehicle", "symptom"))
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def upsert(self, channel, talk_id, fields, photos=None, consent=False):
        key = self._dedupe(talk_id, fields)
        if key in self._by_dedupe:  # 重複: 既存案件へ統合し再質問しない
            case = self.cases[self._by_dedupe[key]]
            for k, v in fields.items():
                if v and not case.fields.get(k):
                    case.fields[k] = v
            if photos:
                case.photos.extend(p for p in photos if p not in case.photos)
            case.consent = case.consent or consent
            return case, False
        cid = "CASE-" + key[:8].upper()
        case = Case(cid, channel, talk_id, dict(fields), list(photos or []), consent, dedupe_key=key)
        self.cases[cid] = case
        self._by_dedupe[key] = cid
        return case, True

    def next_question(self, case):
        """未回答項目だけを聞く。危険検知が最優先。"""
        text = " ".join(str(v) for v in case.fields.values())
        if any(w in text for w in DANGER):
            case.status = "escalated"
            return "安全のため、まず使用を中止し、専門担当へ引き継ぎます。連絡先を教えてください。"
        for k in REQUIRED:
            if not case.fields.get(k):
                return {"symptom": "症状を教えてください。", "vehicle": "車種を教えてください。",
                        "year": "年式を教えてください。", "location": "お住まいの地域を教えてください。",
                        "desired_timing": "希望時期を教えてください。",
                        "bring_in_intent": "岡山工場への持ち込みは可能ですか（可能／費用次第／困難／相談したい）。"}[k]
        if not case.consent:
            return "担当者へ引き継ぐため、連絡先の利用に同意いただけますか。"
        case.status = "ready_for_handover"
        return None

    def handover_ticket(self, case):
        """担当者への引き継ぎ受付票。約束表現を含めない。"""
        if case.status not in ("ready_for_handover", "escalated"):
            raise ValueError("引き継ぎ条件未充足")
        ticket = {"case_id": case.case_id, "channel": case.channel, "status": case.status,
                  "fields": dict(case.fields), "photo_count": len(case.photos),
                  "next_action": "担当者が受入可否・見積り・回答予定日を確認する",
                  "sla": "初動2営業時間以内／見積りまたは回答予定日を1営業日以内に連絡"}
        blob = str(ticket)
        assert not any(w in blob for w in PROMISE_WORDS), "約束表現が含まれています"
        case.status = "registered"
        self.notifications.append({"type": "mock_handover", "case_id": case.case_id})
        return ticket
