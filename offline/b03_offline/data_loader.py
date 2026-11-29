"""读取并校验 B03 离线场景数据（拓扑、业务、脚本与测试用例夹具）。

本模块仅以只读方式读取原始 JSON 文件，绝不修改官方数据集。
路径搜索不会从本模块读取 service-paths.json。
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class DataValidationError(ValueError):
    """输入文件缺失、格式错误或引用不一致时抛出的异常。"""


@dataclass(frozen=True)
class Position:
    x: float
    y: float

    def to_dict(self) -> dict[str, float]:
        return {"x": self.x, "y": self.y}


@dataclass
class Node:
    node_id: str
    name: str
    node_type: str
    ip: str
    mask: str
    position: Position
    status: str = "online"

    def clone(self) -> Node:
        return Node(
            node_id=self.node_id,
            name=self.name,
            node_type=self.node_type,
            ip=self.ip,
            mask=self.mask,
            position=Position(self.position.x, self.position.y),
            status=self.status,
        )


@dataclass
class LinkParams:
    delay_ms: float
    jitter_ms: float
    bandwidth_bps: int
    ber: float
    packet_loss_rate: float

    def clone(self) -> LinkParams:
        return LinkParams(
            delay_ms=self.delay_ms,
            jitter_ms=self.jitter_ms,
            bandwidth_bps=self.bandwidth_bps,
            ber=self.ber,
            packet_loss_rate=self.packet_loss_rate,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "delayMs": self.delay_ms,
            "jitterMs": self.jitter_ms,
            "bandwidthBps": self.bandwidth_bps,
            "ber": self.ber,
            "packetLossRate": self.packet_loss_rate,
        }


@dataclass
class Link:
    link_id: str
    link_type: str
    src_node_id: str
    dst_node_id: str
    params: LinkParams
    status: str = "up"

    def clone(self) -> Link:
        return Link(
            link_id=self.link_id,
            link_type=self.link_type,
            src_node_id=self.src_node_id,
            dst_node_id=self.dst_node_id,
            params=self.params.clone(),
            status=self.status,
        )


@dataclass(frozen=True)
class QoSRequirement:
    delay_ms: float
    jitter_ms: float
    bandwidth_bps: int
    ber: float
    packet_loss_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "delayMs": self.delay_ms,
            "jitterMs": self.jitter_ms,
            "bandwidthBps": self.bandwidth_bps,
            "ber": self.ber,
            "packetLossRate": self.packet_loss_rate,
        }


@dataclass(frozen=True)
class Service:
    service_id: str
    category: str
    service_type: str
    src_node_id: str
    dst_node_id: str
    requirement: QoSRequirement
    priority: int
    start_at_sec: float = 0.0
    media: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "serviceId": self.service_id,
            "category": self.category,
            "serviceType": self.service_type,
            "srcNodeId": self.src_node_id,
            "dstNodeId": self.dst_node_id,
            "requirement": self.requirement.to_dict(),
            "priority": self.priority,
            "startAtSec": self.start_at_sec,
        }
        if self.media is not None:
            data["media"] = dict(self.media)
        return data


@dataclass(frozen=True)
class ScriptEvent:
    index: int
    time: int
    event_type: str
    attrs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "time": self.time,
            "eventType": self.event_type,
            "attrs": dict(self.attrs),
        }


@dataclass(frozen=True)
class ScenarioData:
    scenario_id: str
    area: dict[str, float]
    nodes: dict[str, Node]
    links: dict[str, Link]
    services: dict[str, Service]
    events: list[ScriptEvent]
    topology_path: Path
    service_path: Path
    script_path: Path


@dataclass(frozen=True)
class CaseSpec:
    case_id: str
    title: str
    suite_id: str
    scenario_id: str
    script_id: str
    scenario_dir: str
    script_file: str
    event_index: int
    expected_event_time_sec: int
    expected_link_id: str
    service_id: str
    initial_path_link_ids: tuple[str, ...]
    initial_path_assumption: str
    scope_notice: str
    max_candidates: int = 3
    max_expansions: int = 5000
    max_hops: int = 12
    transit_node_types: tuple[str, ...] = ("ground",)
    case_path: Path | None = None


def sha256_file(path: Path) -> str:
    """计算文件的 SHA-256 摘要，用于验证原始文件未被改动。"""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path, label: str) -> Any:
    if not path.is_file():
        raise DataValidationError(f"{label} 文件不存在: {path}")
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as exc:
        raise DataValidationError(f"{label} JSON 解析失败 ({path}): {exc}") from exc


def _require_non_empty_str(obj: dict[str, Any], key: str, context: str) -> str:
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip():
        raise DataValidationError(f"{context} 缺少有效字符串字段 {key}")
    return val


def _require_finite_number(obj: dict[str, Any], key: str, context: str) -> float:
    val = obj.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise DataValidationError(f"{context} 字段 {key} 必须为有限数值，当前为: {val!r}")
    return float(val)


def parse_qos_params(raw: dict[str, Any], context: str) -> LinkParams:
    if not isinstance(raw, dict):
        raise DataValidationError(f"{context} 参数必须为 JSON 对象")
    delay_ms = _require_finite_number(raw, "delayMs", context)
    jitter_ms = _require_finite_number(raw, "jitterMs", context)
    bw_raw = _require_finite_number(raw, "bandwidthBps", context)
    ber = _require_finite_number(raw, "ber", context)
    plr = _require_finite_number(raw, "packetLossRate", context)

    if delay_ms < 0:
        raise DataValidationError(f"{context} delayMs 不能为负: {delay_ms}")
    if jitter_ms < 0:
        raise DataValidationError(f"{context} jitterMs 不能为负: {jitter_ms}")
    if bw_raw <= 0:
        raise DataValidationError(f"{context} bandwidthBps 必须大于 0: {bw_raw}")
    if not (0.0 <= ber <= 1.0):
        raise DataValidationError(f"{context} ber 超出 [0, 1] 范围: {ber}")
    if not (0.0 <= plr <= 1.0):
        raise DataValidationError(f"{context} packetLossRate 超出 [0, 1] 范围: {plr}")

    return LinkParams(
        delay_ms=delay_ms,
        jitter_ms=jitter_ms,
        bandwidth_bps=int(round(bw_raw)),
        ber=ber,
        packet_loss_rate=plr,
    )


def load_topology(topology_path: Path) -> tuple[str, dict[str, float], dict[str, Node], dict[str, Link]]:
    raw = _read_json(topology_path, "拓扑")
    if not isinstance(raw, dict):
        raise DataValidationError(f"拓扑根节点必须为对象: {topology_path}")

    scenario_id = _require_non_empty_str(raw, "scenarioId", "net-topo.json")
    area_raw = raw.get("area")
    if not isinstance(area_raw, dict):
        raise DataValidationError("net-topo.json 缺少 area 对象")
    area = {
        "w": _require_finite_number(area_raw, "w", "net-topo.json.area"),
        "h": _require_finite_number(area_raw, "h", "net-topo.json.area"),
    }

    raw_nodes = raw.get("nodes")
    raw_links = raw.get("links")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise DataValidationError("net-topo.json 缺少非空 nodes 列表")
    if not isinstance(raw_links, list) or not raw_links:
        raise DataValidationError("net-topo.json 缺少非空 links 列表")

    nodes: dict[str, Node] = {}
    for idx, item in enumerate(raw_nodes):
        ctx = f"nodes[{idx}]"
        if not isinstance(item, dict):
            raise DataValidationError(f"{ctx} 必须为对象")
        node_id = _require_non_empty_str(item, "nodeId", ctx)
        if node_id in nodes:
            raise DataValidationError(f"重复的节点 ID: {node_id}")
        pos_raw = item.get("position")
        if not isinstance(pos_raw, dict):
            raise DataValidationError(f"{ctx} ({node_id}) 缺少 position 对象")
        pos = Position(
            x=_require_finite_number(pos_raw, "x", f"{ctx}.position"),
            y=_require_finite_number(pos_raw, "y", f"{ctx}.position"),
        )
        nodes[node_id] = Node(
            node_id=node_id,
            name=_require_non_empty_str(item, "name", ctx),
            node_type=_require_non_empty_str(item, "nodeType", ctx),
            ip=_require_non_empty_str(item, "ip", ctx),
            mask=_require_non_empty_str(item, "mask", ctx),
            position=pos,
            status=str(item.get("status", "online")),
        )

    links: dict[str, Link] = {}
    for idx, item in enumerate(raw_links):
        ctx = f"links[{idx}]"
        if not isinstance(item, dict):
            raise DataValidationError(f"{ctx} 必须为对象")
        link_id = _require_non_empty_str(item, "linkId", ctx)
        if link_id in links:
            raise DataValidationError(f"重复的链路 ID: {link_id}")
        src = _require_non_empty_str(item, "srcNodeId", ctx)
        dst = _require_non_empty_str(item, "dstNodeId", ctx)
        if src not in nodes:
            raise DataValidationError(f"链路 {link_id} 引用了不存在的源节点: {src}")
        if dst not in nodes:
            raise DataValidationError(f"链路 {link_id} 引用了不存在的宿节点: {dst}")
        if src == dst:
            raise DataValidationError(f"链路 {link_id} 存在自环端点: {src}")
        params = parse_qos_params(item.get("params"), f"link {link_id}.params")
        links[link_id] = Link(
            link_id=link_id,
            link_type=_require_non_empty_str(item, "linkType", ctx),
            src_node_id=src,
            dst_node_id=dst,
            params=params,
            status=str(item.get("status", "up")),
        )

    return scenario_id, area, nodes, links


def load_services(service_path: Path, valid_node_ids: set[str]) -> dict[str, Service]:
    raw = _read_json(service_path, "业务")
    if not isinstance(raw, list) or not raw:
        raise DataValidationError(f"bg-service.json 必须为非空数组: {service_path}")

    services: dict[str, Service] = {}
    for idx, item in enumerate(raw):
        ctx = f"services[{idx}]"
        if not isinstance(item, dict):
            raise DataValidationError(f"{ctx} 必须为对象")
        service_id = _require_non_empty_str(item, "serviceId", ctx)
        if service_id in services:
            raise DataValidationError(f"重复的业务 ID: {service_id}")
        src = _require_non_empty_str(item, "srcNodeId", ctx)
        dst = _require_non_empty_str(item, "dstNodeId", ctx)
        if src not in valid_node_ids:
            raise DataValidationError(f"业务 {service_id} 的源节点不存在于拓扑中: {src}")
        if dst not in valid_node_ids:
            raise DataValidationError(f"业务 {service_id} 的宿节点不存在于拓扑中: {dst}")
        if src == dst:
            raise DataValidationError(f"业务 {service_id} 源宿节点相同: {src}")
        req_parsed = parse_qos_params(item.get("requirement"), f"service {service_id}.requirement")
        priority_val = item.get("priority")
        if isinstance(priority_val, bool) or not isinstance(priority_val, int) or not (1 <= priority_val <= 8):
            raise DataValidationError(f"业务 {service_id} 的 priority 须为 1–8 整数，当前: {priority_val!r}")
        start_at = _require_finite_number(item, "startAtSec", ctx) if "startAtSec" in item else 0.0
        media = item.get("media")
        if media is not None and not isinstance(media, dict):
            raise DataValidationError(f"业务 {service_id} 的 media 必须为对象或省略")

        services[service_id] = Service(
            service_id=service_id,
            category=_require_non_empty_str(item, "category", ctx),
            service_type=_require_non_empty_str(item, "serviceType", ctx),
            src_node_id=src,
            dst_node_id=dst,
            requirement=QoSRequirement(
                delay_ms=req_parsed.delay_ms,
                jitter_ms=req_parsed.jitter_ms,
                bandwidth_bps=req_parsed.bandwidth_bps,
                ber=req_parsed.ber,
                packet_loss_rate=req_parsed.packet_loss_rate,
            ),
            priority=priority_val,
            start_at_sec=start_at,
            media=media,
        )

    return services


def load_script_events(
    script_path: Path,
    valid_node_ids: set[str],
    valid_link_ids: set[str],
) -> list[ScriptEvent]:
    raw = _read_json(script_path, "事件脚本")
    if not isinstance(raw, list):
        raise DataValidationError(f"事件脚本必须为数组: {script_path}")

    events: list[ScriptEvent] = []
    for idx, item in enumerate(raw):
        ctx = f"events[{idx}]"
        if not isinstance(item, dict):
            raise DataValidationError(f"{ctx} 必须为对象")
        time_val = item.get("time")
        if isinstance(time_val, bool) or not isinstance(time_val, int) or time_val < 0:
            raise DataValidationError(f"{ctx} time 必须为非负整数，当前: {time_val!r}")
        event_type = _require_non_empty_str(item, "eventType", ctx)
        attrs = item.get("attrs")
        if not isinstance(attrs, dict):
            raise DataValidationError(f"{ctx} attrs 必须为对象")

        # 校验事件引用的节点/链路确实存在于拓扑中
        if event_type == "link_param_change":
            link_id = _require_non_empty_str(attrs, "linkId", f"{ctx}.attrs")
            if link_id not in valid_link_ids:
                raise DataValidationError(f"{ctx} 引用了不存在的链路: {link_id}")
            parse_qos_params(attrs, f"{ctx}.attrs({link_id})")
        elif event_type == "link_state":
            link_id = _require_non_empty_str(attrs, "linkId", f"{ctx}.attrs")
            if link_id not in valid_link_ids:
                raise DataValidationError(f"{ctx} 引用了不存在的链路: {link_id}")
            state = _require_non_empty_str(attrs, "state", f"{ctx}.attrs")
            if state not in {"up", "down"}:
                raise DataValidationError(f"{ctx} link_state.state 须为 up/down，当前: {state!r}")
        elif event_type in {"node_offline", "node_online"}:
            node_id = _require_non_empty_str(attrs, "nodeId", f"{ctx}.attrs")
            if node_id not in valid_node_ids:
                raise DataValidationError(f"{ctx} 引用了不存在的节点: {node_id}")
            if "state" in attrs:
                expected_state = "offline" if event_type == "node_offline" else "online"
                if attrs["state"] != expected_state:
                    raise DataValidationError(
                        f"{ctx} {event_type} 的 state 应为 {expected_state!r}，当前: {attrs['state']!r}"
                    )
        elif event_type == "node_move":
            node_id = _require_non_empty_str(attrs, "nodeId", f"{ctx}.attrs")
            if node_id not in valid_node_ids:
                raise DataValidationError(f"{ctx} 引用了不存在的节点: {node_id}")
            for coord_key in ("fromX", "fromY", "toX", "toY"):
                _require_finite_number(attrs, coord_key, f"{ctx}.attrs")
        elif event_type == "service_adjust":
            op = _require_non_empty_str(attrs, "op", f"{ctx}.attrs")
            if op == "add":
                _require_non_empty_str(attrs, "serviceId", f"{ctx}.attrs")
                _require_non_empty_str(attrs, "serviceType", f"{ctx}.attrs")
                src = _require_non_empty_str(attrs, "srcNodeId", f"{ctx}.attrs")
                dst = _require_non_empty_str(attrs, "dstNodeId", f"{ctx}.attrs")
                if src not in valid_node_ids or dst not in valid_node_ids:
                    raise DataValidationError(f"{ctx} 新增业务端点不存在于拓扑中: {src} -> {dst}")
                parse_qos_params(attrs.get("requirement"), f"{ctx}.attrs.requirement")
                prio = attrs.get("priority")
                if isinstance(prio, bool) or not isinstance(prio, int) or not (1 <= prio <= 8):
                    raise DataValidationError(f"{ctx} 新增业务 priority 须为 1–8 整数，当前: {prio!r}")
        elif event_type == "stop":
            pass
        else:
            raise DataValidationError(f"{ctx} 出现未识别的事件类型: {event_type!r}")

        events.append(ScriptEvent(index=idx, time=time_val, event_type=event_type, attrs=dict(attrs)))

    return events


def parse_added_service_from_event(event: ScriptEvent, valid_node_ids: set[str]) -> Service:
    """将 service_adjust (op=add) 事件转换为 Service 对象。

    与随包收发软件默认口径一致：脚本中省略 category 时默认归类为 test。
    """
    if event.event_type != "service_adjust" or event.attrs.get("op") != "add":
        raise DataValidationError(f"事件 [{event.index}] 不是 service_adjust(op=add)")

    attrs = event.attrs
    ctx = f"event[{event.index}].service_adjust"
    service_id = _require_non_empty_str(attrs, "serviceId", ctx)
    service_type = _require_non_empty_str(attrs, "serviceType", ctx)
    src = _require_non_empty_str(attrs, "srcNodeId", ctx)
    dst = _require_non_empty_str(attrs, "dstNodeId", ctx)
    if src not in valid_node_ids or dst not in valid_node_ids:
        raise DataValidationError(f"{ctx} 端点不存在于拓扑中: {src} -> {dst}")
    if src == dst:
        raise DataValidationError(f"{ctx} 源宿节点相同: {src}")

    req_parsed = parse_qos_params(attrs.get("requirement"), f"{ctx}.requirement")
    priority_val = attrs.get("priority")
    if isinstance(priority_val, bool) or not isinstance(priority_val, int) or not (1 <= priority_val <= 8):
        raise DataValidationError(f"{ctx} priority 须为 1–8 整数，当前: {priority_val!r}")

    category = str(attrs.get("category", "test"))
    media = attrs.get("media") if isinstance(attrs.get("media"), dict) else None

    return Service(
        service_id=service_id,
        category=category,
        service_type=service_type,
        src_node_id=src,
        dst_node_id=dst,
        requirement=QoSRequirement(
            delay_ms=req_parsed.delay_ms,
            jitter_ms=req_parsed.jitter_ms,
            bandwidth_bps=req_parsed.bandwidth_bps,
            ber=req_parsed.ber,
            packet_loss_rate=req_parsed.packet_loss_rate,
        ),
        priority=priority_val,
        start_at_sec=float(event.time),
        media=media,
    )


def discover_offline_scripts(
    project_root: Path,
    *,
    scenarios_root_rel: str = "data/data/scenarios",
    suite_filter: set[str] | None = None,
) -> list[dict[str, Any]]:
    """扫描离线数据集目录，按确定性顺序返回全部 (suite, scenario, script) 清单。"""
    base = (project_root / scenarios_root_rel).resolve()
    if not base.is_dir():
        raise DataValidationError(f"场景根目录不存在: {base}")

    discovered: list[dict[str, Any]] = []
    for suite_dir in sorted(p for p in base.iterdir() if p.is_dir()):
        suite_id = suite_dir.name
        if suite_filter and suite_id not in suite_filter:
            continue
        for sce_dir in sorted(p for p in suite_dir.iterdir() if p.is_dir() and (p / "net-topo.json").is_file()):
            scripts_dir = sce_dir / "scripts"
            if not scripts_dir.is_dir():
                continue
            for script_file in sorted(scripts_dir.glob("script-*.json")):
                discovered.append(
                    {
                        "suiteId": suite_id,
                        "scenarioId": sce_dir.name,
                        "scriptId": script_file.stem,
                        "scenarioDir": sce_dir,
                        "scriptRelPath": f"scripts/{script_file.name}",
                    }
                )
    return discovered


def load_scenario(scenario_dir: Path, script_rel_path: str) -> ScenarioData:
    topology_path = scenario_dir / "net-topo.json"
    service_path = scenario_dir / "bg-service.json"
    script_path = scenario_dir / script_rel_path

    scenario_id, area, nodes, links = load_topology(topology_path)
    valid_node_ids = set(nodes.keys())
    valid_link_ids = set(links.keys())
    services = load_services(service_path, valid_node_ids)
    events = load_script_events(script_path, valid_node_ids, valid_link_ids)

    return ScenarioData(
        scenario_id=scenario_id,
        area=area,
        nodes=nodes,
        links=links,
        services=services,
        events=events,
        topology_path=topology_path,
        service_path=service_path,
        script_path=script_path,
    )


def find_project_root(start: Path | None = None) -> Path:
    """定位包含 data/ 和 offline/ 的项目根目录。"""
    candidates = []
    if start is not None:
        candidates.append(start.resolve())
    candidates.append(Path.cwd().resolve())
    candidates.append(Path(__file__).resolve().parents[2])
    candidates.append(Path(__file__).resolve().parents[1])

    for base in candidates:
        for cur in (base, *base.parents):
            if (cur / "data").is_dir() and (cur / "offline").is_dir():
                return cur
    raise DataValidationError("无法定位包含 data/ 与 offline/ 的项目根目录")


def resolve_case_path(case_arg: str, project_root: Path) -> Path:
    """支持传入用例 ID（如 tsv0001-link-degrade）或 JSON 文件路径。"""
    direct = Path(case_arg)
    if direct.is_file():
        return direct.resolve()

    normalized = case_arg.replace("-", "_")
    if not normalized.endswith(".json"):
        normalized = f"{normalized}.json"
    candidate = project_root / "offline" / "cases" / normalized
    if candidate.is_file():
        return candidate.resolve()

    raise DataValidationError(f"找不到测试用例文件: {case_arg}（已查 {candidate}）")


def load_case_spec(case_path: Path) -> CaseSpec:
    raw = _read_json(case_path, "测试用例夹具")
    if not isinstance(raw, dict):
        raise DataValidationError(f"测试用例夹具必须为 JSON 对象: {case_path}")

    link_ids = raw.get("initialPathLinkIds")
    if not isinstance(link_ids, list) or not link_ids or not all(isinstance(x, str) and x for x in link_ids):
        raise DataValidationError(f"测试用例夹具缺少有效的 initialPathLinkIds: {case_path}")

    search_cfg = raw.get("searchConfig") or {}
    transit_types_raw = search_cfg.get("transitNodeTypes", ["ground"])
    if transit_types_raw is None:
        transit_types: tuple[str, ...] = ()
    else:
        transit_types = tuple(str(x) for x in transit_types_raw)

    return CaseSpec(
        case_id=_require_non_empty_str(raw, "caseId", "case"),
        title=_require_non_empty_str(raw, "title", "case"),
        suite_id=_require_non_empty_str(raw, "suiteId", "case"),
        scenario_id=_require_non_empty_str(raw, "scenarioId", "case"),
        script_id=_require_non_empty_str(raw, "scriptId", "case"),
        scenario_dir=_require_non_empty_str(raw, "scenarioDir", "case"),
        script_file=_require_non_empty_str(raw, "scriptFile", "case"),
        event_index=int(raw["eventIndex"]),
        expected_event_time_sec=int(raw["expectedEventTimeSec"]),
        expected_link_id=_require_non_empty_str(raw, "expectedLinkId", "case"),
        service_id=_require_non_empty_str(raw, "serviceId", "case"),
        initial_path_link_ids=tuple(link_ids),
        initial_path_assumption=_require_non_empty_str(raw, "initialPathAssumption", "case"),
        scope_notice=_require_non_empty_str(raw, "scopeNotice", "case"),
        max_candidates=int(search_cfg.get("maxCandidates", 3)),
        max_expansions=int(search_cfg.get("maxExpansions", 5000)),
        max_hops=int(search_cfg.get("maxHops", 12)),
        transit_node_types=transit_types,
        case_path=case_path,
    )
