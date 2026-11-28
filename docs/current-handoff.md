# 現在の引き継ぎ・次の1件

**唯一の正本**。古い完了報告・計画の「次の作業」よりこの文書を優先する。

## 現行HEAD・最新候補/予備
- GitHub の `main` は Windows 製品版の現行ソース（ローカル `main` に PR #7・Windows 20項目修正・AI索引高速化・検索維持/複数種類/64MP・今回のスキップ理由永続化/ログ表示+容量上限/設定画面AI統合をコミット済み、まだ `origin/main` へ未プッシュ）。
- 最新ローカル公開候補は **Build 72（`v0.1.4-alpha` 予定）** `dist/portable-managed-20261128-72`（`source_revision: 3ce410c2a74e06ecdba7192f63689983b1ca217b`、Windows x64 ZIP `217,175,168` bytes、SHA-256 `5e208f1b2e86cd954b76db23373d37219999cecea980dc1b17e1023bfae67dbd`）。`Aredoko.WinUI` Portable（`frontend-product72`）＋最新バックエンドで梱包し、`Aredoko.exe --self-test`（`0`）・`verify_release`（537 ファイル、`507,675,162` bytes）・`preflight.json`・ZIP `testzip()` 照合（539 エントリ）に合格（状態 `staging-only`）。`v0.1.4-alpha` 添付用一式は `dist/github-release-build72`（9ファイル）に配置済み。
- ローカル直前控えは **Build 71**（`dist/portable-managed-20261128-71`）および **Build 69**（`dist/portable-managed-20261128-69`、ユーザー実データ確認用として保全）、公開済み予備は **Build 67（`v0.1.3-alpha`）**（`dist/portable-managed-20261128-67` / `dist/github-release-build67`）。

## 最近確認した変更・利用者にできること
- **「すべて」タブ統合表示＋全作成済み時の不要スキップボタン解消（`3ce410c`・Build 72）**:
  - `SetSettingsCategory` / `ConfirmDiscardInlineAISettingsAsync` / `RefreshInlineStatusAsync` を `"all"` と `"ai"` の両方で有効化し、「すべて」タブでも AI 検索の詳細設定（モデル・速度/メモリ・対象範囲・スキップ詳細・動画/音声個別準備）まで全部表示するよう修正。また `lastAiCovTarget` があるときは実カバレッジの `skipped_total` / `book_pages_skipped_total` だけでスキップボタン表示を判定し、`94,951/94,951` 完了時に古いジョブ状態の `⚠ スキップ詳細を見る` が残らないよう解消。
  - 検証: `Aredoko.Core.Tests` **1,565 PASS / 失敗 0**、`Aredoko.WinUI` Portable (`frontend-product72`) 0 エラー。
- **スキップ原因可視化・アプリ内ログ管理・AI設定の設定画面統合（`9014ef3`・Build 71）**:
  - **スキップ原因の永続記録と正確カウント**: `VectorStore` に `ai_skipped_items` テーブル（`item` / `book_pages` 両方）を追加し、`decode_failed` / `image_too_large` / `archive_no_images` / `archive_unsupported` / `file_unavailable` 等を記録＋ `ai-index.log` へ出力。`AISearch.coverage()` で `skipped_total` / `book_pages_skipped_total` を集計して `remaining_total` から除外し、再実行でも幻の「未作成残り件数」が消えるように修正。`GET /api/library/ai/skipped` と `POST /api/library/ai/skipped/clear` を追加し、設定 UI から原因一覧・コピー・再試行が可能。
  - **アプリ内ログビューア＋最大ログ容量設定（5–500 MB）**: `app/log_manager.py`・`launch_release.py`・`production_server.py`（`/api/library/logs*`）・`ViewerInputSettings.MaxLogMb`・`AppLog.cs` により「管理・診断」タブ内でログ一覧・末尾表示・マスクコピー・上限設定（既定 50 MB）・古いセッションログ整理を実行可能。
  - **「AI検索を設定」モーダルを「設定 → AI検索」タブへ統合**: 狭いポップアップ `ContentDialog`（`OpenAISettingsAsync`）を廃止し、`SettingsSectionAIDetails`（最大幅 `1040px`・2カラム・`AIScopeEditor` や動画・音声準備パネル・スキップ詳細を最初から展開表示）へ統合。
  - 検証: `Aredoko.Core.Tests` **1,565 PASS / 失敗 0**（日英 XAML 整合含む）、Python 10 スイート **148 OK (`skipped=1`)**、`Aredoko.WinUI` Portable (`frontend-product71`) 0 エラー。
- **検索維持・種類複数選択・高解像度索引耐性強化（`f726e5a`・Build 70）**、**AI 索引作成の品質無劣化高速化（`e25c774`, `4e5ee7e`）**、**PR #7 ＋ Windows 20項目修正（`c5efbba` 以前）**。

## 未受入・未検証
- Build 72 の分離 `--startup-check`（ポート `8769` の既存ユーザープロセス保護のため未実行）・新統合設定画面（「すべて」での全項目表示・スキップ詳細・ログ管理）の実機動作確認。RTX 30 系・別 PC・英語切替・Sandbox（SAC 有効環境）・VC++ 未導入ゲスト。P6-3 `cp313-cu128` 供給元レビュー・`TRUSTED_CATALOGS` 登録。専用 OCR 保留。

## 次の1件（P6 / UI）
- **Build 72（`dist/portable-managed-20261128-72`）の実機動作確認、および承認後の `main` プッシュ ＋ `v0.1.4-alpha` GitHub リリース公開**。
