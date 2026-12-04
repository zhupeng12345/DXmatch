# DXmatch · B03 通信网络资源管控

这个仓库是比赛的**代码、文档和可分享小型证据**。要找模型是哪一版、某个分数怎么来的、现在该接哪项工作，按下面入口走。

## 现在用哪个版本

- **代码**：P0 基线在 `main`，实现 commit `c7383c9`，合并 commit `73a4d26`，Git tag `b03-v2026.12.04-p0-conf01-sce05-script01`。
- **模型**：本地同场景全程复测使用 `Qwen2.5-0.5B-B03-SFT-v2-Q4_K_M`，GGUF 的 SHA-256 和本地验证情况见模型卡。
- **代码质量**：81 项单元测试通过。P0 包含异步事件感知、RX/mismatch 防重复、BGV 快照去重、LLM 输入压缩和搜索改进。

## 去哪里找

| 我想找 | 打开这里 |
| --- | --- |
| 全部代码、模型和评测版本目录 | [versions/ 总目录](versions/README.md) |
| 已验证的代码基线 | [P0 代码版本卡](versions/01-code/B03-v2026.12.04-p0-conf01-sce05-script01/README.md) |
| 当前使用的 0.5B 模型 | [SFT-v2 Q4_K_M 模型卡](versions/02-models/qwen2.5-0.5b-b03-sft-v2-q4_k_m/README.md) |
| VM921 官方线上成绩和问题 | [官方评测运行记录](versions/03-evaluations/2026-12-04-vm921-conf01-sce05-script01/README.md) |
| 本地官方参赛包同场景自测 | [11010 运行记录](versions/03-evaluations/2026-12-04-local-11010-conf01-sce05-script01/README.md) |
| 一次读懂官方与本地结果 | [2026-12-04 详细评测报告](offline/docs/B03_2026-12-04_%E5%AE%98%E6%96%B9%E8%AF%84%E6%B5%8B%E4%B8%8E%E6%9C%AC%E5%9C%B0%E7%A6%BB%E7%BA%BF%E8%87%AA%E6%B5%8B%E6%8A%A5%E5%91%8A.md) |
| 两位队友的当前优化任务 | [P0 队友任务单](offline/docs/TEAMMATE_P0_OPTIMIZATION_BRIEF_20261204.md) |
| 可以下载后离线复盘的小证据包 | [P0 sce05 证据包](offline/reports/p0_sce05_20261204/README.md) |
| 离线算路框架怎么运行 | [offline 使用说明](offline/README.md) |
| 全队这周先做什么 | [TASKS.md](TASKS.md) |

## 目前的评测结论

| 运行 | 场景 | 客观结果 | 状态 |
| --- | --- | ---: | --- |
| VM921 主办方环境 | `conf01/sce05/script-01` | `53.375113 / 85`，AI 加权参考 `61.10 / 100` | `reference`，模型文件信息未进入评测，不能发布 |
| 本地官方参赛包 + 隔离 `11010` | `conf01/sce05/script-01` | `76.773744 / 100`，AI 加权参考 `77.92` | `reference`，Q13 未确认，不能发布 |

两次运行的场景和脚本相同，但代码、模型信息和运行环境不同，**不能把两分数的差值当作严格 A/B**。VM921 报告的 `CONTEST_LLM` 是 AI 评审模型字段，没记录参赛 GGUF 版本。本地全程复测使用 SFT-v2 Q4_K_M。官方线上和本地评分都不是可发布正式成绩。

## 仓库里没有什么

官方原始数据、`官方评测/` 原始输出、完整仿真日志、GGUF 权重和部署凭据不放在 GitHub。它们留在团队本机或实验盘。版本记录只保留可分享的说明和小型脱敏证据。
