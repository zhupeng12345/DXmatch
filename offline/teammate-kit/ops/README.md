# Ops 队友本地优化工具包

这套工具给没有 Ubuntu 官方仿真镜像的队友使用。代码和测试从 DXmatch 的最新 `main` 获取，单独下载的压缩包提供 SFT-v2 GGUF 权重和 llama.cpp CPU 运行时。运行离线 badcase 测试不要求模型服务，模型服务用于额外验证现有小模型调用链。

Ops 的实际入口是 `offline/b03_offline/teammate_ops.py` 和 `offline/teammate/运维agent/qos_route.py`。Ops 代码本身是确定性 Python 算路诊断，不由 GGUF 模型生成。模型是配套的 ResCtl 工具调用模型，用来检查 Ops 输出接入整条工单链时是否能正常工作。

## 快速开始

### 1. 拉最新代码

```bash
git clone https://github.com/zhupeng12345/DXmatch.git
cd DXmatch
git pull --ff-only origin main
```

需要 Python 3.10 或更新版本。Ops 核心和单测只使用 Python 标准库，不需要 Docker、官方仿真包、显卡、API Token 或 Python 第三方依赖。

### 2. 下载模型和本地运行时

从 [B03 Ops Offline Kit Release](https://github.com/zhupeng12345/DXmatch/releases/download/b03-ops-offline-kit-2026.12.04/B03-Ops-Offline-Kit-2026.12.04.zip) 下载 `B03-Ops-Offline-Kit-2026.12.04.zip`，解压到：

```text
offline/teammate-kit/ops/assets/B03-Ops-Offline-Kit/
```

解压后应能看到 `model/`、`runtimes/`、`manifest.json` 和 `README.txt`。包内模型的 SHA-256 是：

```text
b44b546ddcba039b36293e813c738e7c25812fc1241e844f6b538828ef25c9cc
```

压缩包包含 Qwen2.5 0.5B B03 SFT-v2 Q4_K_M 权重、Apache-2.0 许可，以及 llama.cpp `b12977` CPU 运行时。支持 Windows x64/ARM64、macOS Intel/Apple Silicon 和 Ubuntu x64/ARM64。启动器会先校验权重哈希，再按当前系统选择运行时。

### 3. 运行 Ops 回归

```bash
python offline/teammate-kit/ops/run_checks.py
```

这个命令运行整个标准库单测集。队友改完 Ops 算路、诊断字段或相关控制逻辑后，重复运行并提交测试结果。

### 4. 启动本地模型并做工具调用回归

启动本地 CPU 模型服务：

```bash
python offline/teammate-kit/ops/run_model.py
```

服务就绪后，在另一个终端运行锁定题和留出题：

```bash
cd offline
python -m scripts.eval_http_serving \
  --base-url http://127.0.0.1:18080/v1 \
  --model qwen2.5-0.5b-b03-sft-v2 \
  --out-json offline/runs/teammate-model-check.json
```

服务默认只监听本机 `127.0.0.1:18080`，纯 CPU、上下文 8192。测试结束后在模型服务终端按 `Ctrl+C` 停止。

工具包已在 Linux x64 CPU 上完成烟雾验证：锁定题 `8/8`、留出题 `24/24`，合计 `32/32`，非法工具尝试和非法状态变更均为 `0`。这是 ResCtl 模型工具调用回归，不代表 Ops badcase 已修复，也不是官方仿真评分。

## 本地要复现的 Badcase

数字来自 VM921 官方评测统计、官方线上复盘记录和本地 `11010` 全程评测。每次运行环境不同，不能把官方和本地的工单数、模型信息或分数互相代用。

| 案例 | 已知事实 | 离线优化目标 |
| --- | --- | --- |
| `TSV0010` | VM921 中在两个共享相同入口/尾部的环路方向间切换 10 次；本地 `11010` 得分 `0.272`，有 9 张工单、5 次 `FOUND`、5 次路径受理，但本地记录不足以断言发生乒乓。 | 保留历史路径和节点序列。候选只是平行边替换时报告“节点序列未改变”，官方 10 次乒乓作为去重回归目标。 |
| `TSV0008` | VM921 中相同节点序列的平行链路 `L00020/L00022` 间切换 9 次；本地得分 `0.646`。 | 报告共同瓶颈和节点序列等价性，区分换链路与真正绕行。 |
| `TSV0014` | VM921 中 `L00241` 的 220 kbps UHF 路径导致 9 次 mismatch 拒绝；附近 `L00240` 为 29 Mbps 微波。本地得分 `0.058`，9 张工单均判 `NO_PATH/BANDWIDTH_UNSATISFIED`，没有下发。 | 分清窄带 QoS 不满足、带宽不足、端点离线和状态过期。推荐替代路前核验它当前在线、容量可用且节点序列有变化。 |
| `TSV0016` | 本地得分 `0.000`，9 张工单均 `NO_PATH/BANDWIDTH_UNSATISFIED`，没有提交。 | 报告具体过载链路、方向、剩余容量和所需容量。状态未变时去重，容量变动后重算。 |
| `TSV0019` | 本地得分 `0.175`，9 张工单均 `NO_PATH/NO_QOS_FEASIBLE_PATH`，BER 与容量同时超限。 | 同时指出硬 QoS 和容量阻塞，不要把搜索预算问题、链路不可行和端点离线混成一个 `NO_PATH`。 |
| `TSV0020/21/24/25` | 本地 Ops 对这些业务都曾报过 `FOUND`，且各有一次路径受理确认；其中 `TSV0020/25` 的 QoS 达标秒仍为 0，`TSV0021` 仅 6 秒，`TSV0024` 为 878 秒。 | 不把“有候选”或“下发成功”当成恢复。离线回放需对齐换路前后 RX，并说明共享瓶颈和候选变化。 |
| `TSV0015/0006/0007/0002/0020/0021/0024` | VM921 复盘中被重复失败路径占队列，长时间没有有效调度；本地运行均有至少一次确认换路，不能据此抹去官方 badcase。 | 检查优先级排序、等待年龄、失败次数和重试条件。首次待处理业务不能被同一业务的无状态重复诊断长期压住。 |
| `TSV0012/13/18/22/23` | 本地 25 条初始 TSV 中没有进入工单，但得分分别为 `0.964/0.818/0.970/0.909/0.827`。 | 健康业务不必强制派工单，但必须在覆盖账本中明确记作 `KEEP` 并给出路径有效依据，区分健康保持和漏检。 |
| `EVT011` | VM921 标记 `not_sensed`；官方事件感知均值 `14.873 s`。本地 `11010` 的 10/10 事件均被感知。 | Ops 诊断不能阻塞事件采集。离线事件回放需保留 eventId 到业务、工单、处置或无影响原因的完整关联。 |

## 验收标准

队友不需要启动 Ubuntu 官方镜像。每次 PR 用以下项目交付证据：

- `python offline/teammate-kit/ops/run_checks.py` 通过，完整标准库单测无回归。
- 25 条初始 TSV 全部在处置账本中有且只有一个当前状态。健康项有理由标 `KEEP`，不可行项记录结构化阻塞原因，结束项标 `EXPIRED`。
- 对同一拓扑/容量版本，Ops 和 ResCtl 的可行性结论一致。`FOUND` 候选通过端点、路径连续性、五项 QoS 与方向容量检查。
- 同一快照下重复输入 9 次不会生成 9 条等价的 `NO_PATH` 工单。拓扑、容量或端点版本变化后允许重新诊断。
- `TSV0010/0008` 的平行边候选明确标记节点序列是否变化。`TSV0014` 不能无解释地重复推荐 UHF 路径。
- 每个事件均关联到受影响业务和 workOrderId，或提供明确的“无业务受影响”原因。字段包含 eventId、serviceId、snapshot/version 和处置状态。
- 若启动可选模型回归，保存 32 道锁定/留出用例的 pass 数、非法工具调用数、非法状态变更数、耗时和模型哈希。模型回归不能替代 Ops 定向 badcase 单测。

PR 应包含改动代码、新增的确定性测试和一张 Badcase 结果表。不能修改评分数据、降低 QoS/容量硬条件或把“模型/官方镜像没跑”写成官方评测通过。

## 结果记录

把新增或修复的 badcase 写入 PR 描述。记录输入快照、业务 ID、修改前输出、修改后输出、测试命令、通过数量和是否运行了可选模型回归。不要把模型权重、运行产物或本地私密凭据提交到 Git。
