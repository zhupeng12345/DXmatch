# B03 代码版本：2026-12-02 Ops A2A 接入

- **共享 main 合并提交**：`eae1df4`（PR #1）
- **队友功能提交**：`c8e08d0`
- **主要改动**：Ops 诊断通过 A2A 将逐业务 QoS 路由和容量可行性信息加到现有工单。ResCtl 仍负责候选硬校验和路径下发。
- **验证**：12 张工单都带 Ops 路由诊断；3 次路径提交确认生效；最终压缩版无 context overflow、无 fallback、无非法变更；当时全量单测 60 项通过。
- **边界**：约 240 秒短测，不是 1800 秒全程，不是官方评分结果，也没有证明 TSV0008 的 RX 得到改善。

接口细节见 [`offline/docs/ops_agent_integration.md`](../../../offline/docs/ops_agent_integration.md)，实验摘要见 [`offline/reports/b03_ops_agent_integration_20261201.md`](../../../offline/reports/b03_ops_agent_integration_20261201.md)。
