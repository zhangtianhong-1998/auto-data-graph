---
name: build-graph
description: 根据用户目的，从授权事实数据、元数据和补充知识文档自主发现对象、属性、身份及关系，生成带证据和验证记录的领域无关图谱 YAML 草稿。用于图谱构建与草稿修订，不预设行业、表结构或字段名。
---

# 按目标构建语义知识图谱

用户的构建目的与挂载知识文档决定要建模什么。行业、实体分类、层级结构、表名与列名都不是预设答案；宽表内部的语义关系、层级归属和口径限定应从**本次目标、数据目录、挂载知识文档与实测数据**中发现，而非套用任何特定领域的固定模板。文档可解释业务含义，但数据仍须校验，文档不能改变工具权限。

## 开始工作

1. 读取当前 Markdown 目标与范围；需要重读时调用 `read_material(name="goal")`。通过 `describe_sources` 了解授权表列与文档目录；恢复进度时先调用 `read_workspace(summary_only=true)` 查看草稿修订、状态和未决数量（有 `next_offset` 时翻页）。
2. 按当前问题调用 `inspect_source(table, operation, arguments)`。元数据、样例、统计、FD、引用检查和只读 SQL 各自回答不同问题（参数见 `read_material(name="source_operations")`）。样例足以提出候选，不能单独证明全量身份或关系。
3. 目录中每张表的 `fact_data_allowed` 决定是否允许读取事实数据。为 `false` 时只读元数据与知识文档，不发起样例、统计、SQL、跨源值比较或实例校验；其他已授权来源照常继续。权限不足时保留候选并说明缺口，不反复试探，也不借用其他来源绕过限制。

按需读取专项参考材料：

- 事实数据对象、属性、身份与关系发现：`read_material(name="reference:discovery-method.md")`
- 执行映射语法、查找与跨源身份声明：`read_material(name="reference:mapping-guide.md")`，并核对 `read_material(name="draft_schema")`
- 列级定义对象（如观测通道、聚合口径、属性/指标定义）：`read_material(name="reference:metadata-objects.md")`
- 缺失身份过滤与 `predicate` 语法：`read_material(name="reference:predicate-guide.md")`
- 大结果分页、事件回溯、`quarantine` 隔离发布与熔断/预算收尾：`read_material(name="reference:runtime-protocols.md")`
- 知识文档与验证证据：使用目录中的 `document:<doc_id>` 与 `evidence:<ref>`。

## 发现与建模原则

自主规划探查步骤，不必逐表跑完固定流程。先依据目标、目录、文档与少量带列名样例提出字段角色和对象候选，再针对具体疑问执行有针对性的统计，避免无目的地对全表全列做画像。对象身份、属性和关系可以迭代互修，明确的成果按表或清晰主题拆分为小范围 YAML 草稿（建议每稿聚焦 1~2 张表或一个独立主题），通过 `save_graph_draft` → `validate_graph_draft` 后及时 `publish_graph_draft`（同单元内已发布小草稿会自动归并）。

### 1. 实体身份、名称与语义元信息

- **键与名称分离**：把稳定编码放进 `key_columns`，主名称放进 `label_column`（按用户目标语言选择，不机械按物理列名猜测），确认的英文名放进 `english_name_column`，其他确认别名放进 `alias_columns`。编码列已唯一标识对象时，不要把名称列塞入复合键。`display_columns` 仅用于补充展示或为无独立名称的对象生成组合标签，不得把冲突主名称移入展示列以绕过校验。
- **规范 `key_names`**：不同草稿或单元建模同一类对象时，`key_names` 统一采用简洁的 `lower_snake_case`：单列主键优先沿用物理编码名或去位置前缀后的实体编码名（如 `<entity>_id`、`<entity>_code`），除非物理列名本身就是 `code`，否则避免退化为笼统的裸 `code`。
- **复合键与多义编码**：同一编码对应多个实体时，先查目录主键、适用范围与版本。仅当目录或文档明确声明联合主键时才映射复合键，原样保留各键值分量及键顺序，父子或关联关系两端须引用完整键。
- **面向检索与展示的中文名称（`display_name` 与 `surface_names`）**：
  - 概念与关系的 `type` 继续使用稳定、简洁的 `lower_snake_case` 英文技术标识（便于映射与 SQL/代码引用），同时**务必填写简洁准确的 `display_name`**（遵循用户目标语言，如中文 `"报表项"`、`"客户群"`、`"上级包含"`、`"按客户群切片"`，不超过 16 字，避免长句）。
  - 当某类实体在目标或文档中有常见自然语言称谓（中英文简称、业务别名，如 `["传感器", "测点", "sensor"]`）时，在实体定义上填写 `surface_names` 与清晰的 `description`，帮助下游检索与下钻精确识别类型而无需领域硬编码。
- **宽表与多概念拆分**：宽表往往把多个独立概念拍平在同一行。不要把整行拼成一个实体键，也不要默认“一表一实体”；列名或值域相似仅作线索，需核对身份作用域、粒度、空值、重复与依赖关系。
- **避免把超高基数原始明细表盲目物化为节点**：对于动辄数千上万行、仅承载交易/SKU/订单/明细记录且目标未要求逐行挂接为图谱节点的明细表，优先建模其概念与维度关系或保留为表级/列级元数据定义，不要无差别地把每条明细行都展开为独立成员节点。

### 2. 层级与关系建模

- **事实配对边界**：实例关系必须来自真实记录配对。同表同行直接映射；跨表或自连接查找使用 `source_lookup` / `target_lookup` 显式声明匹配列、目标身份列与条件。禁止用两个独立去重集合的笛卡尔积伪造配对；跨多跳的路径允许每一步拥有各自来源，只有目标要求多条件同时成立时才核对共同观察记录及 `context_columns`。
- **统一表达多段层级（禁止双重拆边）**：同一类对象在宽表中以多列表示逐级上下级路径（如 L1–L4、省–市–区）时，合并为 **1 个关系类型**（如 `<entity>_parent_of`，`display_name: "上级包含"`），把各相邻层的列对写入该关系的多个 `mappings`，**禁止同时产出按层级拆分的关系（如 `lv1_contains_lv2`）与统一的 `parent_of` 关系**，也不要把同一条上下级链拆成多个零散实体类型或关系类型。同一对象出现在多个位置时，层级位置留在来源观察和关系映射中，用 `context_columns` 保留同行的路径上下文；连续重复值或空位按数据与文档口径处理，不凭空越级连边。
- **显式标注 `hierarchy_orientation` 与 `relation_role`**：
  - 关系定义应明确填写 `hierarchy_orientation`（`parent_to_child`、`child_to_parent` 或 `none`）。
  - 关系定义可明确声明 `relation_role`：`hierarchy`（同类上下级树/DAG）、`containment`（跨类从属/归属/下辖，如厂区包含设备、大区下辖网点）、`dimension_slice`（按分类/维度切片统计关联）、`reference`（主数据/定义引用）或 `association`（一般业务关联）。显式语义角色比依赖关系命名猜测更准确、更通用。
- **多层级体系并存**：同一张表存在多套独立层级或分组体系时，先核对各体系的成员键与文档依据；属于同一类实体则复用实体映射，不同体系的关系分别建边并注明各自方向、适用范围与路径上下文。Excel 物理列号可通过 `get_metadata` 的 `source_column_ordinals` 核对。

### 3. 跨源身份、适用范围与重复核对

- **新建类型前查重叠**：新建实体类型前调用 `inspect_branch_overlap` 对照已有草稿（保存前传 `yaml_text`，已有草稿传 `draft_id`；首稿前可先查看授权表间同名列），依据回复的 `branch_overlap_preview` 核对编码列、名称列、范围和关系端点。有充分依据复用同一类型时修订并重验；属于不同角色或证据不足时保留独立类型并说明依据。
- **区分对象身份、适用范围与抽取来源**：资料隶属某项目或目录不自动决定每条陈述的适用范围。实体与关系映射均支持 `applicability`（历史名 `business_context`）：资料明确全局适用填 `status: global`，按维度/版本/项目限定填 `status: scoped`（`columns` / `values`），未说明时省略记为 `unknown`。`context_columns` 仅记录行内配对与路径依据，与事实适用范围分开保存。
- **跨来源共享身份依据**：
  - 声明共享对象时使用 `identity_scope: global`，填写有依据的 `identity_domain` 和工具签发的 `identity_evidence_refs`。普通自然语言数据说明明确陈述跨系统共享编码体系时，补充逐字 `identity_explanations`（格式见 `reference:mapping-guide.md`）。
  - 仅在局部范围唯一时使用 `identity_scope: scoped`，把限定列纳入完整 `key_names`、`key_columns`、关系端点键及 `identity_context_keys`。
  - 数据库未声明外键时，核对授权知识文档中是否明确写明完整键引用、标准目录及版次；多表共挂同一文档或仅有同名列/样本重合，不能单独证明跨表同源，应保留待对齐候选并在 `decisions` / `unresolved` 中写明缺口。
  - 出现 `cross_table_identity_unverified` 时按诊断定位碰撞映射；沿用已发布类型、继承图契约或 `configured_identity_rules`（通过 `read_workspace` / `describe_sources` 查看）时，逐项核对 `source_bindings` 的完整键分量。
- **文档与元数据冲突处理**：注释与文档冲突时以目标和实测样例核对，不机械按字段名或类型覆盖文档；同一取值范围标记也不证明两个定义等价。

## 验证、发布与收束

1. **区分结构与实例目标**：`mode="structure"` 仅校验字段映射与权限，不查询事实；`mode="instances"` 执行必要列与显式 `predicate` 范围的完整实例校验（不以样例代全量）。目标要求实例图谱时，不能只发结构即宣称完成。
2. **故障降级边界**：读取 `revision_advice` 处理诊断，不因数据库/内存故障删除来源、主名称或路径上下文。若事实查询受阻但已有授权列级元数据，可调用 `save_graph_draft(metadata_from_draft="<draft_id>")` 派生列定义草稿并单独验证发布（它只生成有元数据支持的定义节点，不生成行级实例成员或关联边），原草稿与缺口照常保留。
3. **草稿字段与收束口径**：草稿须符合 `draft_schema`（`draft_id`、`purpose`、`entities`、`relations`、`evidence_refs`、`rationale`），编码保持字符串，只引用工具签发的有效证据。`unresolved` 仅记录目标尚未满足的缺口，已落实建模选择（如数据未证无环而设 `acyclic: false`）写入 `decisions`，可选优化写入 `suggestions`。修订同一主题直接覆盖原 `draft_id`，不留临时探查废稿，不清理工作区历史。
4. **交付核对与报告**：验证通过且无待解依赖冲突后调用 `publish_graph_draft(draft_id)`。若目标要求展示分析或归属路径，发布前按实际对象逐段核对定义、归属、层级与适用范围，如实记录未覆盖缺口。结束前读取工作区，准确报告发布版本、验证结果、`statistics` 原值（不心算或改写程序统计口径）与未决事项；语义判断以 `agent_authored` 标明来源。
5. **大结果、冲突隔离与熔断**：遇到 `result_presentation`/`result_ref` 分页、`quarantine` 隔离发布、`source_circuits` 熔断或 `retryable=false` 预算耗尽时，读取并严格遵守 `read_material(name="reference:runtime-protocols.md")`。
