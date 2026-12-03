# 抽取与合并对照

对照实验分别回答两个问题：抽取 Agent 是否发现了正确对象和关系；合并 Agent 是否在相同抽取成果上减少了有证据的重复，同时保留应当独立的对象。节点数更少不能单独证明效果更好。

## 准备输入

按[运行基线指南](run_baseline_guide.md)记录代码、配置、输入和发布版本。实际模型实验使用新启动的进程与明确模型配置；脚本模型只能验证相应工程行为。

先完成一组抽取并冻结检查点，再将同一组上游分别交给确定性合并与模型审查合并。记录每个上游的完整产物 ID、摘要、授权与读取范围。若输入、策略或来源快照不同，应先说明可比范围。

正例、负例和未知项分别标注。Gold 和业务裁决由独立评测器读取，不写入 Agent 的提示、材料或工具回复。

## 核查已提交结果

以下命令中的路径与节点 ID 均需替换为本次实验的实际值：

```bash
.venv/bin/python scripts/audit_checkpoint_merge.py /path/to/project/runs/run-id.json --node merge_1
.venv/bin/python scripts/audit_fusion_census.py run /path/to/project/runs/deterministic-run.json --node merge_1 --output outputs/merge-comparison/deterministic --committed-only
.venv/bin/python scripts/audit_fusion_census.py run /path/to/project/runs/review-run.json --node merge_1 --output outputs/merge-comparison/review --committed-only
.venv/bin/python scripts/audit_fusion_census.py compare-committed outputs/merge-comparison/deterministic outputs/merge-comparison/review --truth /path/to/truth.json --result outputs/merge-comparison/pairs.json
```

检查输出中的实际提交、离线重放和模拟结果，不混用其节点数。检查点重放使用当前代码时，要同时保留原提交结果与重放结果。详细字段与模式见[合并普查指南](fusion_census_guide.md)。

## 可选的本机合成实验

`acceptance/run_local_merge_ab.py` 使用合成来源及脚本化抽取草稿，合并审查调用指定的本机兼容模型服务。它可以检查合并工具与模型接线，但不证明模型自主抽取质量。

```bash
.venv/bin/python scripts/acceptance/run_local_merge_ab.py --output outputs/local-merge-comparison --url http://127.0.0.1:9000/v1 --model your-model --scenario same-role
```

服务地址必须符合脚本的本机限制；运行会实际调用该服务。可选场景和复用方式以脚本 `--help` 为准。

## 记录结果

分别报告有依据的合并、误合并、漏合并、未知、关系来源丢失和范围不相容。对象和关系均保留原始输入到输出的对应，模型调用数、用量和失败原因单独记录。缺少原来源或冻结快照时，明确哪些结论无法核实。

实验只在指定输出目录生成核查结果，不代表已将某份模拟结果发布为正式项目图。需要归集证据时，使用[证据采集说明](fusion_evidence_collection.md)。
