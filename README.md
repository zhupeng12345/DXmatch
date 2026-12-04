# DXmatch · B03 资源受限通信网络资源管控

## 当前评测版本

P0 代码和同场景复测证据已合入 `main`。当前版本为 `B03-v2026.12.04-p0-conf01-sce05-script01`，Git tag `b03-v2026.12.04-p0-conf01-sce05-script01`，全量单测 `81/81` 通过。

- VM921 官方线上评测：客观分 `53.375113/85`，AI 综合参考值 `61.10/100`，结果 `reference / publishable=false`。模型选型项因评测实例无模型文件检测信息而 invalid。
- 本地官方参赛包同场景复测：使用真实 `Qwen2.5-0.5B-B03-SFT-v2-Q4_K_M`，本地隔离评测 `11010` objective reference `76.773744/100`，同样 `publishable=false`。
- 两次运行都使用 `conf01/sce05/script-01`，但运行环境、模型元数据与代码版本不同，分数不是严格同条件 A/B。

详细官方指标、模型信息、已发现问题和本地自测结果见 [2026-12-04 官方评测与本地离线自测报告](offline/docs/B03_2026-12-04_%E5%AE%98%E6%96%B9%E8%AF%84%E6%B5%8B%E4%B8%8E%E6%9C%AC%E5%9C%B0%E7%A6%BB%E7%BA%BF%E8%87%AA%E6%B5%8B%E6%8A%A5%E5%91%8A.md)。版本索引见 [versions/README.md](versions/README.md)，队友当前任务见 [P0 优化任务单](offline/docs/TEAMMATE_P0_OPTIMIZATION_BRIEF_20261204.md)。

官方原始评测文件保存在负责人本机 `官方评测/2026-12-04 10:18:34/`，模型权重和完整仿真日志放在外置实验盘。它们不随 Git 提交。
