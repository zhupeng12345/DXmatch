"""四方同题盲测对比脚本：在锁定 8 题 + 未见 24 题 holdout 上对比 Rule / 原版 1.5B-Q4 / 原版 3B-Q4 / 微调 1.5B-SFT。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from b03_offline.agents import LocalTransformersGGUFBackend, RuleDecisionBackend
from b03_offline.benchmark import run_benchmark_suite
from b03_offline.data_loader import find_project_root


def run_eval_target(
    root: Path,
    cases_file: Path,
    label: str,
    model_dir: str | None,
    gguf_file: str,
    out_subdir: str,
) -> dict[str, Any]:
    if model_dir is None:
        be = RuleDecisionBackend()
        res = run_benchmark_suite(root, cases_path=cases_file, backends=[be], out_dir=root / out_subdir)
        return res
    be = LocalTransformersGGUFBackend(
        model_dir=model_dir,
        gguf_file=gguf_file,
        model_label=label,
        device="cuda:0",
    )
    try:
        return run_benchmark_suite(root, cases_path=cases_file, backends=[be], out_dir=root / out_subdir)
    finally:
        be.unload()


def main() -> None:
    parser = argparse.ArgumentParser(description="对比原版 1.5B/3B 与微调版 1.5B-B03-SFT")
    parser.add_argument("--sft-bf16-dir", default="/ExtHDD/Data/Data/models_shared/Qwen2.5-1.5B-B03-SFT")
    parser.add_argument("--sft-gguf-dir", default="/ExtHDD/Data/Data/models_shared/Qwen2.5-1.5B-B03-SFT-GGUF")
    parser.add_argument("--sft-gguf-file", default="qwen2.5-1.5b-b03-sft-q4_k_m.gguf")
    parser.add_argument("--skip-baselines", action="store_true")
    args = parser.parse_args()

    root = find_project_root()
    suites = [
        ("locked_8", root / "offline/cases/p3_cases.jsonl"),
        ("holdout_24", root / "offline/cases/p3_holdout_24.jsonl"),
    ]

    targets: list[tuple[str, str | None, str]] = []
    if not args.skip_baselines:
        targets.extend([
            ("Rule", None, ""),
            ("Qwen2.5-1.5B-Base-Q4", "/ExtHDD/Data/Data/models_shared/Qwen2.5-1.5B-Instruct-GGUF", "qwen2.5-1.5b-instruct-q4_k_m.gguf"),
            ("Qwen2.5-3B-Base-Q4", "/ExtHDD/Data/Data/models_shared/Qwen2.5-3B-Instruct-GGUF", "qwen2.5-3b-instruct-q4_k_m.gguf"),
        ])
    if Path(args.sft_bf16_dir).is_dir():
        targets.append(("Qwen2.5-1.5B-B03-SFT-BF16", args.sft_bf16_dir, ""))
    if (Path(args.sft_gguf_dir) / args.sft_gguf_file).is_file():
        targets.append(("Qwen2.5-1.5B-B03-SFT-Q4_K_M", args.sft_gguf_dir, args.sft_gguf_file))

    report: dict[str, Any] = {}
    for suite_name, cases_file in suites:
        report[suite_name] = {}
        for label, mdir, gfile in targets:
            print(f">>> [{suite_name}] Evaluating {label}...", flush=True)
            out_sub = f"offline/runs/sft_compare/{suite_name}/{label.lower()}"
            res = run_eval_target(root, cases_file, label, mdir, gfile, out_sub)
            agg = next(iter(res["aggregates"].values()))
            report[suite_name][label] = agg
            print(
                f"    {label}: {agg['passedCases']}/{agg['totalCases']} ({agg['passRate']*100:.1f}%) | "
                f"illegal={agg['totalIllegalAttempts']} | execIllegal={agg['totalExecutedIllegalMutations']} | "
                f"tokens={agg['totalTokens']}",
                flush=True,
            )

    out_report = root / "offline/runs/sft_compare/comparison_report.json"
    out_report.parent.mkdir(parents=True, exist_ok=True)
    out_report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("=== FULL COMPARISON SAVED TO:", out_report, "===", flush=True)


if __name__ == "__main__":
    main()
