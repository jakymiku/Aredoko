# 現在の引き継ぎ・次の1件

**唯一の正本**。古い完了報告・計画の「次の作業」よりこの文書を優先する。

## 現行HEAD・最新候補/予備
- GitHub の `main`（`origin/main` 同期済み）は Windows 製品版の現行ソース（Waves 1–6：バックアップ/ログ安全化・重大バグ一掃・AI/SQLite/サムネイル/起動高速化・Bootstrap 堅牢化・曖昧日本語ハイブリッド AI 検索・スコープ付きスキップ再試行・`WDTagger` 短命常駐化を反映済み）。
- 最新公開ビルドは **Build 74（`v0.1.6-alpha` 公開済み：`https://github.com/jakymiku/Aredoko/releases/tag/v0.1.6-alpha`）** `dist/portable-managed-20261229-74`（`version: alpha-managed-20261229-74`、`source_revision: 1504b884f1e285d9015d09d1611c813a7a29e5c4`、Windows x64 ZIP `217,114,557` bytes、SHA-256 `a6dac9042fd585a0cc05e95af26c35e1c98f52e56209c2f9ddae3e62682c35e3`）。`Aredoko.WinUI` Portable（`frontend-product74`）＋現行バックエンド＋`aredoko_native.dll`＋新 `Aredoko.exe`/`PythonSetup.exe` で梱包し、`Aredoko.exe --self-test`（`0`）・`launch_release.py --verify-only`・`verify_release`（536 manifest / 538 ZIP エントリ、`507,573,850` bytes）・ZIP `testzip()` 照合・GitHub アセット 9 件アップロード完了。一式控えは `dist/github-release-build74`。デスクトップショートカット（`C:\AI\Aredoko_alpha\Aredoko\Aredoko.exe`）も Build 74 へ反映済み（直前控え `C:\AI\Aredoko_alpha\Aredoko.before-build74-*`）。
- ローカル直前控えは **Build 73（`v0.1.5-alpha`）**（`dist/portable-managed-20261201-73` / `dist/github-release-build73`）、**Build 72（`v0.1.4-alpha`）**（`dist/portable-managed-20261128-72`）。

## 最近確認した変更・利用者にできること
- **Waves 1–4（`7053cbc`）— 重大不具合・バックアップ/ログ安全化・AI検索基盤高速化**:
  - 現行 WinUI の既定設定（`max_log_mb`）および AI 検索データ込み（`ai_skipped_items`）バックアップの失敗を修正し、無効ルート完全削除の残留も解消。
  - ログ整理を Aredoko 所有セッション＋通常ログのみに限定（`shutil.rmtree` 廃止・reparse/ハードリンク保護）、バックアップ先とログフォルダの重複拒否、復元後のログ設定パス統一。
  - AI 対象 `ZIP`（`archive`）保持、未承認タグ候補の除外適用、直接動画/音声の `tag` 絞り込み対応、読点タグ保全、一括棚編集時の詳細同期、`ArchiveReaderView` 端連打クラッシュ防止、履歴削除×関連語のデッドロック解消、インライン AI 設定の未保存確認、サムネイル再バインド残像解消、動的 JOIN 切替＋`ScoreSpool` `executemany`/逐次ストリーム化、Rust dotfile/`FILETIME`/Rayon 閾値改善。
- **Wave 5.1–5.2（`67e61fe`・`c416368`）— I/O・JSON・SQLite・起動高速化＋Bootstrap/UI 整合**:
  - 本/ZIP サムネイル重複オープン削減（ミス 6→1 回・RAM ヒット 3→0 回）、ライブバックアップ DB コピー（4→2 回）・`integrity_check`（7→2 回・停止中 3→0 回）削減、WinUI サムネイル先読み/可視 `inflight` 共有（実機スモークで HTTP 半減 6→3 回）、`ResultSession.RangeAsync` 1 パス JSON 解析化、AI 初期化エラー分類（日英対応）、音響類似順位の正常化。
  - Rust 計算チャンク 2,048 拡大（3.36×）・履歴検索 `JOIN` 化（9.94×）・起動 `sync_index()` 最適化（6.46×）・閲覧履歴/読書位置保存で AI 検索が中断しない変更検知分離・Managed-Python 起動検証キャッシュ化。`Bootstrap.cs` 破損 artifact 単独隔離・`PythonSetup.cs` 直接バイト比較・`PerMonitorV2`/`longPathAware` マニフェスト、`mean-rrf` グループ切替整理と棚交差警告。
- **Wave 6（`1504b88`）— 曖昧日本語ハイブリッド AI 検索・スコープ付きスキップ再試行・ワーカー再利用**:
  - AI 検索へ関連語辞書（`TermRelations.expand()`）と名前/タグ/棚一致を RRF 統合し、`matched_modalities` 根拠と `expansions`・`hybrid_literal_total` を出力（合成評価セットで Recall@5 `37.5%→100%` (max) / `87.5%` (mean-rrf)）。
  - スキップ再試行を `retry_skipped_reason` により AI スコープ内・成功時個別解除へ変更。`page_text` N+1 根拠クエリ解消・`WDTagger` 短命常駐化（60 秒アイドル解放）・`AIScopeEditor` 複数種別対応・`XamlReader` テンプレートキャッシュ化。
- **検証済み**: Python 統合スイート（Wave 1–4: 407 PASS、Wave 5.1: 151+52 PASS、Wave 5.2: 164+25 PASS、Wave 6: 262 PASS、すべて失敗 0）、`Aredoko.Core.Tests -c Release` **1,605 PASS / 0 FAIL**、Rust `cargo test` **6/6 PASS**、`Bootstrap` `--self-test` / `BootstrapNativeCpu` / `PythonSetup --verify` PASS、`frontend-product74` 実機起動スモーク（生成 PNG 3 件・全 12 HTTP 200・終了コード 0）。

## 未受入・未検証
- Build 74 実機環境での手動操作・日本語ハイブリッド検索の実モデル/GPU 精度検証、RTX 30 系・別 PC・英語切替・Windows Sandbox（SAC 有効環境）・VC++ 未導入ゲスト。P6-3 `cp313-cu128` 供給元レビュー・`TRUSTED_CATALOGS` 登録。専用 OCR 保留。

## 次の1件（P6 / UI）
- **`v0.1.6-alpha`（Build 74）の実環境・実モデルでのハイブリッド検索／バックアップ復元動作確認と、P6-3 `cp313-cu128` 供給元レビュー・別 PC / Windows Sandbox 検証の継続**。
