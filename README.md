# パレタイズ計画プロトタイプ

## このプロジェクトについて

嵌合・リブ付き空箱を対象に、品番ごとの実荷姿に基づくパレタイズ計画を扱う試作プロジェクトです。荷姿要件は[荷姿制約仕様](constraints/constraints.md)を参照してください。

## 現在利用できる資産

- [荷姿制約仕様](constraints/constraints.md)：現在の荷姿要件。
- [作業仕様書一覧](todo/README.md)：作業仕様書の場所と用途。
- [エージェント作業フロー仕様](todo/agent-workflow.md)：開発支援の作業フロー。
- [運用資産の移行仕様](todo/migrate-operational-assets.md)：運用資産の移行方針。
- [Copilot エージェント定義](.github/agents/README.md) と [改善サイクル用プロンプト](.github/prompts/README.md)：開発支援設定。
- `algorithm/`：品番方式のパレタイズ計算コード、関連テスト、上載せ支持幾何ヘルパー。詳細は [algorithm/README.md](algorithm/README.md)。
- `viewer/`：品番DBとケースデータを閲覧・編集する2つのWeb画面。
- `db/` と `tests/test_cases.json`：ビューアおよびアルゴリズムCLIが参照する現行運用データ。

## 運用データの構成

6つの現行JSON DBを `db/` で一括管理し、品番方式のケースを `tests/test_cases.json` に保存します。

| ファイル | 内容 |
| --- | --- |
| `db/box_type_db.json` | 品番・箱種 |
| `db/box_model_db.json` | 共通箱モデルと互換蓋 |
| `db/lid_db.json` | 蓋 |
| `db/skid_db.json` | スキッド |
| `db/supplier_db.json` | 仕入先番号と仕入先名 |
| `db/pallet_db.json` | パレット |
| `tests/test_cases.json` | 品番方式のケースと採用状態 |

主要な参照関係は、ケース→スキッド・品番、スキッド→パレット・候補品番、品番→箱モデル・固定蓋、箱モデル→互換蓋です。仕入先は各DB間で `supplier_name` の文字列を照合します。`migration.json` はこの運用構成で移行・生成せず、DBやケースの編集に必要としません。

## ビューアの起動

リポジトリのルートで、利用する画面のコマンドを実行してください。サーバーは停止するまで起動し、既定ブラウザーで画面を開きます。

- DB編集画面: `python viewer\serve_viewer.py`（既定URL `http://localhost:8081/catalog_viewer.html`）
- ケース編集画面: `python viewer\serve_testcase_viewer.py`（既定URL `http://localhost:8083/catalog_cases.html`）

どちらの画面も同じ `db/` と `tests/test_cases.json` を参照します。保存前に変更内容と影響が表示されます。品番・箱モデル・蓋・パレットの登録済みID変更は無効です。スキッドID変更と仕入先名訂正は、影響確認と確認保存の手順を維持します。

品番方式の計算パッケージは `algorithm/src/palletizing/` にあります。実行前にリポジトリルートから `python -m pip install -e .\algorithm` を実行し、`python -m palletizing.cli --catalog-case <case_id> -o <new-result-path.json>` または `python -m palletizing.cli <case.json> -o <new-result-path.json>` を使用してください。構成・テスト・CLIの詳細は [algorithm/README.md](algorithm/README.md) を参照してください。現在の品番方式結果を独立に検査するAPIの一部は `tests/runner/validate.py` にあり、一括実行の `tests/runner/run_tests.py` とは別です。これは全採用ケース実行・結果フォルダ運用・ベースライン作成を提供するものではなく、実結果に対する独立検証も今回実施していません。ビューアの利用はDB・ケースの編集に限ります。

## フォルダ構成

```text
.github/                       Copilot エージェント・プロンプト
constraints/constraints.md    荷姿制約仕様
algorithm/src/palletizing/     品番方式アルゴリズムパッケージ
algorithm/tests/               unit・integrationテスト
db/                            6つの現行JSON DB
tests/test_cases.json          品番方式のケース
viewer/                        DB・ケース編集ビューア
todo/                           作業仕様書
AGENTS.md                       エージェント向け規約
README.md                       このマニュアル
```

## プロジェクトのルールを確認する

エージェント向けの規約・安全条件・開発プロセスは [AGENTS.md](AGENTS.md) を参照してください。荷姿要件は[荷姿制約仕様](constraints/constraints.md)を参照してください。
