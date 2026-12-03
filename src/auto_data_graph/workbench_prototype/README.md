# Auto Data Graph 工作台交互原型

本目录使用静态文件和合成数据演示项目目标、来源与文档、模拟运行、元数据图和业务图。所有状态保存在页面内存中，刷新后恢复初始状态；不连接数据库、不上传文件、不调用模型或后端服务。

从仓库根目录启动：

```bash
python3 -m http.server 4173 --bind 127.0.0.1 --directory src/auto_data_graph/workbench_prototype
```

打开 [http://127.0.0.1:4173/](http://127.0.0.1:4173/)。入口为 `index.html`，样式为 `styles.css`，合成数据与交互逻辑在 `app.js`。

模拟运行、发布、清理和 SQL 守卫用于说明交互，不证明后端实际执行了这些操作。正式 Vue 工作台位于 `src/workbench/`，产品行为见[工作台设计](../../../design/auto_data_graph/WORKBENCH_DESIGN.md)与[验收行为](../../../design/auto_data_graph/WORKBENCH_US.md)。
