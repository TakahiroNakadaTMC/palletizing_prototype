# エージェント構成

共通規約はリポジトリ直下の [`AGENTS.md`](../../AGENTS.md)、制約は [`constraints/constraints.md`](../../constraints/constraints.md) を参照します。エージェント間で仕様を独自に変えたり、担当外の運用データを編集したりしません。

| エージェント | ファイル | 担当 |
|---|---|---|
| Coordinator | [coordinator.agent.md](coordinator.agent.md) | 依頼分解、担当調整、最大3回の改善サイクルと完了報告 |
| Requirements | [requirements.agent.md](requirements.agent.md) | 荷姿要件の確認・明文化、仕様変更承認の確認 |
| Algorithm Developer | [algorithm-developer.agent.md](algorithm-developer.agent.md) | アルゴリズムと関連する最小テストの実装 |
| Test Runner | [test-runner.agent.md](test-runner.agent.md) | 全採用ケースの実行と結果集計 |
| Independent Validator | [independent-validator.agent.md](independent-validator.agent.md) | 計算結果の独立検証と制約違反報告 |

箱仕様やアルゴリズム方式の調査専任エージェントは設けません。テストケース作成やビューア開発は通常サイクルの必須役割ではありません。
