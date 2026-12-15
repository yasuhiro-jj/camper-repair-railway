# 24時間AI営業受付 統合設計（2026-12-12、CP-007次工程）

## 既存構成（既存記録による読み取り調査）
- 既存チャットボット: OpenAI API `gpt-4o-mini`、バックエンドは Railway 上の
  `yasuhiro-jj/camper-repair-railway`（`gunicorn unified_backend_api:app`、
  LangChain `ChatOpenAI`、キー環境変数、embeddings/RAG は OpenAI + Chroma）。
  フロントは `yasuhiro-jj/camper-repair-unified`。会話ログは Notion 保存。
- 本番 LINE / Messaging API 接続状態は未検証。相談LINE @003kcpjk は所有者が
  別にいるため、Messaging API 有効化・webhook 変更は所有者との共同作業。
- 本設計では既存リポジトリのコード実行・取り込みは行わず、新規隔離
  パッケージとして統合層を実装した（本番未接続）。

## 統合方針（工程1）
既存チャットボットを置き換えず、受付・案件管理を担う統合層を後段に置く。
- `ChatbotAdapter`: 既存ボットの構造化抽出（症状・車種等）と返信下書きの口。
  本番接続時は unified_backend_api 側に薄いアダプタを追加する想定。
- 返信文は `validate_outgoing` で約束表現（可否・原因・価格・工期）を拒否。
- 危険案件はヒアリングより優先して人間へ引き継ぐ。

## データモデル（工程2）
SQLite（本番移行時は Postgres 等へ同一スキーマで移行可能）。
- customers: channel+external_id 一意、contact 一致で媒体をまたいで統合。
- cases: dedupe_key（talk_id+車種+症状）一意で重複案件を統合。
  status（受付状態）と stage（営業進捗 intake→awaiting_reply→quoted→
  negotiating→won/lost）を分離。
- events / notifications（モックキュー）/ followups を監査可能に記録。

## 期限・通知・リマインダー（工程3・4）
- 回答期限は翌営業日17時（日曜休み想定、設定変更可）。
- 引き継ぎ・危険・リマインダーは notifications にモック登録のみ。
  実通知（LINE/メール/社内通知）は別途承認後に送信アダプタを接続。
- リマインダーは期限超過の awaiting_reply 案件へ1日1回まで。

## 追客・提案営業（工程5・6）
- 見積り送信を記録すると +3日/+7日 の追客が自動生成され、
  won/lost で自動終了。pipeline_summary で進捗集計。
- スコアリングはキーワード基盤（FFヒーター/エアコン/ソーラー等）。
  価格提示はせず、担当者の提案候補提示までに留める。

## 知識・画像連携（工程7）
- `KnowledgeProvider`（Notion専門知識、読み取り専用想定）と
  `ImageAnalyzer`（写真認識、担当者確認前提の参考情報）の
  インターフェース＋モックを用意。本接続は別途承認。

## 本番接続に必要な承認・所有者作業
1. LINE所有者との共同作業: Messaging API 有効化、webhook、既存自動応答との競合調査。
2. 本番DB・通知送信先・担当者アサインルールの確定。
3. 岡山受入台帳（対応可否・予約枠）連携、価格・施工可否提示ルール確定。
4. 実顧客通知の開始承認。

## 巡回間隔について
総監督指示の「共有ボード30分〜1時間間隔確認」は、既存 camper 巡回
（3時間間隔）との関係整理が必要。完全自動化最優先のため、間隔変更は
提案として記録し、勝手に変更しない（Message 47 で提案）。
