# 現在の引き継ぎ・次の1件

**唯一の正本**。古い完了報告・計画の「次の作業」よりこの文書を優先する。

## 現行HEAD・最新候補/予備
- GitHub の `main` は Windows 製品版の現行ソース（ローカル `main` に PR #7 統合・Windows 20項目修正・AI索引高速化・下記3件修正をコミット済み、まだ `origin/main` へ未プッシュ）。
- 最新ローカル公開候補は **Build 70（`v0.1.4-alpha` 予定）** `dist/portable-managed-20261128-70`（`source_revision: f726e5a9c71200b3fa32a35b10a36143f7dd447f`、Windows x64 ZIP `199,721,227` bytes、SHA-256 `0a706227de2546a0f9daca2763f5bd3430b4d1c894525bc0761cd2dbac43f9f7`）。`Aredoko.WinUI` Portable（`frontend-product70`）＋最新バックエンドで梱包し、`Aredoko.exe --self-test`（`0`）・`verify_release`（536 ファイル、`507,540,490` bytes）・`preflight.json`・ZIP `testzip()` 照合（538 エントリ）に合格（状態 `staging-only`）。`v0.1.4-alpha` 添付用一式は `dist/github-release-build70`（9ファイル）に配置済み。
- ローカル直前控えは **Build 69**（`dist/portable-managed-20261128-69`、ユーザー稼働中のため保全）、公開済み予備は **Build 67（`v0.1.3-alpha`）**（`dist/portable-managed-20261128-67` / `dist/github-release-build67`）。

## 最近確認した変更・利用者にできること
- **検索維持・種類複数選択・高解像度索引耐性強化（`f726e5a`・Build 70）**:
  - **AI 索引作成中の文字・履歴検索維持**: `page_snapshots`/`page_entries`/`page_heads` の書込を `catalog.result_generation()` から分離して `catalog.page_generation()` へ独立化し、`PageIndex.refresh` も変更時のみ `page_heads` を更新するよう修正。全ページ索引中でも名前・タグ文字検索／履歴検索が「更新されたか有効期限が切れました（HTTP 409）」にならなくなりました。
  - **種類の複数選択（チェックボックス方式）**: `DropDownButton`＋`Flyout`（`すべての種類（選択解除）` と 6 種の `CheckBox`）を実装し、`media_filters.py` / `ai_scope.py` / `production.py` / `ai_search.py` / `page_text.py` / `tag_candidate_search.py` / `MediaKindFilter` 全般で `image,compressed` 等の複数指定に対応。
  - **高解像度画像上限拡大・失敗/スキップ可視化**: 画像上限を `16 MP → 64 MP`（`image_animations.py` / `ai_process.py` / `ai_worker.py`）へ拡張して 17–25 MP 級でのスキップを解消し、`VectorStore` SQLite `timeout=30`・`PreviewReader(max_slots=12)`・`PreviewBusyError` 最大5回リトライを適用。さらに `AISearchStatus.SettingsDataStatus` / `FolderSummary` で `failed` 停止や `complete` 時スキップ件数が部分作成表示に隠れないよう明示。
  - 検証: `Aredoko.Core.Tests` **1,561 PASS**（日英 XAML 整合含む）、Python 関連9スイート **145 OK (`skipped=1`)**、`Aredoko.WinUI` Portable (`frontend-product70`) 0 エラー。
- **AI 索引作成の品質無劣化高速化（`e25c774`, `4e5ee7e`・RTX 4070 Ti 実 GPU 検証済み）**:
  - 同一ロジックのホスト側先行 `zrgb` 変換＋ダブルバッファ並列化・`load_location_rows`＋`root_cache`・`all_pages` ターボ 64 枚バッチ先読み・`_auto_tune_batch` 飽和点自動停止（RTX 4070 Ti `bs=4..8`・`11.59 件/秒`・`min_cos=0.999985`）。
- **PR #7 ＋ Windows 20項目修正（`R1–R5`, `B1–B3`, `W1–W8`, `U1–U4`・`c5efbba` 以前）** および **95k 規模 UI 改善（Build 67 含む）**。

## 未受入・未検証
- Build 70 の分離 `--startup-check`（ポート `8769` でユーザー稼働中の Build 69 を保護するため未実行）・新チェックボックス複数種類 UI の実ウィンドウ操作・実ライブラリでの Build 70 完了確認。RTX 30 系・別 PC・英語切替・Sandbox（SAC 有効環境）・VC++ 未導入ゲスト。P6-3 `cp313-cu128` 供給元レビュー・`TRUSTED_CATALOGS` 登録。専用 OCR 保留。

## 次の1件（P6 / UI）
- **Build 70（`dist/portable-managed-20261128-70`）の実機動作確認（AI 索引中の文字検索・複数種類選択・完走表示）、または承認後の `main` プッシュ ＋ `v0.1.4-alpha` GitHub リリース公開**。
