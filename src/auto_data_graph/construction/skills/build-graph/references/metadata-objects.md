# 列定义对象及其与实际行的关系

当用户目标需要建模**列级语义定义**（例如传感器采样通道定义、质量检测项定义、聚合口径或度量定义等）时，来源往往是表的字段元数据或知识文档，而不是事实表里的每个原始数值。先确认这些定义与构建目标相关、且对应物理列已获授权；即使没有单独的“定义维表”，也可以直接建立列定义节点。

## 列定义对象

读取 `inspect_source(table, operation="get_metadata")` 或标为 `definition_evidence` 的适用文档章节，取得工具签发的证据引用，再核对 `draft_schema`。标为 `exploration_guidance` 的段落用于指导探查，字段定义和关系端点另需定义依据。

以下仅示意 `metadata_column` 语法（表名、列名、实体类型与语义注解完全由本次目标与授权表决定，切勿照抄）：

```yaml
draft_id: semantic_analysis
entities:
  - type: ColumnDefinition
    key_names: [source_id, schema, table, column]
    mappings:
      - kind: metadata_column
        source_id: facts
        schema: public
        table: observations
        column: comparison_total
        label: 对比期观测汇总
        aliases: [Comparison period total]
        semantic_annotations:
          definition_summary: 按对比周期累计的观测数值列
        evidence_refs: [e1]
```

> 举例说明：在工业物联网场景下，同类映射可将 `vibration_rms` 建为 `ChannelDefinition`（注解采样频率与量纲）；在财务或经营分析场景下，可将某数值列建为 `MeasureDefinition`（注解计算口径）。

`key_names` 固定为 `[source_id, schema, table, column]` 四个物理位置标识。不要用 `key_columns: [comparison_total]` 代替，那会把该列里的每个数值单元格当成独立对象。列对象不查询事实数值，空表同样具备列定义。不同来源或表的同名列默认是不同定义对象；跨列等价合并须另提供身份解释，本算子不自动合并。

`label`、`aliases` 和 `semantic_annotations` 是 Agent 据证据声明的含义，输出保留其来源；目录数据类型、空值约束与原生注释另行保存。未提供 `label` 时回退到目录注释，再回退到物理列名。不要根据列名自动翻译或覆盖相互矛盾的文档，也禁止用语义属性覆盖程序记录的 `physical_column`、`data_type`、`nullable`、`catalog_comment`。

引用必须由工具签发且适用于该表和列。查询结果与历史验证编号不能代替定义证据；`document_version` 不能代替已读完的章节正文。引用存在仅证明出处可追溯，不等于业务解释已通过独立验收。

## 行对象与列定义的关系

在同一草稿中先定义实际行对象和列定义对象，再添加关系。列端使用 `target_metadata`（或反向使用 `source_metadata`），另一端仍使用实际行键或显式查找：

```yaml
type: has_column_definition
source_type: ObservedObject
target_type: ColumnDefinition
relation_role: reference
mappings:
  - source_id: facts
    schema: public
    table: observations
    source_key_columns: [object_code]
    target_metadata:
      source_id: facts
      schema: public
      table: observations
      column: comparison_total
      evidence_refs: [e1]
    metadata_basis: schema_applies_to_rows
```

列端必须与关系输入表对应，且对应列对象已在草稿中定义。列端不填 `key_columns` 或 lookup，不能同时声明两种身份。行端若需跨表解析身份，仍使用 `source_lookup` 显式声明匹配列、目标身份列与限定条件。

`metadata_basis` 必须明确二选一：

- `schema_applies_to_rows`：依据元数据或文档声明该列定义适用于当前筛选范围中的实际行对象。存在行记录与适用性声明分别保留，不宣称每行数值均非空。
- `observed_non_null`：只连接该列非空的实际行对象。执行器将非空条件下推到 SQL，不把原始数值读出来当作身份或塞入图谱。某行为 NULL 不足以证明该定义在语义上不适用。

两种方式均保留实际行身份，禁止将全图所有行对象与全部列对象做笛卡尔乘积。`predicate` 与 `context_columns` 同样适用；需排除空键时参阅 `reference:predicate-guide.md`。纯文档虚构的行身份或两个任意列定义之间的关系，不由本行配对算子表达。

## 覆盖目标并检查结果

按构建目标分别核对：行对象定义、行对象之间的实际配对、行对象到列定义的适用性或非空观测，以及跨表匹配。文档中的字段引用只是关系候选依据，不自动证明物理外键。不能因仅观察到一个对象就宣称关系无须建立，也不能把单个对象的证据泛化到全体对象。

结构校验不读取事实数据；实例校验时，列对象只查授权目录，行关系仍须完整执行其显式范围。列对象可见范围为目录的 `public`；事实关系沿用行支持的 `scope_ref`，不根据业务编码猜测权限。发布前核对统计，区分列定义节点数、实际行对象数与关系边数。

## 事实来源中断后保留定义

混合草稿包含失败的事实映射时，不能把候选节点数当作发布结果。调用 `save_graph_draft(metadata_from_draft="<已保存草稿编号>")` 可从该修订派生纯列定义草稿，再用返回的 `draft_id` 执行 `instances` 验证与发布（此步骤不发起事实查询）。原草稿、关系映射与未决事项继续保留；若原草稿无 `metadata_column` 映射，此入口不会凭空根据数值列名猜测定义。

来源中断后可先发布有依据的列级定义节点，而事实行成员、行间关联及非空观测归属仍须待来源恢复后对原主草稿重新验证发布。已确认的目录仅代表本次读取时的结构；目录变化或权限失效时不能复用旧目录。同次验证内，程序会自动复用来源、实际投影列与筛选条件完全一致的完整结果，每条关系仍保留各自的列端依据，无需为复用手工增减列或删掉必要条件。
