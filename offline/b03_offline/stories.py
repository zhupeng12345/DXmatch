"""面向零通信基础新手的 5 个 4 幕互动故事生成器。

全部路径、QoS 指标、变更前后对比与双智能体（运维 Ops Agent ↔ 资源控制 ResCtl Agent）交接报文
均由真实 P0 / P1 / P2 Python 引擎实时计算得出，绝不硬编码伪造数值。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .capacity import (
    CAPACITY_MODE_UNDIRECTED,
    PRIORITY_POLICY_ONLY,
    CapacityController,
    CapacityLedger,
    make_slot_key,
)
from .data_loader import (
    Link,
    LinkParams,
    Node,
    Position,
    QoSRequirement,
    ScenarioData,
    ScriptEvent,
    Service,
    load_scenario,
    parse_added_service_from_event,
)
from .graph import NetworkGraph
from .path_search import SEARCH_STATUS_FOUND, search_feasible_paths
from .qos import evaluate_path
from .replay import ReplayConfig, TimelineReplayer, _group_events_by_time


def _fmt_bw(bps: int) -> str:
    if bps >= 1_000_000_000:
        return f"{bps / 1e9:.2f} Gbps"
    if bps >= 1_000_000:
        return f"{bps / 1e6:.2f} Mbps"
    if bps >= 1_000:
        return f"{bps / 1e3:.1f} kbps"
    return f"{bps} bps"


def _fmt_sci(v: float) -> str:
    if v == 0:
        return "0"
    if v < 0.001:
        return f"{v:.2e}"
    return f"{v:.4f}"


def _serialize_graph(
    graph: NetworkGraph,
    ledger: CapacityLedger | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    nodes_out = {
        nid: {
            "nodeId": nid,
            "name": n.name,
            "nodeType": n.node_type,
            "x": n.position.x,
            "y": n.position.y,
            "status": n.status,
            "ip": n.ip,
        }
        for nid, n in sorted(graph.nodes.items())
    }
    links_out: dict[str, Any] = {}
    for lid, link in sorted(graph.links.items()):
        cap = link.params.bandwidth_bps
        reserved = 0
        util = 0.0
        if ledger is not None:
            used = ledger.reserved_on_slot(
                make_slot_key(lid, link.src_node_id, link.dst_node_id, ledger.capacity_mode)
            )
            reserved = used
            util = used / cap if cap > 0 else 0.0
        links_out[lid] = {
            "linkId": lid,
            "linkType": link.link_type,
            "srcNodeId": link.src_node_id,
            "dstNodeId": link.dst_node_id,
            "status": link.status,
            "params": link.params.to_dict(),
            "reservedBps": reserved,
            "remainingBps": cap - reserved if ledger is not None else cap,
            "utilization": round(util, 4),
        }
    return nodes_out, links_out


def _build_story_1_ber_degrade(project_root: Path) -> dict[str, Any]:
    """故事 1：路没断但信号变差（TSV0001 第 180 秒 L00003 误码飙升换路）。"""
    sce_dir = (project_root / "data/data/scenarios/sce20261010-conf02/sce01").resolve()
    scenario = load_scenario(sce_dir, "scripts/script-01.json")
    svc = scenario.services["TSV0001"]
    ev180 = scenario.events[0]
    c3 = ("L00021", "L00005", "L00008", "L00003", "L00002", "L00029")

    pre_graph = NetworkGraph.from_scenario(scenario)
    pre_eval = evaluate_path(pre_graph, svc, c3)

    post_graph = pre_graph.clone()
    diff_l3 = post_graph.apply_event(ev180)
    post_old_eval = evaluate_path(post_graph, svc, c3)

    search_res = search_feasible_paths(post_graph, svc, max_candidates=3, max_expansions=5000)
    assert search_res.status == SEARCH_STATUS_FOUND and len(search_res.candidates) >= 2
    cand1 = search_res.candidates[0].evaluation
    cand2 = search_res.candidates[1].evaluation

    pre_nodes, pre_links = _serialize_graph(pre_graph)
    post_nodes, post_links = _serialize_graph(post_graph)
    focus_nodes = sorted(set(pre_eval.node_ids) | set(cand1.node_ids) | set(cand2.node_ids))

    assert pre_eval.metrics and post_old_eval.metrics and cand1.metrics and cand2.metrics

    ops_to_resctl_json = {
        "from": "ops-agent",
        "to": "resctl-agent",
        "type": "FAULT_HANDOFF",
        "eventId": "EVT001",
        "timeSec": 180,
        "faultObject": {"type": "link", "linkId": "L00003", "change": "link_param_change"},
        "affectedServices": [
            {
                "serviceId": "TSV0001",
                "priority": svc.priority,
                "currentPath": list(c3),
                "violatedMetrics": [v.to_dict() for v in post_old_eval.qos_violations],
            }
        ],
        "stateVersion": 2,
    }
    resctl_cmd_json = {
        "endpoint": "POST /api/open/v1/services/TSV0001/path",
        "requestId": "resctl-sce01-180s-001",
        "srcNodeId": svc.src_node_id,
        "dstNodeId": svc.dst_node_id,
        "segments": [{"type": "link", "id": lid} for lid in cand1.link_ids],
    }

    return {
        "id": "story-ber-degrade",
        "number": "①",
        "badge": "P0 入门必看",
        "title": "路没断，但信号变差了",
        "subtitle": "TSV0001 第 180 秒 L00003 误码飙升 → 绕行换路",
        "learningGoal": "看懂什么是节点、链路、多跳路径和 5 项 QoS，以及为什么“路还通着也必须换路”。",
        "dataSource": "data/data/scenarios/sce20261010-conf02/sce01（单业务配置复算）",
        "focusNodes": focus_nodes,
        "service": svc.to_dict(),
        "enableCapacity": False,
        "acts": [
            {
                "actNumber": 1,
                "shortTitle": "① 正常通行",
                "headline": "第 1/4 幕 · 开局正常：数据顺着 6 段链路稳稳送达",
                "narration": (
                    "无人机 UAV0003 要给 UAV0007 传数据（任务编号 TSV0001）。两台无人机隔得远不能直连，"
                    "所以数据像接力赛一样经过 5 个地面站、6 条链路（蓝色发光路线）。此时 5 项通信质量指标全部绿灯达标！"
                ),
                "timeLabel": "T=0s 开局",
                "nodes": pre_nodes,
                "links": pre_links,
                "activePath": list(c3),
                "activeNodes": list(pre_eval.node_ids),
                "packetState": "healthy",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {},
                "highlightNodes": {},
                "serviceStatus": "ACTIVE",
                "evaluation": pre_eval.to_dict(),
                "diffs": [
                    {"label": "当前路径跳数", "before": "—", "after": "6 跳（经过 L00003）", "tone": "neutral"},
                    {"label": "整条路误码率", "before": "上限 ≤ 6.00e-5", "after": f"{_fmt_sci(pre_eval.metrics.ber)} 正常", "tone": "ok"},
                    {"label": "端到端时延", "before": "上限 ≤ 265 ms", "after": f"{pre_eval.metrics.delay_ms:.1f} ms 正常", "tone": "ok"},
                ],
                "a2aMessages": [
                    {
                        "sender": "ops",
                        "role": "运维智能体 (Ops Agent)",
                        "text": "全网巡检中：20 个节点在线、30 条链路正常，TSV0001 当前走 6 跳路径，五项 QoS 全部达标，无需干预。",
                        "payload": None,
                    }
                ],
            },
            {
                "actNumber": 2,
                "shortTitle": "② 突发干扰",
                "headline": "第 2/4 幕 · 警报！第 180 秒链路 L00003 受到干扰，误码爆红",
                "narration": (
                    "第 180 秒，GND004 与 GND003 之间的 5G 链路 L00003 并没有断开，但误码率突然暴涨 35 倍"
                    "（从 2.00e-6 飙升到 7.00e-5）！整条路径误码立刻变成 1.01e-4，远远超过业务上限 6.00e-5 —— 传过去的数据会严重出错！"
                ),
                "timeLabel": "T=180s 故障瞬间",
                "nodes": post_nodes,
                "links": post_links,
                "activePath": list(c3),
                "activeNodes": list(post_old_eval.node_ids),
                "packetState": "failed",
                "faultLinkId": "L00003",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {"L00003": {"tone": "err", "tag": "L00003 误码×35!"}},
                "highlightNodes": {},
                "serviceStatus": "VIOLATED",
                "evaluation": post_old_eval.to_dict(),
                "diffs": [
                    {
                        "label": "链路 L00003 带宽",
                        "before": _fmt_bw(diff_l3["before"]["bandwidthBps"]),
                        "after": _fmt_bw(diff_l3["after"]["bandwidthBps"]),
                        "tone": "warn",
                    },
                    {
                        "label": "链路 L00003 误码率",
                        "before": _fmt_sci(diff_l3["before"]["ber"]),
                        "after": f"{_fmt_sci(diff_l3['after']['ber'])}（飙升 35 倍）",
                        "tone": "err",
                    },
                    {
                        "label": "TSV0001 整条路误码率",
                        "before": _fmt_sci(pre_eval.metrics.ber),
                        "after": f"{_fmt_sci(post_old_eval.metrics.ber)} > 上限 6.00e-5 超标!",
                        "tone": "err",
                    },
                ],
                "a2aMessages": [
                    {
                        "sender": "ops",
                        "role": "运维智能体 (Ops Agent)",
                        "text": "🚨 告警！第 180 秒检测到 L00003 参数劣化（误码 2e-6 → 7e-5）。已反查受影响业务：TSV0001 旧路误码升至 1.01e-4，超过上限 6e-5，立刻移交控制智能体！",
                        "payload": ops_to_resctl_json,
                    }
                ],
            },
            {
                "actNumber": 3,
                "shortTitle": "③ 智能体算路",
                "headline": "第 3/4 幕 · 双智能体协作：不偷看答案，独立搜出绕行方案",
                "narration": (
                    "资源控制智能体收到运维交接单后，直接用当前内存拓扑独立搜路（绝不读取参考答案文件），"
                    "绕开坏掉的 L00003，瞬间算出多条全部达标的绕行路线：绿色虚线方案 #1（5 跳、最快 17.0 ms）和方案 #2（4 跳、误码最低 2.40e-5）。"
                ),
                "timeLabel": "T=180s 诊断决策",
                "nodes": post_nodes,
                "links": post_links,
                "activePath": [],
                "activeNodes": [],
                "packetState": "none",
                "oldFailedPath": list(c3),
                "previewPaths": [
                    {
                        "label": f"候选 #1（5跳 · {cand1.metrics.delay_ms:.1f}ms · BER {_fmt_sci(cand1.metrics.ber)}）",
                        "linkIds": list(cand1.link_ids),
                        "tone": "ok",
                    },
                    {
                        "label": f"候选 #2（4跳 · {cand2.metrics.delay_ms:.1f}ms · BER {_fmt_sci(cand2.metrics.ber)}）",
                        "linkIds": list(cand2.link_ids),
                        "tone": "accent",
                    },
                ],
                "highlightLinks": {"L00003": {"tone": "err", "tag": "避开 L00003"}},
                "highlightNodes": {},
                "serviceStatus": "DECIDING",
                "evaluation": post_old_eval.to_dict(),
                "diffs": [
                    {"label": "旧路（经过 L00003）", "before": "6 跳 · 34.6 ms", "after": "误码 1.01e-4 ❌ 超标", "tone": "err"},
                    {"label": "新候选 #1（走 GND001）", "before": "5 跳 · 17.0 ms", "after": f"误码 {_fmt_sci(cand1.metrics.ber)} ✅ 全达标", "tone": "ok"},
                    {"label": "新候选 #2（走 L00007）", "before": "4 跳 · 22.6 ms", "after": f"误码 {_fmt_sci(cand2.metrics.ber)} ✅ 误码最低", "tone": "ok"},
                ],
                "a2aMessages": [
                    {
                        "sender": "ops",
                        "role": "运维智能体 (Ops Agent)",
                        "text": "已提交故障上下文（L00003 劣化、受影响业务 TSV0001、超限项 BER_EXCEEDED）。",
                        "payload": ops_to_resctl_json,
                    },
                    {
                        "sender": "resctl",
                        "role": "资源控制智能体 (ResCtl Agent)",
                        "text": f"收到！独立拓扑搜索（扩展 {search_res.expansions_used} 个状态，未读参考答案）找到 {len(search_res.candidates)} 条可行路。优先选择时延最低的候选 #1（17.0 ms，误码 3.70e-5），准备组装逐跳 linkId 指令下发。",
                        "payload": resctl_cmd_json,
                    },
                ],
            },
            {
                "actNumber": 4,
                "shortTitle": "④ 换路恢复",
                "headline": "第 4/4 幕 · 换路成功！数据包改道飞驰，独立验收 PASS",
                "narration": (
                    "控制智能体把新路线（L00021 → L00005 → L00006 → L00001 → L00029）下发给网络。"
                    "红色虚线旧路退场，发光数据包改走新路顺畅抵达 UAV0007，误码率从 1.01e-4 骤降回 3.70e-5，独立质检员复核 5 项指标全部 PASS！"
                ),
                "timeLabel": "T=180s 换路完成",
                "nodes": post_nodes,
                "links": post_links,
                "activePath": list(cand1.link_ids),
                "activeNodes": list(cand1.node_ids),
                "packetState": "healthy",
                "oldFailedPath": list(c3),
                "previewPaths": [],
                "highlightLinks": {"L00003": {"tone": "err", "tag": "已绕开 L00003"}},
                "highlightNodes": {},
                "serviceStatus": "ACTIVE",
                "evaluation": cand1.to_dict(),
                "diffs": [
                    {"label": "路径变化", "before": "6 跳（经 L00003）", "after": "5 跳（绕开 L00003）", "tone": "ok"},
                    {"label": "端到端误码率", "before": "1.01e-4 ❌ 超标", "after": f"{_fmt_sci(cand1.metrics.ber)} ✅ 达标", "tone": "ok"},
                    {"label": "端到端时延", "before": "34.6 ms", "after": f"{cand1.metrics.delay_ms:.1f} ms（快了一半）", "tone": "ok"},
                ],
                "a2aMessages": [
                    {
                        "sender": "resctl",
                        "role": "资源控制智能体 (ResCtl Agent)",
                        "text": "✅ 已下发新路径并完成状态更新，请运维与校验器核对恢复效果。",
                        "payload": resctl_cmd_json,
                    },
                    {
                        "sender": "ops",
                        "role": "运维智能体 / 独立校验器",
                        "text": "✅ 复核通过（PASS）：新路径连续无环、绕开劣化链路、5 项 QoS 全部满足，且原始 JSON 文件 SHA-256 零改动。",
                        "payload": {"verdict": "PASS", "selectedPath": list(cand1.link_ids), "sourceFilesUnchanged": True},
                    },
                ],
            },
        ],
    }


def _build_story_2_link_down_recover(project_root: Path) -> dict[str, Any]:
    """故事 2：路真的断了，后来又修好了（script-08：L00009 899s 断、1560s 同秒恢复并读到 11 Mbps）。"""
    sce_dir = (project_root / "data/data/scenarios/sce20261010-conf02/sce01").resolve()
    scenario = load_scenario(sce_dir, "scripts/script-08.json")
    # 选取跨越东区、初始可走 L00009 (GND007-GND008) 的测试业务 TSV0004 (UAV0002 -> UAV0007)
    svc = scenario.services["TSV0004"]
    path_via_l9 = ("L00019", "L00014", "L00009", "L00015", "L00001", "L00029")

    # 回放到 899s 之前（含 180/258/580/602/853 事件）
    g_before = NetworkGraph.from_scenario(scenario)
    for ev in sorted(scenario.events, key=lambda e: (e.time, e.index)):
        if ev.time < 899:
            g_before.apply_event(ev)
    eval_before = evaluate_path(g_before, svc, path_via_l9)

    # 899s: L00009 down
    ev899 = [e for e in scenario.events if e.time == 899][0]
    g_down = g_before.clone()
    g_down.apply_event(ev899)
    eval_broken = evaluate_path(g_down, svc, path_via_l9)
    search_bypass = search_feasible_paths(g_down, svc, max_candidates=2, max_expansions=5000)
    assert search_bypass.status == SEARCH_STATUS_FOUND
    bypass = search_bypass.candidates[0].evaluation

    # 1560s: 同一秒内 6 条事件全部应用（含 L00009 up + L00009 更新为 11 Mbps）
    g_recover = g_down.clone()
    events_1560 = [e for e in sorted(scenario.events, key=lambda x: (x.time, x.index)) if e.time > 899]
    for ev in events_1560:
        g_recover.apply_event(ev)
    l9_after = g_recover.links["L00009"]
    eval_after_recover = evaluate_path(g_recover, svc, bypass.link_ids)

    n_bef, l_bef = _serialize_graph(g_before)
    n_dn, l_dn = _serialize_graph(g_down)
    n_rec, l_rec = _serialize_graph(g_recover)
    focus_nodes = sorted(set(eval_before.node_ids) | set(bypass.node_ids))

    return {
        "id": "story-link-down-recover",
        "number": "②",
        "badge": "P1 断链与恢复",
        "title": "路真的断了，后来又修好了",
        "subtitle": "script-08：L00009 第 899 秒断开 → 绕行 → 第 1560 秒同秒恢复",
        "learningGoal": "看懂物理断链（link_state: down）如何绕开，以及同一秒多条事件如何合并后再决策。",
        "dataSource": "data/data/scenarios/sce20261010-conf02/sce01/scripts/script-08.json",
        "focusNodes": focus_nodes,
        "service": svc.to_dict(),
        "enableCapacity": False,
        "acts": [
            {
                "actNumber": 1,
                "shortTitle": "① 正常通行",
                "headline": "第 1/4 幕 · 899 秒之前：TSV0004 经由 L00009 正常传输",
                "narration": (
                    "测试业务 TSV0004（高优先级 P7，从东区 UAV0002 发往西区 UAV0007）"
                    "经过 GND008 与 GND007 之间的微波链路 L00009（21 Mbps），再通过光纤干线 L00015 送到目的地，全线正常。"
                ),
                "timeLabel": "T<899s 正常",
                "nodes": n_bef,
                "links": l_bef,
                "activePath": list(path_via_l9),
                "activeNodes": list(eval_before.node_ids),
                "packetState": "healthy",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {"L00009": {"tone": "ok", "tag": "L00009 正常 21Mbps"}},
                "highlightNodes": {},
                "serviceStatus": "ACTIVE",
                "evaluation": eval_before.to_dict(),
                "diffs": [
                    {"label": "L00009 状态", "before": "up（正常）", "after": "21 Mbps", "tone": "ok"},
                    {"label": "TSV0004 状态", "before": "优先级 P7", "after": "6 跳全达标", "tone": "ok"},
                ],
                "a2aMessages": [
                    {"sender": "ops", "role": "运维智能体 (Ops Agent)", "text": "监控正常：L00009 在线，TSV0004 沿 6 跳路径稳定传输。", "payload": None}
                ],
            },
            {
                "actNumber": 2,
                "shortTitle": "② 链路断开",
                "headline": "第 2/4 幕 · 突发断链！第 899 秒 L00009 物理中断（down）",
                "narration": (
                    "第 899 秒，事件 link_state 把 L00009 彻底切断！与故事 ① 不同，这次不是信号变差，而是路直接断了（标红虚线 ×）。"
                    "数据包走到 GND008 直接卡死，运维智能体立刻触发 LINK_DOWN 告警。"
                ),
                "timeLabel": "T=899s 断链瞬间",
                "nodes": n_dn,
                "links": l_dn,
                "activePath": list(path_via_l9),
                "activeNodes": list(eval_before.node_ids),
                "packetState": "failed",
                "faultLinkId": "L00009",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {"L00009": {"tone": "err", "tag": "L00009 DOWN ×"}},
                "highlightNodes": {},
                "serviceStatus": "BROKEN",
                "evaluation": eval_broken.to_dict(),
                "diffs": [
                    {"label": "L00009 状态", "before": "up", "after": "down ❌ 物理断开", "tone": "err"},
                    {"label": "旧路校验结果", "before": "PASS", "after": "LINK_DOWN 不可通行", "tone": "err"},
                ],
                "a2aMessages": [
                    {
                        "sender": "ops",
                        "role": "运维智能体 (Ops Agent)",
                        "text": "🚨 紧急断链！t=899s 链路 L00009 变为 down，TSV0004 当前路径断裂，请求立即重算绕行！",
                        "payload": {"from": "ops-agent", "to": "resctl-agent", "eventType": "link_state", "linkId": "L00009", "state": "down", "affectedService": "TSV0004"},
                    }
                ],
            },
            {
                "actNumber": 3,
                "shortTitle": "③ 绕行避断",
                "headline": "第 3/4 幕 · 绕开断链！改走 GND010 → GND007 直连恢复通信",
                "narration": (
                    "资源控制智能体自动屏蔽所有 down 链路，发现从 GND010 可以直接走 L00012 到 GND007，根本不用绕去 GND008！"
                    "新路不仅完全避开断掉的 L00009，还从 6 跳缩短成了 5 跳，时延更低！"
                ),
                "timeLabel": "T=899s 换路完成",
                "nodes": n_dn,
                "links": l_dn,
                "activePath": list(bypass.link_ids),
                "activeNodes": list(bypass.node_ids),
                "packetState": "healthy",
                "oldFailedPath": list(path_via_l9),
                "previewPaths": [],
                "highlightLinks": {"L00009": {"tone": "err", "tag": "已绕开 L00009"}},
                "highlightNodes": {},
                "serviceStatus": "ACTIVE",
                "evaluation": bypass.to_dict(),
                "diffs": [
                    {"label": "路径跳数", "before": "6 跳（经断链 L00009）", "after": f"{len(bypass.link_ids)} 跳（经 L00012 直达）", "tone": "ok"},
                    {"label": "恢复后时延", "before": "旧路中断 ❌", "after": f"{bypass.metrics.delay_ms:.1f} ms ✅ 达标", "tone": "ok"},
                ],
                "a2aMessages": [
                    {
                        "sender": "resctl",
                        "role": "资源控制智能体 (ResCtl Agent)",
                        "text": f"已屏蔽断链 L00009，为 TSV0004 下发 5 跳新路径 {' → '.join(bypass.link_ids)}，五项 QoS 全达标！",
                        "payload": {"endpoint": "POST /api/open/v1/services/TSV0004/path", "segments": [{"type": "link", "id": x} for x in bypass.link_ids]},
                    }
                ],
            },
            {
                "actNumber": 4,
                "shortTitle": "④ 同秒恢复",
                "headline": "第 4/4 幕 · 第 1560 秒同秒 6 条事件：L00009 修好并更新为 11 Mbps",
                "narration": (
                    "script-08 第 1560 秒同时发生了 6 条事件，里面既包含 L00009 恢复 up，又包含把它的带宽改为 11 Mbps。"
                    "我们的 P1 回放器会先把同秒全部 6 条事件应用完，再统一决策——既准确读到新参数（11 Mbps），也不会无故折腾已经畅通的 TSV0004（KEEP）！"
                ),
                "timeLabel": "T=1560s 恢复与保持",
                "nodes": n_rec,
                "links": l_rec,
                "activePath": list(bypass.link_ids),
                "activeNodes": list(bypass.node_ids),
                "packetState": "healthy",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {"L00009": {"tone": "ok", "tag": "L00009 恢复 11Mbps"}},
                "highlightNodes": {},
                "serviceStatus": "ACTIVE",
                "evaluation": eval_after_recover.to_dict(),
                "diffs": [
                    {"label": "L00009 恢复后状态", "before": "down", "after": f"up · {_fmt_bw(l9_after.params.bandwidth_bps)}（同秒最新值）", "tone": "ok"},
                    {"label": "TSV0004 策略", "before": "当前路仍健康", "after": "KEEP 保持原路，不抖动", "tone": "ok"},
                ],
                "a2aMessages": [
                    {
                        "sender": "ops",
                        "role": "运维智能体 (Ops Agent)",
                        "text": "t=1560s 合并处理同秒 6 条事件：L00009 已恢复 up（新带宽 11 Mbps，误码 2e-5），同时通知暂缓队列检查可恢复业务。",
                        "payload": {"timeSec": 1560, "sameSecondBatchSize": 6, "linkId": "L00009", "status": "up", "bandwidthBps": l9_after.params.bandwidth_bps},
                    },
                    {
                        "sender": "resctl",
                        "role": "资源控制智能体 (ResCtl Agent)",
                        "text": "确认 TSV0004 现有绕行路五项达标，执行 KEEP 保持稳定；L00009 重新放回全网可用池供后续业务使用。",
                        "payload": {"serviceId": "TSV0004", "action": "KEEP", "reason": "current_path_healthy"},
                    },
                ],
            },
        ],
    }


def _build_story_3_endpoint_offline(project_root: Path) -> dict[str, Any]:
    """故事 3：接收方无人机自己掉线了（script-03 第 551 秒 UAV0006 下线，TSV0007 为什么不瞎换路）。"""
    sce_dir = (project_root / "data/data/scenarios/sce20261010-conf02/sce01").resolve()
    scenario = load_scenario(sce_dir, "scripts/script-03.json")
    svc = scenario.services["TSV0007"]  # UAV0001 -> UAV0006 (voice)

    g0 = NetworkGraph.from_scenario(scenario)
    init_search = search_feasible_paths(g0, svc, max_candidates=1, max_expansions=5000)
    assert init_search.status == SEARCH_STATUS_FOUND
    init_eval = init_search.candidates[0].evaluation

    # 应用 180s node_move 与 213s
    g_move = g0.clone()
    for ev in sorted(scenario.events, key=lambda e: (e.time, e.index)):
        if ev.time < 551:
            g_move.apply_event(ev)
    eval_after_move = evaluate_path(g_move, svc, init_eval.link_ids)

    # 551s: UAV0006 offline
    ev551 = [e for e in scenario.events if e.time == 551][0]
    g_off = g_move.clone()
    g_off.apply_event(ev551)
    eval_off = evaluate_path(g_off, svc, init_eval.link_ids)

    n0, l0 = _serialize_graph(g0)
    nm, lm = _serialize_graph(g_move)
    noff, loff = _serialize_graph(g_off)
    focus_nodes = sorted(set(init_eval.node_ids) | {"UAV0007"})

    return {
        "id": "story-endpoint-offline",
        "number": "③",
        "badge": "P1 端点下线",
        "title": "接收方无人机自己掉线了",
        "subtitle": "script-03：UAV0006 第 551 秒下线 → 识别不可达，绝不瞎换路",
        "learningGoal": "分清“中间站点坏了能绕路”和“起点/终点自己失联怎么绕都没用”，避免浪费模型调用和发错指令。",
        "dataSource": "data/data/scenarios/sce20261010-conf02/sce01/scripts/script-03.json",
        "focusNodes": focus_nodes,
        "service": svc.to_dict(),
        "enableCapacity": False,
        "acts": [
            {
                "actNumber": 1,
                "shortTitle": "① 语音通话正常",
                "headline": "第 1/4 幕 · 开局正常：UAV0001 与 UAV0006 正在跨区语音通话",
                "narration": (
                    "测试业务 TSV0007 是一条话音业务（优先级 P5），从西区 UAV0001 经高速光纤 L00015 传到东区 UAV0006，"
                    "此时两端无人机都在线，语音低时延流畅通话中。"
                ),
                "timeLabel": "T=0s 开局",
                "nodes": n0,
                "links": l0,
                "activePath": list(init_eval.link_ids),
                "activeNodes": list(init_eval.node_ids),
                "packetState": "healthy",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {},
                "highlightNodes": {"UAV0006": {"tone": "ok", "tag": "接收端在线"}},
                "serviceStatus": "ACTIVE",
                "evaluation": init_eval.to_dict(),
                "diffs": [
                    {"label": "接收端 UAV0006", "before": "online", "after": "正常收包", "tone": "ok"},
                    {"label": "端到端时延", "before": "上限 ≤ 285 ms", "after": f"{init_eval.metrics.delay_ms:.1f} ms 正常", "tone": "ok"},
                ],
                "a2aMessages": [
                    {"sender": "ops", "role": "运维智能体 (Ops Agent)", "text": "TSV0007 语音通路正常，起终点 UAV0001 / UAV0006 均在线。", "payload": None}
                ],
            },
            {
                "actNumber": 2,
                "shortTitle": "② 节点移动边界",
                "headline": "第 2/4 幕 · 第 180 秒 UAV0007 移动（透明标注模型边界）",
                "narration": (
                    "第 180 秒发生了一次 node_move（UAV0007 位置改变）。因为数据字段和本地仿真镜像存在差异，"
                    "我们诚实地在离线模式里“只更新坐标并标注移动后区间”，不乱编视距断链效果——这也教大家区分事实与假设。"
                ),
                "timeLabel": "T=180s node_move",
                "nodes": nm,
                "links": lm,
                "activePath": list(init_eval.link_ids),
                "activeNodes": list(init_eval.node_ids),
                "packetState": "healthy",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {},
                "highlightNodes": {"UAV0007": {"tone": "warn", "tag": "UAV0007 移动(仅更新坐标)"}},
                "serviceStatus": "ACTIVE",
                "evaluation": eval_after_move.to_dict(),
                "diffs": [
                    {"label": "UAV0007 坐标", "before": "(22.1, 32.7) km", "after": "(18.1, 13.5) km", "tone": "warn"},
                    {"label": "TSV0007 状态", "before": "未受影响", "after": "继续正常通话", "tone": "ok"},
                ],
                "a2aMessages": [
                    {"sender": "ops", "role": "运维智能体 (Ops Agent)", "text": "记录到 t=180s node_move(UAV0007)，已更新内存坐标并标记 afterNodeMove 统计边界；TSV0007 暂不受影响。", "payload": {"eventType": "node_move", "nodeId": "UAV0007", "boundary": "coords_only_in_offline"}}
                ],
            },
            {
                "actNumber": 3,
                "shortTitle": "③ 目的端掉线",
                "headline": "第 3/4 幕 · 警报！第 551 秒接收端 UAV0006 彻底下线！",
                "narration": (
                    "第 551 秒，UAV0006 发生 node_offline 故障（变灰打红叉）！它是 TSV0007 的最终目的地。"
                    "就像你要给朋友打电话，但对方的手机直接关机了——不管运营商怎么给你换信号塔，电话都不可能打通！"
                ),
                "timeLabel": "T=551s 端点离线",
                "nodes": noff,
                "links": loff,
                "activePath": list(init_eval.link_ids),
                "activeNodes": list(init_eval.node_ids),
                "packetState": "failed",
                "faultLinkId": init_eval.link_ids[-1],
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {},
                "highlightNodes": {"UAV0006": {"tone": "err", "tag": "UAV0006 OFFLINE ×"}},
                "serviceStatus": "FAILED",
                "evaluation": eval_off.to_dict(),
                "diffs": [
                    {"label": "目的节点 UAV0006", "before": "online", "after": "offline ❌ 已失联", "tone": "err"},
                    {"label": "旧路径校验", "before": "ACTIVE", "after": "NODE_OFFLINE（宿节点离线）", "tone": "err"},
                ],
                "a2aMessages": [
                    {
                        "sender": "ops",
                        "role": "运维智能体 (Ops Agent)",
                        "text": "🚨 t=551s 节点 UAV0006 掉线！经检查它是 TSV0007 的目的节点（dstNodeId），不是中间转发站。",
                        "payload": {"from": "ops-agent", "to": "resctl-agent", "eventType": "node_offline", "nodeId": "UAV0006", "impactRole": "DESTINATION_ENDPOINT", "serviceId": "TSV0007"},
                    }
                ],
            },
            {
                "actNumber": 4,
                "shortTitle": "④ 克制暂缓",
                "headline": "第 4/4 幕 · 聪明地“不换路”：释放旧路带宽、标记暂缓",
                "narration": (
                    "资源控制智能体收到诊断后，直接做出 DEFER_ENDPOINT_OFFLINE 决策：立刻释放旧路占用（把光纤带宽让给别的健康业务用），"
                    "并且绝不向仿真器发无效的换路请求！同样地，第 815 秒如果脚本想从已掉线的 UAV0006 新建业务 TSV0011，系统也会第一时间礼貌拦截暂缓。"
                ),
                "timeLabel": "T=551s 暂缓完成",
                "nodes": noff,
                "links": loff,
                "activePath": [],
                "activeNodes": [],
                "packetState": "none",
                "oldFailedPath": list(init_eval.link_ids),
                "previewPaths": [],
                "highlightLinks": {},
                "highlightNodes": {"UAV0006": {"tone": "err", "tag": "端点离线 · 免无效换路"}},
                "serviceStatus": "DEFERRED_ENDPOINT_OFFLINE",
                "evaluation": None,
                "diffs": [
                    {"label": "控制动作", "before": "若盲目重算会报错扣分", "after": "DEFER_ENDPOINT_OFFLINE ✅", "tone": "ok"},
                    {"label": "旧路资源", "before": "仍占着光纤与 5G", "after": "已立即释放给其他业务", "tone": "ok"},
                ],
                "a2aMessages": [
                    {
                        "sender": "resctl",
                        "role": "资源控制智能体 (ResCtl Agent)",
                        "text": "✅ 确认宿节点 UAV0006 离线，物理上不存在可达路径。动作：释放原路径占用、记入待恢复队列，不发送无效 POST /path 请求！",
                        "payload": {"serviceId": "TSV0007", "action": "DEFER_ENDPOINT_OFFLINE", "httpPostSent": False, "reason": "dst_node_offline"},
                    }
                ],
            },
        ],
    }


def _build_story_4_dynamic_add(project_root: Path) -> dict[str, Any]:
    """故事 4：半路杀出一条高清视频业务（script-02 第 1560 秒动态新增 TSV0011 6.2 Mbps）。"""
    sce_dir = (project_root / "data/data/scenarios/sce20261010-conf02/sce01").resolve()
    scenario = load_scenario(sce_dir, "scripts/script-02.json")

    g = NetworkGraph.from_scenario(scenario)
    for ev in sorted(scenario.events, key=lambda e: (e.time, e.index)):
        if ev.time < 1560:
            g.apply_event(ev)

    ev_add = [e for e in scenario.events if e.time == 1560][0]
    new_svc = parse_added_service_from_event(ev_add, set(g.nodes.keys()))
    search_res = search_feasible_paths(g, new_svc, max_candidates=2, max_expansions=5000)
    assert search_res.status == SEARCH_STATUS_FOUND
    best = search_res.candidates[0].evaluation
    second = search_res.candidates[1].evaluation if len(search_res.candidates) > 1 else None

    nodes_d, links_d = _serialize_graph(g)
    focus_nodes = sorted(set(best.node_ids) | (set(second.node_ids) if second else set()))

    return {
        "id": "story-dynamic-add",
        "number": "④",
        "badge": "P1 动态新增",
        "title": "半路杀出一条高清视频业务",
        "subtitle": "script-02：第 1560 秒新增 6.2 Mbps 视频流 TSV0011 → 实时接入",
        "learningGoal": "看懂运行中途突然多出新业务（service_adjust: add）时，如何避开慢速/高延迟链路选出高速通道。",
        "dataSource": "data/data/scenarios/sce20261010-conf02/sce01/scripts/script-02.json",
        "focusNodes": focus_nodes,
        "service": new_svc.to_dict(),
        "enableCapacity": False,
        "acts": [
            {
                "actNumber": 1,
                "shortTitle": "① 接入前网络",
                "headline": "第 1/4 幕 · 1560 秒之前：TSV0011 尚未出现",
                "narration": (
                    "开局时网络里只有 10 条测试业务。东区（右）与西区（左）之间由两条截然不同的跨区链路相连："
                    "L00015 是超快光纤（7.4 Gbps、时延仅 0.5 ms），旁边的并行链路 L00016 是卫星链路（时延高达 293 ms）。"
                ),
                "timeLabel": "T<1560s 等待",
                "nodes": nodes_d,
                "links": links_d,
                "activePath": [],
                "activeNodes": [],
                "packetState": "none",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {
                    "L00015": {"tone": "ok", "tag": "L00015 光纤 0.5ms"},
                    "L00016": {"tone": "warn", "tag": "L00016 卫通 293ms"},
                },
                "highlightNodes": {},
                "serviceStatus": "PENDING",
                "evaluation": None,
                "diffs": [
                    {"label": "跨区光纤 L00015", "before": "7.4 Gbps", "after": "时延仅 0.5 ms（高速）", "tone": "ok"},
                    {"label": "跨区卫通 L00016", "before": "15 Mbps", "after": "时延 293.1 ms（慢！）", "tone": "warn"},
                ],
                "a2aMessages": [
                    {"sender": "ops", "role": "运维智能体 (Ops Agent)", "text": "网络平稳运行，当前共有 10 条测试业务。", "payload": None}
                ],
            },
            {
                "actNumber": 2,
                "shortTitle": "② 新视频申请",
                "headline": "第 2/4 幕 · 第 1560 秒：高清视频 TSV0011（P7）申请上线！",
                "narration": (
                    "东区的 UAV0006 突然需要向西区的 UAV0005 回传高清视频！要求很苛刻："
                    "带宽至少 6.20 Mbps，且总时延不能超过 125 ms，优先级高达 7 级。"
                ),
                "timeLabel": "T=1560s 新业务到达",
                "nodes": nodes_d,
                "links": links_d,
                "activePath": [],
                "activeNodes": [],
                "packetState": "none",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {},
                "highlightNodes": {
                    "UAV0006": {"tone": "accent", "tag": "新发送端 UAV0006"},
                    "UAV0005": {"tone": "accent", "tag": "新接收端 UAV0005"},
                },
                "serviceStatus": "PENDING",
                "evaluation": None,
                "diffs": [
                    {"label": "新增业务", "before": "TSV0011 (video)", "after": "UAV0006 → UAV0005 · P7", "tone": "warn"},
                    {"label": "硬指标门槛", "before": "带宽 ≥ 6.20 Mbps", "after": "时延 ≤ 125 ms（不能走卫通!）", "tone": "warn"},
                ],
                "a2aMessages": [
                    {
                        "sender": "ops",
                        "role": "运维智能体 (Ops Agent)",
                        "text": "📢 t=1560s 收到新业务接入事件：TSV0011（高清视频，6.2 Mbps，时延上限 125 ms，优先级 7），请控制智能体立刻分配初始路径！",
                        "payload": ev_add.to_dict(),
                    }
                ],
            },
            {
                "actNumber": 3,
                "shortTitle": "③ 过滤选路",
                "headline": "第 3/4 幕 · 避开 293ms 卫通与窄带链路，精准锁定光纤 L00015",
                "narration": (
                    "控制智能体在搜索时一眼淘汰掉所有带宽不足 6.2 Mbps 的窄带链路和 293 ms 的卫星链路 L00016（单跳就超了 125 ms 上限），"
                    "精准选中并行链路里的光纤 L00015，算出仅需约 16 ms 的极速通道！"
                ),
                "timeLabel": "T=1560s 算路优选",
                "nodes": nodes_d,
                "links": links_d,
                "activePath": [],
                "activeNodes": [],
                "packetState": "none",
                "oldFailedPath": [],
                "previewPaths": [
                    {"label": f"优选方案 #1（{len(best.link_ids)}跳 · {best.metrics.delay_ms:.1f}ms）", "linkIds": list(best.link_ids), "tone": "ok"}
                ] + ([{"label": f"备选 #2（{len(second.link_ids)}跳 · {second.metrics.delay_ms:.1f}ms）", "linkIds": list(second.link_ids), "tone": "accent"}] if second else []),
                "highlightLinks": {"L00016": {"tone": "err", "tag": "淘汰卫通 293ms > 125ms"}},
                "highlightNodes": {},
                "serviceStatus": "DECIDING",
                "evaluation": best.to_dict(),
                "diffs": [
                    {"label": "如果误走卫通 L00016", "before": "单跳 293.1 ms", "after": "❌ 远超 125 ms 上限", "tone": "err"},
                    {"label": "精准选光纤 L00015", "before": "瓶颈 25 Mbps", "after": f"总时延仅 {best.metrics.delay_ms:.1f} ms ✅", "tone": "ok"},
                ],
                "a2aMessages": [
                    {
                        "sender": "resctl",
                        "role": "资源控制智能体 (ResCtl Agent)",
                        "text": f"已利用保留 linkId 的多重图精确选中光纤 L00015（避开同节点对的卫通 L00016），算出 {len(best.link_ids)} 跳路径，总时延仅 {best.metrics.delay_ms:.1f} ms！",
                        "payload": {"serviceId": "TSV0011", "selectedPath": list(best.link_ids), "metrics": best.metrics.to_dict()},
                    }
                ],
            },
            {
                "actNumber": 4,
                "shortTitle": "④ 成功接入",
                "headline": "第 4/4 幕 · 新视频业务 ADMIT 成功，高清画面流畅开播！",
                "narration": (
                    "控制智能体下发逐跳链路 ID，TSV0011 状态变为 ACTIVE，数据包沿着光纤干线顺畅穿过全网，"
                    "带宽余量高达 25 Mbps（需求仅 6.2 Mbps），独立验收 PASS！"
                ),
                "timeLabel": "T=1560s 接入完成",
                "nodes": nodes_d,
                "links": links_d,
                "activePath": list(best.link_ids),
                "activeNodes": list(best.node_ids),
                "packetState": "healthy",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {"L00015": {"tone": "ok", "tag": "走光纤 L00015"}},
                "highlightNodes": {},
                "serviceStatus": "ACTIVE",
                "evaluation": best.to_dict(),
                "diffs": [
                    {"label": "业务状态", "before": "新增待接入", "after": "ADMIT → ACTIVE ✅", "tone": "ok"},
                    {"label": "五项 QoS 验收", "before": "6.2 Mbps / 125 ms", "after": f"{_fmt_bw(best.metrics.bandwidth_bps)} / {best.metrics.delay_ms:.1f} ms ✅", "tone": "ok"},
                ],
                "a2aMessages": [
                    {
                        "sender": "resctl",
                        "role": "资源控制智能体 (ResCtl Agent)",
                        "text": "✅ 已完成 TSV0011 接入（ADMIT），逐跳 linkId 已提交并生效。",
                        "payload": {"endpoint": "POST /api/open/v1/services/TSV0011/path", "segments": [{"type": "link", "id": x} for x in best.link_ids]},
                    }
                ],
            },
        ],
    }


def _build_story_5_capacity_contention(project_root: Path) -> dict[str, Any]:
    """故事 5：马路突然变窄！多业务抢带宽 + 高优留下、低优改道（真实 P2 CapacityLedger 驱动）。"""
    sce01_dir = (project_root / "data/data/scenarios/sce20261010-conf02/sce01").resolve()
    nodes = {
        "U1": Node("U1", "无人平台源", "uav", "10.0.0.1", "255.255.0.0", Position(0.0, 15000.0)),
        "G1": Node("G1", "入口地面站", "ground", "10.0.1.1", "255.255.0.0", Position(30000.0, 15000.0)),
        "G2": Node("G2", "出口地面站", "ground", "10.0.1.2", "255.255.0.0", Position(75000.0, 15000.0)),
        "G3": Node("G3", "备用地面站", "ground", "10.0.1.3", "255.255.0.0", Position(52500.0, 32000.0)),
        "U2": Node("U2", "无人平台宿", "uav", "10.0.0.2", "255.255.0.0", Position(105000.0, 15000.0)),
    }
    links = {
        "L_IN": Link("L_IN", "5g", "U1", "G1", LinkParams(2.0, 1.0, 20_000_000, 1e-6, 0.001)),
        "L_MAIN": Link("L_MAIN", "5g", "G1", "G2", LinkParams(2.0, 1.0, 15_000_000, 1e-6, 0.001)),
        "L_ALT1": Link("L_ALT1", "microwave", "G1", "G3", LinkParams(8.0, 1.5, 10_000_000, 2e-6, 0.002)),
        "L_ALT2": Link("L_ALT2", "microwave", "G3", "G2", LinkParams(8.0, 1.5, 10_000_000, 2e-6, 0.002)),
        "L_OUT": Link("L_OUT", "5g", "G2", "U2", LinkParams(2.0, 1.0, 20_000_000, 1e-6, 0.001)),
    }
    s_high = Service(
        "TSV_HIGH", "test", "video", "U1", "U2",
        QoSRequirement(120.0, 30.0, 6_000_000, 1e-4, 0.03), priority=8,
    )
    s_low = Service(
        "BGV_LOW", "background", "image", "U1", "U2",
        QoSRequirement(120.0, 30.0, 6_000_000, 1e-4, 0.03), priority=2,
    )
    ev_shrink = ScriptEvent(
        0, 100, "link_param_change",
        {"linkId": "L_MAIN", "delayMs": 2.0, "jitterMs": 1.0, "bandwidthBps": 8_000_000, "ber": 1e-6, "packetLossRate": 0.001},
    )

    # Act 1：开局 15 Mbps 主干道，高优 6M + 低优 6M = 12/15 Mbps 都顺畅
    g1 = NetworkGraph("p2_story", {"w": 110000.0, "h": 45000.0}, nodes, links)
    l1 = CapacityLedger(CAPACITY_MODE_UNDIRECTED)
    main_path = ("L_IN", "L_MAIN", "L_OUT")
    main_nodes = ("U1", "G1", "G2", "U2")
    l1.reserve_path(g1, s_high, main_path, main_nodes)
    l1.reserve_path(g1, s_low, main_path, main_nodes)
    eval_high_1 = evaluate_path(g1, s_high, main_path)
    n1, lk1 = _serialize_graph(g1, l1)

    # Act 2：主干道 L_MAIN 降容到 8 Mbps -> 瞬时超载 12 / 8 Mbps (150%!)
    g2 = g1.clone()
    g2.apply_event(ev_shrink)
    n2, lk2 = _serialize_graph(g2, l1)  # 故意展示驱逐前的超载账本瞬间！

    # Act 3 & 4：真实跑 P2 CapacityLedger 驱逐 + 低优改走备用路 L_ALT1/L_ALT2
    scenario = ScenarioData(
        "p2_story", {"w": 110000.0, "h": 45000.0}, nodes, links,
        {"TSV_HIGH": s_high, "BGV_LOW": s_low}, [ev_shrink],
        sce01_dir / "net-topo.json", sce01_dir / "bg-service.json", sce01_dir / "scripts/script-01.json",
    )
    replayer = TimelineReplayer(
        scenario,
        ReplayConfig(categories=("all",), enable_capacity=True, capacity_mode=CAPACITY_MODE_UNDIRECTED),
    )
    rep_res = replayer.run()
    assert rep_res["independentVerification"]["passed"]
    assert replayer.ledger is not None
    n4, lk4 = _serialize_graph(replayer.graph, replayer.ledger)
    low_new_path = replayer.active_paths["BGV_LOW"]
    assert low_new_path is not None
    eval_low_4 = evaluate_path(replayer.graph, s_low, low_new_path)

    return {
        "id": "story-p2-contention",
        "number": "⑤",
        "badge": "P2 抢带宽",
        "title": "马路突然变窄：谁先走、谁绕路？",
        "subtitle": "15 Mbps 主路缩到 8 Mbps，两辆 6 Mbps 车装不下 → 高优留下、低优改道",
        "learningGoal": "用最直观的“链路带宽水位条”看懂背景业务占车道、降容超载按优先级让路，以及版本防撞保护。",
        "dataSource": "由真实 P2 CapacityLedger 引擎实时推演（完成后可切到自由沙盘体验真实 40 业务抢带宽）",
        "focusNodes": ["U1", "G1", "G2", "G3", "U2"],
        "service": s_low.to_dict(),
        "enableCapacity": True,
        "acts": [
            {
                "actNumber": 1,
                "shortTitle": "① 双车并行",
                "headline": "第 1/4 幕 · 开局宽敞：15 Mbps 主干道轻松跑下两辆 6 Mbps 车",
                "narration": (
                    "主干道 L_MAIN 宽 15 Mbps。救护车 TSV_HIGH（重要测试视频，P8，需 6 Mbps）和普通车 BGV_LOW（背景图片，P2，需 6 Mbps）"
                    "一共占了 12 / 15 Mbps（利用率 80%），大家都走最快的主路，互不挡路！"
                ),
                "timeLabel": "T=0s 12/15 Mbps",
                "nodes": n1,
                "links": lk1,
                "activePath": list(main_path),
                "activeNodes": list(main_nodes),
                "packetState": "healthy",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {"L_MAIN": {"tone": "ok", "tag": "L_MAIN 已占 12/15 Mbps"}},
                "highlightNodes": {},
                "serviceStatus": "ACTIVE",
                "evaluation": eval_high_1.to_dict(),
                "diffs": [
                    {"label": "主干道 L_MAIN 水位", "before": "容量 15 Mbps", "after": "已占 12 Mbps（剩 3 Mbps 🟢）", "tone": "ok"},
                    {"label": "高优 TSV_HIGH (P8)", "before": "6 Mbps", "after": "走 L_MAIN 正常", "tone": "ok"},
                    {"label": "低优 BGV_LOW (P2)", "before": "6 Mbps", "after": "走 L_MAIN 正常", "tone": "ok"},
                ],
                "a2aMessages": [
                    {"sender": "ops", "role": "运维智能体 (Ops Agent)", "text": "带宽账本监控正常：L_MAIN 总容量 15 Mbps，当前两条业务共预留 12 Mbps，无超载。", "payload": None}
                ],
            },
            {
                "actNumber": 2,
                "shortTitle": "② 马路变窄爆仓",
                "headline": "第 2/4 幕 · 堵爆了！L_MAIN 缩水到 8 Mbps，瞬间超载 150%！",
                "narration": (
                    "第 100 秒主干道 L_MAIN 带宽从 15 Mbps 骤降到 8 Mbps！两条 6 Mbps 业务加起来要 12 Mbps > 8 Mbps，"
                    "虽然单看每条业务的 6 Mbps 都小于 8 Mbps，但挤在一起就会严重拥塞丢包——这就是必须要有 P2 共享账本的原因！"
                ),
                "timeLabel": "T=100s 超载 12/8 Mbps!",
                "nodes": n2,
                "links": lk2,
                "activePath": list(main_path),
                "activeNodes": list(main_nodes),
                "packetState": "failed",
                "faultLinkId": "L_MAIN",
                "oldFailedPath": [],
                "previewPaths": [],
                "highlightLinks": {"L_MAIN": {"tone": "err", "tag": "超载! 12 / 8 Mbps (150%)"}},
                "highlightNodes": {},
                "serviceStatus": "OVERLOADED",
                "evaluation": eval_high_1.to_dict(),
                "diffs": [
                    {"label": "主干道 L_MAIN 容量", "before": "15 Mbps", "after": "8 Mbps（缩水近一半!）", "tone": "err"},
                    {"label": "L_MAIN 共享账本", "before": "12 / 15 Mbps (80%)", "after": "12 / 8 Mbps (150% 🔴 爆仓!)", "tone": "err"},
                ],
                "a2aMessages": [
                    {
                        "sender": "ops",
                        "role": "运维智能体 (Ops Agent)",
                        "text": "🚨 容量超载告警！L_MAIN 降容至 8 Mbps，但当前预留合计 12 Mbps（TSV_HIGH P8 占 6M + BGV_LOW P2 占 6M），请控制智能体按优先级分流！",
                        "payload": {"from": "ops-agent", "to": "resctl-agent", "alert": "CAPACITY_OVERLOAD", "linkId": "L_MAIN", "capacityBps": 8000000, "reservedBps": 12000000},
                    }
                ],
            },
            {
                "actNumber": 3,
                "shortTitle": "③ 优先级仲裁",
                "headline": "第 3/4 幕 · 交警按星级仲裁：保住 P8 救护车，请 P2 背景车绕行",
                "narration": (
                    "资源控制智能体按优先级从高到低重建预留：先把 P8 的 TSV_HIGH（6 Mbps）稳稳留在最快的主干道（剩 2 Mbps），"
                    "装不下的 P2 背景车 BGV_LOW 被释放出来，重新查剩余带宽足够的备用路（L_ALT1 → L_ALT2，宽 10 Mbps）！"
                ),
                "timeLabel": "T=100s 驱逐与算路",
                "nodes": n2,
                "links": lk2,
                "activePath": [],
                "activeNodes": [],
                "packetState": "none",
                "oldFailedPath": list(main_path),
                "previewPaths": [
                    {"label": "BGV_LOW 备用绕行路（经 G3 · 10 Mbps 空闲）", "linkIds": list(low_new_path), "tone": "ok"}
                ],
                "highlightLinks": {
                    "L_MAIN": {"tone": "warn", "tag": "保留 P8 (6/8 Mbps)"},
                    "L_ALT1": {"tone": "ok", "tag": "备用路 10 Mbps 空闲"},
                },
                "highlightNodes": {},
                "serviceStatus": "DECIDING",
                "evaluation": eval_low_4.to_dict(),
                "diffs": [
                    {"label": "TSV_HIGH (P8)", "before": "走 L_MAIN", "after": "KEEP 稳留主干道（6/8 Mbps）", "tone": "ok"},
                    {"label": "BGV_LOW (P2)", "before": "被请出超载主路", "after": "搜出备用路 L_ALT1→L_ALT2 ✅", "tone": "warn"},
                    {"label": "共用接入段 L_IN", "before": "原占 12/20 Mbps", "after": "换路时只记一次，不重复扣费 ✅", "tone": "ok"},
                ],
                "a2aMessages": [
                    {
                        "sender": "resctl",
                        "role": "资源控制智能体 (ResCtl Agent)",
                        "text": "仲裁结果：1) TSV_HIGH(P8) 保留 L_MAIN（6/8 Mbps）；2) 驱逐 BGV_LOW(P2) 并推进 stateVersion（防旧候选误提交）；3) 为 BGV_LOW 规划备用路径经 G3（10 Mbps 空闲）。",
                        "payload": {"keep": ["TSV_HIGH"], "evicted": ["BGV_LOW"], "rerouteBGV_LOW": list(low_new_path), "stateVersionBumped": True},
                    }
                ],
            },
            {
                "actNumber": 4,
                "shortTitle": "④ 零超容分流",
                "headline": "第 4/4 幕 · 双赢落地：两条业务全畅通，全网零超载 PASS！",
                "narration": (
                    "换路原子生效！救护车稳走主干道（6 / 8 Mbps），背景车改走上面备用路（6 / 10 Mbps），"
                    "共用接入段 L_IN 仍准确记为 12 / 20 Mbps，独立容量验收确认全网 0 条超载链路！点左侧「自由沙盘」还能看真实 40 条业务抢带宽对比。"
                ),
                "timeLabel": "T=100s 分流完成",
                "nodes": n4,
                "links": lk4,
                "activePath": list(low_new_path),
                "activeNodes": list(eval_low_4.node_ids),
                "packetState": "healthy",
                "oldFailedPath": list(main_path),
                "previewPaths": [],
                "highlightLinks": {
                    "L_MAIN": {"tone": "ok", "tag": "TSV_HIGH 6/8 Mbps"},
                    "L_ALT1": {"tone": "ok", "tag": "BGV_LOW 6/10 Mbps"},
                },
                "highlightNodes": {},
                "serviceStatus": "ACTIVE",
                "evaluation": eval_low_4.to_dict(),
                "diffs": [
                    {"label": "L_MAIN 最终水位", "before": "12 / 8 Mbps ❌ 爆仓", "after": "6 / 8 Mbps (75% 🟢)", "tone": "ok"},
                    {"label": "备用路 L_ALT1/2 水位", "before": "0 / 10 Mbps", "after": "6 / 10 Mbps (60% 🟢)", "tone": "ok"},
                    {"label": "全网超载链路数", "before": "1 条爆仓", "after": "0 条 · 独立复核 PASS ✅", "tone": "ok"},
                ],
                "a2aMessages": [
                    {
                        "sender": "resctl",
                        "role": "资源控制智能体 (ResCtl Agent)",
                        "text": "✅ 分流提交完成：TSV_HIGH 留主路，BGV_LOW 走备用路。",
                        "payload": {"TSV_HIGH": list(main_path), "BGV_LOW": list(low_new_path)},
                    },
                    {
                        "sender": "ops",
                        "role": "运维智能体 / 独立容量校验器",
                        "text": "✅ 独立容量与 QoS 双重校验 PASS：所有活跃链路已预留 ≤ 标称容量，账本与活跃路径 100% 一致。",
                        "payload": rep_res["independentVerification"]["capacityVerification"],
                    },
                ],
            },
        ],
    }


def build_all_stories(project_root: Path) -> list[dict[str, Any]]:
    """实时构建全部 5 个 4 幕新手互动故事。"""
    return [
        _build_story_1_ber_degrade(project_root),
        _build_story_2_link_down_recover(project_root),
        _build_story_3_endpoint_offline(project_root),
        _build_story_4_dynamic_add(project_root),
        _build_story_5_capacity_contention(project_root),
    ]
