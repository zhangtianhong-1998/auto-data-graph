# 合并普查与已提交结果对照

`scripts/audit_fusion_census.py` 对工作流的已提交检查点进行普查、重放和独立评分。输入是实际运行 JSON，输出使用新目录。工具用途是核查证据与成员对应，不用统计猜测替代业务裁决。

## 普查模式

```bash
.venv/bin/python scripts/audit_fusion_census.py run /path/to/project/runs/run-id.json --node merge_1 --output outputs/fusion-census --committed-only
```

- `--committed-only`：只分析已提交策略并取得成员映射，跳过探索和假设模拟。
- `--census-only`：只做普查。
- 未指定上述选项时，可以按当前实现执行探索与模拟；这些结果须与原提交分别标注。
- `--workers` 控制并行数；`--simulation` 可指定已有逐键模拟清单；`--relation-families` 指定本次要核查的关系类型清单。

原图节点数、业务断言数、默认画布连线数和来源支持条数是不同分母，不应互换。模型提议只有通过程序核查并进入提交，才能算作该合并的实际效果。

## 独立裁决与对照

```bash
.venv/bin/python scripts/audit_fusion_census.py score outputs/fusion-census --truth /path/to/truth.json --result outputs/fusion-score.json
.venv/bin/python scripts/audit_fusion_census.py compare-committed outputs/first-census outputs/second-census --truth /path/to/truth.json --result outputs/fusion-comparison.json
.venv/bin/python scripts/audit_fusion_census.py compare-source-relations /path/to/first-run.json /path/to/second-run.json --node merge_1 --result outputs/relation-comparison.json
```

裁决必须绑定实际输入节点、来源与产物；两次合并应使用相同冻结抽取检查点。正例、负例和未知项分别统计。两份图不能仅凭相同名称、编码或总数视为可比。

关系对照核对有方向的端点、真实类型、物理列、行粒度、条件和适用范围。来源证据不足时记录无法比较，不以后一轮重新读取的行号冒充前一轮的来源位置。

所有输出按项目权限保管。向其他环境提供结果时，只传递完成判断所需的计数、定位与最小脱敏反例；原始数据、凭据和完整请求留在获准环境。
