# Auto Data Graph 使用的内核源码

本目录固定 DeepSeek Harness `dsh-v0.2.3-alpha.3`，来源 commit 为 `841f76d3c51966375ebed9b25512ebce4ac02079`。上游源码保持原样，来源、文件哈希与排除清单分别记录在 `SOURCE.yaml`、`SOURCE_FILES.yaml` 和 `SOURCE_EXCLUSIONS.yaml`。这些清单和本说明属于集成资料；上游主许可证及各依赖许可证完整保留。

Auto Data Graph 的构建运行器导入本目录 `python/sdk/src/deepseek_harness`，启动本目录源码构建的 `dsh` 运行时。运行时源入口为 `apps/cli/src/bin.ts`，上游命令为 `pnpm dsh`。配置和会话使用项目独立目录，不读取开发者个人 Harness 配置。

本目录包含 workspace 包清单、`pnpm-lock.yaml`、`pnpm-workspace.yaml`、补丁、Python SDK、运行时、Cordis 依赖源码和构建脚本。Node.js 要求为 `^24.22.3 || >=26.13.1`，包管理器固定为 `pnpm@11.28.5`。

源码副本不包含 Git 历史、已安装的 `node_modules`、录制会话、上游开发笔记，以及排除清单中列出的数据和截图夹具。运行所需的文本及界面资产保留。缺少对应夹具时，不能声称完整上游快照和文档截图测试已经通过。

在项目根目录执行 `python scripts/bootstrap_harness.py` 安装锁定依赖并编译本机原生模块；完成后可用 `python scripts/bootstrap_harness.py --check` 核对启动条件。源码复制不等于依赖已经安装或内核已经构建。模型凭据、业务数据和运行会话不应放入本目录。

更新此依赖时，需要同时维护原始文件哈希、排除项和许可证，并重新验证 SDK 启动、领域工具、持久化、压缩、预算与图谱构建行为。`SOURCE.yaml` 的 `validation` 字段记录依赖导入时的检查，其中 `source_runtime_build: native_system_built` 不表示新仓库已构建；新副本不附带这些构建产物。这些历史来源记录不代表新项目在当前环境的验收结果。
