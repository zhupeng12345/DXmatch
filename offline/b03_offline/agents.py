"""P3 双智能体协同（OpsAgent ↔ ResCtlAgent）、硬校验工具层与 OpenAI 兼容小模型后端。

核心设计原则（严格对齐赛题 PDF 与 B03 离线执行方案）：
1. 角色分工与 A2A 协议：
   - OpsAgent（通信网络运维智能体）：采集事件与态势，定位受影响业务与超限/断链/端点离线原因，
     输出结构化 A2AWorkOrder 工单交给控制端；
   - ResCtlAgent（通信网络资源控制智能体）：基于工单决定保持（keep_path）、换路（find_paths + apply_path）
     或暂缓（defer_service），支持纯规则基线与小参数量化 LLM 在完全同一套工具契约上切换对照。
2. Python 硬校验守门：
   - 模型只输出决策与工具调用参数，所有路径连通性、五项 QoS、剩余带宽、stateVersion 过期校验与
     requestId 幂等均由 AgentToolRuntime + CapacityController 硬执行，确保已执行的非法修改数 = 0。
3. 小模型兼容（纯标准库 urllib.request）：
   - 原生支持 OpenAI `/v1/chat/completions`（兼容官方 eval-litellm 10110/v1、Ollama、vLLM、llama-server）；
   - 同时支持标准 `tool_calls` 与小参数量化 Qwen 常见的 `<tool_call>` / 纯 JSON 动作回退解析，
     显著提升小模型工具调用成功率并压低 Token 开销。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence

from .capacity import CapacityController, service_priority_key
from .data_loader import ScriptEvent, Service
from .path_search import SEARCH_STATUS_NO_PATH
from .qos import evaluate_path


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "find_paths",
            "description": "在当前拓扑与剩余带宽下为指定业务独立搜索可行路径，返回当前路径诊断、候选列表与绑定的 stateVersion。",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {"type": "string", "description": "业务 ID，例如 TSV0001"},
                },
                "required": ["service_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "apply_path",
            "description": "按 find_paths 返回的 candidate_id 提交新路径。Python 会硬校验版本、连通性、QoS 与剩余带宽。",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {"type": "string", "description": "业务 ID"},
                    "candidate_id": {"type": "string", "description": "来自最近一次 find_paths 的 candidateId"},
                    "request_id": {"type": "string", "description": "幂等请求 ID（≤64 字符）"},
                },
                "required": ["service_id", "candidate_id", "request_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "keep_path",
            "description": "当业务当前路径仍然完全满足五项 QoS 且未超载时，明确宣布保持原路不变。",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {"type": "string", "description": "业务 ID"},
                    "reason": {"type": "string", "description": "保持原路的简要原因"},
                },
                "required": ["service_id", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "defer_service",
            "description": "当业务端点离线、拓扑断开、无满足 QoS/容量的可行路径或预算受限时，暂缓该业务并记录原因。",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {"type": "string", "description": "业务 ID"},
                    "reason": {"type": "string", "description": "暂缓原因（如 endpoint_offline / no_feasible_path / capacity_insufficient）"},
                },
                "required": ["service_id", "reason"],
            },
        },
    },
]


SYSTEM_PROMPT = (
    "你是 B03 通信网络资源控制智能体（ResCtl Agent）。"
    "你会收到运维智能体（Ops Agent）发来的 A2A 故障/变更工单。"
    "请严格按优先级逐条处理每条受影响业务，每次只发起 1 个工具调用，等拿到工具返回值后再做下一步：\n"
    "1. 若 currentPathValid=true（当前路径仍然达标），严禁调用 find_paths 或 apply_path，直接调用 keep_path；\n"
    "2. 若 endpointOffline=true（源或宿端点离线），严禁调用 find_paths，直接调用 defer_service；\n"
    "3. 其余情况（旧路失效、新接入或待恢复），先调用 find_paths(service_id)；"
    "拿到返回结果后，若 searchStatus='FOUND'，取 candidates[0] 的真实 candidateId 调用 apply_path（request_id 简短即可，如 req-1）；"
    "若遇到 stale_candidate，重新调用 find_paths 刷新候选再提交；"
    "若返回 NO_PATH、SEARCH_LIMITED 或 NO_IMPROVEMENT，调用 defer_service，并在原因中保留搜索状态。\n"
    "4. 禁止编造 candidateId。每条业务必须成功调用 apply_path、keep_path 或 defer_service 才算处理完毕。"
    "不得用文字代替工具。全部处置完成后用一句话总结。"
)


def _model_work_order(work_order: A2AWorkOrder) -> dict[str, Any]:
    services = []
    for item in work_order.affected_services:
        service = {
            key: item[key] for key in ("serviceId", "priority", "endpointOffline", "currentPathValid")
        }
        service["failureReasons"] = [reason.split(":", 1)[0] for reason in item.get("failureReasons", ())]
        if assessment := item.get("teammateRouteAssessment"):
            service["capacitySearch"] = assessment["capacitySearch"]["status"]
        services.append(service)
    return {
        "workOrderId": work_order.work_order_id,
        "affectedServices": services,
    }


def _model_tool_result(name: str, result: dict[str, Any]) -> dict[str, Any]:
    if name == "find_paths" and result.get("ok"):
        return {
            "ok": True,
            "serviceId": result["serviceId"],
            "searchStatus": result["searchStatus"],
            "candidates": [
                {key: candidate[key] for key in ("candidateId", "linkIds")}
                for candidate in result["candidates"]
            ],
        }
    return {
        key: value for key, value in result.items()
        if key in {"ok", "accepted", "serviceId", "action", "error"}
    }


@dataclass(frozen=True)
class A2AWorkOrder:
    work_order_id: str
    from_agent: str
    to_agent: str
    time_sec: int
    state_version: int
    events_summary: list[dict[str, Any]]
    affected_services: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "workOrderId": self.work_order_id,
            "fromAgent": self.from_agent,
            "toAgent": self.to_agent,
            "timeSec": self.time_sec,
            "stateVersion": self.state_version,
            "eventsSummary": self.events_summary,
            "affectedServices": self.affected_services,
        }


class OpsAgent:
    """通信网络运维智能体：诊断当前状态变化，为控制智能体生成结构化 A2A 工单。"""

    agent_id = "ops-agent"

    def diagnose(
        self,
        controller: CapacityController,
        *,
        work_order_id: str,
        time_sec: int,
        events: Sequence[ScriptEvent],
        target_service_ids: Sequence[str],
        newly_added_ids: set[str] | None = None,
    ) -> A2AWorkOrder:
        added = newly_added_ids or set()
        events_summary = [
            {"eventIndex": ev.index, "time": ev.time, "eventType": ev.event_type, "attrs": dict(ev.attrs)}
            for ev in events
        ]

        ordered_sids = sorted(
            set(target_service_ids),
            key=lambda sid: service_priority_key(controller.services[sid], controller.priority_policy),
        )

        overloaded_slots = controller.ledger.find_overloaded_slots(controller.graph)
        overloaded_service_ids = {s for slot in overloaded_slots for s in slot["serviceIds"]}

        affected: list[dict[str, Any]] = []
        for sid in ordered_sids:
            svc = controller.services[sid]
            offline_eps = [
                nid
                for nid in (svc.src_node_id, svc.dst_node_id)
                if nid not in controller.graph.nodes or controller.graph.nodes[nid].status != "online"
            ]
            cur_links = controller.active_paths.get(sid)
            if cur_links:
                ev = evaluate_path(controller.graph, svc, cur_links, require_simple=True)
                touches_overloaded = sid in overloaded_service_ids
                cur_valid = ev.passed and not touches_overloaded
                failure_reasons = list(ev.failure_reasons())
                if touches_overloaded:
                    failure_reasons.append("CAPACITY_OVERLOAD: 当前路径经过已超载链路")
                metrics_dict = ev.metrics.to_dict() if ev.metrics else None
            else:
                cur_valid = False
                failure_reasons = ["NO_ACTIVE_PATH: 业务当前尚无分配路径"]
                metrics_dict = None

            rx_degraded = cur_valid and controller.rx_degraded_paths.get(sid) == cur_links
            if rx_degraded:
                cur_valid = False
                failure_reasons.append("RX_ACTUAL_DEGRADED: 当前路径的接收实测未达标")
            if offline_eps:
                impact_role = "ENDPOINT_OFFLINE"
            elif sid in added:
                impact_role = "NEW_SERVICE_ADMISSION"
            elif cur_links is None:
                impact_role = "PENDING_RECOVERY"
            elif rx_degraded:
                impact_role = "RX_ACTUAL_DEGRADED"
            elif cur_valid:
                impact_role = "HEALTHY_NO_ACTION_NEEDED"
            else:
                impact_role = "PATH_DEGRADED_OR_BROKEN"

            affected.append(
                {
                    "serviceId": sid,
                    "category": svc.category,
                    "serviceType": svc.service_type,
                    "priority": svc.priority,
                    "srcNodeId": svc.src_node_id,
                    "dstNodeId": svc.dst_node_id,
                    "requirement": svc.requirement.to_dict(),
                    "impactRole": impact_role,
                    "endpointOffline": bool(offline_eps),
                    "offlineEndpoints": offline_eps,
                    "currentPath": list(cur_links) if cur_links else None,
                    "currentPathValid": cur_valid,
                    "currentMetrics": metrics_dict,
                    "failureReasons": failure_reasons,
                }
            )

        return A2AWorkOrder(
            work_order_id=work_order_id,
            from_agent=self.agent_id,
            to_agent="resctl-agent",
            time_sec=time_sec,
            state_version=controller.state_version,
            events_summary=events_summary,
            affected_services=affected,
        )


class AgentToolRuntime:
    """带硬校验与全量调用审计的工具运行时。"""

    def __init__(self, controller: CapacityController, *, retain_observed_paths: bool = False) -> None:
        self.controller = controller
        self.retain_observed_paths = retain_observed_paths
        self.call_log: list[dict[str, Any]] = []
        self.decisions: dict[str, dict[str, Any]] = {}
        self.illegal_attempts: int = 0
        self.executed_illegal_mutations: int = 0

    def execute_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        illegal_attempt = False
        result: dict[str, Any]

        if name == "find_paths":
            sid = str(arguments.get("service_id", ""))
            result = self.controller.find_paths(sid)
            if not result.get("ok"):
                illegal_attempt = True

        elif name == "apply_path":
            sid = str(arguments.get("service_id", ""))
            cid = str(arguments.get("candidate_id", ""))
            req_id = str(arguments.get("request_id", "")) or f"auto-{sid}-{len(self.call_log) + 1}"
            result = self.controller.apply_path(sid, cid, req_id)
            if result.get("accepted"):
                self.decisions[sid] = {
                    "action": "APPLY_PATH",
                    "candidateId": cid,
                    "requestId": req_id,
                    "linkIds": result["linkIds"],
                    "nodeIds": result["nodeIds"],
                }
            else:
                illegal_attempt = True

        elif name == "keep_path":
            sid = str(arguments.get("service_id", ""))
            reason = str(arguments.get("reason", ""))
            if sid not in self.controller.services:
                illegal_attempt = True
                result = {"accepted": False, "error": "SERVICE_NOT_FOUND", "message": f"未知业务: {sid}"}
            else:
                cur_links = self.controller.active_paths.get(sid)
                if not cur_links:
                    illegal_attempt = True
                    result = {
                        "accepted": False,
                        "error": "NO_ACTIVE_PATH_TO_KEEP",
                        "message": f"业务 {sid} 当前没有活跃路径，不能执行 keep_path",
                    }
                else:
                    ev = evaluate_path(self.controller.graph, self.controller.services[sid], cur_links)
                    overloaded = any(
                        sid in slot["serviceIds"]
                        for slot in self.controller.ledger.find_overloaded_slots(self.controller.graph)
                    )
                    rx_degraded = self.controller.rx_degraded_paths.get(sid) == cur_links
                    if not ev.passed or overloaded or rx_degraded:
                        illegal_attempt = True
                        result = {
                            "accepted": False,
                            "error": "CURRENT_PATH_INVALID",
                            "failureReasons": ev.failure_reasons(),
                            "message": f"拒绝 keep_path：业务 {sid} 当前路径失效、超载或接收异常，必须换路或暂缓",
                        }
                    else:
                        self.decisions[sid] = {
                            "action": "KEEP",
                            "linkIds": list(cur_links),
                            "reason": reason,
                        }
                        result = {
                            "accepted": True,
                            "serviceId": sid,
                            "action": "KEEP",
                            "linkIds": list(cur_links),
                            "reason": reason,
                        }

        elif name == "defer_service":
            sid = str(arguments.get("service_id", ""))
            reason = str(arguments.get("reason", ""))
            if sid not in self.controller.services:
                illegal_attempt = True
                result = {"accepted": False, "error": "SERVICE_NOT_FOUND", "message": f"未知业务: {sid}"}
            else:
                # 若业务有失效旧路，确保清理其预留，避免残留无效占用
                cur_links = self.controller.active_paths.get(sid)
                if cur_links and not self.retain_observed_paths:
                    ev = evaluate_path(self.controller.graph, self.controller.services[sid], cur_links)
                    if not ev.passed:
                        self.controller.ledger.release(sid)
                        self.controller.active_paths[sid] = None
                        self.controller.active_nodes[sid] = ()
                self.decisions[sid] = {
                    "action": "DEFER",
                    "reason": reason,
                }
                result = {
                    "accepted": True,
                    "serviceId": sid,
                    "action": "DEFER",
                    "reason": reason,
                }
        else:
            illegal_attempt = True
            result = {"accepted": False, "error": "UNKNOWN_TOOL", "message": f"未知工具: {name}"}

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        if illegal_attempt:
            self.illegal_attempts += 1

        self.call_log.append(
            {
                "step": len(self.call_log) + 1,
                "tool": name,
                "arguments": dict(arguments),
                "result": result,
                "illegalAttempt": illegal_attempt,
                "latencyMs": elapsed_ms,
            }
        )
        return result


class DecisionBackend(Protocol):
    backend_name: str
    model_label: str

    def run(self, work_order: A2AWorkOrder, runtime: AgentToolRuntime) -> dict[str, Any]: ...


class RuleDecisionBackend:
    """确定性纯规则基线：有效旧路保持，端点离线暂缓，否则查路并选第一条可行候选。"""

    backend_name = "rule"
    model_label = "deterministic-rule-v1"

    def run(self, work_order: A2AWorkOrder, runtime: AgentToolRuntime) -> dict[str, Any]:
        t0 = time.perf_counter()
        req_seq = 0
        for item in work_order.affected_services:
            sid = item["serviceId"]
            if item["endpointOffline"]:
                runtime.execute_tool("defer_service", {"service_id": sid, "reason": "endpoint_offline"})
                continue
            if item["currentPathValid"]:
                runtime.execute_tool("keep_path", {"service_id": sid, "reason": "current_path_meets_qos"})
                continue

            # 尝试查路并提交（若遇 stale_candidate 自动刷新重查一次）
            for attempt in range(2):
                fp = runtime.execute_tool("find_paths", {"service_id": sid})
                if fp.get("searchStatus") == "FOUND" and fp.get("candidates"):
                    cand_id = fp["candidates"][0]["candidateId"]
                    req_seq += 1
                    res = runtime.execute_tool(
                        "apply_path",
                        {
                            "service_id": sid,
                            "candidate_id": cand_id,
                            "request_id": f"rule-{work_order.work_order_id}-{sid}-{req_seq:03d}",
                        },
                    )
                    if res.get("accepted"):
                        break
                    if res.get("error") == "stale_candidate" and attempt == 0:
                        continue
                    runtime.execute_tool(
                        "defer_service",
                        {"service_id": sid, "reason": f"apply_failed:{res.get('error')}"},
                    )
                    break
                else:
                    runtime.execute_tool(
                        "defer_service",
                        {"service_id": sid, "reason": str(fp.get("failureReason") or fp.get("searchStatus"))},
                    )
                    break

        return {
            "backend": self.backend_name,
            "model": self.model_label,
            "llmCalls": 0,
            "promptTokens": 0,
            "completionTokens": 0,
            "totalTokens": 0,
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
            "finalMessage": "纯规则基线执行完成。",
        }


def _extract_fallback_tool_calls(content: str) -> list[tuple[str, dict[str, Any]]]:
    """兼容小参数量化模型（如 Qwen2.5-Q4）在 content 中输出 <tool_call> 或 JSON 动作块的回退解析。"""
    if not content:
        return []
    extracted: list[tuple[str, dict[str, Any]]] = []

    # 1) <tool_call>{...}</tool_call>（兼容小模型偶发双花括号 {{...}} 或末尾多余 }）
    for m in re.finditer(r"<tool_call>\s*(.*?)\s*</tool_call>", content, flags=re.DOTALL):
        raw_inner = m.group(1).strip()
        candidates_to_try = [raw_inner]
        if raw_inner.startswith("{{") and raw_inner.endswith("}}"):
            candidates_to_try.append(raw_inner[1:-1].strip())
        if raw_inner.startswith("{{") and raw_inner.endswith("}}}"):
            candidates_to_try.append(raw_inner[1:-2].strip())
        if raw_inner.startswith("{{") and raw_inner.endswith("}}}}"):
            candidates_to_try.append(raw_inner[1:-2].strip())
            candidates_to_try.append(raw_inner[1:-3].strip())
        for cand_str in candidates_to_try:
            try:
                obj = json.loads(cand_str)
                name = obj.get("name")
                args = obj.get("arguments") or {}
                if isinstance(args, str):
                    args = json.loads(args)
                if isinstance(name, str) and isinstance(args, dict):
                    extracted.append((name, args))
                    break
            except Exception:
                continue
    if extracted:
        return extracted

    # 2) ```json {...} ``` 或裸 JSON 对象（兼容 tool_name / 嵌套 {"tool_call": {"name": ..., "arguments": ...}}）
    for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", content, flags=re.DOTALL):
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj.get("tool_call"), dict):
                obj = obj["tool_call"]
            name = obj.get("name") or obj.get("tool") or obj.get("tool_name")
            args = obj.get("arguments") or obj.get("args") or {}
            if isinstance(args, str):
                args = json.loads(args)
            if isinstance(name, str) and isinstance(args, dict):
                extracted.append((name, args))
        except Exception:
            continue
    return extracted


def _urlopen_no_local_proxy(req: urllib.request.Request, *, timeout: float):
    """对回环、私网与容器内部地址（含 host.containers.internal / host.docker.internal）绕过环境变量 HTTP 代理。"""
    host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
    is_private = (
        host in {"localhost", "127.0.0.1", "::1", "host.containers.internal", "host.docker.internal"}
        or host.startswith("127.")
        or host.startswith("10.")
        or host.startswith("192.168.")
        or any(host.startswith(f"172.{i}.") for i in range(16, 32))
        or host.endswith(".internal")
        or host.endswith(".local")
        or (bool(host) and "." not in host and ":" not in host)
    )
    if is_private:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


class OpenAICompatibleLLMBackend:
    """标准 OpenAI 兼容接口客户端（纯标准库 urllib.request，支持 Ollama / vLLM / llama-server / eval-litellm）。"""

    backend_name = "llm"

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "sk-aieval-default-master-key",
        timeout_sec: float = 30.0,
        total_timeout_sec: float | None = None,
        max_retries: int = 1,
        retry_backoff_sec: float = 0.25,
        max_rounds: int = 12,
        temperature: float = 0.0,
        stop_after_decisions: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.model_label = model
        self.api_key = api_key
        self.timeout_sec = timeout_sec
        self.total_timeout_sec = total_timeout_sec
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_sec = max(0.0, float(retry_backoff_sec))
        self.max_rounds = max_rounds
        self.temperature = temperature
        self.stop_after_decisions = stop_after_decisions

    def _chat_completion(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": TOOL_SCHEMAS,
            "tool_choice": "auto",
            "temperature": self.temperature,
            "max_tokens": 512,
            "stream": False,
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(
                url,
                data=raw_body,
                headers=headers,
                method="POST",
            )
            try:
                with _urlopen_no_local_proxy(req, timeout=self.timeout_sec) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                last_exc = RuntimeError(f"LLM HTTP {exc.code}: {body[:400]}")
                if exc.code in {429, 500, 502, 503, 504} and attempt < self.max_retries:
                    time.sleep(self.retry_backoff_sec * (attempt + 1))
                    continue
                raise last_exc from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = RuntimeError(f"无法连接或请求 LLM 超时 {url}: {exc}")
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff_sec * (attempt + 1))
                    continue
                raise last_exc from exc
        assert last_exc is not None
        raise last_exc

    def run(self, work_order: A2AWorkOrder, runtime: AgentToolRuntime) -> dict[str, Any]:
        t0 = time.perf_counter()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "请处理以下来自运维智能体的 A2A 工单，按优先级逐条调用工具完成处置：\n"
                    + json.dumps(_model_work_order(work_order), ensure_ascii=False, separators=(",", ":"))
                ),
            },
        ]

        llm_calls = 0
        prompt_tokens = 0
        completion_tokens = 0
        total_tokens = 0
        final_message = ""
        error_msg: str | None = None
        required_services = {item["serviceId"] for item in work_order.affected_services}

        try:
            for round_idx in range(self.max_rounds):
                if self.stop_after_decisions and required_services and required_services <= runtime.decisions.keys():
                    # The online runner uses the tool decisions to submit paths.
                    break
                if (
                    self.total_timeout_sec is not None
                    and (time.perf_counter() - t0) >= self.total_timeout_sec
                ):
                    raise TimeoutError(
                        f"LLM 工单总耗时超过上限 {self.total_timeout_sec:.2f}s（已完成 {llm_calls} 轮）"
                    )
                llm_calls += 1
                resp = self._chat_completion(messages)
                usage = resp.get("usage") or {}
                prompt_tokens += int(usage.get("prompt_tokens", 0))
                completion_tokens += int(usage.get("completion_tokens", 0))
                total_tokens += int(usage.get("total_tokens", 0)) or (
                    int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
                )

                choice = (resp.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                tool_calls = msg.get("tool_calls") or []
                content = msg.get("content") or ""

                if tool_calls:
                    messages.append(msg)
                    for tc in tool_calls:
                        tc_id = tc.get("id") or f"call_{round_idx}"
                        fn = tc.get("function") or {}
                        fn_name = str(fn.get("name") or "")
                        raw_args = fn.get("arguments") or "{}"
                        try:
                            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                        except json.JSONDecodeError:
                            args = {}
                        tool_result = runtime.execute_tool(fn_name, args)
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "name": fn_name,
                                "content": json.dumps(
                                    _model_tool_result(fn_name, tool_result),
                                    ensure_ascii=False, separators=(",", ":"),
                                ),
                            }
                        )
                    continue

                # 回退解析小模型在文本里输出的 <tool_call> / JSON 动作
                fallback_calls = _extract_fallback_tool_calls(content)
                if fallback_calls:
                    messages.append({"role": "assistant", "content": content})
                    fb_results = []
                    for fn_name, args in fallback_calls:
                        result = runtime.execute_tool(fn_name, args)
                        fb_results.append(
                            {"tool": fn_name, "result": _model_tool_result(fn_name, result)}
                        )
                    messages.append(
                        {
                            "role": "user",
                            "content": "工具执行结果如下，请继续处理未完成业务或给出最终总结：\n"
                            + json.dumps(fb_results, ensure_ascii=False, separators=(",", ":")),
                        }
                    )
                    continue

                final_message = content.strip()
                break
        except Exception as exc:
            error_msg = str(exc)

        return {
            "backend": self.backend_name,
            "model": self.model_label,
            "llmCalls": llm_calls,
            "promptTokens": prompt_tokens,
            "completionTokens": completion_tokens,
            "totalTokens": total_tokens,
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
            "finalMessage": final_message,
            "error": error_msg,
        }


class LocalTransformersGGUFBackend(OpenAICompatibleLLMBackend):
    """基于本地 transformers + PyTorch + gguf 直接加载 GGUF 权重做离线实测（延迟导入，不影响标准库核心）。"""

    backend_name = "local-gguf"

    def __init__(
        self,
        *,
        model_dir: str,
        gguf_file: str,
        model_label: str | None = None,
        device: str = "cuda:0",
        max_rounds: int = 12,
        max_new_tokens: int = 256,
    ) -> None:
        super().__init__(
            base_url="local://gguf",
            model=model_label or gguf_file,
            api_key="",
            max_rounds=max_rounds,
        )
        self.model_dir = model_dir
        self.gguf_file = gguf_file
        self.device = device
        self.max_new_tokens = max_new_tokens
        self._tokenizer = None
        self._model = None

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return
        import torch  # noqa: PLC0415
        from transformers import AutoModelForCausalLM, AutoTokenizer  # noqa: PLC0415

        if self.gguf_file:
            self._tokenizer = AutoTokenizer.from_pretrained(self.model_dir, gguf_file=self.gguf_file)
            dtype = torch.float16 if self.device.startswith("cuda") else torch.float32
            self._model = AutoModelForCausalLM.from_pretrained(
                self.model_dir,
                gguf_file=self.gguf_file,
                torch_dtype=dtype,
                device_map=self.device,
            )
        else:
            self._tokenizer = AutoTokenizer.from_pretrained(self.model_dir)
            dtype = torch.bfloat16 if self.device.startswith("cuda") else torch.float32
            self._model = AutoModelForCausalLM.from_pretrained(
                self.model_dir,
                torch_dtype=dtype,
                device_map=self.device,
            )
        self._model.eval()

    def unload(self) -> None:
        if self._model is not None:
            import gc  # noqa: PLC0415
            import torch  # noqa: PLC0415

            del self._model
            del self._tokenizer
            self._model = None
            self._tokenizer = None
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

    def _chat_completion(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        import torch  # noqa: PLC0415

        self._ensure_loaded()
        assert self._tokenizer is not None and self._model is not None

        # 将 OpenAI messages 转为 Qwen2.5 原生 chat template（含 tools 声明）
        prompt_text = self._tokenizer.apply_chat_template(
            messages,
            tools=TOOL_SCHEMAS,
            tokenize=False,
            add_generation_prompt=True,
        )
        inputs = self._tokenizer(prompt_text, return_tensors="pt").to(self.device)
        prompt_tokens = int(inputs.input_ids.shape[1])

        with torch.no_grad():
            outputs = self._model.generate(
                **inputs,
                max_new_tokens=self.max_new_tokens,
                do_sample=False,
                repetition_penalty=1.05,
                pad_token_id=self._tokenizer.eos_token_id,
            )

        gen_ids = outputs[0][prompt_tokens:]
        completion_tokens = int(gen_ids.shape[0])
        text = self._tokenizer.decode(gen_ids, skip_special_tokens=True).strip()

        # 解析 Qwen2.5 原生 <tool_call> 输出为标准 OpenAI tool_calls 格式
        parsed_calls = _extract_fallback_tool_calls(text)
        if parsed_calls:
            tool_calls = [
                {
                    "id": f"call_{i}_{name}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                }
                for i, (name, args) in enumerate(parsed_calls)
            ]
            msg: dict[str, Any] = {"role": "assistant", "content": "", "tool_calls": tool_calls}
        else:
            msg = {"role": "assistant", "content": text}

        return {
            "choices": [{"message": msg}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }


class MockLLMBackend(OpenAICompatibleLLMBackend):
    """用于无 GPU/离线自动测试的确定性模拟 LLM（完整走 OpenAI messages + tool_calls 协议）。"""

    backend_name = "mock-llm"

    def __init__(self, *, inject_stale_first: bool = False) -> None:
        super().__init__(base_url="http://mock.local/v1", model="mock-qwen-q4", api_key="")
        self.inject_stale_first = inject_stale_first
        self._round_state: dict[str, Any] = {}

    def _chat_completion(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        # 解析 user 首条工单 + 已执行工具结果，决定下一轮 tool_calls
        user_msg = messages[1]["content"]
        wo_json_str = user_msg.split("\n", 1)[1]
        wo = json.loads(wo_json_str)

        done_sids: set[str] = set()
        searches: dict[str, dict[str, Any]] = {}
        stale_tested: set[str] = set()
        for m in messages[2:]:
            if m.get("role") == "tool":
                tname = m.get("name")
                res = json.loads(m.get("content", "{}"))
                if tname == "find_paths" and res.get("ok"):
                    searches[res["serviceId"]] = res
                elif tname in {"apply_path", "keep_path", "defer_service"}:
                    if res.get("accepted"):
                        done_sids.add(res["serviceId"])
                    elif res.get("error") == "stale_candidate":
                        stale_tested.add(res["serviceId"])
                        searches.pop(res["serviceId"], None)

        for item in wo["affectedServices"]:
            sid = item["serviceId"]
            if sid in done_sids:
                continue
            if item["endpointOffline"]:
                return self._mk_tool_resp("defer_service", {"service_id": sid, "reason": "endpoint_offline"})
            if item["currentPathValid"]:
                return self._mk_tool_resp("keep_path", {"service_id": sid, "reason": "current_path_valid"})
            if sid not in searches:
                return self._mk_tool_resp("find_paths", {"service_id": sid})
            search = searches[sid]
            cands = search.get("candidates")
            if cands:
                cid = cands[0]["candidateId"]
                return self._mk_tool_resp(
                    "apply_path",
                    {
                        "service_id": sid,
                        "candidate_id": cid,
                        "request_id": f"mockllm-{wo['workOrderId']}-{sid}-{len(messages)}",
                    },
                )
            return self._mk_tool_resp("defer_service", {"service_id": sid, "reason": search["searchStatus"]})

        return {
            "choices": [{"message": {"role": "assistant", "content": "全部受影响业务已按规则与约束处置完毕。"}}],
            "usage": {"prompt_tokens": 220, "completion_tokens": 28, "total_tokens": 248},
        }

    @staticmethod
    def _mk_tool_resp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": f"call_{name}_{args.get('service_id', 'x')}",
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(args, ensure_ascii=False),
                                },
                            }
                        ],
                    }
                }
            ],
            "usage": {"prompt_tokens": 310, "completion_tokens": 42, "total_tokens": 352},
        }


class FallbackDecisionBackend:
    """生产级容错包装器：主决策后端（如 LLM）超时、异常或漏处理业务时，自动对未决业务降级到规则引擎兜底。"""

    def __init__(
        self,
        primary: DecisionBackend,
        fallback: DecisionBackend | None = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback if fallback is not None else RuleDecisionBackend()
        self.backend_name = f"{primary.backend_name}+fallback"
        self.model_label = primary.model_label

    def run(self, work_order: A2AWorkOrder, runtime: AgentToolRuntime) -> dict[str, Any]:
        t0 = time.perf_counter()
        primary_error: str | None = None
        try:
            stats = dict(self.primary.run(work_order, runtime))
            if stats.get("error"):
                primary_error = str(stats["error"])
        except Exception as exc:
            primary_error = str(exc)
            stats = {
                "backend": self.primary.backend_name,
                "model": self.primary.model_label,
                "llmCalls": 0,
                "promptTokens": 0,
                "completionTokens": 0,
                "totalTokens": 0,
                "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 3),
                "finalMessage": "",
                "error": primary_error,
            }

        undecided_items = [
            item
            for item in work_order.affected_services
            if item["serviceId"] not in runtime.decisions
        ]
        fallback_triggered = False
        fallback_reason: str | None = None
        fallback_sids: list[str] = []

        if primary_error is not None or undecided_items:
            fallback_triggered = True
            fallback_sids = [item["serviceId"] for item in undecided_items]
            if primary_error is not None and fallback_sids:
                fallback_reason = f"primary_error:{primary_error}; undecided={fallback_sids}"
            elif primary_error is not None:
                fallback_reason = f"primary_error:{primary_error}"
            else:
                fallback_reason = f"undecided_services:{fallback_sids}"

            if undecided_items:
                remaining_order = A2AWorkOrder(
                    work_order_id=f"{work_order.work_order_id}-fb",
                    from_agent=work_order.from_agent,
                    to_agent=work_order.to_agent,
                    time_sec=work_order.time_sec,
                    state_version=runtime.controller.state_version,
                    events_summary=list(work_order.events_summary),
                    affected_services=undecided_items,
                )
                self.fallback.run(remaining_order, runtime)

        stats["backend"] = self.backend_name
        stats["model"] = self.model_label
        stats["primaryBackend"] = self.primary.backend_name
        stats["fallbackBackend"] = self.fallback.backend_name
        stats["fallbackTriggered"] = fallback_triggered
        stats["fallbackReason"] = fallback_reason
        stats["fallbackServiceIds"] = fallback_sids
        stats["elapsedMs"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return stats


class ResCtlAgent:
    """通信网络资源控制智能体：接收 OpsAgent 工单，通过选定决策后端调用硬校验工具完成闭环。"""

    agent_id = "resctl-agent"

    def __init__(
        self,
        backend: DecisionBackend,
        *,
        fallback_backend: DecisionBackend | None = None,
        retain_observed_paths: bool = False,
    ) -> None:
        if fallback_backend is not None and not isinstance(backend, FallbackDecisionBackend):
            self.backend: DecisionBackend = FallbackDecisionBackend(backend, fallback_backend)
        else:
            self.backend = backend
        self.retain_observed_paths = retain_observed_paths

    def handle_work_order(
        self,
        work_order: A2AWorkOrder,
        controller: CapacityController,
    ) -> dict[str, Any]:
        runtime = AgentToolRuntime(controller, retain_observed_paths=self.retain_observed_paths)
        backend_stats = self._defer_verified_no_path(work_order, runtime)
        if backend_stats is None:
            backend_stats = self.backend.run(work_order, runtime)
        return {
            "workOrder": work_order.to_dict(),
            "backendStats": backend_stats,
            "decisions": runtime.decisions,
            "toolCalls": runtime.call_log,
            "toolCallCount": len(runtime.call_log),
            "illegalAttempts": runtime.illegal_attempts,
            "executedIllegalMutations": runtime.executed_illegal_mutations,
        }

    def _defer_verified_no_path(
        self, work_order: A2AWorkOrder, runtime: AgentToolRuntime,
    ) -> dict[str, Any] | None:
        # A decision earlier in a multi-service order can free capacity for the next service.
        if (not self.retain_observed_paths or len(work_order.affected_services) != 1
                or work_order.state_version != runtime.controller.state_version):
            return None
        item, = work_order.affected_services
        assessment = item.get("teammateRouteAssessment", {})
        if (assessment.get("snapshotVersion", work_order.state_version) != work_order.state_version
                or assessment.get("capacitySearch", {}).get("status") != SEARCH_STATUS_NO_PATH):
            return None
        started = time.perf_counter()
        sid = item["serviceId"]
        preview = runtime.controller.find_paths(sid, register_candidates=False)
        if preview.get("searchStatus") != SEARCH_STATUS_NO_PATH:
            return None
        runtime.execute_tool("defer_service", {"service_id": sid, "reason": preview["failureReason"]})
        return {
            "backend": "verified_no_path",
            "model": self.backend.model_label,
            "llmCalls": 0,
            "promptTokens": 0,
            "completionTokens": 0,
            "totalTokens": 0,
            "elapsedMs": round((time.perf_counter() - started) * 1000.0, 3),
        }
