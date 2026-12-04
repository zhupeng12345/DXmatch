# P0 SCE05 离线复盘证据包

对应 sce20261031-conf01 / sce05 / script-01，实例 20261204-114928。此为本地 11010 的 objective reference 结果，不是正式比赛发布分。

对应代码 commit `c7383c9`，合并 commit `73a4d26`，Git tag `b03-v2026.12.04-p0-conf01-sce05-script01`。真实参赛模型是 `Qwen2.5-0.5B-B03-SFT-v2-Q4_K_M`，权重信息见根目录 [`versions/02-models/`](../../../versions/02-models/README.md)。全部代码、模型和评分运行记录见 [`versions/`](../../../versions/README.md)。

## 文件说明

- online_trace.jsonl：102 张工单、决策和路径提交轨迹。可用于复查派单、DEFER、APPLY 和 fallback。
- official-score.json：七项客观评分和总分。
- evaluation-summary.json：精简分数、sense/generate 事件结果、服务派单覆盖和窗口统计。
- metric-details/：11010 为 sense、generate、issue 输出的逐项明细。
- service-evidence-summary.json：从 11010 service 明细按 TSV 和媒体类型压缩的汇总，保留业务得分、QoS 样本和媒体质量计数。原始逐记录 service 明细留在负责人本机的完整实验目录中。
- scenario_event_stat.log：本场脚本事件的计划与生效记录。
- link_event_stat.log：仿真器记录的链路状态变化。
- path_event_stat.log：实际路径提交、接受或拒绝记录。

场景拓扑、业务和脚本使用仓库中的官方只读数据：data/仿真环境-参赛包-新版/simulator/data/scenarios/sce20261031-conf01/sce05/。

## 无 Ubuntu 仿真包的复盘方式

1. 查看 evaluation-summary.json 的事件 sense/generate 和八条重点业务首次确认路径时间。
2. 将 scenario_event_stat.log 中脚本事件与 online_trace.jsonl 的事件工单对齐。
3. 将 path_event_stat.log 与 metric-details/issue.json 对齐，区分 accepted、rejected、已消失业务和窗口尾部 pending；用 service-evidence-summary.json 定位低分业务与媒体质量问题。
4. 用仓库数据与上述轨迹实现纯 Python 离线回放/单测。不需要启动 netsim、servicesim、11010 或容器。

本包只放小型结构化日志及摘要，没有原始媒体包、容器镜像、模型权重或访问凭据。
