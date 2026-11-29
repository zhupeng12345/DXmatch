"""单业务端到端 QoS 配置复算与路径有效性检查。

合成口径与生成器及配置校验一致（单流名义配置复算，非在线实测）：
- 带宽 B = min(b_i)                     (bps)
- 时延 D = sum(d_i)                     (ms)
- 抖动 J = sqrt(sum(j_i^2))             (ms)
- 丢包率 P = 1 - prod(1 - p_i)          (0~1 小数)
- 误码率 E ≈ sum(e_i)                   (0~1 小数)
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

from .data_loader import Link, QoSRequirement, Service
from .graph import NetworkGraph

QOS_EPS = 1e-12


@dataclass(frozen=True)
class PathMetrics:
    bandwidth_bps: int
    delay_ms: float
    jitter_ms: float
    packet_loss_rate: float
    ber: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "bandwidthBps": self.bandwidth_bps,
            "bandwidthMbps": round(self.bandwidth_bps / 1_000_000.0, 6),
            "delayMs": round(self.delay_ms, 6),
            "jitterMs": round(self.jitter_ms, 6),
            "packetLossRate": round(self.packet_loss_rate, 9),
            "packetLossPct": round(self.packet_loss_rate * 100.0, 6),
            "ber": float(f"{self.ber:.12g}"),
        }


@dataclass(frozen=True)
class QoSViolation:
    metric: str
    code: str
    actual: float | int
    threshold: float | int
    operator: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "code": self.code,
            "actual": self.actual,
            "threshold": self.threshold,
            "operator": self.operator,
            "message": self.message,
        }


@dataclass(frozen=True)
class StructuralError:
    code: str
    message: str
    hop_index: int | None = None
    link_id: str | None = None
    node_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hop_index is not None:
            data["hopIndex"] = self.hop_index
        if self.link_id is not None:
            data["linkId"] = self.link_id
        if self.node_id is not None:
            data["nodeId"] = self.node_id
        return data


@dataclass(frozen=True)
class PathEvaluation:
    link_ids: tuple[str, ...]
    node_ids: tuple[str, ...]
    structural_valid: bool
    qos_passed: bool
    passed: bool
    metrics: PathMetrics | None
    structural_errors: tuple[StructuralError, ...] = field(default_factory=tuple)
    qos_violations: tuple[QoSViolation, ...] = field(default_factory=tuple)

    def failure_reasons(self) -> list[str]:
        reasons = [f"{err.code}: {err.message}" for err in self.structural_errors]
        reasons.extend(f"{v.code}: {v.message}" for v in self.qos_violations)
        return reasons

    def to_dict(self) -> dict[str, Any]:
        return {
            "linkIds": list(self.link_ids),
            "nodeIds": list(self.node_ids),
            "hopCount": len(self.link_ids),
            "structuralValid": self.structural_valid,
            "qosPassed": self.qos_passed,
            "passed": self.passed,
            "metrics": self.metrics.to_dict() if self.metrics is not None else None,
            "structuralErrors": [e.to_dict() for e in self.structural_errors],
            "qosViolations": [v.to_dict() for v in self.qos_violations],
            "failureReasons": self.failure_reasons(),
        }


def compute_path_metrics(links: Sequence[Link]) -> PathMetrics:
    """按单业务配置口径逐跳合成五项端到端 QoS 指标。"""
    if not links:
        raise ValueError("链路列表不能为空，无法计算端到端 QoS")

    bandwidth_bps = min(link.params.bandwidth_bps for link in links)
    delay_ms = sum(link.params.delay_ms for link in links)
    jitter_ms = math.sqrt(sum(link.params.jitter_ms ** 2 for link in links))
    survival = math.prod(1.0 - link.params.packet_loss_rate for link in links)
    packet_loss_rate = 1.0 - survival
    ber = sum(link.params.ber for link in links)

    return PathMetrics(
        bandwidth_bps=bandwidth_bps,
        delay_ms=delay_ms,
        jitter_ms=jitter_ms,
        packet_loss_rate=packet_loss_rate,
        ber=ber,
    )


def check_qos_violations(metrics: PathMetrics, requirement: QoSRequirement) -> list[QoSViolation]:
    """逐项核对五项 QoS 约束，返回所有超限项。"""
    violations: list[QoSViolation] = []

    if metrics.bandwidth_bps < requirement.bandwidth_bps:
        violations.append(
            QoSViolation(
                metric="bandwidthBps",
                code="BANDWIDTH_INSUFFICIENT",
                actual=metrics.bandwidth_bps,
                threshold=requirement.bandwidth_bps,
                operator=">=",
                message=(
                    f"瓶颈带宽不足: {metrics.bandwidth_bps} bps "
                    f"({metrics.bandwidth_bps / 1e6:.3f} Mbps) < 需求下限 {requirement.bandwidth_bps} bps"
                ),
            )
        )

    if metrics.delay_ms > requirement.delay_ms + QOS_EPS:
        violations.append(
            QoSViolation(
                metric="delayMs",
                code="DELAY_EXCEEDED",
                actual=round(metrics.delay_ms, 6),
                threshold=requirement.delay_ms,
                operator="<=",
                message=f"端到端时延超限: {metrics.delay_ms:.4f} ms > 需求上限 {requirement.delay_ms} ms",
            )
        )

    if metrics.jitter_ms > requirement.jitter_ms + QOS_EPS:
        violations.append(
            QoSViolation(
                metric="jitterMs",
                code="JITTER_EXCEEDED",
                actual=round(metrics.jitter_ms, 6),
                threshold=requirement.jitter_ms,
                operator="<=",
                message=f"端到端抖动超限: {metrics.jitter_ms:.4f} ms > 需求上限 {requirement.jitter_ms} ms",
            )
        )

    if metrics.packet_loss_rate > requirement.packet_loss_rate + QOS_EPS:
        violations.append(
            QoSViolation(
                metric="packetLossRate",
                code="PACKET_LOSS_EXCEEDED",
                actual=round(metrics.packet_loss_rate, 9),
                threshold=requirement.packet_loss_rate,
                operator="<=",
                message=(
                    f"端到端丢包率超限: {metrics.packet_loss_rate * 100:.4f}% "
                    f"> 需求上限 {requirement.packet_loss_rate * 100:.4f}%"
                ),
            )
        )

    if metrics.ber > requirement.ber + QOS_EPS:
        violations.append(
            QoSViolation(
                metric="ber",
                code="BER_EXCEEDED",
                actual=float(f"{metrics.ber:.12g}"),
                threshold=requirement.ber,
                operator="<=",
                message=f"端到端误码率超限: {metrics.ber:.6g} > 需求上限 {requirement.ber:.6g}",
            )
        )

    return violations


def evaluate_path(
    graph: NetworkGraph,
    service: Service,
    link_ids: Sequence[str],
    *,
    require_simple: bool = True,
) -> PathEvaluation:
    """校验路径连通性、可用性、无环性与起终点，并复算五项 QoS。"""
    link_tuple = tuple(link_ids)
    errors: list[StructuralError] = []

    src_id = service.src_node_id
    dst_id = service.dst_node_id

    if src_id not in graph.nodes:
        errors.append(StructuralError("NODE_NOT_FOUND", f"源节点不存在于拓扑中: {src_id}", node_id=src_id))
    elif graph.nodes[src_id].status != "online":
        errors.append(StructuralError("NODE_OFFLINE", f"源节点离线: {src_id}", node_id=src_id))

    if dst_id not in graph.nodes:
        errors.append(StructuralError("NODE_NOT_FOUND", f"宿节点不存在于拓扑中: {dst_id}", node_id=dst_id))
    elif graph.nodes[dst_id].status != "online":
        errors.append(StructuralError("NODE_OFFLINE", f"宿节点离线: {dst_id}", node_id=dst_id))

    if not link_tuple:
        errors.append(StructuralError("EMPTY_PATH", "路径链路序列为空"))
        return PathEvaluation(
            link_ids=link_tuple,
            node_ids=(),
            structural_valid=False,
            qos_passed=False,
            passed=False,
            metrics=None,
            structural_errors=tuple(errors),
            qos_violations=(),
        )

    if errors:
        return PathEvaluation(
            link_ids=link_tuple,
            node_ids=(),
            structural_valid=False,
            qos_passed=False,
            passed=False,
            metrics=None,
            structural_errors=tuple(errors),
            qos_violations=(),
        )

    traversed_nodes: list[str] = [src_id]
    visited_nodes: set[str] = {src_id}
    used_links: list[Link] = []
    current = src_id

    for hop_idx, link_id in enumerate(link_tuple):
        link = graph.links.get(link_id)
        if link is None:
            errors.append(
                StructuralError(
                    "LINK_NOT_FOUND",
                    f"第 {hop_idx + 1} 跳链路不存在: {link_id}",
                    hop_index=hop_idx,
                    link_id=link_id,
                )
            )
            break

        if link.status != "up":
            errors.append(
                StructuralError(
                    "LINK_DOWN",
                    f"第 {hop_idx + 1} 跳链路处于不可用状态 ({link.status}): {link_id}",
                    hop_index=hop_idx,
                    link_id=link_id,
                )
            )

        next_node = graph.other_endpoint(link_id, current)
        if next_node is None:
            errors.append(
                StructuralError(
                    "PATH_DISCONTINUOUS",
                    (
                        f"第 {hop_idx + 1} 跳链路 {link_id} ({link.src_node_id}–{link.dst_node_id}) "
                        f"与当前节点 {current} 不连续"
                    ),
                    hop_index=hop_idx,
                    link_id=link_id,
                    node_id=current,
                )
            )
            break

        if next_node not in graph.nodes:
            errors.append(
                StructuralError(
                    "NODE_NOT_FOUND",
                    f"第 {hop_idx + 1} 跳到达的节点不存在: {next_node}",
                    hop_index=hop_idx,
                    link_id=link_id,
                    node_id=next_node,
                )
            )
            break

        if graph.nodes[next_node].status != "online":
            errors.append(
                StructuralError(
                    "NODE_OFFLINE",
                    f"第 {hop_idx + 1} 跳经过的节点离线: {next_node}",
                    hop_index=hop_idx,
                    link_id=link_id,
                    node_id=next_node,
                )
            )

        if require_simple and next_node in visited_nodes:
            errors.append(
                StructuralError(
                    "PATH_CYCLE",
                    f"第 {hop_idx + 1} 跳链路 {link_id} 回到已访问节点 {next_node}，存在环路",
                    hop_index=hop_idx,
                    link_id=link_id,
                    node_id=next_node,
                )
            )

        traversed_nodes.append(next_node)
        visited_nodes.add(next_node)
        used_links.append(link)
        current = next_node

    if not errors and current != dst_id:
        errors.append(
            StructuralError(
                "ENDPOINT_MISMATCH",
                f"路径终点为 {current}，与业务目的节点 {dst_id} 不一致",
                node_id=current,
            )
        )

    structural_valid = len(errors) == 0
    if not structural_valid:
        return PathEvaluation(
            link_ids=link_tuple,
            node_ids=tuple(traversed_nodes),
            structural_valid=False,
            qos_passed=False,
            passed=False,
            metrics=None,
            structural_errors=tuple(errors),
            qos_violations=(),
        )

    metrics = compute_path_metrics(used_links)
    violations = check_qos_violations(metrics, service.requirement)
    qos_passed = len(violations) == 0
    return PathEvaluation(
        link_ids=link_tuple,
        node_ids=tuple(traversed_nodes),
        structural_valid=True,
        qos_passed=qos_passed,
        passed=qos_passed,
        metrics=metrics,
        structural_errors=(),
        qos_violations=tuple(violations),
    )
