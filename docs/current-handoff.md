# 現在の引き継ぎ・次の1件

**唯一の正本**。古い完了報告・計画の「次の作業」よりこの文書を優先する。

## 現行HEAD・最新候補/予備
- GitHub の `main`（`origin/main` 同期済み）は Windows 製品版の現行ソース（狭幅レイアウト崩れ全面修正・設定画面AI統合・ログ管理/スキップ永続化・AI索引高速化・PR #7・Windows 20項目修正を反映済み）。
- 最新公開ビルドは **Build 73（`v0.1.5-alpha` プレリリース公開済み：`https://github.com/jakymiku/Aredoko/releases/tag/v0.1.5-alpha`）** `dist/portable-managed-20261201-73`（`source_revision: 8d045a12eaceb34defe8272fb26945423dd549f0`、Windows x64 ZIP `199,791,035` bytes、SHA-256 `c1083ee8874acb943b41cf0ade6c8a15c65aca3442a96d513bee5a08a11eb140`）。`Aredoko.WinUI` Portable（`frontend-product73`）＋現行バックエンドで梱包し、`Aredoko.exe --self-test`（`0`）・`launch_release.py --verify-only`・`verify_release`（537 manifest / 539 files、`507,888,729` bytes）・ZIP `testzip()` 照合（539 エントリ）・GitHub アセット 9 件アップロード完了。一式控えは `dist/github-release-build73`。
- ローカル直前控えは **Build 72（`v0.1.4-alpha`）**（`dist/portable-managed-20261128-72` / `dist/github-release-build72`）、**Build 71**（`dist/portable-managed-20261128-71`）、**Build 69**（`dist/portable-managed-20261128-69`）、旧公開控え **Build 67（`v0.1.3-alpha`）**（`dist/portable-managed-20261128-67` / `dist/github-release-build67`）。

## 最近確認した変更・利用者にできること
- **Build 73 後の変更（公開配布版には未反映）**：閲覧履歴で非対応の AI 検索への切替を無効化。文字検索で 0 件になった場合は、最後の一致タグを削除した直後も、絞り込みを維持したまま「検索語を変更」できる。操作の折り返しと縦スクロールに対応。詳細ではタグ確定後も未保存の編集と検証エラーを保持し、再保存と移動・終了時の破棄確認に対応。
  - Core.Tests Release 1,571 PASS、WinUI Portable x64 ビルド・537 項目の整合性・自己テスト・基本環境検証に成功。生成データ 2 件の WinUI 実機試験（tools/test_p3_native_containers.py --edit-recovery-only）19/19 PASS：61 文字拒否、再入力、再試行、編集継続、破棄、棚・確認済みの保持、履歴復帰、最後の一致タグ削除後の 0 件→条件解除を確認。通常データ・AI 推論は試験対象外。
- **登録フォルダ・設定・各種ツールバーの狭幅レイアウト崩れ全面修正（`8d045a1`・Build 73）**:
  - 折り返しパネル `FlowWrapPanel` を導入し、`FolderAIStatusBar`（右側「フォルダの設定」ペイン表示時に状態文が縦長に潰れる不具合）・フォルダ一覧/選択バー・検索フィルタバー・選択フロートバー・棚ツールバー・設定/AI検索ボタン群・ログツールバー・`TagSuggestionsView` の横方向はみ出し/圧迫を解消。
  - `RenderFolderHub` 一覧行を幅 `680px` 未満で操作ボタン下段折り返しとし、状態バッジの `MaxWidth` を `140`→`260`（棚 `200`）へ拡大して件数省略（`93,325...`）を解消。`SettingsHubView`・`MainPage.AISettings`・`AIScopeEditor` の 4列/3列/2列カードや `*, Auto` 設定行、`SearchAIUnreadyBar`、`GettingStarted` も画面幅に応じて自動段組みへ対応。
  - 検証: `Aredoko.Core.Tests -c Release` **1,565 PASS / 失敗 0**（日英 XAML 整合含む）、`Aredoko.WinUI` Portable (`frontend-product73`) 0 エラー、`Aredoko.exe --self-test` 終了コード `0`。
- **「すべて」タブ統合表示＋全作成済み時スキップ表示解消（`3ce410c`・Build 72）**、**スキップ原因永続化・ログ管理・AI設定統合（`9014ef3`・Build 71）**。

## 未受入・未検証
- Build 73 の分離 `--startup-check`（ポート `8769` の既存ユーザープロセス保護のため未実行）および実機画面でのレイアウト目視確認。RTX 30 系・別 PC・英語切替・Sandbox（SAC 有効環境）・VC++ 未導入ゲスト。P6-3 `cp313-cu128` 供給元レビュー・`TRUSTED_CATALOGS` 登録。専用 OCR 保留。

## 次の1件（P6 / UI）
- **`v0.1.5-alpha`（Build 73）の実環境でのレイアウト・動作確認と、P6-3 `cp313-cu128` 供給元レビュー・別 PC / RTX 30 系 / Windows Sandbox 検証の継続**。
