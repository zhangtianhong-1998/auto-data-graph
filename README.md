# Auto Data Graph

Auto Data Graph 根据用户目标，从授权的数据和知识文档中发现对象、属性、身份与关系，生成带来源证据和版本的知识图谱。支持 Excel、CSV、Markdown、Gauss 和 MySQL，并提供 Vue 工作台、命令行、并行构建、图谱导出和子图检索。

项目使用 DeepSeek Harness 与 `build-graph` skill 自主探查，Python 执行器负责数据访问、映射验证和发布。经营分析、设备与组织等场景共用这套流程，具体对象和关系由目标与证据决定。当前交付范围是图谱构建；本体 skill、Data Agent 和问数应用不在当前实现范围内。

## 安装与启动

按源码安装，需要 Python 3.11+、Node.js 和 pnpm。内核的 Node.js 版本要求为 `^24.22.3 || >=26.13.1`，包管理器固定为 `pnpm@11.28.5`。macOS/Linux 还需要 C 编译器及 Node 开发头文件，用于构建原生模块。第三方版本与许可证见[内核来源说明](vendor/deepseek-harness/VENDOR_README.md)。

在仓库根目录执行：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip install --no-deps -e .
.venv/bin/python scripts/bootstrap_harness.py
npm --prefix src/workbench ci
npm --prefix src/workbench run build
.venv/bin/auto-data-graph serve --port 8001
```

Windows 使用 `.venv\Scripts\python.exe` 和 `.venv\Scripts\auto-data-graph.exe`。打开 [http://127.0.0.1:8001](http://127.0.0.1:8001)，创建项目，配置来源、目标和模型后启动。默认项目根目录为仓库内的 `workspace/`；可通过 `serve --workspace /path/to/workspace` 指定其他目录。

新仓库不附带虚拟环境、Node 依赖、已构建前端、用户数据、运行记录或模型凭据，需要按以上步骤安装并配置。Python 包名为 `auto_data_graph`，命令名为 `auto-data-graph`，本项目环境变量使用 `AUTO_DATA_GRAPH_` 前缀。

## 使用工作台

1. **配置来源。** 上传 Excel/CSV，或建立 Gauss/MySQL 只读连接。明确选择允许访问的表和列。数据库默认仅允许元数据访问，实例查询需要启用相应权限。
2. **填写目标。** 用 Markdown 说明要发现的对象、属性、关系和排除范围。可以补充知识文档，并将文档绑定到适用的表或整个项目。
3. **配置模型与预算。** 填写模型服务地址、模型名称与凭据，设置调用次数、输入输出额度、请求超时和运行时限。保存后的配置对新运行生效。
4. **构建与检查。** Agent 保存草稿、检查来源映射和实例关系，再发布通过验证的成果。工作台展示覆盖缺口、未决问题、版本和来源证据。
5. **检索与导出。** 查看业务图、节点详情和历史版本，按业务范围检索或导出 YAML、Semantica JSON、GraphML。需要向量检索时，再配置嵌入服务并更新索引。

工作流可以将不同表分配给独立抽取节点，再通过合并节点处理重复对象和关系。合并支持确定性规则及模型审查；模型提议仍需程序根据完整键、来源、关系角色和适用范围核对。不能仅凭同名或同码确认对象相同。

运行支持继续上次工作、从零开始并保留历史，以及从指定工作流节点恢复。复用检查点前会核对输入、授权、配置和产物；来源或目标变化后，已有验证不能自动视为仍然有效。

## 命令行与配置

```bash
.venv/bin/auto-data-graph --help
.venv/bin/auto-data-graph run config.yaml
.venv/bin/auto-data-graph discover config.yaml
.venv/bin/auto-data-graph validate draft.yaml
.venv/bin/auto-data-graph export-structure config.yaml structure.yaml
.venv/bin/auto-data-graph export-graph config.yaml graph.json --format semantica-json
.venv/bin/auto-data-graph export-graph config.yaml graph.graphml --format graphml
.venv/bin/auto-data-graph retrieve-subgraph config.yaml '要查找的对象' --sync --method keyword
```

`run` 与 `build-graph` 执行构建和发布；`discover` 仅探索和验证，不发布；`validate` 只检查草稿格式，不查询数据。工作台项目的运行配置是 `config.yaml`，`project.yaml` 负责项目登记。相对路径以运行配置所在目录为准。

下面的配置演示本机模型服务与 Excel 输入。将文件路径、目标和模型名改为实际值，并通过 `AUTO_DATA_GRAPH_API_KEY` 提供凭据：

```yaml
sources:
  - id: source1
    kind: excel_workbook
    path: ./input.xlsx
goal_markdown: |
  根据这些数据，发现设备、部件及其从属关系。
  保留每个对象和关系的来源依据；证据不足的判断列为未决。
documents: []
model:
  mode: in_environment
  base_url: http://127.0.0.1:9000/v1
  model: your-model
  api_key_env: AUTO_DATA_GRAPH_API_KEY
  max_calls: 2000
  max_prompt_tokens: 1048576
  max_output_tokens: 65536
  timeout_seconds: 800
max_run_seconds: 60000
record_trace: true
output_dir: ./runs/graph
```

更多输入示例见 [examples](examples)，模型独立配置见 [agent.example.yaml](examples/agent.example.yaml)。模型调用次数包括重试和压缩；`max_calls: null` 不另设总调用次数限制，`0` 禁止调用。运行时限、数据库查询预算与模型接口超时分别生效。原生 token 估算与服务商实际 usage 分开记录。

## 图谱产物与权限

运行目录包含授权物理目录、草稿修订、验证记录、来源证据、发布清单和报告。并行工作流另有各节点检查点与恢复记录。较大图谱可以通过清单和分片保存；分批加载或分片存储不等于任意规模下的性能保证。

来源权限控制能够读取的数据；`scopes` 和 `document_scopes` 控制证据与结果可见范围；业务适用范围用于区分版本、项目或其他业务上下文。业务 namespace 不授予访问权限。节点名称、属性和关系从当前授权范围内的来源支持重建，跨项目继承也需要核对授权。

模型密钥通过项目凭据机制保存，不写入图谱知识产物。运行轨迹和工具结果可能含获准读取的样本，并会按项目配置保留，供压缩恢复和排查使用。上传数据、日志与输出保存在本地，不属于源码仓库内容。

## 检查与能力边界

安装测试依赖后运行现有回归：

```bash
.venv/bin/python -m pip install -r requirements-test.lock
.venv/bin/python -m pip install --no-deps -e '.[test]'
.venv/bin/python -m pytest
npm --prefix src/workbench test
npm --prefix src/workbench run build
.venv/bin/python scripts/bootstrap_harness.py --check
```

内核检查需要已经安装和构建的 Harness 依赖。工程测试、脚本模型测试、真实模型发现、数据库接入和业务语义验收分别记录，不能用其中一项代替其他项。新仓库不沿用旧项目的测试通过数字或客户验收结论。

结构检查只证明映射格式与目录约束，不证明实例关联或业务语义正确。实例验证使用实际读取的数据与明确映射；发布使用固定验证产物，并保留读取范围及未决事项。语义判断标记为 `agent_authored`，发布成功不表示所有语义已经由业务人员确认。真实数据库版本、模型效果、Windows/Linux 部署与生产规模性能需要在目标环境验收。

## 开发资料

- [架构与目录](design/auto_data_graph/README.md)
- [自主构图与工具协议](design/auto_data_graph/GENERIC_GRAPH_CONSTRUCTION.md)
- [数据、身份与发布契约](design/auto_data_graph/SDD.md)
- [工作台设计](design/auto_data_graph/WORKBENCH_DESIGN.md)
- [整体方案](解决方案设计.md)
- [构建验收定义](design/auto_data_graph/construction_acceptance.yaml)
- [运行基线](scripts/run_baseline_guide.md)与[合并对照](scripts/agent_fusion_test_guide.md)
