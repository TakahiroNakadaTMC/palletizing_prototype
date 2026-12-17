# パレタイズ計画プロトタイプ

## このプロジェクトについて

嵌合・リブ付き空箱を対象に、品番ごとの実荷姿に基づくパレタイズ計画を扱う試作プロジェクトです。このリポジトリには、現時点で荷姿制約の文書、作業仕様書、および開発支援設定が含まれています。

## 現在利用できる資産

- [荷姿制約仕様](constraints/constraints.md)：現在の荷姿要件を確認する文書です。
- [作業仕様書一覧](todo/README.md)：作業仕様書の場所と用途を確認できます。
- [エージェント作業フロー仕様](todo/agent-workflow.md)：プロジェクトの作業フローを記録した仕様書です。
- [運用資産の移行仕様](todo/migrate-operational-assets.md)：運用資産をこのブランチへ移行する作業の仕様書です。
- [Copilot エージェント定義](.github/agents/README.md) と [改善サイクル用プロンプト](.github/prompts/README.md)：開発支援設定の一覧です。

## 現在の利用範囲

このブランチにはパレタイズ計算、データ編集、ケース実行、結果検証のスクリプトと、運用データベースおよびテストケースはまだ含まれていません。そのため、現時点で実行できるパレタイズ計算やケース実行の手順はありません。利用可能な資産は上記の文書と開発支援設定です。

運用資産の移行後に利用可能となる機能や手順は、移行が完了し、実際のファイルと実行方法を確認してからこのマニュアルに追記します。移行仕様は [運用資産の移行仕様](todo/migrate-operational-assets.md) を参照してください。

## フォルダ構成

```text
.github/
  agents/                      Copilot エージェント定義
  prompts/                     Copilot プロンプト
  copilot-instructions.md      Copilot 共通設定への案内
constraints/
  constraints.md               荷姿制約仕様
todo/
  README.md                    作業仕様書一覧
  agent-workflow.md            作業フロー仕様
  migrate-operational-assets.md 運用資産の移行仕様
AGENTS.md                      エージェント向け規約・安全条件・開発プロセス
README.md                      このプロジェクト資産の利用マニュアル
```

## プロジェクトのルールを確認する

エージェント向けの規約・安全条件・開発プロセスは [AGENTS.md](AGENTS.md) を参照してください。荷姿要件は [荷姿制約仕様](constraints/constraints.md) を参照してください。
