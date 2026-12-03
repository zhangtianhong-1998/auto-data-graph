# Auto Data Graph 架构

Auto Data Graph 将用户目标、授权数据和知识文档转换为可验证的图谱映射与实例图。DeepSeek Harness 负责模型会话和工具循环；Python 负责数据访问、验证、融合、存储与发布；Vue 工作台负责配置、运行和结果查看。

## 数据流

```mermaid
flowchart LR
    U[目标与授权配置] --> H[Harness Agent]
    D[数据与知识文档] --> T[受控领域工具]
    H <--> T
    H <--> W[草稿与证据工作区]
    W --> V[结构与实例验证]
    V --> P[版本化发布]
    P --> R[检索与导出]
    P --> B[工作台]
```

程序提供通用的元数据读取、统计、只读查询、投影、关联和检查能力。对象含义、身份域、关系方向及跨表对齐需要当前目标和证据支持。每个事实保留来源与适用范围，名称相同或键值重叠只能作为检查线索。

## 模块目录

| 目录 | 职责 |
| --- | --- |
| `src/auto_data_graph/sources/` | 文件和数据库接入、目录与读取能力 |
| `src/auto_data_graph/runtime/` | 配置、权限、预算、留存与运行基线 |
| `src/auto_data_graph/construction/` | Harness 接线、领域工具、YAML 草稿、实例执行、融合与发布 |
| `src/auto_data_graph/documents/` | 文档关联、材料引用与身份解释 |
| `src/auto_data_graph/retrieval/` | 索引、关键词/向量检索、路径与语义子图 |
| `src/auto_data_graph/web/` | 项目管理、凭据、运行任务和工作台 API |
| `src/workbench/` | Vue 工作台 |
| `vendor/deepseek-harness/` | 固定版本上游源码、SDK、锁文件和许可证 |

`identity/`、`rules/` 与 `store/` 中仍有可复用的身份、执行和旧结果读取接口。当前构建入口使用 `construction/` 的 Harness 与 YAML 协议，不自动回退到旧发现流程。

## 文档职责

- [自主构图](GENERIC_GRAPH_CONSTRUCTION.md)：目标、Agent 工具、运行与恢复。
- [数据契约](SDD.md)：来源权限、身份、验证、发布与检索边界。
- [需求范围](US.md)：当前产品职责及需要独立验收的能力。
- [工作台设计](WORKBENCH_DESIGN.md)与[工作台行为](WORKBENCH_US.md)：用户操作、页面与状态。
- [验收定义](construction_acceptance.yaml)：应验证的情形，不代表已经通过。

旧项目的交接记录、运行 ID、审计报告和通过数量不属于新项目的交付证据。测试结果应绑定实际代码、输入、配置和执行环境。
