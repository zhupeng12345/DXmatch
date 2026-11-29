"""M4-2 官方仿真环境公开 HTTP API 适配层（纯 Python 标准库）。

严格对齐 `data/仿真环境-参赛包/doc/仿真软件接口.md`：
1. 统一包络：`{"code": 0, "msg": "ok", "data": {...}, "time": "...", "tsUs": ...}`；
2. 鉴权与身份：请求头 `X-Open-Token`、`X-Agent-Id`（OpsAgent 与 ResCtlAgent 清晰分离）；
3. 频控与超时重试：默认 6 秒超时；遇错误码 `1005`（频控）/`2000` 或瞬时超时自动退避重试，
   并携带 `X-Retry-Of` 请求头，不计入冗余调用；
4. 幂等提交：`POST /api/open/v1/services/{serviceId}/path` 与 `POST /api/open/v1/simulation/start`
   使用 `{agentId}-{YYYYMMddHHmmss}-{seq:03d}` 构造 <=64 字符 `requestId`，采用纯链路段序列
   `segments=[{"type": "link", "id": "..."}]`；
5. 双智能体闭环：复用离线已通过 35 项单测与 32/32 盲测的 `OpsAgent`、`ResCtlAgent`、
   `CapacityController` 与 `FallbackDecisionBackend`，实现“感知 → 决策 → 下发”在线闭环。
"""

from __future__ import annotations

import datetime
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .agents import (
    DecisionBackend,
    FallbackDecisionBackend,
    OpsAgent,
    ResCtlAgent,
    RuleDecisionBackend,
)
from .capacity import (
    CAPACITY_MODE_UNDIRECTED,
    PRIORITY_POLICY_ONLY,
    CapacityController,
    service_priority_key,
)
from .data_loader import Link, LinkParams, Node, Position, QoSRequirement, ScriptEvent, Service
from .graph import NetworkGraph
from .qos import evaluate_path


class SimulatorAPIError(RuntimeError):
    """官方仿真软件接口返回非 0 错误码或 HTTP 异常。"""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        http_status: int | None = None,
        endpoint: str = "",
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.endpoint = endpoint
        self.data = data


def _make_request_id(agent_id: str, seq: int) -> str:
    """按官方建议格式构造 <=64 字符幂等 requestId: `{agentId}-{YYYYMMddHHmmss}-{三位序号}`。"""
    prefix = (agent_id or "agt").strip()[:24]
    ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    return f"{prefix}-{ts}-{seq:03d}"[:64]


class OfficialSimulatorClient:
    """官方仿真平台 HTTP+JSON 客户端（Base URL: `http://{ip}:10100`，前缀 `/api/open/v1`）。"""

    def __init__(
        self,
        *,
        base_url: str,
        open_token: str = "",
        default_agent_id: str = "ops-agent",
        timeout_sec: float = 6.0,
        max_retries: int = 3,
        retry_backoff_sec: float = 0.5,
    ) -> None:
        cleaned = base_url.rstrip("/")
        if cleaned.endswith("/api/open/v1"):
            cleaned = cleaned[: -len("/api/open/v1")]
        self.base_url = cleaned
        self.api_prefix = f"{self.base_url}/api/open/v1"
        self.open_token = open_token
        self.default_agent_id = default_agent_id[:64]
        self.timeout_sec = float(timeout_sec)
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_sec = max(0.05, float(retry_backoff_sec))

        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        self._req_seq = 0
        self.api_call_count = 0
        self.retry_count = 0
        self.rate_limit_hits = 0
        self.call_log: list[dict[str, Any]] = []

    def next_request_id(self, agent_id: str | None = None) -> str:
        self._req_seq += 1
        return _make_request_id(agent_id or self.default_agent_id, self._req_seq)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        agent_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        url = f"{self.api_prefix}{path}"
        if params:
            filtered = {k: v for k, v in params.items() if v is not None}
            if filtered:
                url = f"{url}?{urllib.parse.urlencode(filtered)}"

        aid = (agent_id or self.default_agent_id)[:64]
        retry_tag = correlation_id or (
            str(body.get("requestId")) if isinstance(body, dict) and body.get("requestId") else self.next_request_id(aid)
        )
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            headers = {
                "Accept": "application/json",
                "X-Agent-Id": aid,
            }
            if self.open_token:
                headers["X-Open-Token"] = self.open_token
            if raw_body is not None:
                headers["Content-Type"] = "application/json"
            if attempt > 0:
                headers["X-Retry-Of"] = retry_tag[:64]
                self.retry_count += 1

            req = urllib.request.Request(url, data=raw_body, headers=headers, method=method.upper())
            t0 = time.perf_counter()
            self.api_call_count += 1
            try:
                host = urllib.parse.urlparse(url).hostname or ""
                is_private = (
                    host in {"localhost", "127.0.0.1", "::1"}
                    or host.startswith("127.")
                    or host.startswith("10.")
                    or host.startswith("192.168.")
                    or any(host.startswith(f"172.{i}.") for i in range(16, 32))
                )
                ctx_resp = (
                    self._opener.open(req, timeout=self.timeout_sec)
                    if is_private
                    else urllib.request.urlopen(req, timeout=self.timeout_sec)
                )
                with ctx_resp as resp:
                    status_code = getattr(resp, "status", 200)
                    payload = json.loads(resp.read().decode("utf-8"))
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                code = int(payload.get("code", -1))
                self.call_log.append(
                    {
                        "method": method.upper(),
                        "path": path,
                        "agentId": aid,
                        "attempt": attempt + 1,
                        "retryOf": headers.get("X-Retry-Of"),
                        "httpStatus": status_code,
                        "code": code,
                        "latencyMs": latency_ms,
                    }
                )
                if code == 0:
                    return payload
                if code == 1005:
                    self.rate_limit_hits += 1
                last_exc = SimulatorAPIError(
                    f"仿真接口 {method} {path} 返回错误码 {code}: {payload.get('msg')}",
                    code=code,
                    http_status=status_code,
                    endpoint=path,
                    data=payload.get("data"),
                )
                # 1005 触发频控 / 2000 内部瞬时错误 -> 退避重试并附 X-Retry-Of
                if code in {1005, 2000} and attempt < self.max_retries:
                    time.sleep(self.retry_backoff_sec * (2**attempt))
                    continue
                raise last_exc
            except urllib.error.HTTPError as exc:
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                err_text = exc.read().decode("utf-8", errors="replace")[:400]
                self.call_log.append(
                    {
                        "method": method.upper(),
                        "path": path,
                        "agentId": aid,
                        "attempt": attempt + 1,
                        "retryOf": headers.get("X-Retry-Of"),
                        "httpStatus": exc.code,
                        "code": None,
                        "latencyMs": latency_ms,
                        "error": err_text,
                    }
                )
                last_exc = SimulatorAPIError(
                    f"仿真接口 HTTP {exc.code} ({method} {path}): {err_text}",
                    http_status=exc.code,
                    endpoint=path,
                )
                if exc.code in {429, 500, 502, 503, 504} and attempt < self.max_retries:
                    if exc.code == 429:
                        self.rate_limit_hits += 1
                    time.sleep(self.retry_backoff_sec * (2**attempt))
                    continue
                raise last_exc from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                self.call_log.append(
                    {
                        "method": method.upper(),
                        "path": path,
                        "agentId": aid,
                        "attempt": attempt + 1,
                        "retryOf": headers.get("X-Retry-Of"),
                        "httpStatus": None,
                        "code": None,
                        "latencyMs": latency_ms,
                        "error": str(exc),
                    }
                )
                last_exc = SimulatorAPIError(
                    f"无法连接或超时 ({method} {path}): {exc}",
                    endpoint=path,
                )
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff_sec * (2**attempt))
                    continue
                raise last_exc from exc

        assert last_exc is not None
        raise last_exc

    def get_time(self, *, agent_id: str | None = None) -> dict[str, Any]:
        return self._request("GET", "/time", agent_id=agent_id)["data"]

    def get_topology(
        self,
        *,
        node_type: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        return self._request("GET", "/topology", params={"type": node_type}, agent_id=agent_id)["data"]

    def get_links(
        self,
        *,
        node_id: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 500,
        agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/links",
            params={"nodeId": node_id, "status": status, "page": page, "size": size},
            agent_id=agent_id,
        )["data"]
        return list(data.get("links") or [])

    def get_services(
        self,
        *,
        status: str | None = None,
        node_id: str | None = None,
        page: int = 1,
        size: int = 500,
        agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/services",
            params={"status": status, "nodeId": node_id, "page": page, "size": size},
            agent_id=agent_id,
        )["data"]
        return list(data.get("services") or [])

    def get_service_detail(self, service_id: str, *, agent_id: str | None = None) -> dict[str, Any]:
        return self._request("GET", f"/services/{service_id}", agent_id=agent_id)["data"]

    def get_service_path(self, service_id: str, *, agent_id: str | None = None) -> dict[str, Any]:
        return self._request("GET", f"/services/{service_id}/path", agent_id=agent_id)["data"]

    def set_service_path(
        self,
        *,
        service_id: str,
        src_node_id: str,
        dst_node_id: str,
        link_ids: Sequence[str],
        request_id: str | None = None,
        agent_id: str = "resctl-agent",
    ) -> dict[str, Any]:
        req_id = (request_id or self.next_request_id(agent_id))[:64]
        body = {
            "requestId": req_id,
            "srcNodeId": src_node_id,
            "dstNodeId": dst_node_id,
            "segments": [{"type": "link", "id": str(lid)} for lid in link_ids],
        }
        return self._request(
            "POST",
            f"/services/{service_id}/path",
            body=body,
            agent_id=agent_id,
            correlation_id=req_id,
        )["data"]

    def poll_events(
        self,
        *,
        since_ts_us: int = 0,
        limit: int = 100,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/events",
            params={"sinceTsUs": since_ts_us, "limit": limit},
            agent_id=agent_id,
        )["data"]

    def start_simulation(
        self,
        *,
        suite_id: str,
        scenario_id: str,
        script_id: str,
        request_id: str | None = None,
        agent_id: str = "ops-agent",
    ) -> dict[str, Any]:
        req_id = (request_id or self.next_request_id(agent_id))[:64]
        body = {
            "requestId": req_id,
            "suiteId": suite_id,
            "scenarioId": scenario_id,
            "scriptId": script_id,
        }
        return self._request(
            "POST",
            "/simulation/start",
            body=body,
            agent_id=agent_id,
            correlation_id=req_id,
        )["data"]


def _extract_link_ids_from_path(path_obj: dict[str, Any] | None) -> tuple[str, ...] | None:
    if not path_obj or not isinstance(path_obj, dict):
        return None
    segments = path_obj.get("segments") or []
    link_ids = [
        str(seg["id"])
        for seg in segments
        if isinstance(seg, dict) and seg.get("type") == "link" and seg.get("id")
    ]
    return tuple(link_ids) if link_ids else None


def _parse_online_node(raw: dict[str, Any]) -> Node:
    pos = raw.get("position") or {}
    return Node(
        node_id=str(raw["nodeId"]),
        name=str(raw.get("name") or raw["nodeId"]),
        node_type=str(raw.get("nodeType") or "uav"),
        ip=str(raw.get("ip") or ""),
        mask=str(raw.get("mask") or "255.255.255.0"),
        position=Position(x=float(pos.get("x", 0.0)), y=float(pos.get("y", 0.0))),
        status=str(raw.get("status") or "online"),
    )


def _parse_online_link(raw: dict[str, Any]) -> Link:
    p = raw.get("params") or {}
    params = LinkParams(
        bandwidth_bps=int(round(float(p.get("bandwidthBps", 0)))),
        delay_ms=float(p.get("delayMs", 0.0)),
        jitter_ms=float(p.get("jitterMs", 0.0)),
        ber=float(p.get("ber", 0.0)),
        packet_loss_rate=float(p.get("packetLossRate", 0.0)),
    )
    return Link(
        link_id=str(raw["linkId"]),
        link_type=str(raw.get("linkType") or "unknown"),
        src_node_id=str(raw["srcNodeId"]),
        dst_node_id=str(raw["dstNodeId"]),
        params=params,
        status=str(raw.get("status") or "up"),
    )


def _infer_service_category(raw: dict[str, Any]) -> str:
    if raw.get("category"):
        return str(raw["category"])
    sid = str(raw.get("serviceId") or "")
    if sid.upper().startswith("TSV"):
        return "test"
    if sid.upper().startswith("BG") or sid.upper().startswith("BSV"):
        return "background"
    return "test"


def _parse_online_service(raw: dict[str, Any]) -> Service:
    req = raw.get("requirement") or {}
    return Service(
        service_id=str(raw["serviceId"]),
        category=_infer_service_category(raw),
        service_type=str(raw.get("serviceType") or "data"),
        src_node_id=str(raw["srcNodeId"]),
        dst_node_id=str(raw["dstNodeId"]),
        priority=int(raw.get("priority", 1)),
        requirement=QoSRequirement(
            bandwidth_bps=int(round(float(req.get("bandwidthBps", 0)))),
            delay_ms=float(req.get("delayMs", 1e9)),
            jitter_ms=float(req.get("jitterMs", 1e9)),
            ber=float(req.get("ber", 1.0)),
            packet_loss_rate=float(req.get("packetLossRate", 1.0)),
        ),
        start_at_sec=float(raw.get("startAtSec", 0.0)),
    )


def check_actual_rx_violations(
    service: Service,
    actual: dict[str, Any] | None,
    *,
    bw_margin_ratio: float = 0.90,
) -> list[str]:
    """检查在线接收端 `actual` 秒级实测统计是否劣化（M5-1 可继续精调阈值）。"""
    if not actual or not isinstance(actual, dict):
        return []
    violations: list[str] = []
    req = service.requirement
    if "avgDelayMs" in actual and actual["avgDelayMs"] is not None:
        val = float(actual["avgDelayMs"])
        if val > req.delay_ms:
            violations.append(f"RX_DELAY_EXCEEDED: actual={val:.2f}ms > limit={req.delay_ms:.2f}ms")
    if "jitterMs" in actual and actual["jitterMs"] is not None:
        val = float(actual["jitterMs"])
        if val > req.jitter_ms:
            violations.append(f"RX_JITTER_EXCEEDED: actual={val:.2f}ms > limit={req.jitter_ms:.2f}ms")
    if "packetLossRate" in actual and actual["packetLossRate"] is not None:
        val = float(actual["packetLossRate"])
        if val > req.packet_loss_rate:
            violations.append(
                f"RX_LOSS_EXCEEDED: actual={val:.4f} > limit={req.packet_loss_rate:.4f}"
            )
    if "effBwBps" in actual and actual["effBwBps"] is not None and req.bandwidth_bps > 0:
        val = float(actual["effBwBps"])
        if val < req.bandwidth_bps * bw_margin_ratio:
            violations.append(
                f"RX_BW_BELOW_REQ: actual={val:.0f}bps < {bw_margin_ratio:.2f}*req({req.bandwidth_bps}bps)"
            )
    return violations


@dataclass
class OnlineRunnerConfig:
    capacity_mode: str = CAPACITY_MODE_UNDIRECTED
    priority_policy: str = PRIORITY_POLICY_ONLY
    poll_interval_sec: float = 1.0
    max_ticks: int = 30
    duration_sec: float | None = None
    max_candidates: int = 3
    max_expansions: int = 5000
    max_hops: int = 16
    manage_categories: tuple[str, ...] = ("test", "background")
    enable_rx_trigger: bool = False
    rx_bw_margin_ratio: float = 0.90
    stop_when_no_active_services: bool = False
    out_dir: Path | None = None


class OnlineClosedLoopRunner:
    """官方仿真环境在线闭环执行器：感知（OpsAgent）→ 决策（ResCtlAgent）→ 路径下发。"""

    def __init__(
        self,
        client: OfficialSimulatorClient,
        backend: DecisionBackend,
        *,
        fallback_backend: DecisionBackend | None = None,
        config: OnlineRunnerConfig | None = None,
    ) -> None:
        self.client = client
        self.config = config or OnlineRunnerConfig()
        self.ops_agent = OpsAgent()
        effective_backend = backend
        if fallback_backend is not None and not isinstance(backend, FallbackDecisionBackend):
            effective_backend = FallbackDecisionBackend(backend, fallback_backend)
        self.resctl_agent = ResCtlAgent(effective_backend)

        self.controller: CapacityController | None = None
        self.service_status: dict[str, str] = {}
        self.service_actuals: dict[str, dict[str, Any]] = {}
        self.last_seen_service_ids: set[str] = set()
        self.since_ts_us: int = 0
        self.t0_ts_us: int | None = None
        self.instance_id: str | None = None
        self.tick_logs: list[dict[str, Any]] = []
        self.submission_logs: list[dict[str, Any]] = []
        self._event_seq = 0

    def sync_snapshot(self) -> CapacityController:
        """从官方仿真平台拉取最新全量拓扑、链路参数与活跃业务状态，重建内存 CapacityController。"""
        topo = self.client.get_topology(agent_id=self.ops_agent.agent_id)
        links_raw = self.client.get_links(agent_id=self.ops_agent.agent_id)
        services_raw = self.client.get_services(agent_id=self.ops_agent.agent_id)

        nodes_map = {n.node_id: n for n in (_parse_online_node(item) for item in (topo.get("nodes") or []))}
        links_map = {l.link_id: l for l in (_parse_online_link(item) for item in links_raw)}
        graph = NetworkGraph(
            scenario_id=self.instance_id or "online",
            area={},
            nodes=nodes_map,
            links=links_map,
        )

        services_map: dict[str, Service] = {}
        initial_paths: dict[str, tuple[str, ...]] = {}
        self.service_status.clear()
        self.service_actuals.clear()

        for s_item in services_raw:
            sid = str(s_item["serviceId"])
            status = str(s_item.get("status") or "running")
            self.service_status[sid] = status
            if status in {"stopped", "finished"}:
                continue
            detail = self.client.get_service_detail(sid, agent_id=self.ops_agent.agent_id)
            svc = _parse_online_service(detail)
            services_map[sid] = svc
            if isinstance(detail.get("actual"), dict):
                self.service_actuals[sid] = dict(detail["actual"])
            path_links = _extract_link_ids_from_path(detail.get("path"))
            if path_links:
                initial_paths[sid] = path_links

        prev_version = self.controller.state_version if self.controller is not None else 0
        ctrl = CapacityController(
            graph=graph,
            services=services_map,
            capacity_mode=self.config.capacity_mode,
            priority_policy=self.config.priority_policy,
            max_candidates=self.config.max_candidates,
            max_expansions=self.config.max_expansions,
            max_hops=self.config.max_hops,
        )
        ctrl.state_version = prev_version + 1

        # 按优先级登记在线已有路径的带宽预留（保持与仿真器现状一致）
        for sid in sorted(
            initial_paths.keys(),
            key=lambda s: service_priority_key(services_map[s], self.config.priority_policy),
        ):
            links_tuple = initial_paths[sid]
            svc = services_map[sid]
            ev = evaluate_path(ctrl.graph, svc, links_tuple, require_simple=True)
            if not ev.structural_errors:
                ctrl.ledger.reserve_path(ctrl.graph, svc, ev.link_ids, ev.node_ids)
                ctrl.active_paths[sid] = ev.link_ids
                ctrl.active_nodes[sid] = ev.node_ids
            else:
                ctrl.active_paths[sid] = links_tuple
                ctrl.active_nodes[sid] = ev.node_ids

        self.controller = ctrl
        return ctrl

    def _convert_online_events(self, raw_events: Sequence[dict[str, Any]]) -> list[ScriptEvent]:
        converted: list[ScriptEvent] = []
        for raw in raw_events:
            self._event_seq += 1
            ts_us = int(raw.get("tsUs") or 0)
            rel_sec = (
                max(0, int((ts_us - self.t0_ts_us) // 1_000_000))
                if (self.t0_ts_us is not None and ts_us >= self.t0_ts_us)
                else self._event_seq
            )
            ev_type = str(raw.get("type") or "unknown")
            payload = dict(raw.get("payload") or {})
            payload["eventId"] = raw.get("eventId")
            payload["tsUs"] = ts_us
            converted.append(
                ScriptEvent(
                    index=self._event_seq,
                    time=rel_sec,
                    event_type=ev_type,
                    attrs=payload,
                )
            )
        return converted

    def _select_target_services(
        self,
        ctrl: CapacityController,
        raw_events: Sequence[dict[str, Any]],
        *,
        is_initial_tick: bool,
    ) -> tuple[list[str], set[str], dict[str, list[str]]]:
        managed_cats = set(self.config.manage_categories)
        managed_sids = [
            sid for sid, svc in ctrl.services.items() if svc.category in managed_cats
        ]
        newly_added = {sid for sid in managed_sids if sid not in self.last_seen_service_ids}
        self.last_seen_service_ids.update(managed_sids)

        changed_links: set[str] = set()
        changed_nodes: set[str] = set()
        changed_services: set[str] = set()
        has_recovery = False

        for raw in raw_events:
            ev_type = str(raw.get("type") or "")
            payload = raw.get("payload") or {}
            if ev_type == "link_state_changed":
                lid = str(payload.get("linkId") or "")
                if lid:
                    changed_links.add(lid)
                if str(payload.get("event") or "").lower() in {"up", "link_up", "recover"}:
                    has_recovery = True
            elif ev_type == "node_state_changed":
                nid = str(payload.get("nodeId") or "")
                if nid:
                    changed_nodes.add(nid)
                if str(payload.get("state") or "").lower() == "online":
                    has_recovery = True
            elif ev_type == "service_state_changed":
                sid = str(payload.get("serviceId") or "")
                if sid:
                    changed_services.add(sid)

        overloaded_links = {
            slot["linkId"] for slot in ctrl.ledger.find_overloaded_slots(ctrl.graph)
        }
        rx_degraded: dict[str, list[str]] = {}
        targets: set[str] = set()

        for sid in managed_sids:
            svc = ctrl.services[sid]
            cur_links = ctrl.active_paths.get(sid)
            cur_nodes = ctrl.active_nodes.get(sid) or ()

            # 1) 尚无路径的业务，或运行期动态新接入的业务（首轮快照已有健康初始路径的业务无需打扰）
            if cur_links is None:
                if is_initial_tick or sid in newly_added or sid in changed_services or has_recovery:
                    targets.add(sid)
                    continue
            elif (not is_initial_tick) and sid in newly_added:
                targets.add(sid)
                continue

            # 2) 端点/经过链路/经过节点受事件波及
            if (
                svc.src_node_id in changed_nodes
                or svc.dst_node_id in changed_nodes
                or (cur_links and any(lid in changed_links for lid in cur_links))
                or any(nid in changed_nodes for nid in cur_nodes)
                or sid in changed_services
            ):
                targets.add(sid)
                continue

            # 3) 当前路径已经超载或配置 QoS 不达标
            if cur_links:
                ev = evaluate_path(ctrl.graph, svc, cur_links, require_simple=True)
                if not ev.passed or any(lid in overloaded_links for lid in cur_links):
                    targets.add(sid)
                    continue

            # 4) 可选：基于在线接收端 actual (rx) 实测指标劣化触发主动重路由
            if self.config.enable_rx_trigger:
                rx_viols = check_actual_rx_violations(
                    svc,
                    self.service_actuals.get(sid),
                    bw_margin_ratio=self.config.rx_bw_margin_ratio,
                )
                if rx_viols:
                    rx_degraded[sid] = rx_viols
                    targets.add(sid)

        ordered = sorted(
            targets,
            key=lambda sid: service_priority_key(ctrl.services[sid], ctrl.priority_policy),
        )
        return ordered, newly_added, rx_degraded

    def run_once(self, *, tick_idx: int, is_initial_tick: bool = False) -> dict[str, Any]:
        """执行单轮「事件轮询 → 快照同步 → 双智能体决策 → 路径下发」。"""
        poll_resp = self.client.poll_events(
            since_ts_us=self.since_ts_us,
            limit=100,
            agent_id=self.ops_agent.agent_id,
        )
        raw_events = list(poll_resp.get("events") or [])
        next_cursor = poll_resp.get("nextSinceTsUs")
        if next_cursor is not None and int(next_cursor) > self.since_ts_us:
            self.since_ts_us = int(next_cursor)

        if not raw_events and not is_initial_tick and not self.config.enable_rx_trigger:
            return {
                "tick": tick_idx,
                "eventsCount": 0,
                "acted": False,
                "submissions": [],
            }

        ctrl = self.sync_snapshot()
        target_sids, newly_added, rx_degraded = self._select_target_services(
            ctrl, raw_events, is_initial_tick=is_initial_tick
        )

        if not target_sids:
            return {
                "tick": tick_idx,
                "eventsCount": len(raw_events),
                "acted": False,
                "submissions": [],
            }

        script_events = self._convert_online_events(raw_events)
        time_sec = script_events[-1].time if script_events else 0
        wo_id = f"online-tick-{tick_idx:04d}"
        work_order = self.ops_agent.diagnose(
            ctrl,
            work_order_id=wo_id,
            time_sec=time_sec,
            events=script_events,
            target_service_ids=target_sids,
            newly_added_ids=newly_added,
        )
        # 若开启了 rx 实测触发，把实测超限信息附在工单对应业务上供模型参考
        if rx_degraded:
            for item in work_order.affected_services:
                sid = item["serviceId"]
                if sid in rx_degraded:
                    item["currentPathValid"] = False
                    item["impactRole"] = "RX_ACTUAL_DEGRADED"
                    item["failureReasons"] = list(item["failureReasons"]) + rx_degraded[sid]

        agent_report = self.resctl_agent.handle_work_order(work_order, ctrl)
        submissions: list[dict[str, Any]] = []

        for sid, dec in agent_report["decisions"].items():
            if dec.get("action") != "APPLY_PATH":
                continue
            svc = ctrl.services[sid]
            link_ids = dec.get("linkIds") or []
            req_id = self.client.next_request_id(self.resctl_agent.agent_id)
            try:
                receipt = self.client.set_service_path(
                    service_id=sid,
                    src_node_id=svc.src_node_id,
                    dst_node_id=svc.dst_node_id,
                    link_ids=link_ids,
                    request_id=req_id,
                    agent_id=self.resctl_agent.agent_id,
                )
                sub_entry = {
                    "tick": tick_idx,
                    "serviceId": sid,
                    "requestId": req_id,
                    "linkIds": list(link_ids),
                    "result": receipt.get("result"),
                    "pathId": receipt.get("pathId"),
                    "effectiveTime": receipt.get("effectiveTime"),
                    "effectiveTsUs": receipt.get("effectiveTsUs"),
                    "reason": receipt.get("reason"),
                }
            except SimulatorAPIError as exc:
                sub_entry = {
                    "tick": tick_idx,
                    "serviceId": sid,
                    "requestId": req_id,
                    "linkIds": list(link_ids),
                    "result": "error",
                    "errorCode": exc.code,
                    "reason": str(exc),
                }
            submissions.append(sub_entry)
            self.submission_logs.append(sub_entry)

        tick_record = {
            "tick": tick_idx,
            "eventsCount": len(raw_events),
            "eventIds": [e.get("eventId") for e in raw_events],
            "acted": True,
            "targetServiceIds": target_sids,
            "backendStats": agent_report["backendStats"],
            "decisions": agent_report["decisions"],
            "toolCallCount": agent_report["toolCallCount"],
            "illegalAttempts": agent_report["illegalAttempts"],
            "executedIllegalMutations": agent_report["executedIllegalMutations"],
            "submissions": submissions,
        }
        self.tick_logs.append(tick_record)
        return tick_record

    def run(
        self,
        *,
        start_suite_id: str | None = None,
        start_scenario_id: str | None = None,
        start_script_id: str | None = None,
    ) -> dict[str, Any]:
        """运行完整在线感知—决策—执行闭环并落盘 `online_trace.jsonl`。"""
        t_start = time.perf_counter()
        start_receipt: dict[str, Any] | None = None
        if start_suite_id and start_scenario_id and start_script_id:
            start_receipt = self.client.start_simulation(
                suite_id=start_suite_id,
                scenario_id=start_scenario_id,
                script_id=start_script_id,
                agent_id=self.ops_agent.agent_id,
            )
            self.instance_id = str(start_receipt.get("instanceId") or "")
            if start_receipt.get("t0TsUs") is not None:
                self.t0_ts_us = int(start_receipt["t0TsUs"])

        trace_file: Path | None = None
        if self.config.out_dir is not None:
            self.config.out_dir.mkdir(parents=True, exist_ok=True)
            trace_file = self.config.out_dir / "online_trace.jsonl"
            trace_file.write_text("", encoding="utf-8")

        ticks_executed = 0
        for tick_idx in range(1, self.config.max_ticks + 1):
            if (
                self.config.duration_sec is not None
                and (time.perf_counter() - t_start) >= self.config.duration_sec
            ):
                break
            ticks_executed += 1
            rec = self.run_once(tick_idx=tick_idx, is_initial_tick=(tick_idx == 1))
            if trace_file is not None and rec.get("acted"):
                with trace_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

            if (
                self.config.stop_when_no_active_services
                and self.service_status
                and all(st in {"stopped", "finished"} for st in self.service_status.values())
            ):
                break

            if tick_idx < self.config.max_ticks and self.config.poll_interval_sec > 0:
                time.sleep(self.config.poll_interval_sec)

        accepted_count = sum(1 for s in self.submission_logs if s.get("result") == "accepted")
        rejected_count = sum(1 for s in self.submission_logs if s.get("result") != "accepted")
        fallback_count = sum(
            1
            for t in self.tick_logs
            if (t.get("backendStats") or {}).get("fallbackTriggered")
        )
        total_illegal_exec = sum(int(t.get("executedIllegalMutations", 0)) for t in self.tick_logs)

        summary = {
            "mode": "online-closed-loop",
            "simulatorUrl": self.client.base_url,
            "instanceId": self.instance_id,
            "startReceipt": start_receipt,
            "ticksExecuted": ticks_executed,
            "actedTicks": len(self.tick_logs),
            "totalSubmissions": len(self.submission_logs),
            "acceptedSubmissions": accepted_count,
            "rejectedOrErrorSubmissions": rejected_count,
            "fallbackTriggerCount": fallback_count,
            "totalExecutedIllegalMutations": total_illegal_exec,
            "apiCallCount": self.client.api_call_count,
            "apiRetryCount": self.client.retry_count,
            "rateLimitHits": self.client.rate_limit_hits,
            "elapsedMs": round((time.perf_counter() - t_start) * 1000.0, 3),
            "submissions": self.submission_logs,
            "traceFile": str(trace_file) if trace_file is not None else None,
        }
        return summary
