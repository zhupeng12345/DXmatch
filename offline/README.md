# B03 离线通信网络资源管控（P0 + P1 + P2）

## 当前版本状态（2026-12-04）

- 最新代码与队友离线复盘包已推送至 `docs/update-ops-status`，提交 `c7383c9`。本分支包含 P0-1 至 P0-5 改造、对应回归测试，以及 `offline/reports/p0_sce05_20261204/` 的可共享评测证据。
- 全量单测 `81/81` 通过。`sce20261031-conf01/sce05/script-01` 完整 1800 秒运行后，在本地隔离评测端 `11010` 得到客观参考分 `76.773744/100`，任务为 `reference` 且 `publishable=false`，不能当作正式比赛成绩。
- 本轮关键结果：10/10 个计分事件被感知，sense `5/5`；八条重点业务都至少确认一次换路；平均工单 prompt `1546.52` tokens，最大 `2320`，无规则兜底、无非法变更。仍待优化事件到正式路径提交的关联、173 秒拓扑快照缺口、提交拒绝/耗时和高优业务首次调度时延。
- 队友任务与证据入口见 [P0 队友优化任务单](docs/TEAMMATE_P0_OPTIMIZATION_BRIEF_20261204.md) 和 [P0 复盘证据包](reports/p0_sce05_20261204/README.md)。本地完整原始日志位于外置实验盘，不随仓库提交。

本目录仅使用 Python 标准库实现 B03 离线开发框架：
- **P0**：单业务 `TSV0001` 第 180 秒 `L00003` 参数劣化最小闭环（文件校验、多重图、QoS 复算、独立拓扑搜索、自动验收）。
- **P1**：通用动态事件时间轴回放引擎，支持完整脚本按 `(time, 原数组序号)` 顺序回放（同秒事件先全部应用后再统一决策），覆盖 `link_param_change`、`link_state (down/up)`、`node_offline/node_online`、`service_adjust (op=add)`、`node_move`（更新坐标并单独标注移动后区间边界）与 `stop` 事件。
- **P2**：多业务共享链路带宽预留账本与优先级竞争控制（[capacity.py](b03_offline/capacity.py)），支持背景业务与测试业务共同记账、换路原子切换（共用链路只记一次）、链路降容超载按优先级驱逐重建、双容量口径（`undirected_shared` / `directional`）与双优先级策略（`priority_only` / `test_first`）对照，以及带 `stateVersion` 与 `requestId` 幂等的 `CapacityController`（为 P3 LLM 工具接入做准备）。

## 复现命令

全部命令在 `offline/` 目录下直接运行（无需 Docker、无需第三方依赖）：

```bash
cd /home/pz/DXmatch/offline

# 1) P0：运行 TSV0001 第 180 秒劣化单业务闭环
python3 -m b03_offline run-case --case tsv0001-link-degrade

# 2) P1：单流时间轴回放单个完整脚本
python3 -m b03_offline replay-script \
  --scenario data/data/scenarios/sce20261010-conf02/sce01 \
  --script scripts/script-08.json \
  --categories test

# 3) P2：多业务共享链路容量回放（全量 30 背景 + 10 测试业务，保守双向共扣口径）
python3 -m b03_offline replay-script \
  --scenario data/data/scenarios/sce20261010-conf02/sce01 \
  --script scripts/script-01.json \
  --categories all \
  --enable-capacity \
  --capacity-mode undirected_shared \
  --priority-policy priority_only \
  --summary-only

# 4) P2：对照实验（双出口分向计账 + 测试业务优先策略）
python3 -m b03_offline replay-script \
  --scenario data/data/scenarios/sce20261010-conf02/sce01 \
  --script scripts/script-01.json \
  --categories all \
  --enable-capacity \
  --capacity-mode directional \
  --priority-policy test_first \
  --summary-only

# 5) P2：批量跑完 conf02 套件全部 50 条脚本（全业务共享容量验证）
python3 -m b03_offline replay-all \
  --suites sce20261010-conf02 \
  --categories all \
  --enable-capacity \
  --capacity-mode directional \
  --priority-policy test_first

# 6) P3：双智能体与量化小模型同题评测（生成 trace.jsonl 与 summary.csv）
# 先用纯规则 vs 本地模拟 LLM 验证闭环：
python3 -m b03_offline eval-agents --mode rule-vs-mock --out-dir offline/runs/p3_mock

# 接入本机或内网部署的小参数 Qwen 模型（Ollama / vLLM / 官方 eval-litellm 均兼容）：
python3 -m b03_offline eval-agents \
  --mode rule-vs-llm \
  --base-url http://127.0.0.1:11434/v1 \
  --model qwen2.5:3b \
  --api-key "" \
  --out-dir offline/runs/p3_qwen

# 7) 启动可视化推演沙盘网页（awesome-design-md Linear Dark / Vercel Light 双主题）
python3 -m b03_offline serve --host 127.0.0.1 --port 8765
# 浏览器打开 http://127.0.0.1:8765

# 8) 运行全部自动单元测试（P0 + P1 + P2 + P3 + Web）
python3 -m unittest discover -s tests -v
```

## 在线仿真接口

`run-online` 兼容 2026 年 11 月 27 日的接口更新。收到 `2001` 或 `2002` 时等待场景就绪并重新读取快照。提交路径后查询实际链路顺序，收到 `2003` 时退避复查。在线摘要中的 `acceptedSubmissions` 表示受理次数，`confirmedSubmissions` 表示已确认生效次数。运行轨迹保留等待状态和最终确认结果。

在线控制只为测试业务下发换路，背景业务照常计入带宽占用。候选会排除当前路径。P0 版本已完成 `sce05/script-01` 的 1800 秒本地仿真与 `11010` 隔离参考评测。下一阶段按队友任务单分析事件关联、拓扑采样缺口、提交时延和重点业务调度时间，再决定是否构建线上镜像。

部署容器在同一场景内遇到控制进程异常退出时最多重启三次，每次的轨迹和摘要保存在该场景的独立 `restart-*` 子目录中。

## 目录结构

```text
offline/
├── README.md                       # 本说明文档
├── b03_offline/
│   ├── __init__.py
│   ├── __main__.py                 # 支持 python3 -m b03_offline
│   ├── data_loader.py              # 只读加载、事件校验、动态业务解析与全库脚本发现
│   ├── graph.py                    # 保留 linkId 的无向多重图与全事件内存更新
│   ├── qos.py                      # 五项 QoS 配置复算、连通/无环/端点校验
│   ├── path_search.py              # 独立拓扑搜索（支持可选剩余带宽约束，绝不读 service-paths.json）
│   ├── capacity.py                 # P2 带宽预留账本、超载按优先级驱逐与版本化 CapacityController
│   ├── replay.py                   # P1/P2 时间轴动态回放器与全库批量重放
│   ├── verifier.py                 # P0 独立验收校验器（重算 QoS + SHA-256 核对）
│   └── cli.py                      # 命令行入口（run-case / replay-script / replay-all）
├── cases/
│   └── tsv0001_link_degrade.json   # P0 教学测试夹具
└── tests/
    ├── test_qos.py                 # P0 QoS 复算基准、并行边、双向遍历与失败码测试
    ├── test_tsv0001.py             # P0 TSV0001 闭环、禁读参考文件与 SEARCH_LIMITED 测试
    ├── test_p1_replay.py           # P1 全事件类型回放、同秒恢复、node_move 与 150 脚本测试
    └── test_p2_capacity.py         # P2 带宽争抢、版本过期拒绝、原子换路、降容驱逐与全业务测试
```

## P2 离线容量假设与 P4 联调核对点

1. **按需求速率记账**：每条活跃业务按 `requirement.bandwidthBps` 占用沿途各跳带宽（实际 `servicesim-tx` 默认加约 3% 发送余量，P4 联调需以 `rx` 实测吞吐校准）。
2. **两种容量口径供对照**：
   - `undirected_shared`（默认保守口径）：同一 `linkId` 正反向业务共用总容量 `bandwidthBps`；
   - `directional`（对齐随包 `netsim` 双出口分别 `tc` 整形实查）：同一 `linkId` 的 `(u->v)` 与 `(v->u)` 方向各自拥有 `bandwidthBps` 容量。
3. **两种优先级策略供对照**：
   - `priority_only`：所有业务统一按 `(-priority, serviceId)` 排序分配与重建；
   - `test_first`：优先保障占客观分 40 分的 `test` 测试业务，再分配 `background` 背景业务。
4. **真机待复核事项**包括双方向实际并发吞吐、同源宿 IP 的多条业务是否共用底层转发流，以及节点移动如何影响在线链路。
