#!/usr/bin/env python3
"""M5-3 SFT v2 增量数据集构造脚本（纯 dev + 合成多业务顺序/stale-retry 困难样本，严格不碰 holdout）。

目标：针对 0.5B v1 唯一失分项（case-06 遇到 stale_candidate 后直接 defer_service 而未重查 find_paths），
在原有 581 条 dev 训练集基础上追加 120 条专项困难轨迹：
- 80 条严格顺序多业务竞争（先查完并提交 S_HIGH，再查并提交 S_LOW，零 stale、零非法尝试）；
- 40 条显式 stale_candidate -> 重新 find_paths -> apply_path 备用路（或确认 NO_PATH 后再 defer）自愈轨迹。
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

from b03_offline.data_loader import find_project_root
from b03_offline.sft_data import (
    _generate_synthetic_contention_trajectories,
    _make_expert_conversation,
)
from b03_offline.agents import OpsAgent
from b03_offline.capacity import CAPACITY_MODE_UNDIRECTED, CapacityController
from b03_offline.data_loader import Link, LinkParams, Node, Position, QoSRequirement, ScriptEvent, Service
from b03_offline.graph import NetworkGraph


def generate_v2_hard_negatives(count_seq: int = 80, count_stale_recover: int = 40, seed: int = 2026) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    ops = OpsAgent()
    samples: list[dict[str, Any]] = []

    total = count_seq + count_stale_recover
    for i in range(total):
        is_stale_demo = i >= count_seq
        # 强化有备用路径的场景（85% 有备用路，确保模型学会 stale 后重查并切到备用路而非直接放弃）
        has_backup = True if is_stale_demo and (i % 5 != 0) else (i % 4 != 0)
        cap_shared = rng.choice([8_000_000, 10_000_000, 12_000_000, 15_000_000])
        bw_req = int(cap_shared * 0.6)
        prio_hi = rng.randint(6, 9)
        prio_lo = rng.randint(1, 4)

        nodes = {
            "U1": Node("U1", "源节点", "uav", "10.0.0.1", "255.255.0.0", Position(0.0, 0.0)),
            "G1": Node("G1", "中继1", "ground", "10.0.1.1", "255.255.0.0", Position(1000.0, 0.0)),
            "G2": Node("G2", "中继2", "ground", "10.0.1.2", "255.255.0.0", Position(2000.0, 0.0)),
            "G3": Node("G3", "备用中继", "ground", "10.0.1.3", "255.255.0.0", Position(1500.0, 1000.0)),
            "U2": Node("U2", "宿节点", "uav", "10.0.0.2", "255.255.0.0", Position(3000.0, 0.0)),
        }
        links = {
            "L_IN": Link("L_IN", "5g", "U1", "G1", LinkParams(2.0, 1.0, 40_000_000, 1e-6, 0.001)),
            "L_SHARED": Link("L_SHARED", "5g", "G1", "G2", LinkParams(2.0, 1.0, cap_shared, 1e-6, 0.001)),
            "L_OUT": Link("L_OUT", "5g", "G2", "U2", LinkParams(2.0, 1.0, 40_000_000, 1e-6, 0.001)),
        }
        if has_backup:
            links["L_ALT1"] = Link("L_ALT1", "microwave", "G1", "G3", LinkParams(6.0, 1.5, cap_shared, 2e-6, 0.002))
            links["L_ALT2"] = Link("L_ALT2", "microwave", "G3", "G2", LinkParams(6.0, 1.5, cap_shared, 2e-6, 0.002))

        prefix = rng.choice(["S", "TSV", "SVC"])
        sid_hi = f"{prefix}_HI_{i:02d}"
        sid_lo = f"{prefix}_LO_{i:02d}"
        services = {
            sid_hi: Service(sid_hi, "test", "video", "U1", "U2", QoSRequirement(200.0, 50.0, bw_req, 1e-3, 0.05), priority=prio_hi),
            sid_lo: Service(sid_lo, "test", "video", "U1", "U2", QoSRequirement(200.0, 50.0, bw_req, 1e-3, 0.05), priority=prio_lo),
        }
        graph = NetworkGraph(f"v2_syn_{i}", {"w": 4000.0, "h": 4000.0}, nodes, links)
        ctrl = CapacityController(graph, services, capacity_mode=CAPACITY_MODE_UNDIRECTED)
        ev = ScriptEvent(0, 100 + i * 3, "link_param_change", {
            "linkId": "L_SHARED", "delayMs": 2.0, "jitterMs": 1.0,
            "bandwidthBps": cap_shared, "ber": 1e-6, "packetLossRate": 0.001,
        })
        wo = ops.diagnose(
            ctrl,
            work_order_id=f"v2-hn-{i:03d}",
            time_sec=ev.time,
            events=[ev],
            target_service_ids=[sid_hi, sid_lo],
        )
        msgs, cat_tag = _make_expert_conversation(wo.to_dict(), ctrl, inject_stale_for_second=is_stale_demo)
        samples.append({"id": f"v2_hard_neg_{i:03d}", "category": f"v2_{cat_tag}", "messages": msgs})

    return samples


def main() -> None:
    root = find_project_root()
    v1_train = root / "offline/runs/sft_1_5b/train.jsonl"
    out_dir = Path("/ExtHDD/Data/Data/models_shared/.tmp_b03/sft_0_5b_v2")
    out_dir.mkdir(parents=True, exist_ok=True)

    base_rows = [json.loads(line) for line in v1_train.read_text(encoding="utf-8").splitlines() if line.strip()]
    # 去掉旧版中容易让 0.5B 学会“先连查两条触发 stale”的样本，改用更干净的 80 顺序 + 40 明确重查自愈样本
    filtered_base = [r for r in base_rows if not str(r.get("id", "")).startswith("syn_contention_")]
    hard_negs = generate_v2_hard_negatives(count_seq=80, count_stale_recover=40, seed=2026)

    merged = filtered_base + hard_negs
    rng = random.Random(2026)
    rng.shuffle(merged)

    out_train = out_dir / "train_v2.jsonl"
    with out_train.open("w", encoding="utf-8") as fh:
        for row in merged:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"Built SFT v2 dataset: base={len(filtered_base)} + hard_negs={len(hard_negs)} = {len(merged)} -> {out_train}", flush=True)


if __name__ == "__main__":
    main()
