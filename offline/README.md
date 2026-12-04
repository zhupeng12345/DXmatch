# offline：开发、算路和自测

这个目录装的是 B03 的 Python 核心、仿真回放、在线适配、智能体、测试和网页演示。官方大数据、模型权重和完整运行日志不放在这里。

## 先看哪个版本

完整版本不要从目录名猜，去仓库同级的 [`versions/`](../versions/README.md)：

- `01-code/` 说明代码基线和 Git tag。
- `02-models/` 说明模型文件、量化和 SHA-256。
- `03-evaluations/` 按每一次运行分别登记官方线上和本地自测结果。

当前 P0 代码已合并到 `main`，实现 commit `c7383c9`，全量单测 `81/81` 通过。12 月 4 日本地 `conf01/sce05/script-01` 复测是 `11010` 的 reference，`publishable=false`。VM921 官方线上运行是另一份评测，不能和本地结果混成同一分数。大白话的完整对比见 [12 月 4 日评测报告](docs/B03_2026-12-04_官方评测与本地离线自测报告.md)。

## 常用目录

| 目录 | 里面有什么 | 大白话作用 |
| --- | --- | --- |
| `b03_offline/` | Python 模块 | 拓扑、QoS、算路、容量、智能体和在线仿真接口 |
| `cases/` | 小型教学输入 | 单业务算路闭环例子 |
| `tests/` | 单元测试 | 改代码后检查基本行为有没有坏 |
| `scripts/` | 运行、评测、打包工具 | 把重复的命令做成脚本 |
| `deploy/` | Compose、Dockerfile 和启动入口 | 本地或比赛容器怎么启动 |
| `teammate/` | 队友模块 | 运维诊断和资源规划代码 |
| `reports/` | 体积受控的结果 | 保存可随代码分享的报告和小证据 |
| `web/` | 网页沙盘 | 浏览器里看网络和模型工具过程 |
| `docs/` | 说明和交接 | 设计、运行记录、评测解释和接口约定 |

## 从哪里开始

### 跑单测

```bash
cd /home/pz/DXmatch/offline
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost python3 -m unittest discover -s tests -q
```

当前全量结果是 `81/81 OK`。核心 `b03_offline/` 保持 Python 标准库。单独的队友 MILP 规划工具可能需要 NumPy/SciPy。

### 跑一个离线算路教学例子

```bash
cd /home/pz/DXmatch/offline
python3 -m b03_offline run-case --case tsv0001-link-degrade
```

### 跑网页沙盘

```bash
cd /home/pz/DXmatch/offline
python3 -m b03_offline serve --host 127.0.0.1 --port 8765
```

浏览器访问 `http://127.0.0.1:8765`。真实模型服务需要模型文件，权重不随仓库提供。不要把 API key 写进命令历史或 Git。

## 当前团队自测任务

Ops 队友查 10 个计分事件为何只有 1 个形成正式生成关联、5 条初始 TSV 为何没有派单，以及拓扑快照为什么缺 173 秒。ResCtl 队友查可行候选、长期 DEFER、路径拒绝和确认耗时。两边的输入和交付格式写在 [队友 P0 任务单](docs/TEAMMATE_P0_OPTIMIZATION_BRIEF_20261204.md)，小型轨迹和明细在 [sce05 证据包](reports/p0_sce05_20261204/README.md)。

本地 `11010` 的分数是隔离评测参考分，不是正式比赛成绩。版本、模型和每轮评分分开登记在根目录的 `versions/`，完整待办见 [TASKS.md](../TASKS.md)。

## 看历史实验时的规则

- `conf02/sce01` 和 `conf01/sce05` 是不同规模的场景，分数不能直接比高低。
- 同一场景也要核对 script、代码 commit、模型文件 SHA-256、评分配置和运行时参数，条件不同就只能作为不同运行记录。
- VM921 的 12 月 4 日官方任务没有有效的模型文件检测数据；本地 SFT-v2 的 `15/15` 是本地 `11010` 的结果，不是 VM921 返回的结果。
- 运行细节和分项见根目录 [`versions/03-evaluations/`](../versions/03-evaluations/README.md)。官方原始材料仅在队长本机，不在这个目录。
