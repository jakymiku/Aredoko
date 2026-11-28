# 現在の引き継ぎ・次の1件

**唯一の正本**。古い完了報告・計画の「次の作業」よりこの文書を優先する。

## 現行HEAD・最新候補/予備
- GitHub の `main` は Windows 製品版の現行ソース（ローカル `main` に PR #7 統合・Windows 20項目修正・AI索引高速化をコミット済み、まだ `origin/main` へ未プッシュ）。
- 最新ローカル公開候補は **Build 69（`v0.1.4-alpha` 予定）** `dist/portable-managed-20261128-69`（`source_revision: e25c7740f16e4dc7f3b278bd75d8088450bd4687`、Windows x64 ZIP `199,706,699` bytes、SHA-256 `fa0640acd61c1a7b137762d9172de4cf1acd3bdb7651c43bc6115f95d22d7469`）。`Aredoko.WinUI` Portable（`frontend-product68`）＋最新バックエンドで梱包し、`Aredoko.exe --self-test`（`0`）・`verify_release`（536 ファイル、`507,507,792` bytes）・`preflight.json`・ZIP `testzip()` 照合（538 エントリ）に合格（状態 `staging-only`）。
- `v0.1.4-alpha` 添付用一式は `dist/github-release-build69` に配置（9ファイル、新 ZIP ＋ `validation-kit.zip` ＋ BtbN/FFmpeg 同梱キャッシュ＋再生成済み `SHA256SUMS.txt`）。不要な Build 68（未プッシュ中間候補）は `cleanup-20261128-69.txt` 記録の上で整理済み。
- 直前公開済み予備は **Build 67（`v0.1.3-alpha`）**（`dist/portable-managed-20261128-67` / `dist/github-release-build67`、`source_revision: 168cdd24e28349d5d160bda4218d7af74308ce4d`）。

## 最近確認した変更・利用者にできること
- **AI 索引作成の品質無劣化高速化（`e25c774`・Build 69）**:
  - GPU 画像バッチ上限を 16→64、テキスト上限を 64→128 へ拡大し、`_auto_tune_batch` が空き VRAM に応じて 4〜64（12GB VRAM 級で最大 64）まで計測し、OOM 時は半減バックオフ（`bs -> bs//2 -> 1`）で安全に完走。
  - ホスト側スレッドプールで同じ Pillow EXIF＋RGB＋768px 縮小（ビット完全一致を検証済み）を `zrgb` 化して先行処理し、GPU 推論と次バッチ I/O・デコードをダブルバッファ並列化。`load_location_rows` 一括取得と `root_cache` 共有でアイテム毎の SQLite 接続を削減し、`book_pages=all_pages` ターボ時の内部ページバッチも 16→64 へ拡大＋先読み対応。`VECTOR_CONTRACT` / `PAGE_CONTRACT` 不変のため既存の 50,000 件超ベクトルは 100% 再利用可能。
- **PR #7 ＋ Windows 20項目修正（`R1–R5`, `B1–B3`, `W1–W8`, `U1–U4`・`c5efbba` 以前）**:
  - PR #7 バックエンド監査修正統合済み。Rust ネイティブ（`aredoko_native_version() == 2`、FFI 境界、長いパス、PNG `eXIf`/`16,384px`）・Bootstrap（プロセス後始末、`--verify` 修復、HTTPS リダイレクト、キャンセル/ロック競合）・WinUI 3/Core（1,552件テスト合格、検索/詳細/設定/ビューア/動画UX修正）。
- **大規模ライブラリ（95,000 件超）向け索引作成・閲覧体験の抜本改善**（Build 67 含む）:
  - 上限 1,000,000 件化、`FrozenResult` 遅延検証、`coverage()` 軽量化、`AIScopeEditor` 内部ページ即保存・`reused` 可視化・ターボ/普段使い切替。

## 未受入・未検証
- Build 69 の実機 `--startup-check`（ポート `8769` で稼働中の Build 67 を保護するため未実行）およびユーザー 90k ライブラリ / RTX 4070 Ti 実 GPU での実測スループット確認。
- Build 56 のオフライン Sandbox（SAC 有効時未署名 EXE ブロック）、VC++ 未導入ゲストでの CPU AI 自動設定、RTX 30 系・英語切替・別 PC 検証。P6-3 `cp313-cu128` 供給元レビュー・`TRUSTED_CATALOGS` 登録。専用 OCR は保留。

## 次の1件（P6 / UI）
- **Build 69 の実機試用（既存 90k 索引の続きでターボ高速化確認）または承認後の `main` プッシュ ＋ `v0.1.4-alpha` GitHub リリース公開**。
