# B03 三位队友协作交接（2026-12-08）

本文是三位队友开始下一轮开发的当前入口。请从 GitHub 克隆后先读本文件，再按各自分工工作。项目背景和早期 TSV0001 示例仍可参考根目录的 `Antigravity项目理解与起步任务交接.md`，但该文件是早期本地材料，未纳入 Git，且其中“当前阶段”和 P0 起步任务已经过时。

## 当前项目状态

- 比赛项目：B03《资源受限环境下通信网络资源管控》，队伍 B03-20261115-0016。
- GitHub `main` 当前基线：`c07423e`。该提交包含已验证 P0 算法代码和队友离线工具包。P0 算法实现提交为 `c7383c9`，其 2026-12-04 本地完整 `11010` 结果为 `76.773744/100`，参考分，不是正式比赛成绩。
- `main` 最近的完整官方 VM921 评测记录来自 2026-12-04，客观参考分 `53.375113/85`。结果与本地评分配置、分母不同，不可直接作 A/B。
- 队长本地曾评测一个未推送的 Ops 候选 `d034111`，2026-12-07 本地完整 `11010` 得分 `72.861438/100`，低于 P0 基线。候选源码和详细本地日志不在 GitHub `main`，新队友无法从远端检出；请以 `origin/main` 为工作基线，不要把这个本地分数误认为远端代码或官方成绩。
- 当前目标是三条独立功能分支分别改进 Ops、ResCtl 和在线适配层。没有一个新候选通过本地验证前，不合并 `main`。官方 VM 由队长按比赛要求操作。

详细基线、模型身份、评测记录和版本规则见：

1. `versions/README.md`
2. `versions/REPEATABLE_EVALUATION_WORKFLOW.md`
3. `versions/03-evaluations/2026-12-04-local-11010-conf01-sce05-script01/README.md`
4. `versions/03-evaluations/2026-12-04-vm921-conf01-sce05-script01/README.md`
5. `offline/docs/TEAMMATE_P0_OPTIMIZATION_BRIEF_20261204.md`
6. `offline/reports/p0_sce05_20261204/README.md`

注意 P0 简报写于 12 月 4 日，反映当时官方案例。队长本地的 12 月 7 日候选只作背景参考；它不在 GitHub 当前基线中，不能把它与 `main` 的代码身份混为一谈，也不能把本地结果说成官方成绩。

## 访问项目与创建分支

各位使用自己的 GitHub 账号和 SSH 私钥访问仓库。请队长先把各位 GitHub 账号加入仓库协作者；每人把自己的 SSH 公钥添加到自己的 GitHub 账号。不要互相发送私钥、密码、Token 或 `.env`。

```bash
ssh -T git@github.com
git clone git@github.com:zhupeng12345/DXmatch.git
cd DXmatch
git fetch origin
git switch docs/three-agent-handoff-20261208
# 阅读 offline/docs/B03_THREE_TEAMMATE_HANDOFF_20261208.md
git switch -c feat/ops-你的名字-20261208 origin/main
```

按分工将分支名中的 `ops` 换成 `resctl` 或 `online-adapter`。每人使用自己的功能分支和工作区，不在同一分支上同时改代码，不直接提交 `main`。

官方线上服务器账号按赛方要求仅限队长使用。队友不需要、也不应共用队长 SSH 账号。队友交付代码、测试和复盘，由队长审核并决定是否部署官方环境。

## 三人分工

### 队友 A：Ops 运维智能体

**目标**：明确发生了什么、哪些业务受影响、为什么进入或不进入工单。不要以增加工单数为目标。

**负责范围**：

- `offline/b03_offline/agents.py` 中 Ops 专属诊断逻辑
- `offline/b03_offline/teammate_ops.py`
- `offline/b03_offline/ops_evidence.py`
- `offline/scripts/replay_ops_badcases.py`
- `offline/tests/test_teammate_ops.py`、`offline/tests/test_ops_badcases.py` 中 Ops 用例

**主要任务**：

- 对计分事件逐一给出受影响业务、事件是否进入工单、是否关联正式提交及证据理由。
- 对 25 条初始 TSV 都给出明确处置或不处置状态和理由，区分健康保持、端点离线、物理无路、队列等待和事件漏关联。
- 工单信息应保留稳定的 eventId、serviceId、workOrderId、状态版本和排除原因。
- 检查已成功换路但接收质量未改善的情况，不能把“提交成功”当作“业务恢复”。

**验收**：使用仓库中的真实小型回放证据和确定性夹具；逐事件、逐业务输出可读 JSON 或表格；新增回归测试；全量单测通过。不要改路径成本、候选生成和提交语义。

### 队友 B：ResCtl 资源控制智能体

**目标**：对给定工单和拓扑判断路径是否可行、选什么路径、何时提交、怎样确认。不能放宽 QoS 或容量硬约束。

**负责范围**：

- `offline/b03_offline/capacity.py`
- `offline/b03_offline/path_search.py`
- `offline/b03_offline/agents.py` 中 ResCtl 提示、工具调用和硬校验部分
- `offline/tests/test_p2_capacity.py`、`offline/tests/test_p3_agents.py` 中 ResCtl 用例

**主要任务**：

- 分开记录 `NO_PATH`、`SEARCH_LIMITED`、QoS 不满足、容量不足和端点离线。
- 为 TSV0014、TSV0016、TSV0019、TSV0026 建立可复现用例，核实候选拒绝原因、业务结束后的提交拦截和重试条件。
- 降低可行活跃业务的等待，避免无路业务在相同状态下反复占用队列。
- 记录路径 POST、平台受理、生效和确认的不同时间；接受但未确认的路径要有明确状态。

**验收**：25 条 TSV 和动态业务回放均有 KEEP/APPLY/DEFER 及原因；不能误报不可行为成功；零非法路径、重复 requestId 和平台拒单回归；全量单测通过。不要改 Ops 受影响业务集合。

### 队友 C：在线适配、API 可靠性与可观测性

**目标**：让事件、拓扑、业务快照、路径提交和确认的采集可追踪，限流或延迟时仍能准确记录，不改变 Ops 归因和 ResCtl 算路政策。

**负责范围**：

- `offline/b03_offline/online_adapter.py`
- `offline/b03_offline/remote_ops.py` 的在线请求与响应契约部分
- `offline/deploy/run_agent.py` 的启动、健康和运行参数透传部分
- `offline/tests/test_m4_online_adapter.py`、`offline/tests/test_deploy_run_agent.py`

**主要任务**：

- 审计事件轮询、业务快照刷新、限流退避、API 重试、提交超时和 RX 确认等待。
- 保证一次慢请求不会让事件或确认状态无记录地丢失；日志可把事件、工单、业务和 requestId 串起来。
- 提供可注入时钟/假客户端的标准库测试，复现 rate limit、短暂 5xx、重复事件、请求超时和等待确认等场景。
- 评估 2026-12-07 完整候选运行中的 215 次 API 重试、37 次限流及 11 次模型 fallback，但需注意这些数字来自候选 `d034111`，不代表 `main` 基线。

**验收**：明确重试次数和等待上限；重试不重复产生副作用；每个事件和提交最终有成功、失败、过期或超时状态；全量单测通过。不要改业务影响判断和路径排序策略。

## 文件边界与协作

- `online_adapter.py` 归队友 C。队友 A、B 若认为需要改它，先在各自分支写明所需字段/API 契约和理由，交给 C 评估；避免三人同时覆盖共享文件。
- `agents.py` 由 A、B 按 Ops/ResCtl 函数边界分别修改。发生同文件冲突时，由队长合并具体代码块，不整文件覆盖。
- 三人不要互相 cherry-pick 未审查提交。队长负责把通过验收的独立分支合到隔离集成分支，统一全量回归后再决定是否合入 `main`。
- 不能访问 `/ExtHDD/...` 的队友应使用仓库中的 `offline/reports/p0_sce05_20261204/`、`offline/teammate-kit/ops/` 和测试夹具。不得把队长机器私有日志路径当成必需输入，也不要补造原始数据。

## 每人提交的交付

1. 一个个人功能分支和一个或多个清晰 commit。
2. 改动文件、问题假设、改前/改后证据、已知限制。
3. 新增回归用例和完整测试命令/输出摘要。
4. 不依赖官方 Ubuntu 镜像的复现命令。
5. 说明没有运行的项目，不得把离线回放说成在线评分。

全量单测命令：

```bash
cd offline
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost python3 -m unittest discover -s tests -q
```

队友可将已审阅的分支推送到自己的远端功能分支供队长拉取。推送命令为：

```bash
git push -u origin HEAD
```

不要将 `.env`、令牌、密码、API Key、模型权重、镜像 tar、原始完整评测日志提交到 Git。

## 代码和评测版本怎么归档

### 代码候选

通过代码审阅并准备评测的代码版本，在 `versions/01-code/` 建说明卡，格式为：

```text
B03-vYYYY.MM.DD-ops-简短改动名
B03-vYYYY.MM.DD-resctl-简短改动名
B03-vYYYY.MM.DD-online-adapter-简短改动名
```

代码卡记录分支、基线 commit、被测 commit、改动摘要和测试，不复制源码。尚未评分的版本明确写“未评测”。

### 本地离线回放或本地完整 `11010` 评测

每次独立运行记录放 `versions/03-evaluations/`，使用新的目录，不覆盖旧记录：

```text
YYYY-MM-DD-local-replay-<case>-<commit>
YYYY-MM-DD-local-11010-<suite>-<scene>-<script>-<commit>
```

例如：

```text
2026-12-08-local-replay-p0-sce05-a1b2c3d
2026-12-08-local-11010-conf01-sce05-script01-a1b2c3d
```

### 官方线上评测

官方实际部署并产生评分任务后，也放 `versions/03-evaluations/`，目录名与本地评测区分：

```text
YYYY-MM-DD-vm921-official-<suite>-<scene>-<script>-<commit>
```

例如：

```text
2026-12-08-vm921-official-conf01-sce05-script01-a1b2c3d
```

官方目录要登记部署的镜像 tag/digest、模型 SHA-256、服务器窗口、仿真实例 ID、官方评分任务 ID、实际返回分数和官方检查状态。还没有官方 task/score 时只记录“部署验证”或“未评分”，不要填预测分或把本地分标成官方分。

### 大文件和凭据

`versions/03-evaluations/` 只放轻量 README/JSON 摘要。模型、镜像、完整 trace 和大日志放 `/ExtHDD/Data/Data/models_shared/.tmp_b03/` 下的独立运行目录；README 记录路径、文件大小和 SHA-256。任何目录都不能包含密码、Token、LiteLLM Key 或已填密钥的 `.env`。

## 可直接发给三位队友的启动提示

### 发给 Ops 队友

> 你负责 B03 运维智能体。先读 `offline/docs/B03_THREE_TEAMMATE_HANDOFF_20261208.md` 和 `offline/docs/TEAMMATE_P0_OPTIMIZATION_BRIEF_20261204.md` 的 Ops 部分，再读 `versions/03-evaluations/` 中 12 月 4 日和 12 月 7 日评测摘要。请从 `origin/main` 建个人分支，只改 Ops 诊断、工单、证据回放及对应测试。目标是对计分事件和 25 条初始 TSV 给出可审计处置原因，区分健康保持、漏关联、端点离线、无可行路和队列等待。不要改算路/容量政策或 `online_adapter.py`。完成后交代码 diff、回归用例、命令和真实 stdout 摘要，不要声称做了官方评分。

### 发给 ResCtl 队友

> 你负责 B03 资源控制智能体。先读 `offline/docs/B03_THREE_TEAMMATE_HANDOFF_20261208.md` 和 `offline/docs/TEAMMATE_P0_OPTIMIZATION_BRIEF_20261204.md` 的 ResCtl 部分，再读 12 月 4 日和 12 月 7 日评测摘要。请从 `origin/main` 建个人分支，只改容量/路径搜索、ResCtl 决策与硬校验及对应测试。重点核查 TSV0014/0016/0019/0026，区分物理无路、QoS、容量、搜索预算和端点离线，改进活跃可行业务排队与确认状态。不得放宽硬约束，不要改 Ops 目标集合或 `online_adapter.py`。完成后交离线回放表、代码 diff、回归结果和测试 stdout。

### 发给在线适配队友

> 你负责 B03 在线适配与 API 可靠性。先读 `offline/docs/B03_THREE_TEAMMATE_HANDOFF_20261208.md`、`versions/REPEATABLE_EVALUATION_WORKFLOW.md` 和相关评测摘要。请从 `origin/main` 建个人分支，负责 `online_adapter.py`、`remote_ops.py` 在线契约和 `run_agent.py` 参数透传及对应测试。重点复现慢请求、事件/快照采集、rate limit、重试、重复副作用和路径确认超时，给每个事件/提交留下确定状态。不要重写 Ops 归因或 ResCtl 算路策略。完成后交状态时序、回归用例和全量单测输出，不要登录队长官方服务器。
