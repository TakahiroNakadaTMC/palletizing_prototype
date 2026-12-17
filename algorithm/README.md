# 品番方式パレタイズアルゴリズム (`algorithm/`)

## 配置と仕様

実行コードは標準src layoutの `src/palletizing/` にあります。`models.py`、`palletizer.py`、`catalog.py`、`cli.py` と `top_support.py` を1つの `palletizing` パッケージとして配布します。テストは `tests/unit/` と `tests/integration/` に分け、名前を `test_*.py` に統一しています。パッケージ設定とpytestの探索設定は `pyproject.toml` にあります。

荷姿の意味・数値・例外は[現行制約仕様](../constraints/constraints.md)を基準にします。寸法はL × W × Hであり、DBの `length` はL、`width` はWです。座標・寸法キーの意味、回転・嵌合・支持条件等は移動前の実装のままです。上載せ平パレット支持幾何は同梱の `top_support.py` にあり、この構成変更では制約値を変えていません。

## 実行準備とCLI

リポジトリルートからパッケージをeditable installします。CLIはパッケージとともにインストールされ、リポジトリ内の `viewer/` APIおよび現行DBをプロジェクトルートから解決します。

```powershell
python -m pip install -e .\algorithm

# 品番DBに保存済みのケース
python -m palletizing.cli --catalog-case <case_id> -o <new-result-path.json>

# 品番方式のケースJSON
python -m palletizing.cli <case.json> -o <new-result-path.json>

# またはインストールされたCLIエントリポイント
palletize --catalog-case <case_id> -o <new-result-path.json>
```

箱行は `part_number` と `count` を使用します。旧 `box_id` 入力経路は復活させていません。結果には投入・配置・未配置数量と未配置理由が含まれます。一部未配置の際は終了コードだけで判断せず、数量と理由を確認してください。

## テスト

最小の自己完結したunitテスト（標準ライブラリのunittestのみ）:

```powershell
python -m unittest discover -s algorithm/tests/unit -p "test_*.py"
```

全テストのpytest設定は `pyproject.toml` にあり、実行にはテスト追加依存をインストールします。

```powershell
python -m pip install -e ".\algorithm[test]"
python -m pytest -c algorithm/pyproject.toml algorithm/tests
```

`tests/integration/` はCLI・カタログ・配置経路と関連コンポーネントの結合テストです。独立した品番結果検証には `tests/runner/validate.py` を使い、一括実行・数量集計の `tests/runner/run_tests.py` とは別API・別PASSとして扱います。検証コードは現行の品番結果データを確認するための限定移行であり、旧結果パスや独立検証CLI／結果フォルダ一括処理は含みません。個別の統合テストは対象と実行規模を確認して選び、全採用ケースを処理するテスト群をこの限定確認の代わりに実行しないでください。

## 運用評価の境界

この移行では採用ケース全件の実行、ベースライン作成、新規実行結果に対する独立検証を行いません。`tests/runner/validate.py` のAPI移行は、実結果の検証完了を意味しません。DB・実ケース・実結果は編集していません。
