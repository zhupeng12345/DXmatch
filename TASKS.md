# B03 团队任务大纲与分支协作手册

这份文档用来统一全队节奏：**现在是什么版本、两位队友分别查什么、怎么判断改动有没有用**。先看下面的当前状态。旧命令和旧分数只作为历史记录，版本目录在 [`versions/`](versions/README.md)。

## 当前进度（2026-12-04）

- **GitHub**：P0 代码、单测、队友任务单和离线证据包已合并至 `main`，合并提交 `73a4d26`，P0 实现提交 `c7383c9`。本次评测版本登记在 [`versions/01-code/B03-v2026.12.04-p0-conf01-sce05-script01/`](versions/01-code/B03-v2026.12.04-p0-conf01-sce05-script01/README.md)。
- **版本怎么找**：`versions/01-code/` 是代码快照，`versions/02-models/` 是模型权重版本，`versions/03-evaluations/` 是每一次官方/本地运行。分数是“运行”的属性，不是模型或代码目录的名字。
- **验证**：全量单测 `81/81` 通过。`sce20261031-conf01/sce05/script-01` 的 1800 秒运行完成，实例 `20261204-114928`。真实 `0.5B-SFT-v2` 工单 prompt 均值 `1546.52`、最大 `2320` tokens，0 次规则兜底、0 次非法变更；八条重点业务均确认过首次换路。
- **评分**：本地隔离 `11010` 评测客观参考分 `76.773744/100`，任务为 `reference` 且 `publishable=false`。10/10 计分事件被感知，但只有 1/10 形成正式事件关联提交；另有 173 秒拓扑快照缺口、issue 拒绝/耗时及首次调度偏晚问题。`78.221497` 来自不同且规模小七倍的场景，不作为直接 A/B。
- **Ops 队友**：复核 10 个计分事件与工单/正式提交的关联，解释 5 条未进工单的初始 TSV，并定位拓扑快照缺口。
- **ResCtl 队友**：针对长期 DEFER、候选可行性、平台拒绝和提交确认耗时做确定性离线复盘，统计八条重点业务的首次处置时刻。
- **总负责人**：审阅两边结果，合并后运行真实 0.5B 同场景离线回归，再决定是否进行新一轮 `11010` 复测、构建线上镜像或启动 SFT-v3。
- **共享入口**：[版本总目录](versions/README.md)、[队友任务单](offline/docs/TEAMMATE_P0_OPTIMIZATION_BRIEF_20261204.md)、[可共享证据包](offline/reports/p0_sce05_20261204/README.md)、[详细评测解释](offline/docs/B03_2026-12-04_官方评测与本地离线自测报告.md)。
- **队友 PR 状态**：PR #3 仍未合入，改动与 P0 的 A2A/算路文件重叠。请队友先基于最新 `main` 整合、跑全量测试并更新 PR；它不属于当前版本。

---

## 一、已完成的基础工作（历史概览）

2026-11-30 已跑通官方 Docker 的 RX 收包、路径下发和 10010 本地评估。完成同脚本的控制组、共享容量调优组和分方向调优组。共享组本次受理 3/3、规则兜底 0、非法尝试 0，故障后 RX 样本达标率 24.33%。部署审阅包采用共享容量、3% 余量、测试业务优先和 RX 双窗触发。数据见 [在线对照汇总](offline/reports/b03_official_ab_20261130.json) 与 [实验结果分析报告](offline/docs/experiment_report.md)。

10010 三组均为参考结果，完成契约、拓扑日志和队伍归属问题仍影响正式分。两份 Word 与三个包已按官方结构生成审阅版，报名号用于封面、文件名和部署镜像名。

新版仿真参赛包解压在 `data/仿真环境-参赛包-新版/`。`bf5727f` 完成接口适配，`e25b467` 完成路径下发修复并通过 58 项回归测试。2026-12-01 版代码包已从 `30e1492` 构建并验包，两张智能体镜像重新加载、启动验证成功，现有 0.5B 模型权重核对一致且隔离网关调用成功。包内默认分方向计账、测试业务优先、预留 3% 带宽，关闭 RX 主动触发。后续代码、模型和实测结果见 [`versions/`](versions/README.md)。

- [x] **M0（已完成）**：单业务算路与 5 项 QoS 复算闭环（P0）
- [x] **M1（已完成）**：150 套脚本全量动态时间轴回放（P1，150/150 PASS）
- [x] **M2（已完成）**：多业务共享链路带宽账本与优先级驱逐控制（P2，50/50 PASS）
- [x] **M3（已完成）**：双智能体 A2A 框架 + 硬守门 + `Qwen2.5-1.5B-B03-SFT-Q4_K_M`（941 MB，32/32 = 100%）+ 可视化沙盘
- [x] **M4** 模型服务化、官方 API 闭环、规则兜底及官方 Docker RX 实测。
- [x] **M5** 同脚本在线容量与调度对照、轻量模型盲测、长时序压测和实时沙盘。
- [x] **报名号正式定版与五件提交物打包**：已按正式参赛编号 **`B03-20261115-0016`** 导出去重排版后的两份 Word 报告与三类 `.tar.gz` 压缩包（52/52 单测全绿）；后续若官方评估平台解除不可发布状态，可一键重评更新正式分。

---

## 当前阶段：队友离线优化与复核

P0 五项改造已经完成并通过全量单测，完整同场景仿真与本地隔离评分也已完成。当前先用同一批可分享轨迹做 Ops 和 ResCtl 的离线复盘，再决定是否重跑 `11010`。不要把本地 reference 写成正式成绩。

### 当前验收顺序

1. 两位队友分别在独立分支分析提交的轨迹和评测明细。Ops 给出 10 个事件逐项关联表、未派单业务原因和拓扑采样时间缺口。ResCtl 给出长期 DEFER 业务的搜索状态与拒绝原因、路径提交/确认耗时分布、八条重点业务首次处置时刻。
2. 每项改动都补确定性单测，并提供真实轨迹的改前/改后离线回放。不得通过修改评分数据、放宽 QoS/容量硬约束或隐藏困难业务改善指标。
3. 总负责人合并后运行 `cd offline && NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost python3 -m unittest discover -s tests -q`，并用真实 `qwen2.5-0.5b-b03-sft-v2` 跑 `conf01/sce05/script-01` 离线回归。
4. 只有离线证据说明改动有望修复有效评分损失，再决定是否启动本地 `11010` 的 1800 秒复测。复测通过后再讨论新镜像打包；SFT-v3 排在输入格式和调度策略稳定之后。

### 历史执行记录与旧流程（截至 2026-12-02）

2026-12-01 全程基线已完成。新版 `script-01` 实例 `20261201-120419` 在已验包的双智能体镜像上运行，由仿真器自然分配 40 条初始路径，并在第 1800 秒执行停止事件。7 次链路变化均被控制器读到，2 次自主换路均受理并确认生效，接收端累计实收 4,247,975 个包。控制器在停机后最后一次轮询遇到仿真接口关闭，常规摘要未写出，换路汇总从原始轨迹和平台回执复核得到。

本地评分任务 `5844e1de-f3a6-49fe-b7de-1d755ff0f5c9` 已完成，七项均有效，参考贡献合计 **66.354756**。评分报告的唯一发布阻塞是 `CONTRACT_STATUS_UNCONFIRMED`。停机时四个模块均生成清单，两个大包级日志超过平台的单文件哈希核验上限。日志、七项明细、任务配置快照和证据索引保存在全程实验目录 `b03-natural-baseline-20261201/`。正式评分仍需赛题方提供的队伍入口及提交方式。

2026-12-01 历史记录。修复提交 `e25b467` 已限制只给测试业务下发路径，并排除当前路径，58 项回归通过。新版 `script-09` 实例 `20261130-235431` 中，实验准备时预先把 `TSV0010` 放到 `L00010`，关闭 RX 主动触发。第 214 秒链路故障后，控制器自主提交不同路径并于第 257.8 秒确认生效。换路前后各 10 秒的接收样本达标率为 10% 和 60%。后续全程验证已在 12-04 的 `conf01/sce05` 实验完成，当前数据见本文开头和 `offline/reports/p0_sce05_20261204/`。

2026-11-30 P0 短测已执行。新版隔离实例 `20261130-223326` 正常收包并运行到故障后，重新检测模型后的评估任务为 `d0a1fa1e-90b4-4287-be1a-be340633b520`。参考贡献合计 56.287，任务仍为 `partial/reference`，`publishable=false`。感知、连通度、业务保障、行为和模型选型有有效值，生成和下发因本轮无路径提交而样本不足。故障后测试业务 RX 样本达标率为 11.89%。本轮使用本地单队归属模式和新版评分配置，不能直接与旧版参考分对比。原始文件在 `data/.b03-p0-isolated/run-02/` 和 `data/.b03-p0-isolated/run-02-recheck/`。

复盘已完成。共享容量下的 23 次暂缓均复现为剩余带宽不足，根清单缺失与 Q13 确认方式仍待赛题方答复。正式发布也受生成、下发两项的缺失处置限制。详见 [P0 暂缓诊断与 Q13 咨询稿](offline/docs/p0_defer_q13.md)。

上述旧轮次的短测和评分记录用于追溯历史问题。当前全程复测已完成，执行优先级以本文顶部「当前进度」和「当前阶段执行计划」为准。

### 旧 P0 · 新版短测流程（已执行，仅作历史参考）

| 顺序 | 执行项 | 完成凭证 |
| --- | --- | --- |
| 1 · 明确运行环境 | 约定独占实验时段或使用独立主机。保留旧镜像 ID、部署配置和日志以备回滚。新版官方 Compose 有固定容器名与端口。使用独立主机时按官方部署说明加载新版镜像，依次启动 netsim、TX、RX、评估平台，再接入 `0.5B-SFT-v2-Q4_K_M` 和新版智能体代码包。 | 记录代码提交、仿真包版本、各组件镜像 ID、模型文件 SHA-256。确认 `10000` 能查看实例、`10100` 可读仿真状态、`10010` 可进评分界面、`10110` 网关能调通。 |
| 2 · 核对归属和配置 | 智能体调用经评估网关 `10110`，把 `B03-20261115-0016` 与平台要求的身份配置核对。新版 Compose 随包默认 `AIEVAL_DISABLE_TEAM_MATCH=1` 仅用于本地单队调试，记录实际开关。比赛环境使用主办方发放的身份与归属规则。 | 能用时间、业务 ID 和请求 ID 对照控制器、仿真器、网关记录。保存运行时的评分 `configId`、版本、哈希和业务保障基准。 |
| 3 · 短跑 215 秒 | 使用 `sce20261031-conf02 / sce01 / script-01`，覆盖第 180 秒链路劣化及 `[180,210)` 对照窗口。共享容量、3% 带宽余量、`test_first`、RX 连续两窗和 20 秒主动换路冷却。每个实例只启用一种控制器入口。 | TX 有发送、RX 实际收包，四类日志属于同一实例。若触发换路，核对「受理 → 生效」及 RX 走势。看到 `2002` 或 `2003` 时检查退避和追踪轨迹，未出现的状态标记为未覆盖。 |
| 4 · 立刻评一次 | 等运行停止、日志收尾后按同一个 `instanceId` 发起 10010 评估。逐项记录计入和排除的样本数、原因码、发布状态，截取任务摘要。 | 获取 `official-task.json`、`official-metrics.json`、`official-score.json` 或明确的错误回执。每个缺项有可定位的实例和原始证据。 |

预留约 60–90 分钟给部署、起停与短跑。先用现有小模型跑通。此前 CPU 测试中该模型约 0.93 秒/次，租 GPU 可以等网关实测确认推理延迟是瓶颈后再决定。

#### 短跑命令

从仓库根目录执行。`SIM_ROOT` 指向实际运行的新版 `simulator/` 数据根，`B03_RUNS` 指向实验输出目录。`B03_UI_URL`、`B03_SIM_URL`、`B03_EVAL_URL` 和 `B03_LLM_URL` 分别填写 10000、10100、10010、10110 的可达地址，网关 URL 带 `/v1`。在本机设置 `B03_OPEN_TOKEN` 和 `B03_LLM_KEY`。命令使用进程内运维智能体。验收提交镜像时改走包内 Compose 的双智能体入口，也保存同样的证据。

```bash
: "${SIM_ROOT:?请设置新版仿真数据根目录}"
: "${B03_RUNS:?请设置实验输出目录}"
: "${B03_UI_URL:?请设置仿真界面地址}"
: "${B03_SIM_URL:?请设置仿真 API 地址}"
: "${B03_EVAL_URL:?请设置 10010 评估地址}"
: "${B03_LLM_URL:?请设置评估网关地址}"
: "${B03_OPEN_TOKEN:?请设置仿真公开令牌}"
: "${B03_LLM_KEY:?请设置评估网关密钥}"
export B03_OPEN_TOKEN
run_dir="$B03_RUNS/smoke-$(date +%Y%m%d-%H%M%S)"

python3 offline/scripts/run_official_experiment.py \
  --ui-url "$B03_UI_URL" --logs "$SIM_ROOT/logs" --out "$run_dir" \
  --suite sce20261031-conf02 --scene sce01 --script script-01 --seconds 215 -- \
  --sim-url "$B03_SIM_URL" --mode llm --llm-base-url "$B03_LLM_URL" \
  --api-key "$B03_LLM_KEY" --model qwen2.5-0.5b-b03-sft-v2 \
  --capacity-mode undirected_shared --priority-policy test_first \
  --bandwidth-headroom 0.03 --enable-rx-trigger \
  --rx-confirmation-windows 2 --rx-reroute-cooldown 20
```

确认日志已收尾，再运行下面的评估命令。基线和候选使用同一个已核对的 `configId`。

```bash
: "${B03_CONFIG_ID:?请填写评估界面核对过的评分配置 ID}"
python3 offline/scripts/evaluate_official_experiment.py \
  --eval-url "$B03_EVAL_URL" --run-dir "$run_dir" --config-id "$B03_CONFIG_ID"
```

### 旧 P1 · 逐一解除缺项，跑满 1800 秒基线

上次共享组参考贡献 **15.629** 来自模型选型 **15 分**与业务保障 **0.629 分**。业务保障原始值 **40.94%**，当时计分基准为 **40%**。新版包配置文件写的是 **10%**，本轮以实际任务加载的配置为准，并保存配置内容。比较时使用同一口径的原始值和样本，分开记录两套配置的加权贡献。

| 上次缺项 | 新版怎么查 | 负责方 |
| --- | --- | --- |
| 归属与行为样本 | 共享组 413 条调用在感知项都被归属规则剔除。查任务选中的队伍、网关采集窗口、`user`／`tokenId` 的映射，以及任务是否收到真实模型调用。行为项此前提示至少需要 3 条有效归属调用，本轮以平台提示为准。 | 队友核对链路，队长确认报名信息与官方配置 |
| 感知、生成、下发 | 抽查一个故障的事件时间、诊断、模型响应、路径下发和确认时间。重点核对实例 T0、时区与微秒单位、原日志倒序、请求关联字段和 `NOT_PATH_SUBMIT` 等排除原因。 | 队友定位代码或采集环节，平台异常汇报给赛题老师 |
| 连通度 | 先检索新版原始拓扑日志里 `L99001` 的端点 `EXT001` 是否有节点定义。若仍出现未知节点，保留最小原始片段、实例 ID 与错误码，复核官方场景与日志导出器。 | 队友复核，队长跟赛题老师确认 |
| 完成与发布 | 保存 `netsim`、`tx`、`rx`、`llm-gateway` 的收尾记录，复核文件落盘稳定、manifest 及 `readiness`。将 Q13 未确认的任务 ID、`blocking_reasons` 和配置版本交给赛题老师，索要同版本的完成与发布口径。 | 队长跟进，队友提供原始凭证 |

**全程先过运行关。** `script-01` 的自然结束为 T0 后 1800 秒。现有短跑工具默认给控制器 1000 轮、单文件 455 MiB 上限。全程采用提交包的部署启动器，或单独补齐长跑驱动再执行。部署启动器在场景退出时会终止控制器，终止信号可能早于最终摘要写盘。先用短跑演练检查退出时能否拿到 `summary.json`。若只有 `online_trace.jsonl`，先落实优雅退出写摘要或从轨迹独立汇总的流程，再开全程基线。旧共享组约 227 秒产出约 1.0 GiB，线性外推约 8 GiB/次，仅做容量预估。用新版短跑实测日志增长重新预算，单次建议先预留至少 15 GiB，加上保留的其他轮次空间。新版评估默认单文件解析上限 2 GiB，也须按实际可读文件核对。若触发 `FILE_TOO_LARGE` 或收尾异常，保存证据并确认官方支持方式。

**P1 交付一套完整基线。** 使用新版智能体镜像启动双智能体，在图形界面启动同一脚本。进入 `running` 后，把 `/sdn-ui/meta` 的 `run` 对象保存为该轮实验目录中的 `instance.json`，同目录保留控制器轨迹和启动记录。确认控制器覆盖从 T0 到脚本自然结束，统计下发、受理、确认、兜底与异常。结束后核对停机收尾和实例目录，将上面命令的 `--run-dir` 指向该轮目录，再保存七项计分明细。只有运行到自然结束且证据完整才作为全程对照。只有平台给出 `publishState.publishable=true` 和非空 `official-score.json` 的 `total_score` 才填写正式总分。若仅回 `partial/reference`，保留参考贡献、可用原始指标与阻塞事项，继续追踪负责方。一次全程预留约 45–60 分钟含部署启动和评估等待。

### 旧 P2 · 用证据选一个提分改动

先固定 P1 基线的提交、镜像、模型、配置和窗口。业务保障权重 **40 分**，优先用 RX 分业务、分区间的时延、丢包、有效带宽找出拉低指标的原因。连通度、行为质量、模型选型各 15 分，感知、生成、下发三个时效项各 5 分，均按实际有效样本追踪。

| 基线现象 | 首轮只动一项 | 对照看什么 |
| --- | --- | --- |
| 高优业务在拥塞链路丢包，TX 发送量持续高于配置 | 只将全局带宽余量从 3% 调到 5%，容量模式与优先级保持一致 | 业务保障原始值、高优 RX 和未接入业务数 |
| 频繁换路时 RX 出现明显中断 | 只调整 RX 冷却时长或确认窗数中的一项 | 每业务换路次数、恢复时间、高优 RX 与生效率 |
| 故障后下发时间主要耗在工单排队或网关 | 只调整工单调度预算，或者单独验证推理加速 | 事件到有效下发的分段耗时、调用量、频控和兜底 |

先挑一个由本轮数据支持的方向，在同一个脚本、同样条件下对比基线和候选。`script-01` 做复现，`script-02` 做 1560 秒新增业务验收，`script-08` 检验断链与链路恢复。资源允许时让每组至少重复两次，验证趋势是否一致。候选需保持已执行非法变更为 0、受理后能核对实际生效、高优业务表现不退化，并在有效评分维度或对应原始指标上改善，才替换基线。每轮留一行记录 `提交 / 模型 / 配置 / 脚本 / instanceId / taskId / 七项状态 / 样本数 / 结论`。

复现 69.092 分的 `script-01` 实例 `20261202-015040` 时，经 LiteLLM 使用 `qwen2.5-0.5b-b03-sft-v2`，评分配置为 `6bbd7ce6-f7f0-4391-877b-0d9c8958d91f`（版本 `20261103`）。以当前代码构建 ResCtl，在部署配置中启用以下设置。

```dotenv
B03_CAPACITY_MODE=directional
B03_PRIORITY_POLICY=test_first
B03_HEADROOM=0.03
B03_RX_TRIGGER=1
B03_RX_REROUTE_COOLDOWN=90
B03_STOP_AFTER_DECISIONS=1
B03_PATH_SUBMIT_TIMEOUT=10
B03_PRIORITIZE_TOPOLOGY_EVENTS=1
B03_POLL_EVENTS_DURING_CONFIRMATION=1
B03_PARALLEL_SERVICE_DETAILS=1
```

### 旧 P3 · 更新证明材料并演练提交

1. 队友按通过验收的版本刷新实验图表、运行记录和 10010 明细。扩展实验用独立目录，保留旧结果的版本和来源。
2. 队长核对报名号 `B03-20261115-0016`、两份 Word 与三件归档的版本。用 `offline/scripts/package_b03.py` 重建与实验一致的归档。证据包使用完整实例；提交前检查两份报告能打开、归档能解包、镜像能加载，并用干净部署复核一次。
3. 答辩演练走一遍「看到故障 → 给出换路工单 → 验证路径生效 → 解释 RX 和 10010」；准备同一轮的截图和离线录像作为演示备份。

### 两人分工与当天交付

| 角色 | 马上开工 | 当天产出 |
| --- | --- | --- |
| Ops 队友 | 按当前任务单复盘事件关联、工单覆盖和拓扑快照缺口。 | 事件关联审计、未派单 TSV 原因、回放结果和单测。 |
| ResCtl 队友 | 按当前任务单复盘候选可行性、DEFER、下发回执和队列时延。 | 候选审计、提交时延分布、重点业务调度时间、回放结果和单测。 |
| 总负责人 | 复核改动和证据，运行真实 0.5B 回归，决定下一轮 11010 或镜像构建。 | 合并记录、全量测试、同场景回归结果和是否启动正式全程复测的结论。 |

当天以「知道每个缺项为何缺、能跑完并定位完整实例」为交付目标。只有充分确认基线可复核，才开启策略改动分支。评分历史见[原始在线对照汇总](offline/reports/b03_official_ab_20261130.json)和[实验报告](offline/docs/experiment_report.md)。

---

## 二、阶段 M4 归档

### ✅ 任务 M4-1：本地轻量化推理服务封装（已完成并推送 `main`）
- **状态**：已完成（纯 CPU `llama-server --jinja` 实测 `locked_8` + `holdout_24` = **32/32 = 100%**，**0 次非法尝试、0 次非法变更**，工具调用总次数 51 次与 `Rule` 基线完全一致；报告见 `offline/reports/m4_1_llama_server_benchmark.json`）。
- **已交付文件**：`offline/scripts/serve_sft_1_5b.sh`、`offline/scripts/eval_http_serving.py`、`offline/reports/m4_1_llama_server_benchmark.json`。
- **后续可选加速**：当前预编译二进制为纯 CPU 推理（约 2.7–4.9s/次调用，0 显存占用）；有 GPU 环境时可换 CUDA 版 `llama-server --ngl 99` 或本地 GPU HTTP 代理，将单次延迟进一步压至 < 500ms。

### ✅ 任务 M4-2：官方仿真环境薄适配层（Online Adapter，代码与 Mock 联调已完成并推送 `main`）
- **状态**：已完成适配层与本地 Mock 官方仿真服务器端到端测试（严格对齐 `仿真软件接口.md`：支持 `/topology`、`/links`、`/services/{id}`、`POST /services/{id}/path`、`/events?sinceTsUs=...`、`POST /simulation/start`、`X-Open-Token`、`X-Agent-Id`、`1005` 频控退避重试附 `X-Retry-Of`、`requestId` 幂等、可选 `rx` 实测触发与 `online_trace.jsonl` 落盘；全库 **39/39 PASS**）。
- **已交付文件**：`offline/b03_offline/online_adapter.py`、`offline/b03_offline/cli.py`（新增 `run-online` 子命令）、`offline/tests/test_m4_online_adapter.py`。
- 新版实机验收和评估的历史记录见本文顶部“当前进度”和 `versions/03-evaluations/`。本节是 M4 阶段归档，不是当前待办。

### ✅ 任务 M4-3：在线容错与超时自动降级兜底（已完成并推送 `main`）
- **状态**：已完成（`OpenAICompatibleLLMBackend` 支持单次超时、整单总耗时上限 `total_timeout_sec` 与瞬时错误重试；新增 `FallbackDecisionBackend` 与 `ResCtlAgent(..., fallback_backend=...)` 自动兜底，仅补齐未决业务并保留已生效决策；`eval-agents` 新增 `--fallback-rule` / `--total-timeout` 开关）。
- **已交付文件**：`offline/b03_offline/agents.py`、`offline/b03_offline/cli.py`、`offline/tests/test_p3_agents.py`（新增 3 项故障注入单测，全库 **35/35 PASS**）。

### ✅ 任务 M4-4：初版参赛文档搭框架（已完成并推送 `main`）
- **状态**：已完成（严格 1:1 对齐 `赛题/` 两份官方 Word 模板章节结构，填入全部实测架构图、150 脚本回放、5 路模型消融对比、HTTP 32 题实测与 39 项单测数据，并为官方 Docker 真机 `rx` 评分、拓扑/评估截图及 `.tar.gz` 附件打包预留标准填报位）。
- **已交付文件**：`offline/docs/design_plan.md`（《智能体设计方案》初版）、`offline/docs/experiment_report.md`（《智能体实验结果分析报告》初版）。

---

## 三、阶段 M5 历史任务与备选优化

### 优化 M5-1：在线 `rx` 实测校准与主动重路由（业务分核心提分项）
- **推荐分支**：`feat/rx-calibration`
- **做什么**：
  - 根据官方仿真真机实测结果，校准离线假设与在线环境的差异：
    1. 带宽安全余量（应对 `servicesim-tx` 默认 ~3% 发送余量）；
    2. 实测双方向真实并发吞吐（定最终采用 `undirected_shared` 还是 `directional`）；
    3. `node_move` 引发的在线真实视距/断链行为；
    4. 增加 **“配置未变但 `rx` 实测连续超限”** 的主动告警与重路由触发器。
- **验收标准**：同一套在线脚本对比 M4 基础版，实测业务达标率与客观分明显提升。

### 优化 M5-2：调度策略防抖与高优保底增强
- **推荐分支**：`feat/scheduler-tuning`
- **做什么**：
  - 优化 `priority_only` vs `test_first` 策略参数，确保高权重测试业务优先拿到低时延/低误码优质路径；
  - 增加换路防抖冷却窗口，避免短时抖动引发频繁切路丢包；
  - 链路恢复后只对“挂起业务”或“明显劣化业务”回切，避免无谓打断健康流。
- **验收标准**：全量 150 脚本压测无死循环、无超容，无效换路次数下降，在线抖动与丢包降低。

### ✅ 优化 M5-3：长时序（0–1800s）全链路压测 + 极限轻量化帕累托前沿 + SFT v2（已完成并推送 `main`）
- **状态**：全部目标 **100% 达成**（修复 `CapacityController` 复合幂等键边界 Bug + 补 120 条顺序竞争/自愈困难样本完成 0.5B SFT v2，全库 **40/40 单测 PASS**）：
  - **`Qwen2.5-0.5B-B03-SFT-v2-Q4_K_M`（仅 380 MB / 0.37 GiB）**：真实 `llama-server --jinja` 纯 CPU 实测 **`32/32 = 100.0%`**（`locked_8` 8/8 + 未见 `holdout_24` 24/24，**0 非法尝试、0 非法变更**，纯 CPU 0.90–1.00s/次）；
  - **`Qwen2.5-0.5B-B03-SFT-v2-Q8_0`（507 MB / 0.49 GiB）**：**`32/32 = 100.0%`**（**0 非法尝试**，纯 CPU 亚秒级 **0.84–0.96s/次**）；
  - **`Qwen2.5-1.5B-B03-SFT-Q3_K_M`（786 MB / 0.77 GiB）**：**`32/32 = 100.0%`**（**0 非法尝试**）；
  - **`Qwen2.5-1.5B-B03-SFT-Q4_K_M`（941 MB / 0.92 GiB）**：**`32/32 = 100.0%`**（**0 非法尝试**）；
  - **1800s 长时序压测（4 套 20–220 节点全时序脚本，含未见 `holdout`）**：`1.5B-SFT-Q4_K_M` 与 `0.5B-SFT` 均实现 **4/4 脚本终态 91/91 活跃业务 100% 追平 `Rule` 最优基线、0 超容、0 非法尝试、0 非法变更**！
- **已交付文件**：`offline/b03_offline/capacity.py`、`offline/tests/test_p2_capacity.py`、`offline/scripts/build_sft_v2_dataset.py`、`offline/scripts/eval_m5_pareto.py`、`offline/scripts/eval_long_horizon_llm.py`、`offline/reports/m5_3_*.json`、`offline/docs/experiment_report.md`。

### ✅ 优化 M5-4：Web 演示沙盘接入真实 380 MB `0.5B-SFT-v2` 冠军模型（已完成并推送 `main`）
- **状态**：已完成并在 `8765` 沙盘联调通过（全库 **43/43 单测 PASS**，含离线优雅降级、Mock 对决、在线 `/v1/models` 探测与实时 380 MB 真机烟雾验收）：
  - **后端新增 API**（纯 Python 标准库）：`GET /api/llm/status`（轻量探测本地 OpenAI 兼容服务并下发 32 道锁定/未见留出题目）、`GET /api/reports/pareto`（直读 `offline/reports/` 中经过独立验证的 Pareto 前沿与 1800s 长时序数据）、`POST /api/llm/run-case`（同题实时对决 `Rule vs 真实 LLM / Mock LLM`，支持 M4-3 降级开关与拓扑快照返回）；`serve` 子命令新增 `--llm-base-url` / `--llm-model` / `--llm-api-key`。
  - **前端答辩面板**（延续 `awesome-design-md` Linear Dark / Vercel Light 双主题）：新增「🤖 380MB 实机对决」模式，支持 32 道真题（8 核心 + 24 未见大拓扑）一键同题实机对决、双栏耗时/Token/非法尝试/非法变更对照、实时路径拓扑高亮预览、OpsAgent A2A 工单与 ResCtlAgent 逐步工具调用回执时间线、独立 5 项核验清单，以及 Pareto 轻量化前沿对比条形图 + 1800s 长时序追平规则对照表；推理服务离线时自动提示并可一键切入 `Rule vs Mock` 演练或开启规则兜底。
  - **真机实测烟雾验收**（`8765` → `18080` 真实 380 MB `qwen2.5-0.5b-b03-sft-v2`，纯 CPU 零显存、零兜底）：`case-01`（劣化换路）、`case-06`（10M 抢带宽 + 过期候选拒收）、`holdout-01`（220 节点未见大拓扑）全部 **PASS**，**0 非法尝试、0 非法修改**。
- **已交付文件**：`offline/b03_offline/web_server.py`、`offline/b03_offline/cli.py`、`offline/web/index.html`、`offline/scripts/serve_sft_0_5b_v2.sh`、`offline/tests/test_web_server.py`。

---

## 四、团队 Git 分支协作手册（直接照着敲命令）

> 当前 P0 工作基线已合并到 `main`（`73a4d26`）。队友从最新 `origin/main` 开任务分支，并将 PR 目标设为 `main`。

### 1. 队友第一次拉代码并建自己的分支

```bash
git clone https://github.com/zhupeng12345/DXmatch.git
cd DXmatch
git checkout main
git pull --ff-only origin main
git checkout -b feat/ops-event-audit
```

### 2. 开发过程中：如何把队长 `main` 的最新改动同步到自己分支？

队长更新了 `main` 后，队友先提交或暂存自己当前改动，再执行：

```bash
# 1) 把远端最新 main 拉下来
git fetch origin main

# 2) 把最新 main 合并到自己当前分支
git merge origin/main

# 3) 如果有冲突，解决冲突后跑一遍单测确认没破坏任何功能
cd offline && python3 -m unittest discover -s tests -v && cd ..
```

### 3. 功能做完：推送分支并发起合并

```bash
# 提交前务必先跑单元测试！
cd offline && python3 -m unittest discover -s tests -v && cd ..

# 检查 git status，确认没有把 data/、runs/、大权重误加进去
git status

git add offline/...
git commit -m "feat: add online simulator adapter for M4-2"
git push -u origin feat/online-adapter
```

推上去后，在 GitHub 网页点 **Pull Request（任务分支 → `main`）**，队长复核单测和回放结果后合并。

### 4. 队长合并队友分支到 `main` 的快捷命令（或直接在 GitHub 点 Merge PR）

```bash
git checkout main
git pull --ff-only origin main
git merge --no-ff origin/feat/ops-event-audit
cd offline && python3 -m unittest discover -s tests -v && cd ..
git push origin main
```

---

## 五、防踩坑铁律（全员必看）

1. **绝不修改 `data/` 与 `赛题/` 目录里的任何官方文件**，所有开发只放在 `offline/`（文档可放在 `README.md` / `TASKS.md` / `offline/docs/`）。
2. **绝不提交大文件**（数据集、`.gguf`、`.safetensors`、`offline/runs/`），提交前一定看一眼 `git status`。
3. **小步提交、先跑单测**：每个 PR 只做一件明确的事，合并进 `main` 前必须通过 `python3 -m unittest discover -s tests -v`。
4. **严格区分两种指标**：离线配置复算结果写明「离线仿真复算」，只有官方 Docker 仿真器跑出来的才叫「在线实测 `rx` / 官方评分」。
