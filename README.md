# パレタイズ計画プロトタイプ

## 概要

嵌合・リブ付き空箱を対象に、品番ごとの実荷姿からパレタイズ計画を作成・改善するための試作プロジェクトです。開発では、既存の箱・蓋・スキッド・パレットの運用データと採用テストケースを維持しながら、アルゴリズムの改善、荷姿要件の明文化、全ケースの実行と独立検証を反復します。

このブランチは開発エージェント環境と仕様文書を整える初期段階です。現時点では計算・編集・検証スクリプトや運用DB、ケースデータはまだ移行していません。移行手順は [`todo/migrate-operational-assets.md`](todo/migrate-operational-assets.md) を参照してください。

## 開発上の基準

- [AGENTS.md](AGENTS.md) は全エージェント向けの共通開発規約です。
- [荷姿制約](constraints/constraints.md) は現行の荷姿要件の基準文書です。制約の意味、しきい値、例外を変える場合は、実装前に利用者の承認を得ます。
- [`.github/agents/`](.github/agents/) には調整役、要件担当、アルゴリズム開発、テスト実行、独立検証の5エージェントを定義しています。
- [`.github/prompts/palletizing-improvement.prompt.md`](.github/prompts/palletizing-improvement.prompt.md) は改善サイクルの開始プロンプトです。
- 調査専任エージェント、独自ハーネス、グラフ基盤、GitHub Actionsによる自動ループは設けません。

## フォルダ構成

```text
.github/
  agents/       開発・実行・検証を担当する5エージェント
  prompts/      改善サイクルの開始プロンプト
  copilot-instructions.md
AGENTS.md       全エージェント共通の開発規約
constraints/    荷姿制約の仕様
todo/                 移行・開発作業のタスク仕様書
algorithm_programmer/ (移行後) パレタイズ計算
box_research/         (移行後) 箱・蓋・スキッドDBと編集ツール
test_programmer/      (移行後) テストケース編集ツール
tester/               (移行後) ケース実行と結果
supervisor/           (移行後) 独立制約検証
visualizer/           (必要に応じて移行) 結果表示
```

実際の運用データは移行後も既存の品番方式を使います。元CSVなどの資料は参照用として保持し、運用DBを自動再生成する入力には使いません。古い計算結果は新しい実行の基準として再利用しません。

## 開発・検証フロー

1. `@coordinator` または `/palletizing-improvement` で依頼を開始します。
2. 要件担当が制約文書と関連データを確認し、曖昧な荷姿要件を明文化します。制約の意味・数値・例外の変更には利用者の事前承認が必要です。
3. 承認済み要件に従ってアルゴリズム担当が実装します。
4. テスト実行担当が全採用ケースを新しい出力先へ実行し、投入・配置・未配置数と実行エラーを報告します。
5. 独立検証担当が同じ実行結果を計算エンジンから独立して検証します。検証PASSと全箱配置は区別して報告します。
6. 必要な改善サイクルは最大3回です。検証PASSかつ各ケースの配置数が基準値を下回らない場合に限り、既存制約を満たした結果間で品番別返却率を比較します。初回の正式ベースラインは、運用コード・データ移行後に新規作成します。

各サイクルで実行一覧と今回生成した結果だけを使用し、採用状態・計算PASS・独立検証PASS・未配置数を混同しません。ケース数量や品番、蓋、パレット条件を根拠なく変更しません。

## スクリプト実行

この初期ブランチには実行スクリプトがありません。移行後に以下のコマンドを利用し、`<run_name>` には毎回未使用の名前を指定します。

```powershell
# 採用ケースをすべて実行
python .\tester\run_tests.py --output-dir .\tester\catalog_results\<run_name>

# 同じ実行結果を独立検証
python .\supervisor\validate.py --results-dir .\tester\catalog_results\<run_name> --report-dir .\supervisor\catalog_reports\<run_name>

# 単一ケースの計算
python .\algorithm_programmer\cli.py --catalog-case <case_id> -o .\tester\catalog_results\<run_name>\<case_id>.json

# ケース編集画面 / 箱DB画面
python .\test_programmer\serve_testcase_viewer.py
python .\box_research\serve_viewer.py

# 3D結果ビューア（必要なとき）
python .\visualizer\serve_3d_viewer.py --results-dir .\tester\catalog_results\<run_name>
```

これらは移行後の想定手順です。スクリプトと依存関係が配置されるまでは実行できません。実行後は終了コードだけでなく実行一覧、PASS/FAIL/ERROR、投入・配置・未配置数を確認してください。
