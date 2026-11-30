# B03 团队任务大纲与分支协作手册

这份文档用来统一全队节奏：**谁做什么、开什么分支、先做基础闭环还是后做优化、改完怎么和 `main` 同步**，全部写在这里。

---

## 一、总进度总览

2026-11-30 已跑通官方 Docker 的 RX 收包、路径下发和 10010 本地评估。完成同脚本的控制组、共享容量调优组和分方向调优组。共享组本次受理 3/3、规则兜底 0、非法尝试 0，故障后 RX 样本达标率 24.33%。部署审阅包采用共享容量、3% 余量、测试业务优先和 RX 双窗触发。数据见 [在线对照汇总](offline/reports/b03_official_ab_20261130.json) 与 [实验结果分析报告](offline/docs/experiment_report.md)。

10010 三组均为参考结果，完成契约、拓扑日志和队伍归属问题仍影响正式分。两份 Word 与三个包已按官方结构生成审阅版，报名号用于封面、文件名和部署镜像名。

- [x] **M0（已完成）**：单业务算路与 5 项 QoS 复算闭环（P0）
- [x] **M1（已完成）**：150 套脚本全量动态时间轴回放（P1，150/150 PASS）
- [x] **M2（已完成）**：多业务共享链路带宽账本与优先级驱逐控制（P2，50/50 PASS）
- [x] **M3（已完成）**：双智能体 A2A 框架 + 硬守门 + `Qwen2.5-1.5B-B03-SFT-Q4_K_M`（941 MB，32/32 = 100%）+ 可视化沙盘
- [x] **M4** 模型服务化、官方 API 闭环、规则兜底及官方 Docker RX 实测。
- [x] **M5** 同脚本在线容量与调度对照、轻量模型盲测、长时序压测和实时沙盘。
- [x] **报名号正式定版与五件提交物打包**：已按正式参赛编号 **`B03-20261115-0016`** 导出去重排版后的两份 Word 报告与三类 `.tar.gz` 压缩包（52/52 单测全绿）；后续若官方评估平台解除不可发布状态，可一键重评更新正式分。

---

## 二、阶段 M4：先把「比赛最基础闭环」跑通（当前优先！）

> 目标：在最短时间内把离线已经验证好的能力接到**官方仿真环境**里，跑出**第一份真实官方分数**，拿到一份保底可交卷的完整系统。

### ✅ 任务 M4-1：本地轻量化推理服务封装（已完成并推送 `main`）
- **状态**：已完成（纯 CPU `llama-server --jinja` 实测 `locked_8` + `holdout_24` = **32/32 = 100%**，**0 次非法尝试、0 次非法变更**，工具调用总次数 51 次与 `Rule` 基线完全一致；报告见 `offline/reports/m4_1_llama_server_benchmark.json`）。
- **已交付文件**：`offline/scripts/serve_sft_1_5b.sh`、`offline/scripts/eval_http_serving.py`、`offline/reports/m4_1_llama_server_benchmark.json`。
- **后续可选加速**：当前预编译二进制为纯 CPU 推理（约 2.7–4.9s/次调用，0 显存占用）；有 GPU 环境时可换 CUDA 版 `llama-server --ngl 99` 或本地 GPU HTTP 代理，将单次延迟进一步压至 < 500ms。

### ✅ 任务 M4-2：官方仿真环境薄适配层（Online Adapter，代码与 Mock 联调已完成并推送 `main`）
- **状态**：已完成适配层与本地 Mock 官方仿真服务器端到端测试（严格对齐 `仿真软件接口.md`：支持 `/topology`、`/links`、`/services/{id}`、`POST /services/{id}/path`、`/events?sinceTsUs=...`、`POST /simulation/start`、`X-Open-Token`、`X-Agent-Id`、`1005` 频控退避重试附 `X-Retry-Of`、`requestId` 幂等、可选 `rx` 实测触发与 `online_trace.jsonl` 落盘；全库 **39/39 PASS**）。
- **已交付文件**：`offline/b03_offline/online_adapter.py`、`offline/b03_offline/cli.py`（新增 `run-online` 子命令）、`offline/tests/test_m4_online_adapter.py`。
- **真机收口动作**：部署官方 Docker 仿真器（`10100`）与测评网关（`10110`）后，直接执行 `python3 -m b03_offline run-online --sim-url http://<IP>:10100 --token <TOKEN> --llm-base-url http://<IP>:10110/v1 --model qwen2.5-1.5b-b03-sft` 跑出首份官方真分。

### ✅ 任务 M4-3：在线容错与超时自动降级兜底（已完成并推送 `main`）
- **状态**：已完成（`OpenAICompatibleLLMBackend` 支持单次超时、整单总耗时上限 `total_timeout_sec` 与瞬时错误重试；新增 `FallbackDecisionBackend` 与 `ResCtlAgent(..., fallback_backend=...)` 自动兜底，仅补齐未决业务并保留已生效决策；`eval-agents` 新增 `--fallback-rule` / `--total-timeout` 开关）。
- **已交付文件**：`offline/b03_offline/agents.py`、`offline/b03_offline/cli.py`、`offline/tests/test_p3_agents.py`（新增 3 项故障注入单测，全库 **35/35 PASS**）。

### ✅ 任务 M4-4：初版参赛文档搭框架（已完成并推送 `main`）
- **状态**：已完成（严格 1:1 对齐 `赛题/` 两份官方 Word 模板章节结构，填入全部实测架构图、150 脚本回放、5 路模型消融对比、HTTP 32 题实测与 39 项单测数据，并为官方 Docker 真机 `rx` 评分、拓扑/评估截图及 `.tar.gz` 附件打包预留标准填报位）。
- **已交付文件**：`offline/docs/design_plan.md`（《智能体设计方案》初版）、`offline/docs/experiment_report.md`（《智能体实验结果分析报告》初版）。

---

## 三、阶段 M5：基础闭环跑通后，如何一步步优化冲高分？

> 等 M4 拿到第一份真实官方分数后，再逐项推进以下高收益优化（每改一项都对比改前/改后官方分）：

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

> 分工模式：**队长维护 `main` 主线，队友各自开分支开发，定期从 `main` 同步，做完一个功能就合并回 `main`。**

### 1. 队友第一次拉代码并建自己的分支

```bash
git clone https://github.com/zhupeng12345/DXmatch.git
cd DXmatch
# 确认当前在 main 且最新
git checkout main
git pull origin main

# 切一个自己任务的功能分支（举例：做在线适配）
git checkout -b feat/online-adapter
```

### 2. 开发过程中：如何把队长 `main` 的最新改动同步到自己分支？

队长更新了 `main` 后，队友先提交或暂存自己当前改动，再执行：

```bash
# 1) 把远端最新 main 拉下来
git fetch origin main

# 2) 把最新 main 合并到自己当前分支（推荐 merge，对新手最安全）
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

推上去后，在 GitHub 网页点 **Pull Request (`feat/online-adapter` → `main`)**，队长复核并确认单测通过后合并进 `main`。

### 4. 队长合并队友分支到 `main` 的快捷命令（或直接在 GitHub 点 Merge PR）

```bash
git checkout main
git pull origin main
git merge --no-ff origin/feat/online-adapter
cd offline && python3 -m unittest discover -s tests -v && cd ..
git push origin main
```

---

## 五、防踩坑铁律（全员必看）

1. **绝不修改 `data/` 与 `赛题/` 目录里的任何官方文件**，所有开发只放在 `offline/`（文档可放在 `README.md` / `TASKS.md` / `offline/docs/`）。
2. **绝不提交大文件**（数据集、`.gguf`、`.safetensors`、`offline/runs/`），提交前一定看一眼 `git status`。
3. **小步提交、先跑单测**：每个 PR 只做一件明确的事，合并进 `main` 前必须通过 `python3 -m unittest discover -s tests -v`。
4. **严格区分两种指标**：离线配置复算结果写明「离线仿真复算」，只有官方 Docker 仿真器跑出来的才叫「在线实测 `rx` / 官方评分」。
