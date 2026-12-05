# B03 版本总目录

这个目录是全队查版本的唯一入口。代码、模型、仿真运行、官方评分分开记录，因为一个模型会跑多个场景，一份代码也会产生多次评测结果。

| 编号 | 放什么 | 用来回答什么 |
| --- | --- | --- |
| [`01-code/`](01-code/README.md) | Git 代码基线、commit、tag、代码改动和测试 | 这次跑分用哪一版代码？怎么取回？ |
| [`02-models/`](02-models/README.md) | 模型文件、量化、大小、SHA-256 和模型验证 | 这两个运行用的是不是同一份权重？ |
| [`03-evaluations/`](03-evaluations/README.md) | 每一次线上/本地运行的场景、实例、任务、分数和问题 | 这个分是哪次跑出来的？能不能发布？ |

```text
versions/
├── 01-code/          # 代码快照和 Git 位置
├── 02-models/        # 模型权重身份和测试记录
└── 03-evaluations/   # 每次运行的分数、状态和问题
```

## 当前基线

- **代码**：P0 实现 commit `c7383c9`，合入 `main` 的 commit `73a4d26`，tag `b03-v2026.12.04-p0-conf01-sce05-script01`。代码说明在 [`01-code/`](01-code/README.md)。
- **模型**：Qwen2.5 0.5B B03 SFT-v2 Q4_K_M。文件身份和本地验证在 [`02-models/`](02-models/README.md)。
- **最新本地同场景复测**：`11010` 客观参考 `76.773744/100`，`reference / publishable=false`。记录在[本地评测页](03-evaluations/2026-12-04-local-11010-conf01-sce05-script01/README.md)。
- **VM921 官方线上评测**：客观 `53.375113/85`，AI 综合参考 `61.10/100`，`reference / publishable=false`；官方文件没有参赛模型文件检测记录。记录在[官方评测页](03-evaluations/2026-12-04-vm921-conf01-sce05-script01/README.md)。

## 归档规矩

1. 代码版本指向 commit/tag，不复制源码目录。
2. 模型记录精确到模型文件和 SHA-256，别名不能代替权重版本。
3. 每次运行独立建档，记录场景、script、instanceId、taskId、评分配置和发布状态，不覆盖旧记录。
4. 不同场景、script、模型、代码或评分配置的分数不要当成直接 A/B。
5. 原始 `data/`、`赛题/`、`官方评测/`、GGUF、镜像、完整运行日志和凭据不放公开版本目录。

命名建议为 `B03-vYYYY.MM.DD-阶段-套件-场景-scriptNN`。只有评测完成、证据可查时才建评测记录。未评测的代码可记代码版本，但状态写“未评测”。
