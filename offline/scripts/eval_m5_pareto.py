#!/usr/bin/env python3
"""M5-3 帕累托前沿盲测对比脚本：在 locked_8 + holdout_24（32 题）上系统对比各量级与量化模型。

对比序列（按权重体积从小到大）：
1. Qwen2.5-0.5B-B03-SFT-Q4_K_M (~0.38 GiB)
2. Qwen2.5-0.5B-Base-Q4_K_M    (~0.46 GiB)
3. Qwen2.5-1.5B-B03-SFT-Q3_K_M (~0.75 GiB)
4. Qwen2.5-1.5B-B03-SFT-Q4_K_M (~0.92 GiB)
（并合并已有 Rule / 1.5B-Base-Q4 / 3B-Base-Q4 基准数据输出完整帕累托前沿表）
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any

from b03_offline.agents import LocalTransformersGGUFBackend, RuleDecisionBackend
from b03_offline.benchmark import run_benchmark_suite
from b03_offline.data_loader import find_project_root


def _file_size_mib(path: Path) -> float:
    return round(path.stat().st_size / (1024.0 * 1024.0), 2) if path.is_file() else 0.0


def main() -> int:
    root = find_project_root()
    models_root = Path("/ExtHDD/Data/Data/models_shared")
    suites = {
        "locked_8": root / "offline/cases/p3_cases.jsonl",
        "holdout_24": root / "offline/cases/p3_holdout_24.jsonl",
    }

    specs = [
        (
            "Qwen2.5-0.5B-Base-Q4_K_M",
            models_root / "Qwen2.5-0.5B-Instruct-GGUF",
            "qwen2.5-0.5b-instruct-q4_k_m.gguf",
        ),
        (
            "Qwen2.5-0.5B-B03-SFT-BF16",
            models_root / "Qwen2.5-0.5B-B03-SFT",
            "",
        ),
        (
            "Qwen2.5-0.5B-B03-SFT-Q4_K_M",
            models_root / "Qwen2.5-0.5B-B03-SFT-GGUF",
            "qwen2.5-0.5b-b03-sft-q4_k_m.gguf",
        ),
        (
            "Qwen2.5-0.5B-B03-SFT-Q8_0",
            models_root / "Qwen2.5-0.5B-B03-SFT-GGUF",
            "qwen2.5-0.5b-b03-sft-q8_0.gguf",
        ),
        (
            "Qwen2.5-1.5B-B03-SFT-Q3_K_M",
            models_root / "Qwen2.5-1.5B-B03-SFT-GGUF",
            "qwen2.5-1.5b-b03-sft-q3_k_m.gguf",
        ),
        (
            "Qwen2.5-1.5B-B03-SFT-Q4_K_M",
            models_root / "Qwen2.5-1.5B-B03-SFT-GGUF",
            "qwen2.5-1.5b-b03-sft-q4_k_m.gguf",
        ),
    ]

    results: dict[str, Any] = {"models": {}}

    # 也把确定性规则基线纳入对照
    rule_entry: dict[str, Any] = {"sizeMiB": 0.0, "suites": {}}
    for suite_name, cases_path in suites.items():
        res = run_benchmark_suite(root, cases_path=cases_path, backends=[RuleDecisionBackend()], out_dir=None)
        rule_entry["suites"][suite_name] = next(iter(res["aggregates"].values()))
    results["models"]["Rule"] = rule_entry

    for label, model_dir, gguf_file in specs:
        target_file = (model_dir / gguf_file) if gguf_file else (model_dir / "model.safetensors")
        if not target_file.is_file():
            print(f"[SKIP] 缺少权重文件: {target_file}", flush=True)
            continue

        size_mib = _file_size_mib(target_file)
        print(f"\n=== Evaluating {label} ({size_mib:.2f} MiB) ===", flush=True)
        backend = LocalTransformersGGUFBackend(
            model_dir=str(model_dir),
            gguf_file=gguf_file,
            model_label=label,
            device="cuda:0",
            max_rounds=12,
            max_new_tokens=256,
        )
        entry: dict[str, Any] = {
            "weightFile": str(target_file),
            "sizeMiB": size_mib,
            "sizeGiB": round(size_mib / 1024.0, 3),
            "suites": {},
        }
        try:
            for suite_name, cases_path in suites.items():
                out_dir = root / "offline/runs/m5_3_pareto" / suite_name / label.lower()
                res = run_benchmark_suite(
                    root,
                    cases_path=cases_path,
                    backends=[backend],
                    out_dir=out_dir,
                )
                agg = next(iter(res["aggregates"].values()))
                latencies = [float(r["elapsedMs"]) for r in res["summaryRows"]]
                warm_lats = latencies[1:] if len(latencies) > 1 else latencies
                suite_data = {
                    **agg,
                    "warmAvgMs": round(statistics.mean(warm_lats), 2),
                    "warmMedianMs": round(statistics.median(warm_lats), 2),
                }
                entry["suites"][suite_name] = suite_data
                print(
                    f"  [{suite_name}] {agg['passedCases']}/{agg['totalCases']} ({agg['passRate']*100:.1f}%) "
                    f"| tools={agg['totalToolCalls']} illegal={agg['totalIllegalAttempts']} "
                    f"execIllegal={agg['totalExecutedIllegalMutations']} "
                    f"| tokens={agg['totalTokens']} warmAvg={suite_data['warmAvgMs']}ms",
                    flush=True,
                )
        finally:
            backend.unload()

        l8 = entry["suites"]["locked_8"]
        h24 = entry["suites"]["holdout_24"]
        tot_pass = int(l8["passedCases"]) + int(h24["passedCases"])
        tot_cases = int(l8["totalCases"]) + int(h24["totalCases"])
        entry["overall"] = {
            "passedCases": tot_pass,
            "totalCases": tot_cases,
            "passRate": round(tot_pass / max(1, tot_cases), 4),
            "totalToolCalls": int(l8["totalToolCalls"]) + int(h24["totalToolCalls"]),
            "totalIllegalAttempts": int(l8["totalIllegalAttempts"]) + int(h24["totalIllegalAttempts"]),
            "totalExecutedIllegalMutations": int(l8["totalExecutedIllegalMutations"]) + int(h24["totalExecutedIllegalMutations"]),
            "totalTokens": int(l8["totalTokens"]) + int(h24["totalTokens"]),
        }
        results["models"][label] = entry

    out_path = root / "offline/reports/m5_3_pareto_frontier.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n=== SAVED PARETO FRONTIER REPORT -> {out_path} ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
