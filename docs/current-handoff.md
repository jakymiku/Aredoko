# 現在の引き継ぎ・次の1件

**唯一の正本**。古い完了報告・計画の「次の作業」よりこの文書を優先する。

## 現行HEAD・最新候補/予備
- ローカル `main` の現行 HEAD は **`8d045a1`**（`origin/main` の `833e65e` より 1 コミット先・未プッシュ）。
- 最新公開ビルドは **Build 72（`v0.1.4-alpha` プレリリース公開済み：`https://github.com/jakymiku/Aredoko/releases/tag/v0.1.4-alpha`）** `dist/portable-managed-20261128-72`（`source_revision: 3ce410c`、Windows x64 ZIP `217,175,168` bytes、SHA-256 `5e208f1b2e86cd954b76db23373d37219999cecea980dc1b17e1023bfae67dbd`）。
- ローカル検証済み UI 成果物: `data/development-tools/frontend-product73`（`Aredoko.WinUI` Portable x64、`8d045a1` 内容で 0 エラー publish 済み・未梱包）。
- ローカル直前控えは **Build 71**（`dist/portable-managed-20261128-71`）・**Build 69**（`dist/portable-managed-20261128-69`）、前回公開版は **Build 67（`v0.1.3-alpha`）**（`dist/portable-managed-20261128-67` / `dist/github-release-build67`）。

## 最近確認した変更・利用者にできること
- **登録フォルダ・設定・各種ツールバーの狭幅レイアウト崩れ全面修正（`8d045a1`・ローカル未公開）**:
  - 軽量な折り返しパネル `FlowWrapPanel` を追加し、`FolderAIStatusBar`（右の「フォルダの設定」ペイン表示時に状態文が極端に縦長へ潰れる不具合）・フォルダ選択バー・検索フィルタバー・選択フロートバー・棚ツールバー・設定/AI検索ボタン群・ログツールバー・`TagSuggestionsView` の横方向はみ出し/圧迫を自動折り返しへ修正。
  - `RenderFolderHub` の一覧行で幅 680px 未満時に操作ボタンを下段へ折り返し、状態バッジの `MaxWidth` を 140→260（棚 200）へ拡大して件数省略（`93,325...`）を解消。
  - `SettingsHubView`・`MainPage.AISettings`・`AIScopeEditor` の 4列/3列/2列カード群および `*, Auto` 設定行を画面幅に応じて自動段組み（2×2 や 1列）へ切替、`SearchAIUnreadyBar` と `GettingStarted` も狭幅対応。
  - 検証: `Aredoko.Core.Tests -c Release` **1,565 PASS / 失敗 0**（日英 XAML 整合含む）、`Aredoko.WinUI` Portable (`frontend-product73`) 0 エラー。
- **「すべて」タブ統合表示＋全作成済み時の不要スキップボタン解消（`3ce410c`・Build 72）**、**スキップ原因永続化・ログビューア+容量設定・AI設定統合（`9014ef3`・Build 71）**。

## 未受入・未検証
- `8d045a1` の配布パッケージ（Build 73）作成・`Aredoko.exe --self-test`（素の `Aredoko.WinUI.exe` ではなく起動ラッパー側での検証）および実機 UI 目視確認。RTX 30 系・別 PC・英語切替・Sandbox（SAC 有効環境）・VC++ 未導入ゲスト。P6-3 `cp313-cu128` 供給元レビュー・`TRUSTED_CATALOGS` 登録。専用 OCR 保留。

## 次の1件（P6 / UI）
- **`8d045a1` の Build 73 梱包・`--self-test`・プッシュ／リリース反映判断、および実環境確認・P6-3 / Windows Sandbox 検証の継続**。
