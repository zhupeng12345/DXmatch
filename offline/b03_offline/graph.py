"""保留 linkId 的无向多重网络拓扑图及内存事件回放。

同一对节点之间的并行链路（例如 GND001–GND007 间的 L00015 光纤与 L00016 卫通）
作为不同 linkId 的独立边保存在多重图中；链路按双向可通行遍历。
"""

from __future__ import annotations

import math
from typing import Any

from .data_loader import (
    DataValidationError,
    Link,
    Node,
    Position,
    ScenarioData,
    ScriptEvent,
    parse_qos_params,
)


class NetworkGraph:
    """带 linkId 的无向多重图，支持深拷贝与内存态事件更新。"""

    def __init__(
        self,
        scenario_id: str,
        area: dict[str, float],
        nodes: dict[str, Node],
        links: dict[str, Link],
    ) -> None:
        self.scenario_id = scenario_id
        self.area = dict(area)
        self.nodes: dict[str, Node] = {nid: node.clone() for nid, node in nodes.items()}
        self.links: dict[str, Link] = {lid: link.clone() for lid, link in links.items()}
        self._adjacency: dict[str, list[str]] = {nid: [] for nid in self.nodes}
        for link_id in sorted(self.links.keys()):
            link = self.links[link_id]
            if link.src_node_id not in self.nodes or link.dst_node_id not in self.nodes:
                raise DataValidationError(
                    f"链路 {link_id} 端点不存在于节点集合: {link.src_node_id} - {link.dst_node_id}"
                )
            self._adjacency[link.src_node_id].append(link_id)
            self._adjacency[link.dst_node_id].append(link_id)

    @classmethod
    def from_scenario(cls, scenario: ScenarioData) -> NetworkGraph:
        return cls(
            scenario_id=scenario.scenario_id,
            area=scenario.area,
            nodes=scenario.nodes,
            links=scenario.links,
        )

    def clone(self) -> NetworkGraph:
        """返回独立深拷贝，确保事件回放只修改内存副本。"""
        return NetworkGraph(
            scenario_id=self.scenario_id,
            area=self.area,
            nodes=self.nodes,
            links=self.links,
        )

    def other_endpoint(self, link_id: str, node_id: str) -> str | None:
        """沿无向链路从一端走向另一端；若 node_id 不是该链路端点则返回 None。"""
        link = self.links.get(link_id)
        if link is None:
            return None
        if link.src_node_id == node_id:
            return link.dst_node_id
        if link.dst_node_id == node_id:
            return link.src_node_id
        return None

    def parallel_links(self, node_a: str, node_b: str) -> list[Link]:
        """返回两个节点之间的全部并行链路（按 linkId 升序）。"""
        result: list[Link] = []
        for link_id in self._adjacency.get(node_a, ()):
            link = self.links[link_id]
            if self.other_endpoint(link_id, node_a) == node_b:
                result.append(link)
        return result

    def neighbors(
        self,
        node_id: str,
        *,
        only_up_links: bool = True,
        only_online_nodes: bool = True,
    ) -> list[tuple[str, str]]:
        """返回从 node_id 出发的 (link_id, next_node_id) 列表（按 link_id 确定性排序）。"""
        if node_id not in self.nodes:
            return []
        if only_online_nodes and self.nodes[node_id].status != "online":
            return []

        edges: list[tuple[str, str]] = []
        for link_id in self._adjacency[node_id]:
            link = self.links[link_id]
            if only_up_links and link.status != "up":
                continue
            other = self.other_endpoint(link_id, node_id)
            if other is None:
                continue
            if only_online_nodes and self.nodes[other].status != "online":
                continue
            edges.append((link_id, other))
        return edges

    def incident_link_ids(self, node_id: str) -> list[str]:
        """返回连接至指定节点的全部链路 ID（按 linkId 升序）。"""
        return list(self._adjacency.get(node_id, ()))

    def apply_link_param_change(self, event: ScriptEvent) -> dict[str, Any]:
        """在当前内存图中应用 link_param_change 事件，并返回变更前后快照。"""
        if event.event_type != "link_param_change":
            raise DataValidationError(
                f"apply_link_param_change 仅接受 link_param_change，当前为: {event.event_type}"
            )
        link_id = event.attrs.get("linkId")
        if not isinstance(link_id, str) or link_id not in self.links:
            raise DataValidationError(f"事件引用了不存在的链路 ID: {link_id!r}")

        new_params = parse_qos_params(event.attrs, f"event[{event.index}]({link_id})")
        link = self.links[link_id]
        before = link.params.to_dict()
        link.params = new_params
        after = link.params.to_dict()
        return {
            "eventType": event.event_type,
            "linkId": link_id,
            "linkType": link.link_type,
            "endpoints": [link.src_node_id, link.dst_node_id],
            "before": before,
            "after": after,
        }

    def apply_link_state(self, event: ScriptEvent) -> dict[str, Any]:
        """在当前内存图中应用 link_state（up/down）事件。"""
        if event.event_type != "link_state":
            raise DataValidationError(f"apply_link_state 仅接受 link_state，当前为: {event.event_type}")
        link_id = event.attrs.get("linkId")
        state = event.attrs.get("state")
        if not isinstance(link_id, str) or link_id not in self.links:
            raise DataValidationError(f"事件引用了不存在的链路 ID: {link_id!r}")
        if state not in {"up", "down"}:
            raise DataValidationError(f"link_state 非法状态: {state!r}")

        link = self.links[link_id]
        before_status = link.status
        link.status = state
        return {
            "eventType": event.event_type,
            "linkId": link_id,
            "linkType": link.link_type,
            "endpoints": [link.src_node_id, link.dst_node_id],
            "beforeStatus": before_status,
            "afterStatus": link.status,
        }

    def apply_node_state(self, event: ScriptEvent) -> dict[str, Any]:
        """在当前内存图中应用 node_offline / node_online 事件。"""
        if event.event_type not in {"node_offline", "node_online"}:
            raise DataValidationError(f"apply_node_state 收到不支持类型: {event.event_type}")
        node_id = event.attrs.get("nodeId")
        if not isinstance(node_id, str) or node_id not in self.nodes:
            raise DataValidationError(f"事件引用了不存在的节点 ID: {node_id!r}")

        target_status = "offline" if event.event_type == "node_offline" else "online"
        node = self.nodes[node_id]
        before_status = node.status
        node.status = target_status
        return {
            "eventType": event.event_type,
            "nodeId": node_id,
            "nodeType": node.node_type,
            "beforeStatus": before_status,
            "afterStatus": node.status,
            "incidentLinkIds": self.incident_link_ids(node_id),
        }

    def apply_node_move(self, event: ScriptEvent) -> dict[str, Any]:
        """在当前内存图中应用 node_move 事件（P1 仅更新坐标并标记移动边界）。"""
        if event.event_type != "node_move":
            raise DataValidationError(f"apply_node_move 仅接受 node_move，当前为: {event.event_type}")
        node_id = event.attrs.get("nodeId")
        if not isinstance(node_id, str) or node_id not in self.nodes:
            raise DataValidationError(f"事件引用了不存在的节点 ID: {node_id!r}")

        to_x = float(event.attrs["toX"])
        to_y = float(event.attrs["toY"])
        node = self.nodes[node_id]
        before_pos = node.position.to_dict()
        node.position = Position(x=to_x, y=to_y)
        dist = math.hypot(to_x - before_pos["x"], to_y - before_pos["y"])
        return {
            "eventType": event.event_type,
            "nodeId": node_id,
            "nodeType": node.node_type,
            "beforePosition": before_pos,
            "afterPosition": node.position.to_dict(),
            "eventFromPosition": {"x": float(event.attrs["fromX"]), "y": float(event.attrs["fromY"])},
            "distanceMeters": round(dist, 3),
            "boundaryNote": "P1 仅更新节点坐标并单独标记移动后区间；在线视距链路派生与本地镜像字段差异留待联调验证。",
        }

    def apply_event(self, event: ScriptEvent) -> dict[str, Any]:
        """统一分派并应用单条脚本事件到当前内存拓扑。"""
        if event.event_type == "link_param_change":
            return self.apply_link_param_change(event)
        if event.event_type == "link_state":
            return self.apply_link_state(event)
        if event.event_type in {"node_offline", "node_online"}:
            return self.apply_node_state(event)
        if event.event_type == "node_move":
            return self.apply_node_move(event)
        if event.event_type == "service_adjust":
            return {
                "eventType": event.event_type,
                "op": event.attrs.get("op"),
                "serviceId": event.attrs.get("serviceId"),
                "topologyChanged": False,
            }
        if event.event_type == "stop":
            return {"eventType": "stop", "stopped": True, "topologyChanged": False}
        raise DataValidationError(f"不支持的事件类型: {event.event_type!r}")
