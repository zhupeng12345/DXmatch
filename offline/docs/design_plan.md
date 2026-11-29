# 资源受限环境下通信网络资源管控智能体设计方案（初版）

> **对齐模板**：`赛题/资源受限环境下通信网络资源管控智能体设计方案-报名号-YYYYMMDD模板.docx`  
> **文档状态**：M4 基础闭环初版（离线引擎 P0–P3、941 MB 微调模型、HTTP 推理服务与官方 `/api/open/v1` 适配层已完成并通过 39/39 单元测试；待官方 Docker 仿真器真机首跑后补齐实测截图并导出最终 Word 提交）。

---

## 一、动态场景建模

### 1.1 场景规模与动态扰动特征

面向资源受限条件下的异构无人集群通信网络（空-地-无人平台混合组网），本方案基于官方两套递进场景库进行系统建模与全量验证，覆盖从 **20 节点小规模基线** 到 **300 节点大规模极限负载** 共 **15 个场景、150 条脚本、2,316 条动态事件**：

| 场景套件 | 场景范围 | 节点规模（无人/地面/空中） | 链路规模 | 初始业务规模（背景 / 测试） | 脚本数 | 事件总数 |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `sce20261010-conf02` | `sce01`–`sce05` | 20–120（无人 7–79，地面 10–36，空中 3–5） | 30–150 | 背景 30–130 / 测试 10–50 | 50 | 921 |
| `sce20261012-conf01` | `sce01`–`sce10` | 50–300（无人 20–197，地面 27–100，空中 3） | 100–500 | 背景 100–450 / 测试 10–50 | 100 | 1,395 |
| **合计** | **15 个场景** | **20–300 节点** | **30–500 条** | **最多 500 条并发业务** | **150** | **2,316** |

动态扰动按事件簇在时间窗（T0+3 min ~ Tend-4 min）内演进，完整建模以下 6 类典型网络与业务事件：

1. **`link_param_change`（链路参数劣化）**：链路时延、抖动、带宽、误码率或丢包率动态恶化（落在 `linkTypes.json` 工程区间内）；
2. **`link_state`（链路中断/恢复）**：链路突发 `down` 断开与后续 `up` 恢复（同秒可能伴随恢复后参数更新）；
3. **`node_offline` / `node_online`（节点毁伤/恢复）**：无人平台、地面或空中节点离线及上线，同时波及经过该节点与以该节点为端点的所有业务；
4. **`service_adjust (op=add)`（动态新增业务）**：运行期突发接入高优先级视频/语音/图像/数据业务，引发共享链路带宽争用；
5. **`node_move`（节点机动）**：节点坐标随时间迁移，在线环境下插值触发视距（< 40 km）链路通断；离线回放显式更新坐标并标注移动后边界区间；
6. **`stop`（仿真结束事件）**：标记实例正常终止，避免无效轮询与冗余调用。

### 1.2 网络拓扑、QoS 与容量数学建模

1. **保留 `linkId` 的无向多重图模型**（`offline/b03_offline/graph.py`）：
   - 异构网络中同一对节点常同时存在多条并行链路（如 `GND001–GND007` 间并行存在光纤 `L00015` 与卫通 `L00016`）。系统以 `linkId` 作为独立边主键，严格区分并行链路，支持无向双向遍历。
2. **五项端到端 QoS 统一合成公式**（`offline/b03_offline/qos.py`）：
   对由链路序列 $P = (e_1, e_2, \dots, e_k)$ 构成的简单无环路径，端到端指标定义为：
   - 端到端时延：$D(P) = \sum_{i=1}^{k} d(e_i) \le D_{\max}$
   - 端到端抖动：$J(P) = \sqrt{\sum_{i=1}^{k} j(e_i)^2} \le J_{\max}$
   - 端到端丢包率：$L(P) = 1 - \prod_{i=1}^{k}\bigl(1 - l(e_i)\bigr) \le L_{\max}$
   - 端到端误码率（逐跳近似）：$BER(P) = \sum_{i=1}^{k} ber(e_i) \le BER_{\max}$
   - 路径可用带宽：$B(P) = \min_{1 \le i \le k} b_{\mathrm{avail}}(e_i) \ge B_{\min}$
3. **多业务共享链路容量账本与优先级竞争模型**（`offline/b03_offline/capacity.py`）：
   - 支持 **`undirected_shared`**（同一 `linkId` 正反向共用总容量，保守安全口径）与 **`directional`**（按 `(u→v)` 与 `(v→u)` 出口分别计账，对齐 `netsim` 双出口 `tc` 整形）双口径切换；
   - **原子换路记账**：业务从旧路切换到新路时，共用链路只扣减一次带宽；若新路任意跳剩余容量不足，原子回滚并保留原预留；
   - **链路降容超载驱逐**：先释放已失效/断链预留；若仍超载，按优先级策略（`priority_only` 或 `test_first`）从高到低保留，装不下的低优先级业务进入待恢复队列，保证终态零超容；
   - **版本化防过期与幂等**：引入单调递增 `stateVersion` 与 `requestId` 幂等缓存，任何基于过期快照的候选路径提交均被硬拒绝并返回 `stale_candidate`。

---

## 二、多智能体体系设计

### 2.1 整体架构

本系统采用**五层解耦架构**，严格遵循“**轻量化 LLM 负责语义理解与决策编排，确定性 Python 引擎负责精确算路与硬约束守门**”的驾驭工程原则：

```mermaid
flowchart TB
    subgraph L1["1. 仿真环境与网关接入层"]
        SIM["官方仿真平台 HTTP API\n10100/api/open/v1"]
        GW["大模型网关 / 本地推理服务\neval-litellm 10110/v1 或 llama-server"]
    end

    subgraph L2["2. 在线薄适配与状态同步层 (online_adapter.py)"]
        CLIENT["OfficialSimulatorClient\nX-Open-Token / X-Agent-Id / 1005退避+X-Retry-Of"]
        SYNC["快照同步与事件归并\nNetworkGraph + CapacityController + rx 实测监测"]
    end

    subgraph L3["3. 双智能体协同层 (agents.py)"]
        OPS["OpsAgent 运维智能体\n故障定位 / 五类影响诊断 / 生成 A2AWorkOrder"]
        RES["ResCtlAgent 资源控制智能体\n941 MB Qwen2.5-1.5B-B03-SFT-Q4_K_M"]
        OPS -- "结构化 A2AWorkOrder" --> RES
    end

    subgraph L4["4. 硬校验工具与容错兜底层"]
        TOOL["AgentToolRuntime 硬守门\nfind_paths / apply_path / keep_path / defer_service"]
        FB["FallbackDecisionBackend\n超时/断网/乱码自动降级 RuleDecisionBackend"]
        RES --> TOOL
        RES -. "异常/超时触发" .-> FB
        FB --> TOOL
    end

    subgraph L5["5. 确定性内核与可视化验收层"]
        CORE["独立拓扑搜索 (path_search) + QoS 复算 + 容量账本"]
        AUDIT["审计落盘 (trace.jsonl / summary.csv / online_trace.jsonl) + Web 推演沙盘"]
    end

    SIM <--> CLIENT
    CLIENT <--> SYNC
    SYNC --> OPS
    GW <--> RES
    TOOL <--> CORE
    TOOL --> CLIENT
    TOOL --> AUDIT
```

### 2.2 多智能体协同体系架构设计

针对赛题要求的“分工明确、闭环完整、可追溯协同”，本系统设计了 **`OpsAgent`（感知与诊断）↔ `ResCtlAgent`（决策与控制）** 双智能体协同协议：

1. **结构化 A2A 工单协议（`A2AWorkOrder`）**：
   - 包含 `workOrderId`、`fromAgent`、`toAgent`、`timeSec`、`stateVersion`、`eventsSummary` 与按优先级排好序的 `affectedServices` 列表；
   - 每条受影响业务由 `OpsAgent` 预先标注清晰诊断字段：`impactRole`（`ENDPOINT_OFFLINE` / `NEW_SERVICE_ADMISSION` / `PENDING_RECOVERY` / `HEALTHY_NO_ACTION_NEEDED` / `PATH_DEGRADED_OR_BROKEN` / `RX_ACTUAL_DEGRADED`）、`endpointOffline`、`currentPathValid`、`currentMetrics` 与 `failureReasons`。
2. **双身份独立审计**：
   - 在官方仿真接口调用中，`OpsAgent` 携带 `X-Agent-Id: ops-agent` 负责只读状态感知与事件轮询；`ResCtlAgent` 携带 `X-Agent-Id: resctl-agent` 负责幂等路径下发，调用链路在官方日志中清晰可辨。
3. **乐观并发控制闭环**：
   - 当同一工单内高优先级业务先提交路径并推高 `stateVersion` 时，低优先级业务若复用过期候选，`AgentToolRuntime` 拒绝并返回 `stale_candidate`，驱动 `ResCtlAgent` 重新调用 `find_paths` 刷新剩余带宽后再提交。

```mermaid
sequenceDiagram
    participant Sim as 官方仿真平台 (10100)
    participant Ops as OpsAgent (运维智能体)
    participant Res as ResCtlAgent (1.5B-SFT)
    participant Guard as AgentToolRuntime (硬守门)

    Ops->>Sim: GET /events?sinceTsUs=... (X-Agent-Id: ops-agent)
    Sim-->>Ops: 返回链路劣化/断链/节点变更事件
    Ops->>Sim: GET /topology & /links & /services/{id}
    Ops->>Res: 下发 A2AWorkOrder (含优先级排序与故障诊断)
    Res->>Guard: find_paths(service_id)
    Guard-->>Res: 返回 Top-3 达标候选 + stateVersion
    Res->>Guard: apply_path(service_id, candidate_id, request_id)
    Guard-->>Res: 硬校验通过 (accepted=true)
    Guard->>Sim: POST /services/{id}/path (X-Agent-Id: resctl-agent)
    Sim-->>Guard: accepted + pathId + effectiveTime
```

### 2.3 运维智能体（OpsAgent）设计

- **核心职责**：全网态势感知、同秒多事件归并、受影响业务精准召回与优先级排序。
- **关键机制**：
  1. **批量低冗余感知**：在线适配层优先调用单页 `GET /links?size=500` 一次性获取全部链路及最新五项参数，避免逐链路轮询触发 `1005` 频控；
  2. **影响范围精确裁剪**：仅将“经过变化链路/节点、端点变更、新接入、待恢复、容量超载或配置/`rx` 劣化”的业务写入工单，其余健康业务零干扰，显著压低小模型上下文 Token 消耗；
  3. **配置与实测 `rx` 双感知**：在基础配置 QoS 诊断之外，解析 `/services/{id}` 返回的秒级接收实测 `actual`（`avgDelayMs`、`jitterMs`、`effBwBps`、`packetLossRate`），支持按阈值触发 `RX_ACTUAL_DEGRADED` 主动重路由（`--enable-rx-trigger`）。

### 2.4 资源控制智能体（ResCtlAgent）设计

资源受限环境下，大模型既要“**参数小、量化体积轻**”以在模型选型中拿高分，又要“**多轮工具调用 100% 稳定、零幻觉**”。我们围绕 **模型选型 → 领域微调 → 量化压缩 → 驾驭工程** 做了全链路设计：

1. **轻量化模型选型**：选用 `Qwen2.5-1.5B-Instruct` 作为基座，经领域微调后量化为 `Q4_K_M` GGUF，最终单文件仅 **941 MB（0.92 GiB）**，不到 `3B-Q4_K_M`（2.00 GiB）的一半，可在纯 CPU 边缘环境 1.5s 冷启动运行（0 显存占用）。
2. **领域数据合成与 BF16 LoRA 微调**（`offline/b03_offline/sft_data.py`、`offline/scripts/train_lora_1_5b.py`）：
   - **严格防泄漏划分**：仅使用 `dev` 场景（`conf02/sce01..03` + `conf01/sce01..04`）与合成带宽争用/版本过期轨迹构造 **581 条（过滤后 578 条）** 多轮专家工具调用轨迹；`val` 场景构造 **90 条**验证轨迹；`conf01/sce07..10` 完全留出作 24 题盲测；
   - **针对性覆盖小模型痛点**：重点覆盖 `KEEP`（健康旧路严禁误查路）、`DEFER_OFFLINE`（端点离线直接暂缓）、`REROUTE`/`ADMIT`（精确复制 `candidateId` 不截断）、`stale_retry`（遇过期版本自动重查）、以及 `multi_service_mixed`（多业务逐条处置不漏单）；
   - **训练配置**：全线性层（`q/k/v/o/gate/up/down_proj`）BF16 LoRA（`r=16, alpha=32`，可训练参数 1,846 万，占比 1.18%），采用 **assistant-only loss masking**，仅监督模型生成的工具调用与总结 token；3 epochs 后 `val_loss` 从 `0.7283` 收敛至 **`0.00118`**。
3. **权重合并与 `Q4_K_M` 量化**：合并 LoRA 权重后通过 `llama.cpp (b12843)` 转为 `Q4_K_M` GGUF（2,944.68 MiB → **934.69 MiB / 5.08 BPW**），并通过 `llama-server --jinja` 暴露标准 OpenAI `/v1/chat/completions` 工具调用接口。
4. **驾驭工程（硬校验守门 + 自动降级安全网）**：
   - **4 工具最小契约**：`find_paths`、`apply_path`、`keep_path`、`defer_service`，所有路径合法性、五项 QoS、剩余带宽与 `stateVersion` 均由 `AgentToolRuntime` 强制复核，实现 **已执行非法变更数 = 0**；
   - **生产级自动降级（`FallbackDecisionBackend`）**：支持单次超时重试与整单总耗时上限 `total_timeout_sec`；一旦主 LLM 出现超时、断网、返回乱码或中途崩溃，自动**保留主 LLM 已合法生效的业务决策，仅对剩余未决业务无缝切换 `RuleDecisionBackend` 兜底**，确保在线评测零中断、零丢单。

---

## 三、实验验证

### 3.1 实验验证方案设计

采用“**离线全库确定性验证 → 严格隔离盲测消融 → 本地 Mock 官方接口闭环 → 官方 Docker 真机实测**”四级渐进验证方案：

1. **仿真环境部署**：按 `doc/仿真环境使用说明.md` 启动 `netsim`、`servicesim/tx`、`servicesim/rx` 与 `eval` 四个 Docker 模块；将 `qwen2.5-1.5b-b03-sft-q4_k_m.gguf` 挂载至 `eval` 模型检测目录并接入 `eval-litellm`（`10110/v1`）；运行 `python3 -m b03_offline run-online` 连接 `10100/api/open/v1`；
2. **数据集严格隔离**：按整场景锁定划分——`dev` 70 脚本（`conf02/sce01..03` + `conf01/sce01..04`）、`val` 40 脚本（`conf02/sce04..05` + `conf01/sce05..06`）、`holdout` 40 脚本（`conf01/sce07..10`），留出集绝不参与训练与调参。

### 3.2 运维智能体（OpsAgent）实验验证方法

- **单事件与同秒多事件复算测试**（`test_qos.py`、`test_tsv0001.py`、`test_p1_replay.py`）：核对并行链路识别、双向遍历、同秒链路恢复并更新参数（`script-08` 1560s）、节点下线（`script-03` 551s）与 `node_move` 边界标注；
- **在线接口协议与频控测试**（`test_m4_online_adapter.py`）：验证 `1002` 令牌鉴权、`X-Agent-Id: ops-agent` 透传，以及注入 `1005` 频控后自动退避重试并携带 `X-Retry-Of` 请求头。

### 3.3 资源控制智能体（ResCtlAgent）实验验证方法

- **5 路同题盲测消融**（`scripts/eval_sft_compare.py`）：在完全相同的 8 题锁定集（`p3_cases.jsonl`）与 24 题未见盲测集（`p3_holdout_24.jsonl`）上，对比 `Rule`、`1.5B-Base-Q4`、`3B-Base-Q4`、`1.5B-B03-SFT-BF16` 与 `1.5B-B03-SFT-Q4_K_M` 的通过率、工具调用次数、非法尝试、非法变更、Token 与耗时；
- **HTTP 服务化实测**（`scripts/eval_http_serving.py`）：通过真实 `llama-server` OpenAI HTTP 接口复测全部 32 题；
- **硬守门与故障注入测试**（`test_p3_agents.py`）：对劣化旧路故意调用 `keep_path`、编造不存在的 `candidate_id`、复用过期 `stateVersion` 验证 100% 拦截；同时注入 LLM 超时、乱码输出、多业务中途崩溃验证 `FallbackDecisionBackend` 零失误接管。

### 3.4 多智能体协同实验验证方法

- **全量脚本回归**：纯确定性内核在 150 条脚本上验证时间轴闭环（P1），在 `conf02` 全部 50 条脚本的全业务（背景 + 测试）上验证共享链路零超容（P2）；
- **端到端在线模拟闭环**：构建严格遵循 `仿真软件接口.md` 的本地 Mock 官方仿真 HTTP 服务器，验证 `POST /simulation/start` → `GET /events` → `OpsAgent` 诊断 → `ResCtlAgent` 决策 → `POST /services/{id}/path` 生效与独立五项 QoS 复核；
- **官方真机验证（待填报）**：在官方 Docker 仿真环境实跑递进难度脚本，收集 `logs/`、`actual (rx)` 秒级实测曲线与测评平台最终评分，写入《实验结果分析报告》。
