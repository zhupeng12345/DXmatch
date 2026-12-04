# B03 P0 队友优化任务单（2026-12-04）

本文给两位负责人的可执行任务。两位队友没有本地 Ubuntu 官方仿真栈，因此交付标准是确定性离线回归、真实轨迹复盘和代码评审。不要以“已跑官方评分”作为前置条件，也不要改评分数据或伪造官方结果。

用人话说：你们不需要自己跑官方 Docker。负责人已经用完整的 `conf01/sce05/script-01` 跑过 1800 秒，并把轨迹和评测明细放进本仓库。Ops 方向查“哪些事件应该让哪些业务进工单、为什么评分没有把动作和事件连起来”；ResCtl 方向查“哪些业务实际有路、为什么排队或下发慢”。分别按下面的交付表做离线复盘并给出代码/测试改动。

版本、权重、线上官方评测和本地复测分开登记在仓库根目录 [`versions/`](../../versions/README.md)。当前代码基线是 `main` 上的 P0 commit `c7383c9`，当前本地实测模型为 SFT-v2 Q4_K_M。VM921 官方运行没有模型文件检测数据，不要把本地模型分挪到官方结果里。

## 一、共同基线

- 复测场景：sce20261031-conf01 / sce05 / script-01，160 节点、300 条链路、250 条初始 BGV、25 条初始 TSV。
- 实例：20261204-114928，完整控制窗口 1800.606 秒。
- 本地 11010 评测任务：789b77b2-aa4f-4c53-a35c-18deb95120a2。结果是 76.773744/100 objective reference，不是可发布正式成绩。它与旧 conf02/sce01 的 78.221497 来自不同规模场景，不能当成代码改动前后的 A/B。
- 本轮七项贡献：sense 5/5、generate 2.417/5、issue 4.009/5、connectivity 14.652/15、service 20.695/40、behavior 15/15、model 15/15。
- 可直接随代码交付的小型复盘证据包：offline/reports/p0_sce05_20261204/。队友拿到仓库副本即可离线复盘，不依赖负责人机器上的 /ExtHDD。
- 负责人保留的完整官方评估和原始日志：/ExtHDD/Data/Data/models_shared/.tmp_b03/b03-p0-sce05-20261204/full-1800/ 与 /ExtHDD/Data/Data/models_shared/.tmp_b03/b03-rx-trigger-ab-20261201-144227/logs/sce20261031-conf01/sce05/script-01/20261204-114928/。
- 本轮 trace 有 102 张工单、21 条不同 TSV，平均 prompt 1546.52、最大 2320，模型平均工单时延 2.45 秒，0 fallback、0 非法变更。31 次路径提交中 29 次确认，另有一次已受理但结束前仍 pending，一次动态 TSV0026 因业务已不存在而返回 1003。

## 二、负责人 A：运维智能体（Ops）

### 责任边界

负责“发生了什么，哪些业务因此受影响，为什么”。主要改动范围如下：

- offline/b03_offline/agents.py 中 OpsAgent.diagnose
- offline/b03_offline/teammate_ops.py
- 与 Ops 事件相关的 online_adapter.py 逻辑仅在独立分支修改，并在交付时说明对共享部分的接口影响

不要改变 ResCtl 的候选生成、算路成本函数和 apply_path 语义。每张工单要能追溯到事件、受影响业务及影响理由。

### 本轮证据

- Sense 已经 10/10 个计分事件 observed，均值 156.0187 毫秒，EVT011 为 0.409 毫秒。Ops 不需要再把“轮询更快”当主目标。
- Generate 只有 1/10 个事件得到正式关联提交，唯一关联是 EVT010 → TSV0015，时长 33412.565 毫秒。EVT011 虽及时观测，但没有关联的正式路径提交。
- 初始 25 条 TSV 中，20 条进入工单。TSV0012、TSV0013、TSV0018、TSV0022、TSV0023 全场没有进入工单。
- 评测输入的 connectivity 明细显示缺 173 秒 topology 快照；本轮控制器还记录 45 次 rate-limit 命中和 272 次 API 重试。它们相关但因果尚未证实，需要通过离线快照/事件重放分开定位。

### 优化目标

1. 对 10 个事件做逐事件关联审计。写清 scorer 将事件判为可关联的规则，以及事件前路径、事件对象和目标业务之间的依据。
2. 对 EVT002、EVT003、EVT004、EVT005、EVT007、EVT008、EVT009、EVT010、EVT011 逐项产生离线报告，标出受影响 TSV、事件是否进入工单、工单为什么有或没有提交候选。
3. 检查五条从未进入工单的初始 TSV。区分“当前路径健康、端点离线、无可行路径、被队列压住、事件关联漏判”，不要为单纯增加工单数而创建无效工作。
4. 拓扑采样缺失 173 秒要单独做 API 请求频率与快照写入实验，报告采样时间轴中的缺口。已达到的 sense 结果必须保持。

### 离线验收

- 使用真实 online_trace.jsonl、官方场景数据与官方评测 generate/sense 明细建立只读回放输入。未知字段要明确标记，禁止补造事实。
- 新测试覆盖事件与链路、节点、业务的匹配，事件顺序、重复事件、同一事件多个业务、事件无可行动业务、业务结束与场景结束。
- 对每个事件输出表格或 JSON，至少包含 eventId、eventType、observationStatus、affectedServiceIds、selectedWorkOrderServiceIds、submissionRelated、reason。
- 10/10 个计分事件都有明确分类与证据。属于当前路径受影响且业务在线的事件必须进入 Ops 目标集合；不应行动的事件须给出稳定、可复现的排除原因。初始 25 TSV 均须列出被派单或未派单原因。
- 对快照/事件输入重放，所有采样空洞都必须在结果中量化。离线模拟中不得因 LLM 或业务详情读取耗时丢事件。
- 回归运行：cd /home/pz/DXmatch/offline && NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost python3 -m unittest discover -s tests -q

### 交付物

代码 diff、单测、事件关联审计结果、未覆盖 TSV 的逐项原因、拓扑快照缺失分析。目标指标是提高评测可关联事件覆盖，不是单看感知均值。

## 三、负责人 B：资源控制智能体（ResCtl）

### 责任边界

负责“给定工单和拓扑快照，是否可行、选什么路、何时下发、怎样确认”。主要改动范围如下：

- offline/b03_offline/capacity.py
- offline/b03_offline/agents.py 中 SYSTEM_PROMPT、模型消息压缩、ResCtl 工具调用与硬校验逻辑
- offline/b03_offline/path_search.py

Ops 的影响对象及事件关联规则由负责人 A 决定。ResCtl 不得通过改 Ops 工单来隐藏难业务。保护现有硬约束：路径合法、QoS、容量、候选版本和幂等请求。

### 本轮证据

- Generate 为 2.417/5，均值 33.413 秒。下发 Issue 为 4.009/5，均值 6.747 秒。
- 真实 0.5B 每工单 prompt 均值 1546.52、最大 2320，未发生 context overflow；behavior 15/15、fallback 0。单纯继续砍 prompt 不是优先方向。
- TSV0016 九次 DEFER，当前路径有 JITTER_EXCEEDED 和容量超载；TSV0019 九次 DEFER，主要为 BER_EXCEEDED 与容量超载。先区分物理不可行与搜索/账本漏判。
- TSV0014 九次 DEFER 且多次 endpoint_offline。不能把端点离线期间的强行换路设为目标。
- 八条指定重点 TSV 均至少有一次确认路径，但首次换路在 T0 后约 201 至 365 秒。目标是缩短可行且活跃业务的排队时间。
- 有一条平台拒单 TSV0026/code 1003，原因是动态业务在实际下发时已不存在；有一条 accepted 路径在窗口尾部仍 pending。

### 优化目标

1. 做候选审计：为每个持续 DEFER 业务输出搜索状态、限制项、候选拒绝原因、拓扑可达性和端点状态。NO_PATH、SEARCH_LIMITED、QoS 不满足、容量不足、端点离线不能合并成一个原因。
2. 做可行队列公平性：活跃、可行、已受影响的高优先级 TSV 获得快速处置；单一无路业务不能长期重复占用一次一工单的队列。每次 DEFER 必须说明下一次重试条件。
3. 做动态业务时序保护：提交前复核目标仍在当前 service snapshot；遇平台 1003 要从 pending 集合清除，不能重复选同一不存在业务。
4. 做提交时延账本：区分 LLM 决策耗时、路径 POST、平台受理到生效、确认 pending。重点复现 31 次提交中的 3 条 ISSUE_SUBMIT_TIME_MISMATCH 和窗口尾部 pending。
5. 评估 SEARCH_LIMITED 减压、宽带接入保护、8% headroom 与现有 fallback policy 的交互。不要放宽硬 QoS 或把不可行候选标记为成功。

### 离线验收

- 对所有 25 个初始 TSV 和动态 TSV0026 重放真实场景。记录每条业务每个事件窗口的 KEEP/APPLY/DEFER、搜索状态、候选、拒绝原因、队列等待时间。
- 为 TSV0016、TSV0019、TSV0014、TSV0026 分别加入确定性回归测试，包括拓扑断开、超 QoS、capacity overload、SEARCH_LIMITED、endpoint offline、业务结束后提交。
- 报告“可行且活跃业务”的首次提交和确认时延分位数；离线/物理不可行样本单独列出，不与算法漏调度混算。
- 保持 prompt 最大值不超过 4096，不出现 0.5B context overflow，不增加非法 mutation、重复 requestId 或平台拒单。
- 对每条可行且活跃的受影响 TSV，离线 replay 必须最终得到 APPLY_PATH/KEEP 或有明确下一次重试条件的 DEFER；同一状态下不得重复无效 DEFER。对确认下发统计 P50/P90/P95，并将重点八条的 P90 目标设为 T0 后 120 秒以内，若离线事件时间表在两分钟内不存在可行窗口，则逐条列证据和可达到的最早时刻。
- 对结束中的动态业务，下发前本地状态复核应拦下已消失的 TSV0026，不发出平台 1003。待确认提交必须有超时、后续确认或窗口结束分类测试。
- 回归运行同一条全量 unittest 命令，另给出无需容器的 25 TSV replay 命令和结果文件。

### 交付物

候选审计表、业务队列时延分位数、4 类重点 badcase 的回归单测、代码 diff。不得声称拿到了官方评分，除非由总负责人后来实际部署复评。

## 四、协作方式与交接格式

1. 两位队友分别在自己的分支或 worktree 工作。online_adapter.py 是共享边界，修改前先写清函数和数据契约，避免把未确认改动直接覆盖到同一文件。
2. 提交前附上基线 commit、改动文件、测试命令和完整 stdout 摘要。
3. 每人交一份改前/改后离线明细。总负责人负责合并、用同一 25 TSV 离线回归、再决定是否启动 11010 的 1800 秒复测。
4. 不要求队友安装或部署 Ubuntu 官方评测包。核心 offline/b03_offline 维持 Python 标准库；回归数据与报告留在本地测试输出，不将比赛原始日志、token 或评测私有数据提交到 Git。

## 五、可直接转发的任务提示词

**给 Ops 负责人**

> 请负责 B03 P0 运维智能体离线优化。先阅读 offline/docs/TEAMMATE_P0_OPTIMIZATION_BRIEF_20261204.md 的“负责人 A”部分，并查看 offline/reports/p0_sce05_20261204/ 中的 evaluation-summary.json、metric-details/sense.json、metric-details/generate.json、online_trace.jsonl 和场景事件日志。你没有本地 Ubuntu 官方仿真包，请只做标准库单测和真实轨迹离线重放，不要声称做了官方评分。目标是查明 9/10 个事件没有关联正式提交的原因、5 条初始 TSV 未进入工单的原因，以及 173 秒 topology 快照缺失是否与轮询/限流有关。交付代码 diff、逐事件关联表、未覆盖业务原因和测试结果。

**给 ResCtl 负责人**

> 请负责 B03 P0 资源控制智能体离线优化。先阅读 offline/docs/TEAMMATE_P0_OPTIMIZATION_BRIEF_20261204.md 的“负责人 B”部分，并查看 offline/reports/p0_sce05_20261204/ 中的 evaluation-summary.json、metric-details/issue.json、service-evidence-summary.json、online_trace.jsonl 和 path_event_stat.log。你没有本地 Ubuntu 官方仿真包，请用场景数据和确定性回放分析 TSV0016/0019/0014/0026，分开判定不可行、离线、搜索耗尽和队列饥饿。目标是减少可行活跃业务等待、处理路径确认尾部和动态业务消失，不得弱化 QoS/容量硬约束。交付候选审计表、队列时延统计、回归单测和测试结果，不要声称做了官方评分。
