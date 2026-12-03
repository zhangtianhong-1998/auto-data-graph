# 采集合并审查证据

本工具读取指定运行、两份普查结果及独立裁决，核对模型提议与实际提交的对应关系。运行前准备以下内容：模型审查运行 JSON、确定性合并普查目录、模型审查普查目录和绑定同一批输入的真值文件。

## Python

在仓库根目录执行，替换为本次实验的实际路径：

```bash
.venv/bin/python scripts/collect_fusion_evidence.py --review-run /path/to/project/runs/review-run.json --det-census /path/to/deterministic-census --review-census /path/to/review-census --truth /path/to/truth.json --output outputs/fusion-evidence
```

输出目录必须是新目录。脚本核对已保存证据，不连接数据库，也不重新调用模型。输入不匹配或缺少证据时，应保留诊断，不用相近运行替换。

## Windows PowerShell

```powershell
.\scripts\collect_fusion_evidence.ps1 -ReviewRunFile 'D:\data\project\runs\review-run.json' -DetCensus 'D:\data\det-census' -ReviewCensus 'D:\data\review-census' -Truth 'D:\data\truth.json'
```

`-ReviewRunFile`、`-DetCensus`、`-ReviewCensus` 和 `-Truth` 都是必传参数。脚本默认从自身位置解析仓库，使用该仓库的 `.venv\Scripts\python.exe`，默认输出到 `outputs/fusion-evidence-时间戳`。可用 `-Repo` 指定其他源码目录，或用 `-Output` 指定全新输出目录。

## 结果解释

逐对检查原始节点是否进入候选、是否送交模型、模型如何裁决、程序是否核实、最终是否进入提交。名称和编码相同的对象仍需比较来源、完整键、类型、关系角色与业务范围。

将证据充分的应合并、应分离和未知分别统计。缺少的来源材料、未保存的检查点证据及无法重建的历史状态分别说明。原始图、完整业务键、草稿、授权与请求正文留在获准环境；对外只提供必要的脱敏证据。

相关操作见[合并普查](fusion_census_guide.md)、[对照实验](agent_fusion_test_guide.md)和[运行基线](run_baseline_guide.md)。
