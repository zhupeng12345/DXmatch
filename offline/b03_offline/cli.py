"""B03 P0 离线闭环命令行入口。

示例：
    python -m b03_offline run-case --case tsv0001-link-degrade
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .data_loader import (
    CaseSpec,
    DataValidationError,
    find_project_root,
    load_case_spec,
    load_scenario,
    resolve_case_path,
)
from .agents import (
    DecisionBackend,
    FallbackDecisionBackend,
    MockLLMBackend,
    OpenAICompatibleLLMBackend,
    RuleDecisionBackend,
)
from .benchmark import run_benchmark_suite
from .capacity import (
    CAPACITY_MODE_DIRECTIONAL,
    CAPACITY_MODE_UNDIRECTED,
    PRIORITY_POLICY_ONLY,
    PRIORITY_POLICY_TEST_FIRST,
)
from .graph import NetworkGraph
from .online_adapter import OfficialSimulatorClient, OnlineClosedLoopRunner, OnlineRunnerConfig
from .path_search import search_feasible_paths
from .qos import evaluate_path
from .replay import ReplayConfig, replay_all_offline_scripts, replay_script
from .verifier import compute_source_hashes, verify_case_result
from .web_server import run_web_server


def execute_case(
    case_spec: CaseSpec,
    project_root: Path,
    *,
    max_candidates: int | None = None,
    max_expansions: int | None = None,
    max_hops: int | None = None,
) -> dict[str, Any]:
    """执行单个 P0 离线用例并返回完整的机器可读结果字典。"""
    scenario_dir = (project_root / case_spec.scenario_dir).resolve()
    scenario = load_scenario(scenario_dir, case_spec.script_file)

    source_hashes_before = compute_source_hashes(
        scenario.topology_path,
        scenario.service_path,
        scenario.script_path,
    )

    if scenario.scenario_id != case_spec.scenario_id:
        raise DataValidationError(
            f"场景 ID 不一致: 夹具={case_spec.scenario_id}, 拓扑文件={scenario.scenario_id}"
        )
    if case_spec.service_id not in scenario.services:
        raise DataValidationError(f"业务 {case_spec.service_id} 不存在于 {scenario.service_path}")
    if not (0 <= case_spec.event_index < len(scenario.events)):
        raise DataValidationError(
            f"事件下标越界: eventIndex={case_spec.event_index}, 总事件数={len(scenario.events)}"
        )

    event = scenario.events[case_spec.event_index]
    if event.time != case_spec.expected_event_time_sec:
        raise DataValidationError(
            f"事件时刻不匹配: 预期 {case_spec.expected_event_time_sec}s，实际 {event.time}s"
        )
    modified_link_id = str(event.attrs.get("linkId", ""))
    if modified_link_id != case_spec.expected_link_id:
        raise DataValidationError(
            f"事件目标链路不匹配: 预期 {case_spec.expected_link_id}，实际 {modified_link_id}"
        )

    service = scenario.services[case_spec.service_id]
    pre_graph = NetworkGraph.from_scenario(scenario)

    # 1. 事件前复算初始路径
    pre_eval = evaluate_path(pre_graph, service, case_spec.initial_path_link_ids, require_simple=True)

    # 2. 在内存副本上回放第 1 条事件（原 JSON 文件保持只读）
    post_graph = pre_graph.clone()
    link_change_diff = post_graph.apply_link_param_change(event)

    # 3. 事件后重新评估旧路径
    post_eval = evaluate_path(post_graph, service, case_spec.initial_path_link_ids, require_simple=True)
    affected_by_event = modified_link_id in case_spec.initial_path_link_ids

    # 4. 独立从拓扑搜索替代候选路径（不读取 service-paths.json）
    eff_max_candidates = max_candidates if max_candidates is not None else case_spec.max_candidates
    eff_max_expansions = max_expansions if max_expansions is not None else case_spec.max_expansions
    eff_max_hops = max_hops if max_hops is not None else case_spec.max_hops

    search_result = search_feasible_paths(
        post_graph,
        service,
        max_candidates=eff_max_candidates,
        max_expansions=eff_max_expansions,
        max_hops=eff_max_hops,
        transit_node_types=case_spec.transit_node_types,
    )

    # 5. 独立校验器复核
    verification = verify_case_result(
        case_spec=case_spec,
        project_root=project_root,
        search_result=search_result,
        source_hashes_before=source_hashes_before,
    )

    # 构造清晰的机器可读结果
    rel_topo = str(scenario.topology_path.relative_to(project_root))
    rel_svc = str(scenario.service_path.relative_to(project_root))
    rel_script = str(scenario.script_path.relative_to(project_root))

    return {
        "caseId": case_spec.case_id,
        "title": case_spec.title,
        "calculationScope": "single_service_nominal_config_only",
        "scopeNotice": case_spec.scope_notice,
        "scenario": {
            "suiteId": case_spec.suite_id,
            "scenarioId": case_spec.scenario_id,
            "topologyFile": rel_topo,
            "serviceFile": rel_svc,
        },
        "script": {
            "scriptId": case_spec.script_id,
            "scriptFile": rel_script,
            "eventIndex": event.index,
        },
        "eventTimeSec": event.time,
        "modifiedLinkId": modified_link_id,
        "event": event.to_dict(),
        "linkParamDiff": link_change_diff,
        "affectedService": {
            "serviceId": service.service_id,
            "category": service.category,
            "serviceType": service.service_type,
            "srcNodeId": service.src_node_id,
            "dstNodeId": service.dst_node_id,
            "priority": service.priority,
            "requirement": service.requirement.to_dict(),
            "usesModifiedLink": affected_by_event,
        },
        "initialPath": {
            "linkIds": list(case_spec.initial_path_link_ids),
            "nodeIds": list(pre_eval.node_ids),
            "assumption": case_spec.initial_path_assumption,
        },
        "oldPathPreEvent": pre_eval.to_dict(),
        "oldPathPostEvent": post_eval.to_dict(),
        "violatedMetrics": [v.to_dict() for v in post_eval.qos_violations],
        "searchStatus": search_result.status,
        "searchFailureReason": search_result.failure_reason,
        "searchBudget": search_result.to_dict()["searchBudget"],
        "alternativeCandidatePaths": [c.to_dict() for c in search_result.candidates],
        "independentVerification": verification.to_dict(),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m b03_offline",
        description="B03 通信网络资源管控离线最小闭环（P0：单业务配置复算与独立拓扑搜索）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_cmd = subparsers.add_parser("run-case", help="运行指定的离线测试用例并输出 JSON 结果")
    run_cmd.add_argument(
        "--case",
        required=True,
        help="测试用例 ID（如 tsv0001-link-degrade）或用例 JSON 文件路径",
    )
    run_cmd.add_argument(
        "--project-root",
        default=None,
        help="项目根目录路径（默认自动向上定位含 data/ 与 offline/ 的目录）",
    )
    run_cmd.add_argument(
        "--max-candidates",
        type=int,
        default=None,
        help="覆盖用例默认的最大候选路径数",
    )
    run_cmd.add_argument(
        "--max-expansions",
        type=int,
        default=None,
        help="覆盖用例默认的最大搜索状态扩展预算",
    )
    run_cmd.add_argument(
        "--max-hops",
        type=int,
        default=None,
        help="覆盖用例默认的最大允许跳数",
    )
    run_cmd.add_argument(
        "--output",
        default=None,
        help="可选：将 JSON 结果同时写入指定文件路径（必须在 offline/ 目录下或临时路径）",
    )
    run_cmd.add_argument(
        "--compact",
        action="store_true",
        help="以紧凑单行 JSON 输出（默认缩进美化输出）",
    )

    # P1: 单脚本动态时间轴回放
    replay_cmd = subparsers.add_parser(
        "replay-script",
        help="P1：按时间顺序回放完整脚本（link_param_change/link_state/node_offline/service_adjust/node_move）",
    )
    replay_cmd.add_argument(
        "--scenario",
        required=True,
        help="场景目录路径（如 data/data/scenarios/sce20261010-conf02/sce01）",
    )
    replay_cmd.add_argument(
        "--script",
        required=True,
        help="脚本相对场景目录路径（如 scripts/script-08.json）",
    )
    replay_cmd.add_argument(
        "--project-root",
        default=None,
        help="项目根目录路径（默认自动向上定位）",
    )
    replay_cmd.add_argument(
        "--categories",
        default="test",
        help="跟踪的业务类别，逗号分隔：test、background 或 all（默认 test）",
    )
    replay_cmd.add_argument(
        "--service-ids",
        default=None,
        help="可选：仅跟踪指定业务 ID，逗号分隔（如 TSV0001,TSV0007）",
    )
    replay_cmd.add_argument(
        "--stop-at-sec",
        type=int,
        default=None,
        help="可选：回放到指定秒数后停止",
    )
    replay_cmd.add_argument("--max-candidates", type=int, default=3, help="最大候选路径数（默认 3）")
    replay_cmd.add_argument("--max-expansions", type=int, default=5000, help="搜索预算上限（默认 5000）")
    replay_cmd.add_argument("--max-hops", type=int, default=16, help="最大允许跳数（默认 16）")
    replay_cmd.add_argument(
        "--enable-capacity",
        action="store_true",
        help="P2：启用多业务共享链路带宽预留账本与超载按优先级重建",
    )
    replay_cmd.add_argument(
        "--capacity-mode",
        choices=[CAPACITY_MODE_UNDIRECTED, CAPACITY_MODE_DIRECTIONAL],
        default=CAPACITY_MODE_UNDIRECTED,
        help="P2 容量共享口径：undirected_shared（保守双向共扣，默认）或 directional（双出口分向计账）",
    )
    replay_cmd.add_argument(
        "--priority-policy",
        choices=[PRIORITY_POLICY_ONLY, PRIORITY_POLICY_TEST_FIRST],
        default=PRIORITY_POLICY_ONLY,
        help="优先级排序策略：priority_only（仅按 priority，默认）或 test_first（测试业务优先于背景业务）",
    )
    replay_cmd.add_argument("--summary-only", action="store_true", help="省略逐秒 ticks 详情，仅输出汇总")
    replay_cmd.add_argument("--output", default=None, help="可选：将 JSON 结果写入文件")
    replay_cmd.add_argument("--compact", action="store_true", help="紧凑单行 JSON 输出")

    # P1/P2: 批量回放全部离线脚本（15 场景 × 10 脚本 = 150 条）
    batch_cmd = subparsers.add_parser(
        "replay-all",
        help="P1/P2：批量回放离线数据集全部场景脚本（默认 15 场景 × 10 脚本 = 150 条）",
    )
    batch_cmd.add_argument("--project-root", default=None, help="项目根目录路径")
    batch_cmd.add_argument(
        "--scenarios-root",
        default="data/data/scenarios",
        help="场景库根目录相对路径（默认 data/data/scenarios）",
    )
    batch_cmd.add_argument(
        "--suites",
        default=None,
        help="可选：只跑指定套件，逗号分隔（如 sce20261010-conf02）",
    )
    batch_cmd.add_argument(
        "--categories",
        default="test",
        help="跟踪的业务类别：test、background 或 all（默认 test）",
    )
    batch_cmd.add_argument("--max-expansions", type=int, default=5000, help="搜索预算上限（默认 5000）")
    batch_cmd.add_argument("--max-hops", type=int, default=16, help="最大允许跳数（默认 16）")
    batch_cmd.add_argument(
        "--enable-capacity",
        action="store_true",
        help="P2：启用多业务共享链路带宽预留账本与超载按优先级重建",
    )
    batch_cmd.add_argument(
        "--capacity-mode",
        choices=[CAPACITY_MODE_UNDIRECTED, CAPACITY_MODE_DIRECTIONAL],
        default=CAPACITY_MODE_UNDIRECTED,
        help="P2 容量共享口径：undirected_shared（默认）或 directional",
    )
    batch_cmd.add_argument(
        "--priority-policy",
        choices=[PRIORITY_POLICY_ONLY, PRIORITY_POLICY_TEST_FIRST],
        default=PRIORITY_POLICY_ONLY,
        help="优先级排序策略：priority_only（默认）或 test_first",
    )
    batch_cmd.add_argument("--output", default=None, help="可选：将汇总 JSON 写入文件")
    batch_cmd.add_argument("--compact", action="store_true", help="紧凑单行 JSON 输出")

    # P3: 双智能体与小模型同题自动评测（产出 trace.jsonl 与 summary.csv）
    eval_cmd = subparsers.add_parser(
        "eval-agents",
        help="P3：在锁定用例集上对比纯规则基线与量化小模型（支持 OpenAI 兼容接口 / Ollama / vLLM / eval-litellm）",
    )
    eval_cmd.add_argument("--project-root", default=None, help="项目根目录路径")
    eval_cmd.add_argument(
        "--cases",
        default="offline/cases/p3_cases.jsonl",
        help="锁定用例清单路径（默认 offline/cases/p3_cases.jsonl）",
    )
    eval_cmd.add_argument(
        "--mode",
        choices=["rule", "mock-llm", "llm", "rule-vs-mock", "rule-vs-llm"],
        default="rule-vs-mock",
        help="评测模式：rule / mock-llm / llm / rule-vs-mock / rule-vs-llm（默认 rule-vs-mock）",
    )
    eval_cmd.add_argument(
        "--base-url",
        default="http://127.0.0.1:11434/v1",
        help="OpenAI 兼容接口地址（Ollama 默认 http://127.0.0.1:11434/v1，vLLM 常用 http://127.0.0.1:8000/v1，测评代理 http://127.0.0.1:10110/v1）",
    )
    eval_cmd.add_argument("--model", default="qwen2.5:3b", help="模型名称（如 qwen2.5:3b / Qwen2.5-7B-Instruct-AWQ）")
    eval_cmd.add_argument("--api-key", default="sk-aieval-default-master-key", help="Bearer 密钥（本地无鉴权时可留默认或传空串）")
    eval_cmd.add_argument("--timeout", type=float, default=45.0, help="单次模型请求超时秒数（默认 45）")
    eval_cmd.add_argument(
        "--total-timeout",
        type=float,
        default=None,
        help="可选：单条工单总耗时上限秒数（超时后触发错误或规则降级）",
    )
    eval_cmd.add_argument(
        "--fallback-rule",
        action="store_true",
        help="M4 容错模式：LLM 超时/断网/漏处置时自动降级到 RuleDecisionBackend 兜底",
    )
    eval_cmd.add_argument("--max-rounds", type=int, default=12, help="单用例最大工具对话轮次（默认 12）")
    eval_cmd.add_argument("--splits", default=None, help="可选：只跑指定划分，逗号分隔（dev,val,holdout）")
    eval_cmd.add_argument("--out-dir", default="offline/runs/p3_latest", help="导出 trace.jsonl 与 summary.csv 的目录")
    eval_cmd.add_argument("--output", default=None, help="可选：将汇总 JSON 另存路径")
    eval_cmd.add_argument("--compact", action="store_true", help="紧凑单行 JSON 输出")

    # Web 沙盘服务（awesome-design-md Linear Dark / Vercel Light 风格）
    serve_cmd = subparsers.add_parser(
        "serve",
        help="启动 B03 离线可视化推演沙盘网页服务（Linear Dark / Vercel Light 风格，支持实时 0.5B-SFT-v2 模型对决）",
    )
    serve_cmd.add_argument("--project-root", default=None, help="项目根目录路径")
    serve_cmd.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    serve_cmd.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    serve_cmd.add_argument(
        "--llm-base-url",
        default="http://127.0.0.1:18080/v1",
        help="实时对决面板连接的 OpenAI 兼容 LLM 地址（默认 http://127.0.0.1:18080/v1）",
    )
    serve_cmd.add_argument(
        "--llm-model",
        default="qwen2.5-0.5b-b03-sft-v2",
        help="实时对决面板默认模型名（默认 qwen2.5-0.5b-b03-sft-v2）",
    )
    serve_cmd.add_argument(
        "--llm-api-key",
        default="",
        help="可选：实时对决面板 LLM Bearer 密钥（本地 llama-server 留空即可）",
    )

    # M4-2: 对接官方仿真软件公开 HTTP API（10100/api/open/v1）在线闭环
    online_cmd = subparsers.add_parser(
        "run-online",
        help="M4-2：连接官方仿真平台 /api/open/v1 与大模型网关，运行在线感知-决策-下发闭环",
    )
    online_cmd.add_argument("--project-root", default=None, help="项目根目录路径")
    online_cmd.add_argument(
        "--sim-url",
        default="http://127.0.0.1:10100",
        help="官方仿真平台地址（默认 http://127.0.0.1:10100）",
    )
    online_cmd.add_argument("--token", default="", help="仿真平台 X-Open-Token 公开令牌")
    online_cmd.add_argument(
        "--mode",
        choices=["rule", "mock-llm", "llm"],
        default="llm",
        help="决策后端：llm（默认）/ rule / mock-llm",
    )
    online_cmd.add_argument(
        "--llm-base-url",
        default="http://127.0.0.1:10110/v1",
        help="大模型 OpenAI 兼容网关地址（官方 eval-litellm 默认 http://127.0.0.1:10110/v1）",
    )
    online_cmd.add_argument("--model", default="qwen2.5-1.5b-b03-sft", help="大模型名称")
    online_cmd.add_argument(
        "--api-key",
        default="sk-aieval-default-master-key",
        help="大模型网关 Bearer 密钥（官方默认 sk-aieval-default-master-key）",
    )
    online_cmd.add_argument("--sim-timeout", type=float, default=6.0, help="仿真 API 单次超时秒数（官方建议 6s）")
    online_cmd.add_argument("--path-submit-timeout", type=float, help="路径下发请求的单次超时秒数，默认沿用 --sim-timeout")
    online_cmd.add_argument("--llm-timeout", type=float, default=15.0, help="LLM 单次请求超时秒数（默认 15s）")
    online_cmd.add_argument("--total-timeout", type=float, default=25.0, help="单工单 LLM 总超时秒数（默认 25s）")
    online_cmd.add_argument(
        "--stop-after-decisions",
        action="store_true",
        help="工单全部业务已有工具决策时结束 LLM 对话，省去最后一轮文字总结",
    )
    online_cmd.add_argument(
        "--no-fallback-rule",
        action="store_true",
        help="关闭默认开启的 LLM 异常自动降级规则兜底（仅调试时使用）",
    )
    online_cmd.add_argument("--start-suite", default=None, help="可选：自动调用 /simulation/start 启动指定套件")
    online_cmd.add_argument("--start-scenario", default=None, help="可选：自动启动指定场景实例（如 sce01）")
    online_cmd.add_argument("--start-script", default=None, help="可选：自动启动指定脚本（如 script-01）")
    online_cmd.add_argument("--instance-id", default=None, help="已通过界面启动的实例标识")
    online_cmd.add_argument("--t0-ts-us", type=int, default=None, help="已启动实例的起始时间戳（微秒）")
    online_cmd.add_argument("--ops-agent-url", default=None, help="独立部署的运维智能体 A2A 地址")
    online_cmd.add_argument("--poll-interval", type=float, default=1.0, help="事件轮询间隔秒数（官方要求 <=10s，默认 1.0）")
    online_cmd.add_argument("--max-ticks", type=int, default=30, help="最大轮询轮次（默认 30）")
    online_cmd.add_argument("--duration-sec", type=float, default=None, help="可选：最长运行秒数")
    online_cmd.add_argument("--chunk-size", type=int, choices=(1, 2), default=1, help="每张工单的业务数（默认 1）")
    online_cmd.add_argument("--max-work-orders-per-tick", type=int, default=1, help="每轮轮询间最多派发的工单数")
    online_cmd.add_argument("--prioritize-topology-events", action="store_true", help="优先派发当前路径受拓扑事件影响的业务")
    online_cmd.add_argument("--poll-events-during-confirmation", action="store_true", help="等待路径生效时继续轮询并暂存事件")
    online_cmd.add_argument("--parallel-service-details", action="store_true", help="使用并发请求读取业务详情")
    online_cmd.add_argument("--detail-workers", type=int, default=12, help="并发读取业务详情的线程数（默认 12）")
    online_cmd.add_argument("--max-hops", type=int, default=20, help="最大允许跳数（默认 20）")
    online_cmd.add_argument("--max-expansions", type=int, default=12000, help="搜索预算上限（默认 12000）")
    online_cmd.add_argument(
        "--congestion-relief",
        action="store_true",
        help="启用负载感知排序、必经接入瓶颈增量减压、防饥饿暂缓冷却与无效抖动抑制",
    )
    online_cmd.add_argument("--defer-cooldown", type=float, default=90.0, help="congestion-relief 下 DEFER 业务的重试冷却秒数（默认 90）")
    online_cmd.add_argument("--bandwidth-headroom", type=float, default=0, help="带宽余量比例（如 0.03 表示 3%%）")
    online_cmd.add_argument("--rx-confirmation-windows", type=int, default=2, help="RX 触发换路所需的连续超限窗数")
    online_cmd.add_argument("--rx-reroute-cooldown", type=float, default=20, help="抑制 RX 主动换路的冷却秒数")
    online_cmd.add_argument(
        "--capacity-mode",
        choices=[CAPACITY_MODE_UNDIRECTED, CAPACITY_MODE_DIRECTIONAL],
        default=CAPACITY_MODE_UNDIRECTED,
        help="离线容量账本口径（默认 undirected_shared）",
    )
    online_cmd.add_argument(
        "--priority-policy",
        choices=[PRIORITY_POLICY_ONLY, PRIORITY_POLICY_TEST_FIRST],
        default=PRIORITY_POLICY_ONLY,
        help="优先级排序策略（默认 priority_only）",
    )
    online_cmd.add_argument(
        "--enable-rx-trigger",
        action="store_true",
        help="启用基于在线接收端 actual(rx) 实测指标超限的主动重路由触发",
    )
    online_cmd.add_argument(
        "--rx-check-interval",
        type=float,
        default=10.0,
        help="启用 rx 触发时，两次接收指标检查的最短间隔秒数（默认 10）",
    )
    online_cmd.add_argument("--out-dir", default="offline/runs/m4_online_latest", help="在线轨迹落盘目录")
    online_cmd.add_argument("--output", default=None, help="可选：将汇总 JSON 另存路径")
    online_cmd.add_argument("--compact", action="store_true", help="紧凑单行 JSON 输出")
    return parser


def _emit_json(payload: dict[str, Any], *, output_path: str | None, compact: bool) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=None if compact else 2)
    if output_path:
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "run-online" and not args.rx_check_interval > 0:
        parser.error("--rx-check-interval 必须大于 0")
    if args.command == "run-online" and args.path_submit_timeout is not None and not args.path_submit_timeout > 0:
        parser.error("--path-submit-timeout 必须大于 0")

    try:
        project_root = (
            Path(args.project_root).resolve() if args.project_root else find_project_root()
        )
        if args.command == "run-case":
            case_path = resolve_case_path(args.case, project_root)
            case_spec = load_case_spec(case_path)
            result = execute_case(
                case_spec,
                project_root,
                max_candidates=args.max_candidates,
                max_expansions=args.max_expansions,
                max_hops=args.max_hops,
            )
            _emit_json(result, output_path=args.output, compact=args.compact)
            return 0 if result["independentVerification"]["passed"] else 1

        if args.command == "replay-script":
            scenario_path = Path(args.scenario)
            if not scenario_path.is_absolute():
                scenario_path = (project_root / scenario_path).resolve()
            cats = tuple(c.strip() for c in args.categories.split(",") if c.strip())
            sids = (
                tuple(s.strip() for s in args.service_ids.split(",") if s.strip())
                if args.service_ids
                else None
            )
            cfg = ReplayConfig(
                categories=cats,
                service_ids=sids,
                stop_at_time_sec=args.stop_at_sec,
                max_candidates=args.max_candidates,
                max_expansions=args.max_expansions,
                max_hops=args.max_hops,
                include_tick_traces=not args.summary_only,
                enable_capacity=args.enable_capacity,
                capacity_mode=args.capacity_mode,
                priority_policy=args.priority_policy,
            )
            result = replay_script(scenario_path, args.script, config=cfg)
            _emit_json(result, output_path=args.output, compact=args.compact)
            return 0 if result["independentVerification"]["passed"] else 1

        if args.command == "replay-all":
            cats = tuple(c.strip() for c in args.categories.split(",") if c.strip())
            suite_filter = (
                {s.strip() for s in args.suites.split(",") if s.strip()}
                if args.suites
                else None
            )
            result = replay_all_offline_scripts(
                project_root,
                scenarios_root_rel=args.scenarios_root,
                suite_filter=suite_filter,
                categories=cats,
                max_expansions=args.max_expansions,
                max_hops=args.max_hops,
                enable_capacity=args.enable_capacity,
                capacity_mode=args.capacity_mode,
                priority_policy=args.priority_policy,
            )
            _emit_json(result, output_path=args.output, compact=args.compact)
            return 0 if result["allPassed"] else 1

        if args.command == "eval-agents":
            cases_path = Path(args.cases)
            if not cases_path.is_absolute():
                cases_path = (project_root / cases_path).resolve()
            out_dir = Path(args.out_dir) if args.out_dir else None
            if out_dir is not None and not out_dir.is_absolute():
                out_dir = (project_root / out_dir).resolve()
            split_filter = (
                {s.strip() for s in args.splits.split(",") if s.strip()}
                if args.splits
                else None
            )

            backends: list[DecisionBackend] = []
            if args.mode in {"rule", "rule-vs-mock", "rule-vs-llm"}:
                backends.append(RuleDecisionBackend())
            if args.mode in {"mock-llm", "rule-vs-mock"}:
                backends.append(MockLLMBackend())
            if args.mode in {"llm", "rule-vs-llm"}:
                llm_backend: DecisionBackend = OpenAICompatibleLLMBackend(
                    base_url=args.base_url,
                    model=args.model,
                    api_key=args.api_key,
                    timeout_sec=args.timeout,
                    total_timeout_sec=args.total_timeout,
                    max_rounds=args.max_rounds,
                )
                if args.fallback_rule:
                    llm_backend = FallbackDecisionBackend(llm_backend, RuleDecisionBackend())
                backends.append(llm_backend)

            result = run_benchmark_suite(
                project_root,
                cases_path=cases_path,
                backends=backends,
                out_dir=out_dir,
                split_filter=split_filter,
            )
            _emit_json(result, output_path=args.output, compact=args.compact)
            all_ok = all(agg["passedCases"] == agg["totalCases"] for agg in result["aggregates"].values())
            return 0 if all_ok else 1

        if args.command == "serve":
            run_web_server(
                project_root,
                host=args.host,
                port=args.port,
                llm_base_url=args.llm_base_url,
                llm_model=args.llm_model,
                llm_api_key=args.llm_api_key,
            )
            return 0

        if args.command == "run-online":
            from .remote_ops import RemoteOpsAgent

            out_dir = Path(args.out_dir) if args.out_dir else None
            if out_dir is not None and not out_dir.is_absolute():
                out_dir = (project_root / out_dir).resolve()

            client = OfficialSimulatorClient(
                base_url=args.sim_url,
                open_token=args.token,
                timeout_sec=args.sim_timeout,
                path_submit_timeout_sec=args.path_submit_timeout,
            )
            primary_backend: DecisionBackend
            fallback_backend: DecisionBackend | None = None
            if args.mode == "rule":
                primary_backend = RuleDecisionBackend()
            elif args.mode == "mock-llm":
                primary_backend = MockLLMBackend()
                if not args.no_fallback_rule:
                    fallback_backend = RuleDecisionBackend()
            else:
                primary_backend = OpenAICompatibleLLMBackend(
                    base_url=args.llm_base_url,
                    model=args.model,
                    api_key=args.api_key,
                    timeout_sec=args.llm_timeout,
                    total_timeout_sec=args.total_timeout,
                    stop_after_decisions=args.stop_after_decisions,
                )
                if not args.no_fallback_rule:
                    fallback_backend = RuleDecisionBackend()

            runner = OnlineClosedLoopRunner(
                client=client,
                backend=primary_backend,
                fallback_backend=fallback_backend,
                ops_agent=RemoteOpsAgent(args.ops_agent_url) if args.ops_agent_url else None,
                config=OnlineRunnerConfig(
                    capacity_mode=args.capacity_mode,
                    priority_policy=args.priority_policy,
                    poll_interval_sec=args.poll_interval,
                    max_ticks=args.max_ticks,
                    max_hops=args.max_hops,
                    max_expansions=args.max_expansions,
                    duration_sec=args.duration_sec,
                    enable_rx_trigger=args.enable_rx_trigger,
                    out_dir=out_dir,
                    chunk_size=args.chunk_size,
                    rx_check_interval_sec=args.rx_check_interval,
                    instance_id=args.instance_id,
                    t0_ts_us=args.t0_ts_us,
                    bandwidth_headroom=args.bandwidth_headroom,
                    rx_confirmation_windows=args.rx_confirmation_windows,
                    rx_reroute_cooldown_sec=args.rx_reroute_cooldown,
                    max_work_orders_per_tick=args.max_work_orders_per_tick,
                    prioritize_topology_events=args.prioritize_topology_events,
                    poll_events_during_confirmation=args.poll_events_during_confirmation,
                    parallel_service_details=args.parallel_service_details,
                    detail_workers=args.detail_workers,
                    congestion_relief=args.congestion_relief,
                    defer_cooldown_sec=args.defer_cooldown,
                ),
            )
            result = runner.run(
                start_suite_id=args.start_suite,
                start_scenario_id=args.start_scenario,
                start_script_id=args.start_script,
            )
            _emit_json(result, output_path=args.output, compact=args.compact)
            return 0 if result["rejectedOrErrorSubmissions"] == 0 else 1
    except DataValidationError as exc:
        err_payload = {"error": "DATA_VALIDATION_ERROR", "message": str(exc)}
        print(json.dumps(err_payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
