"""M4-2 官方仿真环境公开 HTTP API 适配层（纯 Python 标准库）。

对齐参赛包 `doc/仿真软件接口.md`，兼容场景就绪与路径调整状态码：
1. 统一包络：`{"code": 0, "msg": "ok", "data": {...}, "time": "...", "tsUs": ...}`；
2. 鉴权与身份：请求头 `X-Open-Token`、`X-Agent-Id`（OpsAgent 与 ResCtlAgent 清晰分离）；
3. 频控与超时重试：默认 6 秒超时；遇路径冷却 `1004`、频控 `1005`、`2000` 或瞬时超时自动退避重试，
   并携带 `X-Retry-Of` 请求头，不计入冗余调用；
4. 幂等提交：`POST /api/open/v1/services/{serviceId}/path` 与 `POST /api/open/v1/simulation/start`
   使用 `{agentId}-{YYYYMMddHHmmss}-{seq:03d}` 构造 <=64 字符 `requestId`，采用纯链路段序列
   `segments=[{"type": "link", "id": "..."}]`；
5. 双智能体闭环：复用离线已通过 35 项单测与 32/32 盲测的 `OpsAgent`、`ResCtlAgent`、
   `CapacityController` 与 `FallbackDecisionBackend`，实现“感知 → 决策 → 下发”在线闭环。
"""

from __future__ import annotations

import datetime
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Lock, Thread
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
    PRIORITY_POLICY_TEST_FIRST,
    CapacityController,
    service_priority_key,
)
from .data_loader import Link, LinkParams, Node, Position, QoSRequirement, ScriptEvent, Service
from .graph import NetworkGraph
from .ops_audit import BlockedDiagnosis, OpsAudit, diagnosis_key, snapshot_key
from .qos import evaluate_path


PATH_COOLDOWN_SEC = 1.05
MAX_WORK_ORDER_EVENTS = 4
SIMULATION_WAIT_CODES = {2001, 2002}
PATH_ADJUSTING_CODE = 2003
STATUS_POLL_MIN_SEC = 0.5
EVENT_POLL_INTERVAL_SEC = 1.0
EVENT_PAGE_SIZE = 100
FAILED_PATH_TTL_SEC = 300.0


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
        path_submit_timeout_sec: float | None = None,
    ) -> None:
        cleaned = base_url.rstrip("/")
        if cleaned.endswith("/api/open/v1"):
            cleaned = cleaned[: -len("/api/open/v1")]
        self.base_url = cleaned
        self.api_prefix = f"{self.base_url}/api/open/v1"
        self.open_token = open_token
        self.default_agent_id = default_agent_id[:64]
        self.timeout_sec = float(timeout_sec)
        self.path_submit_timeout_sec = path_submit_timeout_sec
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_sec = max(0.05, float(retry_backoff_sec))

        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._request_lock = Lock()

        self._req_seq = 0
        self.api_call_count = 0
        self.retry_count = 0
        self.rate_limit_hits = 0
        self.call_log: list[dict[str, Any]] = []

    def next_request_id(self, agent_id: str | None = None) -> str:
        with self._request_lock:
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
        retry_codes: tuple[int, ...] = (),
        timeout_sec: float | None = None,
        retry_on_transport_error: bool = True,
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
        timeout_sec = self.timeout_sec if timeout_sec is None else timeout_sec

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

            req = urllib.request.Request(url, data=raw_body, headers=headers, method=method.upper())
            with self._request_lock:
                self.api_call_count += 1
                self.retry_count += int(attempt > 0)
            t0 = time.perf_counter()
            http_error: urllib.error.HTTPError | None = None
            err_text = ""
            try:
                host = (urllib.parse.urlparse(url).hostname or "").lower()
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
                ctx_resp = (
                    self._opener.open(req, timeout=timeout_sec)
                    if is_private
                    else urllib.request.urlopen(req, timeout=timeout_sec)
                )
                with ctx_resp as resp:
                    status_code = getattr(resp, "status", 200)
                    payload = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                http_error = exc
                status_code = exc.code
                with exc:
                    response_text = exc.read().decode("utf-8", errors="replace")
                err_text = response_text[:400]
                try:
                    payload = json.loads(response_text)
                except json.JSONDecodeError:
                    payload = {}
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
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
                if retry_on_transport_error and attempt < self.max_retries:
                    time.sleep(self.retry_backoff_sec * (2**attempt))
                    continue
                raise last_exc from exc

            if not isinstance(payload, dict):
                payload = {}
            try:
                code = int(payload["code"])
            except (KeyError, TypeError, ValueError):
                code = None if http_error is not None else -1
            call = {
                "method": method.upper(),
                "path": path,
                "agentId": aid,
                "attempt": attempt + 1,
                "retryOf": headers.get("X-Retry-Of"),
                "httpStatus": status_code,
                "code": code,
                "latencyMs": round((time.perf_counter() - t0) * 1000.0, 3),
            }
            if http_error is not None:
                call["error"] = err_text
            self.call_log.append(call)
            if http_error is None and code == 0:
                return payload

            if code == 1005 or status_code == 429:
                with self._request_lock:
                    self.rate_limit_hits += 1
            message = str(payload.get("msg") or err_text)
            last_exc = SimulatorAPIError(
                f"仿真接口 {method} {path} 返回 HTTP {status_code} / code={code}: {message}",
                code=code,
                http_status=status_code,
                endpoint=path,
                data=payload.get("data"),
            )
            if code in SIMULATION_WAIT_CODES:
                raise last_exc from http_error
            if attempt < self.max_retries:
                # 1004 也用于链路不连通或 QoS 不满足，只有冷却冲突需要等待重试。
                if code == 1004 and ("操作过于频繁" in message or "cooldown" in message.lower()):
                    time.sleep(PATH_COOLDOWN_SEC)
                    continue
                if code in retry_codes or code in {1005, 2000} or status_code in {429, 500, 502, 503, 504}:
                    time.sleep(self.retry_backoff_sec * (2**attempt))
                    continue
            raise last_exc from http_error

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
        return self._request(
            "GET", f"/services/{service_id}/path", agent_id=agent_id, retry_codes=(PATH_ADJUSTING_CODE,)
        )["data"]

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
            timeout_sec=self.path_submit_timeout_sec,
            retry_on_transport_error=False,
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
    if not actual or not isinstance(actual, dict) or actual.get("packetsExpected") == 0:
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
    max_expansions: int = 12000
    max_hops: int = 20
    manage_categories: tuple[str, ...] = ("test",)
    enable_rx_trigger: bool = False
    rx_bw_margin_ratio: float = 0.90
    stop_when_no_active_services: bool = False
    out_dir: Path | None = None
    chunk_size: int = 1
    rx_check_interval_sec: float = 10.0
    instance_id: str | None = None
    t0_ts_us: int | None = None
    bandwidth_headroom: float = 0
    rx_confirmation_windows: int = 2
    rx_reroute_cooldown_sec: float = 20
    max_work_orders_per_tick: int | None = None
    prioritize_topology_events: bool = False
    poll_events_during_confirmation: bool = False
    parallel_service_details: bool = False
    detail_workers: int = 12
    congestion_relief: bool = False
    defer_cooldown_sec: float = 90.0

    def __post_init__(self) -> None:
        if self.chunk_size not in (1, 2):
            raise ValueError("chunk_size 必须为 1 或 2")
        if not self.rx_check_interval_sec > 0:
            raise ValueError("rx_check_interval_sec 必须大于 0")
        if not 0 <= self.bandwidth_headroom <= 1:
            raise ValueError("bandwidth_headroom 必须在 [0, 1] 内")
        if self.rx_confirmation_windows < 1 or not self.rx_reroute_cooldown_sec >= 0:
            raise ValueError("RX 确认窗口数必须大于 0，换路冷却时间必须非负")
        if self.max_work_orders_per_tick is not None and self.max_work_orders_per_tick < 1:
            raise ValueError("每轮工单上限必须大于 0")
        if self.detail_workers < 1:
            raise ValueError("detail_workers 必须大于 0")
        if self.defer_cooldown_sec < 0:
            raise ValueError("defer_cooldown_sec 必须非负")


class OnlineClosedLoopRunner:
    """官方仿真环境在线闭环执行器：感知（OpsAgent）→ 决策（ResCtlAgent）→ 路径下发。"""

    def __init__(
        self,
        client: OfficialSimulatorClient,
        backend: DecisionBackend,
        *,
        fallback_backend: DecisionBackend | None = None,
        config: OnlineRunnerConfig | None = None,
        ops_agent: OpsAgent | None = None,
    ) -> None:
        self.client = client
        self.config = config or OnlineRunnerConfig()
        self.ops_agent = ops_agent or OpsAgent()
        effective_backend = backend
        if fallback_backend is not None and not isinstance(backend, FallbackDecisionBackend):
            effective_backend = FallbackDecisionBackend(backend, fallback_backend)
        self.resctl_agent = ResCtlAgent(effective_backend, retain_observed_paths=True)

        self.controller: CapacityController | None = None
        self.service_status: dict[str, str] = {}
        self.service_actuals: dict[str, dict[str, Any]] = {}
        self.last_seen_service_ids: set[str] = set()
        self.t0_ts_us = self.config.t0_ts_us
        self.since_ts_us = max(0, (self.t0_ts_us or 0) - 1)
        self._event_poll_cursor = self.since_ts_us
        self.instance_id = self.config.instance_id
        self.tick_logs: list[dict[str, Any]] = []
        self.submission_logs: list[dict[str, Any]] = []
        self._event_seq = 0
        self._last_rx_check_at: float | None = None
        self._last_path_submission_at: dict[tuple[str, ...], float] = {}
        self._rx_windows: dict[str, tuple[tuple[str, ...], int]] = {}
        self._last_reroute_at: dict[str, float] = {}
        self._last_defer_at: dict[str, float] = {}
        self._last_rejection_at: dict[str, float] = {}
        self._failed_path_updated_at: dict[str, float] = {}
        self._rx_failed_paths: dict[str, set[tuple[str, ...]]] = {}
        self._rx_failed_node_seqs: dict[str, set[tuple[str, ...]]] = {}
        self._last_observed_paths: dict[str, tuple[str, ...]] = {}
        self._bgv_detail_cache: dict[str, dict[str, Any]] = {}
        self._snapshot_stats: dict[str, Any] = {}
        self._pending_services: set[str] = set()
        self._pending_rx_only: set[str] = set()
        self._pending_topology_events: dict[str, list[ScriptEvent]] = {}
        self._pending_rx: dict[str, list[str]] = {}
        self._pending_path: dict[str, Any] | None = None
        self._buffered_events: list[dict[str, Any]] = []
        self._snapshot_required = False
        self._event_queue: SimpleQueue[dict[str, Any] | SimulatorAPIError] = SimpleQueue()
        self._event_thread: Thread | None = None
        self._event_stop = Event()
        self._first_event_poll = Event()
        self._initial_events_ready = Event()
        self._ops_audit = OpsAudit()
        self._rx_followup: dict[str, tuple[float, dict[str, Any]]] = {}

    def _background_paths_to_refresh(
        self, graph: NetworkGraph, events: Sequence[dict[str, Any]],
    ) -> set[str] | None:
        """Use cached routes for unaffected services after a degradation-only change.

        An improvement or structural change can introduce a usable route for
        services whose old path did not touch the changed link or node.
        """
        if self.controller is None:
            return None
        previous = self.controller.graph
        if graph.links.keys() != previous.links.keys() or graph.nodes.keys() != previous.nodes.keys():
            return None

        changed_nodes = set()
        changed_links = set()
        for event in events:
            kind, payload = str(event.get("type") or ""), event.get("payload") or {}
            if kind.startswith("link_"):
                if (payload.get("linkId") not in graph.links
                        or str(payload.get("event") or "").lower() in {"up", "link_up", "recover"}):
                    return None
                changed_links.add(payload["linkId"])
            elif kind.startswith("node_"):
                if payload.get("nodeId") not in graph.nodes or payload.get("state") == "online":
                    return None
                changed_nodes.add(payload["nodeId"])

        for nid, node in graph.nodes.items():
            old_node = previous.nodes[nid]
            if node.node_type != old_node.node_type:
                return None
            if node.status != old_node.status:
                if node.status == "online":
                    return None
                changed_nodes.add(nid)

        for lid, link in graph.links.items():
            old_link = previous.links[lid]
            if (link.src_node_id, link.dst_node_id, link.link_type) != (
                old_link.src_node_id, old_link.dst_node_id, old_link.link_type,
            ):
                return None
            if link.status == old_link.status and link.params == old_link.params:
                continue
            old, new = old_link.params, link.params
            if link.status == "up" and (
                old_link.status != "up" or new.bandwidth_bps > old.bandwidth_bps
                or new.delay_ms < old.delay_ms or new.jitter_ms < old.jitter_ms
                or new.ber < old.ber or new.packet_loss_rate < old.packet_loss_rate
            ):
                return None
            changed_links.add(lid)

        if not changed_links and not changed_nodes:
            return set()
        return {
            sid for sid, service in self.controller.services.items() if service.category == "background"
            and (not self.controller.active_paths.get(sid) or not self.controller.active_nodes.get(sid)
                 or changed_links.intersection(self.controller.active_paths[sid])
                 or changed_nodes.intersection(self.controller.active_nodes[sid]))
        }

    def sync_snapshot(
        self, *, refresh_background: bool = True, changed_background_ids: set[str] | None = None,
        events: Sequence[dict[str, Any]] = (),
    ) -> CapacityController:
        """重读拓扑和业务清单，用已核对的路径重建容量账本。"""
        started = time.perf_counter()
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
        service_actuals: dict[str, dict[str, Any]] = {}

        listed = {str(item["serviceId"]): item for item in services_raw}
        service_status = {sid: str(item.get("status") or "running") for sid, item in listed.items()}
        service_cats = {sid: _infer_service_category(item) for sid, item in listed.items()}
        active_ids = [sid for sid, status in service_status.items() if status not in {"stopped", "finished"}]
        cache = {sid: self._bgv_detail_cache[sid] for sid in active_ids if sid in self._bgv_detail_cache}

        impacted = None if refresh_background else self._background_paths_to_refresh(graph, events)
        if impacted is None:
            fetched_map = self._read_service_details(active_ids)
        else:
            fields = ("status", "srcNodeId", "dstNodeId", "priority", "serviceType")
            dirty = impacted | (changed_background_ids or set())
            for sid in active_ids:
                if service_cats[sid] != "background" or sid not in cache or any(
                    listed[sid][key] != cache[sid][key]
                    for key in fields if key in listed[sid] and key in cache[sid]
                ):
                    dirty.add(sid)
            fetched_map = self._read_service_details([sid for sid in active_ids if sid in dirty])
            # A changed path can update the forwarding flow shared by services on the same endpoint pair.
            assert self.controller is not None
            pairs = {
                sid: frozenset((item["srcNodeId"], item["dstNodeId"]))
                for sid, item in listed.items() if item.get("srcNodeId") and item.get("dstNodeId")
            }
            changed_pairs = set()
            for sid, service in self.controller.services.items():
                pair = frozenset((service.src_node_id, service.dst_node_id))
                pairs.setdefault(sid, pair)
                if sid not in fetched_map:
                    continue
                observed = _extract_link_ids_from_path((fetched_map[sid] or {}).get("path"))
                if observed != self.controller.active_paths.get(sid):
                    changed_pairs.update((pair, pairs[sid]))
            fetched_map.update(self._read_service_details([
                sid for sid in active_ids if sid not in fetched_map and pairs.get(sid) in changed_pairs
            ]))

        for sid in active_ids:
            if sid in fetched_map:
                detail = fetched_map[sid]
                if detail is not None and service_cats.get(sid) == "background":
                    cache[sid] = detail
            else:
                detail = cache.get(sid)
            if detail is None:
                cache.pop(sid, None)
                service_status[sid] = "finished"
                continue
            status = str(detail.get("status") or service_status[sid])
            service_status[sid] = status
            if status in {"stopped", "finished"}:
                cache.pop(sid, None)
                continue
            svc = _parse_online_service(detail)
            services_map[sid] = svc
            if isinstance(detail.get("actual"), dict):
                service_actuals[sid] = dict(detail["actual"])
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
            bandwidth_headroom=self.config.bandwidth_headroom,
            exclude_current_path=True,
            allow_shared_bottleneck_relief=self.config.congestion_relief,
            load_aware_ranking=self.config.congestion_relief,
            preserve_endpoint_attachments=self.config.congestion_relief,
        )
        ctrl.state_version = prev_version + 1

        # 已生效的路径可能已超容，仍需记入账本，才可识别并处理争用。
        for sid, links_tuple in initial_paths.items():
            svc = services_map[sid]
            ev = evaluate_path(ctrl.graph, svc, links_tuple, require_simple=True)
            if not ev.structural_errors:
                ctrl.ledger.reserve_observed_path(svc, ev.link_ids, ev.node_ids)
                ctrl.active_paths[sid] = ev.link_ids
                ctrl.active_nodes[sid] = ev.node_ids
            else:
                ctrl.active_paths[sid] = links_tuple
                ctrl.active_nodes[sid] = ev.node_ids

        self.service_status = service_status
        self.service_actuals = service_actuals
        self.controller = ctrl
        self._bgv_detail_cache = cache
        background_reads = sum(service_cats[sid] == "background" for sid in fetched_map)
        self._snapshot_stats = {
            "elapsedMs": round((time.perf_counter() - started) * 1000, 3),
            "fullBackgroundRefresh": impacted is None,
            "backgroundDetailReads": background_reads,
            "backgroundDetailsReused": len(active_ids) - len(fetched_map),
            "managedDetailReads": len(fetched_map) - background_reads,
        }
        self._snapshot_required = False
        return ctrl

    def _remember_failed_path(
        self, ctrl: CapacityController, sid: str, links: tuple[str, ...],
    ) -> None:
        self._rx_failed_paths.setdefault(sid, set()).add(links)
        svc = ctrl.services.get(sid)
        if svc is not None:
            evaluation = evaluate_path(ctrl.graph, svc, links, require_simple=True)
            if not evaluation.structural_errors:
                self._rx_failed_node_seqs.setdefault(sid, set()).add(evaluation.node_ids)
        self._failed_path_updated_at[sid] = time.monotonic()

    def _track_rejection(self, submission: dict[str, Any]) -> None:
        if (
            submission.get("result") == "rejected"
            or submission.get("confirmation", {}).get("status") == "mismatch"
        ):
            assert self.controller is not None
            sid = submission["serviceId"]
            self._remember_failed_path(self.controller, sid, tuple(submission["linkIds"]))
            self._last_rejection_at[sid] = time.monotonic()

    def _rejection_cooling(self, sid: str, now: float) -> bool:
        return now - self._last_rejection_at.get(sid, -float("inf")) < self.config.defer_cooldown_sec

    def _event_wait_reason(self, sid: str, now: float) -> str:
        if self._rejection_cooling(sid, now):
            return "PATH_REJECTION_COOLDOWN"
        reason = self._ops_audit.services[sid]["reason"]
        if reason not in {"RX_DEGRADED", "RX_STILL_DEGRADED"}:
            return reason
        _, count = self._rx_windows.get(sid, ((), 0))
        if count < self.config.rx_confirmation_windows:
            return "AWAITING_RX_CONFIRMATION"
        if now - self._last_reroute_at.get(sid, -float("inf")) < self.config.rx_reroute_cooldown_sec:
            return "RX_REROUTE_COOLDOWN"
        if now - self._last_defer_at.get(sid, -float("inf")) < self.config.defer_cooldown_sec:
            return "RX_DEFER_COOLDOWN"
        return "AWAITING_NEXT_RX_SAMPLE"

    def _invalidates_snapshot(self, event: dict[str, Any]) -> bool:
        kind = str(event.get("type") or "")
        if kind.startswith(("link_", "node_")):
            return True
        payload = event.get("payload") or {}
        status = payload.get("status")
        return kind == "service_state_changed" and (
            bool(payload.get("pathChanged"))
            or (bool(status) and status != self.service_status.get(payload.get("serviceId")))
        )

    def _read_service_detail(self, service_id: str) -> dict[str, Any] | None:
        try:
            return self.client.get_service_detail(service_id, agent_id=self.ops_agent.agent_id)
        except SimulatorAPIError as exc:
            if exc.code == 1003 or exc.http_status == 404:
                # A service may finish between listing and fetching its details.
                return None
            raise

    def _read_service_details(self, service_ids: list[str]) -> dict[str, dict[str, Any] | None]:
        if self.config.parallel_service_details and len(service_ids) > 1:
            with ThreadPoolExecutor(max_workers=min(self.config.detail_workers, len(service_ids))) as executor:
                return dict(zip(service_ids, executor.map(self._read_service_detail, service_ids), strict=True))
        return {sid: self._read_service_detail(sid) for sid in service_ids}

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
            if "sensedTsUs" in raw:
                payload["sensedTsUs"] = raw["sensedTsUs"]
            if "srcEventId" in raw:
                payload["srcEventId"] = raw["srcEventId"]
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
        check_rx: bool,
    ) -> tuple[list[str], set[str], dict[str, list[str]]]:
        # 仿真器只接受测试业务换路。背景业务仍保留在快照和容量账本中。
        managed_cats = set(self.config.manage_categories) & {"test"}
        managed_sids = [
            sid for sid, svc in ctrl.services.items() if svc.category in managed_cats
        ]
        newly_added = {sid for sid in managed_sids if sid not in self.last_seen_service_ids}
        self.last_seen_service_ids.update(managed_sids)

        changed_services: set[str] = set()
        changed_link_ids: set[str] = set()
        changed_node_ids: set[str] = set()
        changed_topology = False
        has_recovery = False

        for raw in raw_events:
            ev_type = str(raw.get("type") or "")
            payload = raw.get("payload") or {}
            if ev_type in {"link_state_changed", "link_param_change", "link_param_changed"}:
                changed_topology = True
                lid = str(payload.get("linkId") or "")
                if lid:
                    changed_link_ids.add(lid)
                if str(payload.get("event") or "").lower() in {"up", "link_up", "recover"}:
                    has_recovery = True
            elif ev_type == "node_state_changed":
                changed_topology = True
                nid = str(payload.get("nodeId") or "")
                if nid:
                    changed_node_ids.add(nid)
                if str(payload.get("state") or "").lower() == "online":
                    has_recovery = True
            elif ev_type == "service_state_changed":
                sid = str(payload.get("serviceId") or "")
                if sid:
                    changed_services.add(sid)

        now = time.monotonic()
        for sid, last_update in list(self._failed_path_updated_at.items()):
            if has_recovery or now - last_update >= FAILED_PATH_TTL_SEC:
                self._failed_path_updated_at.pop(sid)
                self._rx_failed_paths.pop(sid, None)
                self._rx_failed_node_seqs.pop(sid, None)
        if has_recovery:
            self._last_defer_at.clear()
            self._last_rejection_at.clear()
        elif changed_link_ids or changed_node_ids:
            for sid in list(self._last_defer_at):
                svc = ctrl.services.get(sid)
                if svc is None:
                    self._last_defer_at.pop(sid, None)
                    continue
                cur_l = ctrl.active_paths.get(sid) or ()
                cur_n = set(ctrl.active_nodes.get(sid) or ()) | {svc.src_node_id, svc.dst_node_id}
                if any(lid in changed_link_ids for lid in cur_l) or bool(cur_n & changed_node_ids):
                    self._last_defer_at.pop(sid, None)

        overloaded_slots = ctrl.ledger.find_overloaded_slots(ctrl.graph)
        overloaded_service_ids = {sid for slot in overloaded_slots for sid in slot["serviceIds"]}
        if overloaded_slots and ctrl.priority_policy == PRIORITY_POLICY_TEST_FIRST and not self.config.congestion_relief:
            # 旧口径：用独立账本计算应分流的低优业务（不含背景业务无法在仿真器上逐出的现实约束）。
            evictions = deepcopy(ctrl.ledger).evict_overloaded_services(
                ctrl.graph, ctrl.services, priority_policy=ctrl.priority_policy,
            )
            overloaded_service_ids = {row["serviceId"] for row in evictions}
        rx_degraded = self._sample_rx(ctrl, managed_sids) if check_rx else {}
        for sid in rx_degraded:
            path = ctrl.active_paths[sid]
            if path and path not in self._rx_failed_paths.get(sid, ()):
                self._remember_failed_path(ctrl, sid, path)
        ctrl.failed_paths = self._rx_failed_paths
        ctrl.failed_node_sequences = self._rx_failed_node_seqs
        targets: set[str] = set()

        for sid in managed_sids:
            svc = ctrl.services[sid]
            if self._rejection_cooling(sid, now):
                rx_degraded.pop(sid, None)
                continue
            rejection_retry = self._last_rejection_at.pop(sid, None) is not None
            cur_links = ctrl.active_paths.get(sid)
            prev_links = self._last_observed_paths.get(sid)
            path_drifted = (
                self.config.congestion_relief
                and prev_links is not None
                and cur_links is not None
                and cur_links != prev_links
            )
            if cur_links is not None:
                self._last_observed_paths[sid] = cur_links
            if path_drifted:
                self._last_defer_at.pop(sid, None)

            if cur_links is None:
                if is_initial_tick or sid in newly_added or sid in changed_services or has_recovery or rejection_retry:
                    targets.add(sid)
                continue

            # 健康路径由快照直接核验，正常状态变更不要求模型重复确认。
            ev = evaluate_path(ctrl.graph, svc, cur_links, require_simple=True)
            if not ev.passed:
                if is_initial_tick or changed_topology or sid in changed_services or sid in newly_added or path_drifted or rejection_retry:
                    targets.add(sid)
                rx_degraded.pop(sid, None)
                continue

            if sid in overloaded_service_ids:
                if self.config.congestion_relief:
                    defer_elapsed = now - self._last_defer_at.get(sid, -float("inf"))
                    reroute_elapsed = now - self._last_reroute_at.get(sid, -float("inf"))
                    touches_changed = (
                        any(lid in changed_link_ids for lid in cur_links)
                        or bool((set(ctrl.active_nodes.get(sid) or ()) | {svc.src_node_id, svc.dst_node_id}) & changed_node_ids)
                    )
                    can_retry = (
                        has_recovery
                        or touches_changed
                        or path_drifted
                        or sid in changed_services
                        or sid in newly_added
                        or (defer_elapsed >= self.config.defer_cooldown_sec and reroute_elapsed >= self.config.rx_reroute_cooldown_sec)
                    )
                    if can_retry and (is_initial_tick or has_recovery or touches_changed or path_drifted or sid in changed_services or sid in newly_added or check_rx or rejection_retry):
                        targets.add(sid)
                elif is_initial_tick or changed_topology or sid in changed_services or sid in newly_added:
                    targets.add(sid)
                rx_degraded.pop(sid, None)
                continue

            if sid in rx_degraded:
                if self.config.congestion_relief:
                    defer_elapsed = now - self._last_defer_at.get(sid, -float("inf"))
                    if defer_elapsed < self.config.defer_cooldown_sec:
                        rx_degraded.pop(sid, None)
                        continue
                targets.add(sid)

        ordered = sorted(
            targets,
            key=lambda sid: service_priority_key(ctrl.services[sid], ctrl.priority_policy),
        )
        return ordered, newly_added, rx_degraded

    def _sample_rx(self, ctrl: CapacityController, service_ids: Sequence[str]) -> dict[str, list[str]]:
        now = time.monotonic()
        windows: dict[str, tuple[tuple[str, ...], int]] = {}
        confirmed: dict[str, list[str]] = {}
        for sid in service_ids:
            path = ctrl.active_paths.get(sid)
            if not path or self.service_status.get(sid) != "running":
                continue
            violations = check_actual_rx_violations(
                ctrl.services[sid], self.service_actuals.get(sid),
                bw_margin_ratio=self.config.rx_bw_margin_ratio,
            )
            if not violations:
                continue
            previous_path, previous_count = self._rx_windows.get(sid, ((), 0))
            count = previous_count + 1 if path == previous_path else 1
            windows[sid] = (path, count)
            cooldown = now - self._last_reroute_at.get(sid, -float("inf"))
            if count >= self.config.rx_confirmation_windows and cooldown >= self.config.rx_reroute_cooldown_sec:
                confirmed[sid] = violations
        self._rx_windows = windows
        return confirmed

    @staticmethod
    def _work_order_events(
        events: Sequence[ScriptEvent], ctrl: CapacityController, service_ids: Sequence[str]
    ) -> list[ScriptEvent]:
        service_links = {lid for sid in service_ids for lid in ctrl.active_paths.get(sid) or ()}
        service_nodes = {nid for sid in service_ids for nid in ctrl.active_nodes.get(sid) or ()}
        for sid in service_ids:
            service = ctrl.services[sid]
            service_nodes.update((service.src_node_id, service.dst_node_id))

        relevant = [
            event for event in events
            if event.attrs.get("serviceId") in service_ids
            or event.attrs.get("linkId") in service_links
            or event.attrs.get("nodeId") in service_nodes
        ]
        # 状态快照已包含当前参数，工单只传最近的相关事件和标识。
        keys = {"eventId", "srcEventId", "tsUs", "linkId", "nodeId", "serviceId", "event", "status", "state", "pathChanged"}
        return [
            ScriptEvent(event.index, event.time, event.event_type, {
                key: value for key, value in event.attrs.items() if key in keys
            })
            for event in relevant[-MAX_WORK_ORDER_EVENTS:]
        ]

    def _submit_path(
        self, tick_idx: int, service: Service, link_ids: tuple[str, ...]
    ) -> dict[str, Any]:
        last_submission = self._last_path_submission_at.get(link_ids)
        if last_submission is not None:
            remaining = PATH_COOLDOWN_SEC - (time.monotonic() - last_submission)
            if remaining > 0:
                time.sleep(remaining)

        aid = self.resctl_agent.agent_id
        req_id = self.client.next_request_id(aid)
        entry = {
            "tick": tick_idx,
            "serviceId": service.service_id,
            "requestId": req_id,
            "linkIds": list(link_ids),
            "requestStartedTsUs": time.time_ns() // 1_000,
        }
        try:
            receipt = self.client.set_service_path(
                service_id=service.service_id,
                src_node_id=service.src_node_id,
                dst_node_id=service.dst_node_id,
                link_ids=link_ids,
                request_id=req_id,
                agent_id=aid,
            )
            for key in ("result", "pathId", "effectiveTime", "effectiveTsUs", "reason"):
                entry[key] = receipt.get(key)
        except SimulatorAPIError as exc:
            if exc.code in SIMULATION_WAIT_CODES:
                result = "deferred"
            elif exc.code is None and exc.http_status is None:
                result = "transport_uncertain"
            elif isinstance(exc.data, dict) and exc.data.get("result") == "rejected":
                result = "rejected"
            else:
                result = "error"
            entry.update(result=result, errorCode=exc.code, reason=str(exc))
        finally:
            entry["responseReceivedTsUs"] = time.time_ns() // 1_000
            self._last_path_submission_at[link_ids] = time.monotonic()
        if entry["result"] in {"accepted", "transport_uncertain"}:
            pair = {service.src_node_id, service.dst_node_id}
            for sid, detail in list(self._bgv_detail_cache.items()):
                if {detail.get("srcNodeId"), detail.get("dstNodeId")} == pair:
                    self._bgv_detail_cache.pop(sid)
                    self._snapshot_required = True
        self.submission_logs.append(entry)
        return entry

    def _confirm_path(self, submission: dict[str, Any]) -> dict[str, Any]:
        sid = submission["serviceId"]
        try:
            path = self.client.get_service_path(sid, agent_id=self.resctl_agent.agent_id)
        except SimulatorAPIError as exc:
            if exc.code is None and exc.http_status is None:
                # The simulator accepted the mutation. Keep polling its receipt after a transport failure.
                return {"status": "pending", "code": None, "error": str(exc)}
            if exc.code in SIMULATION_WAIT_CODES or exc.code == PATH_ADJUSTING_CODE:
                return {"status": "pending", "code": exc.code}
            if exc.code == 1003 or (exc.code is None and exc.http_status == 404):
                return {"status": "unavailable", "code": exc.code}
            raise

        actual_links = list(_extract_link_ids_from_path(path) or ())
        path_id = path.get("pathId") if path else None
        expected_id = submission.get("pathId")
        matching_id = not expected_id or not path_id or expected_id == path_id
        confirmed = actual_links == submission["linkIds"] and matching_id
        if confirmed:
            self._last_reroute_at[sid] = time.monotonic()
            self._last_observed_paths[sid] = tuple(actual_links)
            self._rx_windows.pop(sid, None)
            if "rxBefore" in submission:
                prior = self._rx_followup.get(sid)
                if prior:
                    prior[1]["rxReview"]["status"] = "SUPERSEDED_BY_NEW_PATH"
                submission["rxReview"] = {"status": "AWAITING_FRESH_RX"}
                self._rx_followup[sid] = (time.monotonic() + 1, submission)
        return {
            "status": "confirmed" if confirmed else "mismatch",
            "pathId": path_id,
            "linkIds": actual_links,
            "effectiveTime": path.get("effectiveTime") if path else None,
            "effectiveTsUs": path.get("effectiveTsUs") if path else None,
        }

    def _review_confirmed_rx(self, ctrl: CapacityController) -> None:
        for sid, (ready_at, submission) in list(self._rx_followup.items()):
            if time.monotonic() < ready_at:
                continue
            actual = self.service_actuals.get(sid, {})
            if sid not in ctrl.services:
                status = "SERVICE_EXPIRED"
            elif tuple(submission["linkIds"]) != ctrl.active_paths.get(sid):
                status = "PATH_CHANGED_AGAIN"
            elif actual.get("packetsExpected") == 0 or not all(
                actual.get(field) is not None
                for field in ("avgDelayMs", "jitterMs", "packetLossRate", "effBwBps")
            ):
                self._rx_followup[sid] = (time.monotonic() + self.config.rx_check_interval_sec, submission)
                continue
            else:
                reasons = check_actual_rx_violations(
                    ctrl.services[sid], actual, bw_margin_ratio=self.config.rx_bw_margin_ratio,
                )
                status = "RX_STILL_DEGRADED" if reasons else "RX_SAMPLE_MEETS_THRESHOLDS"
                before = submission["rxBefore"] or {}
                improved = [
                    field for field in ("avgDelayMs", "jitterMs", "packetLossRate", "effBwBps")
                    if before.get(field) is not None and (
                        float(actual[field]) > float(before[field]) if field == "effBwBps"
                        else float(actual[field]) < float(before[field])
                    )
                ]
                submission["rxReview"].update(after=actual, remainingViolations=reasons, improvedMetrics=improved)
                if reasons:
                    self._ops_audit.disposition(sid, "RECHECK", status, ctrl.state_version)
            submission["rxReview"]["status"] = status
            self._rx_followup.pop(sid)

    @staticmethod
    def _summarize_backend_stats(work_orders: list[dict[str, Any]]) -> dict[str, Any]:
        stats_list = [order["backendStats"] for order in work_orders]
        combined = dict(stats_list[0])
        if len(stats_list) == 1:
            return combined
        for key in ("llmCalls", "promptTokens", "completionTokens", "totalTokens"):
            combined[key] = sum(stats.get(key, 0) for stats in stats_list)
        combined["elapsedMs"] = round(sum(stats.get("elapsedMs", 0.0) for stats in stats_list), 3)
        if "fallbackTriggered" in combined:
            combined["fallbackTriggered"] = any(stats.get("fallbackTriggered") for stats in stats_list)
            combined["fallbackServiceIds"] = [
                sid for stats in stats_list for sid in stats.get("fallbackServiceIds", [])
            ]
        for key in ("error", "fallbackReason"):
            if key in combined:
                combined[key] = " | ".join(stats[key] for stats in stats_list if stats.get(key)) or None
        return combined

    def run_once(self, *, tick_idx: int, is_initial_tick: bool = False) -> dict[str, Any]:
        """执行单轮「事件轮询 → 快照同步 → 双智能体决策 → 路径下发」。"""
        record = {"tick": tick_idx, "eventsCount": 0, "acted": False, "submissions": []}
        polled_events = False
        previous = self.controller
        audit = self._ops_audit
        if self._pending_path is not None:
            if self._event_thread is None and self.config.poll_events_during_confirmation:
                try:
                    self._collect_event_pages(self._buffered_events.append)
                except SimulatorAPIError as exc:
                    record["eventPollError"] = str(exc)
                else:
                    record["bufferedEventIds"] = [event.get("eventId") for event in self._buffered_events]
                    polled_events = True
            submission = self._pending_path
            confirmation = self._confirm_path(submission)
            submission["confirmation"] = confirmation
            if previous is not None:
                self._ops_audit.record_submission(submission, previous.state_version)
            record["pathConfirmation"] = {
                "serviceId": submission["serviceId"], "requestId": submission["requestId"], **confirmation,
            }
            if confirmation["status"] == "pending":
                record["waitCode"] = confirmation["code"]
                return record
            self._track_rejection(submission)
            self._pending_path = None

        try:
            if self._event_thread is not None:
                initial_ready = self._initial_events_ready.is_set()
                poll_error = self._drain_event_queue()
                if poll_error is not None:
                    if poll_error.http_status in {401, 403} or poll_error.code == 1002:
                        raise poll_error
                    record["eventPollError"] = str(poll_error)
                if not initial_ready:
                    record["waitCode"] = poll_error.code if poll_error is not None else None
                    return record
            elif not polled_events:
                self._collect_event_pages(self._buffered_events.append)
            raw_events = self._buffered_events.copy()
            is_initial_tick = is_initial_tick or self.controller is None
            now = time.monotonic()
            check_rx = self.config.enable_rx_trigger and (
                is_initial_tick
                or self._last_rx_check_at is None
                or now - self._last_rx_check_at >= self.config.rx_check_interval_sec
            )

            review_due = not self.config.enable_rx_trigger and any(
                now >= ready for ready, _ in self._rx_followup.values()
            )
            event_retry_due = any(
                sid in self._last_rejection_at and not self._rejection_cooling(sid, now)
                for sid in audit.pending_events
            )
            needs_snapshot = (bool(raw_events) or is_initial_tick or check_rx or self._snapshot_required
                              or review_due or event_retry_due)
            if not needs_snapshot and not self._pending_services:
                return record

            changed_services = {
                str(payload["serviceId"])
                for ev in raw_events
                if ev.get("type") == "service_state_changed"
                and (payload := ev.get("payload") or {}).get("serviceId")
            }
            ctrl = self.controller
            if needs_snapshot:
                prior_status, prior_actuals, prior_cache = self.service_status, self.service_actuals, self._bgv_detail_cache
                ctrl = self.sync_snapshot(
                    refresh_background=is_initial_tick or "eventPollError" in record,
                    changed_background_ids=changed_services,
                    events=raw_events,
                )
                record["snapshotStats"] = self._snapshot_stats
                if self._event_thread is not None:
                    error = self._drain_event_queue()
                    if error is not None:
                        if error.http_status in {401, 403} or error.code == 1002:
                            raise error
                        record["eventPollError"] = str(error)
                    superseding = [ev.get("eventId") for ev in self._buffered_events[len(raw_events):]
                                   if self._invalidates_snapshot(ev)]
                    if superseding:
                        # Keep the last coherent snapshot and reevaluate with the buffered changes.
                        self.controller = previous
                        self.service_status, self.service_actuals, self._bgv_detail_cache = prior_status, prior_actuals, prior_cache
                        self._snapshot_required = True
                        record["snapshotSupersededBy"] = superseding
                        return record
        except SimulatorAPIError as exc:
            if exc.code not in SIMULATION_WAIT_CODES:
                raise
            self._snapshot_required = True
            record["waitCode"] = exc.code
            return record
        assert ctrl is not None
        record["eventsCount"] = len(raw_events)
        self.since_ts_us = max(
            self.since_ts_us,
            max((int(event.get("tsUs") or 0) for event in raw_events), default=0),
        )
        del self._buffered_events[:len(raw_events)]
        target_sids, newly_added, rx_degraded = self._select_target_services(
            ctrl, raw_events, is_initial_tick=is_initial_tick, check_rx=check_rx
        )
        if needs_snapshot:
            audit.snapshot(ctrl, self.service_status, initial=is_initial_tick, rx=set(self._rx_windows) | set(rx_degraded))
            self._review_confirmed_rx(ctrl)
        script_events = self._convert_online_events(raw_events)
        rx_only_new = set(rx_degraded.keys())
        non_rx_new = set(target_sids) - rx_only_new
        if check_rx:
            self._last_rx_check_at = time.monotonic()
            stale_rx = self._pending_rx_only - set(target_sids)
            self._pending_services.difference_update(stale_rx)
            self._pending_rx_only.difference_update(stale_rx)
            self._pending_rx.clear()
        self._pending_rx.update(rx_degraded)
        self._pending_rx_only = (self._pending_rx_only | rx_only_new) - non_rx_new

        target_ids = (self._pending_services | set(target_sids)).intersection(ctrl.services)
        self._pending_services.clear()
        now = time.monotonic()
        target_ids = {sid for sid in target_ids if not self._rejection_cooling(sid, now)}
        state = snapshot_key(ctrl) if target_ids or audit.blocked else ""
        for sid, block in list(audit.blocked.items()):
            if audit.services[sid]["state"] == "KEEP":
                audit.blocked.pop(sid)
                continue
            if sid in ctrl.services and block.key[0] != state and audit.services[sid]["reason"] != "RX_DEGRADED":
                if (
                    not self._rejection_cooling(sid, now)
                    and now - self._last_defer_at.get(sid, -float("inf")) >= self.config.defer_cooldown_sec
                ):
                    target_ids.add(sid)
            elif sid in ctrl.services and block.key[0] == state:
                audit.disposition(sid, "DEFER", block.reason, ctrl.state_version)
        audit.capture_events(script_events, ctrl, previous, target_ids)
        audit.reconcile_events(target_ids, {
            sid: self._event_wait_reason(sid, now) for sid in audit.pending_events.keys() - target_ids
            if audit.services[sid]["state"] == "RECHECK"
        })
        for sid in target_ids:
            audit.first_queued.setdefault(sid, tick_idx)

        tracked = (target_ids | audit.pending_events.keys()).intersection(ctrl.services)
        self._pending_topology_events = {
            sid: events
            for sid in tracked
            if (events := self._work_order_events(self._pending_topology_events.get(sid, []) + script_events, ctrl, [sid]))
        }
        if not target_ids:
            self._pending_rx_only.clear()
            return record

        broken_sids = {
            sid for sid in target_ids
            if ctrl.active_paths.get(sid) is None
            or not evaluate_path(ctrl.graph, ctrl.services[sid], ctrl.active_paths[sid], require_simple=True).passed
        }
        target_sids = sorted(
            target_ids,
            key=lambda sid: (
                sid in audit.blocked,
                sid in self._rx_failed_paths and sid in self._last_reroute_at,
                self.config.prioritize_topology_events and not any(
                    event.event_type.startswith(("link_", "node_"))
                    for event in self._pending_topology_events.get(sid, ())
                ),
                sid not in broken_sids,
                service_priority_key(ctrl.services[sid], ctrl.priority_policy)[:2],
                audit.first_queued[sid], sid,
            ),
        )
        time_sec = script_events[-1].time if script_events else 0
        pending = deque(target_sids)
        work_orders: list[dict[str, Any]] = []
        decisions: dict[str, Any] = {}
        submissions: list[dict[str, Any]] = []
        triggered_rx: set[str] = set()
        tool_call_count = illegal_attempts = illegal_mutations = 0
        order_limit = self.config.max_work_orders_per_tick
        suppressed: list[str] = []
        while pending and (order_limit is None or len(work_orders) < order_limit):
            chunk = [pending.popleft() for _ in range(min(len(pending), self.config.chunk_size))]
            chunk = [sid for sid in chunk if sid in ctrl.services]
            if not chunk:
                continue
            wo_id = f"online-tick-{tick_idx:04d}-{len(work_orders) + 1:03d}"
            related_events = script_events
            if self._pending_topology_events:
                by_index = {event.index: event for event in script_events}
                for sid in chunk:
                    for event in self._pending_topology_events.get(sid, ()):
                        by_index[event.index] = event
                related_events = sorted(by_index.values(), key=lambda event: event.index)
            ctrl.failed_paths = self._rx_failed_paths
            ctrl.failed_node_sequences = self._rx_failed_node_seqs
            ctrl.rx_degraded_paths.clear()
            for sid in chunk:
                path = ctrl.active_paths.get(sid)
                if sid in self._pending_rx and path and self._rx_windows.get(sid, (None, 0))[0] == path:
                    ctrl.rx_degraded_paths[sid] = path
            state = snapshot_key(ctrl)
            diagnosis_keys = {
                sid: diagnosis_key(ctrl, sid, state, ctrl.rx_degraded_paths.get(sid, ())) for sid in chunk
            }
            for sid, key in diagnosis_keys.items():
                if audit.cached_block(sid, key, ctrl.state_version):
                    suppressed.append(sid)
                    chunk.remove(sid)
            if not chunk:
                continue
            work_order_events = self._work_order_events(related_events, ctrl, chunk)
            previous_paths = {sid: list(ctrl.active_paths.get(sid) or ()) for sid in chunk}
            dispatch_ts_us = time.time_ns() // 1_000
            work_order = self.ops_agent.diagnose(
                ctrl,
                work_order_id=wo_id,
                time_sec=max(time_sec, max((event.time for event in work_order_events), default=0)),
                events=work_order_events,
                target_service_ids=chunk,
                newly_added_ids=newly_added,
            )
            for item in work_order.affected_services:
                sid = item["serviceId"]
                rx_reasons = self._pending_rx.pop(sid, None)
                if (
                    rx_reasons and sid in ctrl.rx_degraded_paths
                    and (item["currentPathValid"] or item["impactRole"] == "RX_ACTUAL_DEGRADED")
                ):
                    triggered_rx.add(sid)
                    item["currentPathValid"] = False
                    item["impactRole"] = "RX_ACTUAL_DEGRADED"
                    item["failureReasons"] = list(item["failureReasons"]) + rx_reasons

            agent_report = self.resctl_agent.handle_work_order(work_order, ctrl)
            work_orders.append({
                "workOrderId": wo_id,
                "dispatchTsUs": dispatch_ts_us,
                "serviceIds": chunk,
                "eventIds": [event["attrs"]["eventId"] for event in work_order.events_summary],
                "affectedServices": work_order.affected_services,
                "backendStats": agent_report["backendStats"],
            })
            tool_call_count += agent_report["toolCallCount"]
            illegal_attempts += agent_report["illegalAttempts"]
            illegal_mutations += agent_report["executedIllegalMutations"]
            chunk_decisions = agent_report["decisions"]
            decisions.update(chunk_decisions)
            tool_no_path = {
                call["arguments"]["service_id"]: call["result"]["failureReason"]
                for call in agent_report["toolCalls"]
                if call["tool"] == "find_paths" and call["result"].get("searchStatus") == "NO_PATH"
            }
            linked_events = {}
            for item in work_order.affected_services:
                sid = item["serviceId"]
                decision = chunk_decisions.get(sid, {})
                action = decision.get("action", "RECHECK")
                if action == "APPLY_PATH":
                    audit.link_candidate(sid, decision["linkIds"], decision.get("nodeIds", ()))
                assessment = item.get("teammateRouteAssessment", {}).get("capacitySearch", {})
                if action == "DEFER" and (sid in tool_no_path or assessment.get("status") == "NO_PATH"):
                    reason = assessment.get("failureCode") or str(tool_no_path.get(sid) or "NO_PATH").split(":", 1)[0]
                    cut_links = frozenset(row["linkId"] for row in assessment.get("bandwidthCut", ()))
                    audit.blocked[sid] = BlockedDiagnosis(diagnosis_keys[sid], reason, wo_id, cut_links)
                else:
                    audit.blocked.pop(sid, None)
                    reason = str(decision.get("reason") or action)
                audit.disposition(sid, action, reason, work_order.state_version)
                linked_events[sid] = audit.record_work(sid, wo_id, work_order.state_version, action, tick_idx, reason=reason)
            work_orders[-1].update(snapshotVersion=work_order.state_version, eventIndexes=linked_events)
            if self.config.congestion_relief:
                now_dec = time.monotonic()
                for sid, dec in chunk_decisions.items():
                    if dec["action"] == "DEFER":
                        self._last_defer_at[sid] = now_dec
                    elif dec["action"] == "APPLY_PATH":
                        self._last_defer_at.pop(sid, None)
            pending_paths = [
                (sid, tuple(dec["linkIds"]))
                for sid, dec in chunk_decisions.items()
                if dec["action"] == "APPLY_PATH"
            ]
            for idx, (sid, link_ids) in enumerate(pending_paths):
                submission = self._submit_path(tick_idx, ctrl.services[sid], link_ids)
                submission.update(
                    workOrderId=wo_id, snapshotVersion=work_order.state_version, opsEventIndexes=linked_events[sid],
                    previousPath=previous_paths[sid], rxBefore=self.service_actuals.get(sid),
                )
                submissions.append(submission)
                if submission["result"] in {"accepted", "transport_uncertain"}:
                    confirmation = self._confirm_path(submission)
                    submission["confirmation"] = confirmation
                    if confirmation["status"] == "confirmed":
                        audit.record_submission(submission, work_order.state_version)
                        continue
                    if confirmation["status"] == "pending":
                        self._pending_path = submission
                        record["waitCode"] = confirmation["code"]
                elif submission["result"] == "deferred":
                    record["waitCode"] = submission["errorCode"]
                audit.record_submission(submission, work_order.state_version)
                self._track_rejection(submission)

                # 剩余路径可能依赖本次变更释放的带宽，须以平台快照重新决策。
                unsubmitted = [remaining_sid for remaining_sid, _ in pending_paths[idx + 1 :]]
                if submission["result"] == "deferred":
                    unsubmitted.insert(0, sid)
                pending.extendleft(reversed(unsubmitted))
                for remaining_sid in unsubmitted:
                    del decisions[remaining_sid]
                    if linked_events[remaining_sid]:
                        audit.pending_events.setdefault(remaining_sid, set()).update(linked_events[remaining_sid])
                self._snapshot_required = True
                if "waitCode" not in record:
                    try:
                        ctrl = self.sync_snapshot(refresh_background=False)
                    except SimulatorAPIError as exc:
                        if exc.code not in SIMULATION_WAIT_CODES:
                            raise
                        record["waitCode"] = exc.code
                break
            if "waitCode" in record:
                break

        self._pending_services.update(pending)
        self._pending_rx_only.intersection_update(self._pending_services)
        self._pending_topology_events = {
            sid: events for sid, events in self._pending_topology_events.items()
            if sid in self._pending_services or sid in audit.pending_events
        }
        tick_record = {
            **record,
            "eventIds": [e.get("eventId") for e in raw_events],
            "acted": bool(work_orders),
            "targetServiceIds": target_sids,
            "rxTriggeredServiceIds": sorted(triggered_rx),
            "workOrders": work_orders,
            "backendStats": self._summarize_backend_stats(work_orders) if work_orders else {},
            "suppressedServiceIds": suppressed,
            "decisions": decisions,
            "toolCallCount": tool_call_count,
            "illegalAttempts": illegal_attempts,
            "executedIllegalMutations": illegal_mutations,
            "submissions": submissions,
        }
        if work_orders:
            self.tick_logs.append(tick_record)
        return tick_record

    def _collect_event_pages(self, enqueue) -> None:
        while not self._event_stop.is_set():
            response = self.client.poll_events(
                since_ts_us=self._event_poll_cursor, limit=EVENT_PAGE_SIZE, agent_id=self.ops_agent.agent_id,
            )
            events = response.get("events") or []
            cursor = max(
                int(response.get("nextSinceTsUs") or 0),
                max((int(event.get("tsUs") or 0) for event in events), default=0),
            )
            sensed = time.time_ns() // 1_000
            for event in events:
                enqueue({**event, "sensedTsUs": sensed})
            advanced = cursor > self._event_poll_cursor
            self._event_poll_cursor = max(self._event_poll_cursor, cursor)
            if len(events) < EVENT_PAGE_SIZE or not advanced:
                return

    def _poll_events_in_background(self) -> None:
        while not self._event_stop.is_set():
            started = time.monotonic()
            try:
                self._collect_event_pages(self._event_queue.put)
            except SimulatorAPIError as exc:
                self._event_queue.put(exc)
            else:
                self._initial_events_ready.set()
            finally:
                self._first_event_poll.set()
            elapsed = time.monotonic() - started
            self._event_stop.wait(max(0.05, EVENT_POLL_INTERVAL_SEC - elapsed))

    def _drain_event_queue(self) -> SimulatorAPIError | None:
        error = None
        while True:
            try:
                item = self._event_queue.get_nowait()
            except Empty:
                return error
            if isinstance(item, SimulatorAPIError):
                error = item
            else:
                self._buffered_events.append(item)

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
                self.since_ts_us = max(0, self.t0_ts_us - 1)
                self._event_poll_cursor = self.since_ts_us

        trace_file: Path | None = None
        if self.config.out_dir is not None:
            self.config.out_dir.mkdir(parents=True, exist_ok=True)
            trace_file = self.config.out_dir / "online_trace.jsonl"
            trace_file.write_text("", encoding="utf-8")

        if self.config.poll_interval_sec <= 0:
            ticks_executed = self._run_ticks(t_start, trace_file)
        else:
            self._event_stop.clear()
            self._first_event_poll.clear()
            self._initial_events_ready.clear()
            self._event_thread = Thread(target=self._poll_events_in_background, name="b03-events", daemon=True)
            self._event_thread.start()
            try:
                self._first_event_poll.wait(timeout=self.config.duration_sec)
                ticks_executed = self._run_ticks(t_start, trace_file)
            finally:
                self._event_stop.set()
                self._event_thread.join()
                self._drain_event_queue()
                self._event_thread = None
        if self._buffered_events:
            self._ops_audit.events_without_snapshot(self._convert_online_events(self._buffered_events))
            self._buffered_events.clear()
        self._ops_audit.finish_pending_events()

        accepted_count = sum(1 for s in self.submission_logs if s.get("result") == "accepted")
        deferred_count = sum(1 for s in self.submission_logs if s.get("result") == "deferred")
        confirmed_count = sum(1 for s in self.submission_logs if s.get("confirmation", {}).get("status") == "confirmed")
        fallback_count = sum(
            1
            for t in self.tick_logs
            for order in t["workOrders"]
            if order["backendStats"].get("fallbackTriggered")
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
            "confirmedSubmissions": confirmed_count,
            "unconfirmedAcceptedSubmissions": accepted_count - confirmed_count,
            "deferredSubmissions": deferred_count,
            "rejectedOrErrorSubmissions": len(self.submission_logs) - accepted_count - deferred_count,
            "fallbackTriggerCount": fallback_count,
            "totalIllegalAttempts": sum(t["illegalAttempts"] for t in self.tick_logs),
            "totalExecutedIllegalMutations": total_illegal_exec,
            "capacityMode": self.config.capacity_mode,
            "priorityPolicy": self.config.priority_policy,
            "bandwidthHeadroom": self.config.bandwidth_headroom,
            "rxTriggerCount": sum(len(t["rxTriggeredServiceIds"]) for t in self.tick_logs),
            "apiCallCount": self.client.api_call_count,
            "apiRetryCount": self.client.retry_count,
            "rateLimitHits": self.client.rate_limit_hits,
            "elapsedMs": round((time.perf_counter() - t_start) * 1000.0, 3),
            "submissions": self.submission_logs,
            "opsAudit": self._ops_audit.report(),
            "traceFile": str(trace_file) if trace_file is not None else None,
        }
        return summary

    def _run_ticks(self, t_start: float, trace_file: Path | None) -> int:
        ticks_executed = 0
        for tick_idx in range(1, self.config.max_ticks + 1):
            if (
                self.config.duration_sec is not None
                and (time.perf_counter() - t_start) >= self.config.duration_sec
            ):
                break
            ticks_executed += 1
            rec = self.run_once(tick_idx=tick_idx, is_initial_tick=(tick_idx == 1))
            if trace_file is not None and (
                rec["acted"] or rec["eventsCount"] or rec.get("suppressedServiceIds")
                or rec.get("snapshotSupersededBy")
                or "waitCode" in rec or "pathConfirmation" in rec or "eventPollError" in rec
            ):
                with trace_file.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

            if (
                self.config.stop_when_no_active_services
                and "waitCode" not in rec
                and self.service_status
                and all(st in {"stopped", "finished"} for st in self.service_status.values())
            ):
                break

            delay = self.config.poll_interval_sec
            if "waitCode" in rec:
                delay = max(delay, STATUS_POLL_MIN_SEC)
            if tick_idx < self.config.max_ticks and delay > 0:
                time.sleep(delay)
        return ticks_executed
