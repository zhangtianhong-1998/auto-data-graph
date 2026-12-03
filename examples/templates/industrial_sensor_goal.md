# 示例项目构建目标模板：工业传感器与设备监测（Industrial IoT / Sensor）

> 本文件展示如何在**零领域代码改动**的前提下，通过项目 `goal_markdown` 与数据说明文档驱动通用构图框架抽取工业设备与传感器知识图谱。

## 构建目标

从授权的工厂设备台账、产线拓扑宽表、传感器测点配置表、故障告警明细表及工艺说明书中，构建支撑根因排查与设备巡检 Agent 的语义知识图谱：

1. **核心对象与 `surface_names`**：
   - 物理拓扑层级：`Plant`（厂区，`surface_names: ["厂区", "工厂", "plant"]`）→ `Workshop`（车间，`surface_names: ["车间", "workshop"]`）→ `ProductionLine`（产线，`surface_names: ["产线", "生产线", "line"]`）→ `Equipment`（设备，`surface_names: ["设备", "机台", "空压机", "equipment"]`）→ `Sensor`（传感器，`surface_names: ["传感器", "测点", "探头", "sensor"]`）。
   - 遥测通道与列级定义：宽表中的遥测数值列（如 `vibration_rms`、`bearing_temp_c`、`discharge_pressure_bar`）使用 `metadata_column` 建模为 `ChannelDefinition`（注解量纲、采样率与告警阈值文档出处）。
   - 故障与工单事件：`FaultEvent` / `AlarmRule`，通过实际明细行配对关联到对应设备与传感器。
2. **层级与关系语义**：
   - 同类拓扑树（如设备总成→子部件）合并为 1 个关系并标注 `relation_role: hierarchy` 与 `hierarchy_orientation: parent_to_child`。
   - 跨类从属关系（厂区包含车间、车间包含产线、产线包含设备、设备安装传感器）标注 `relation_role: containment`。
   - 传感器关联遥测通道定义标注 `relation_role: reference`；故障记录按测点/班次统计关联标注 `relation_role: dimension_slice`。
3. **身份口径与多厂区隔离**：
   - 不同厂区各自编制的设备编号使用 `identity_scope: scoped` 并将厂区列纳入 `identity_context_keys`；仅当设备主数据文档明确声明跨厂区统一资产编码时才使用 `identity_scope: global`。
   - 同一传感器编码在不同量程或采样频率下属于不同配置口径时，通过 `identity_qualifiers` 显式区分。
   - 多厂区运行数据通过 `applicability: {status: scoped, ...}` 严格隔离，避免跨厂区错误桥接。
