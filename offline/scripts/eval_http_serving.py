#!/usr/bin/env python3
"""M4-1: 验证 OpenAI 兼容 HTTP 推理服务（llama-server / vLLM / eval-litellm）在 32 题上的准确率与热态延迟。"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.request
from pathlib import Path

from b03_offline.agents import OpenAICompatibleLLMBackend
from b03_offline.benchmark import run_benchmark_suite
from b03_offline.data_loader import find_project_root


def wait_for_health(base_url: str, timeout_sec: float = 30.0) -> bool:
    health_url = base_url.rstrip("/")
    if health_url.endswith("/v1"):
        health_url = health_url[:-3]
    health_url = f"{health_url}/health"
    deadline = time.perf_counter() + timeout_sec
    while time.perf_counter() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=2.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="M4-1 HTTP 服务 32 题盲测与热态延迟评测")
    parser.add_argument("--base-url", default="http://127.0.0.1:18080/v1")
    parser.add_argument("--model", default="qwen2.5-1.5b-b03-sft")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--out-json", default="offline/reports/m4_1_llama_server_benchmark.json")
    args = parser.parse_args()

    root = find_project_root()
    if not wait_for_health(args.base_url, timeout_sec=15.0):
        print(f"[WARN] /health 未返回 200，继续直接尝试 {args.base_url}/chat/completions")

    backend = OpenAICompatibleLLMBackend(
        base_url=args.base_url,
        model=args.model,
        api_key=args.api_key,
        timeout_sec=args.timeout,
        max_retries=1,
        max_rounds=12,
        temperature=0.0,
    )

    suites = {
        "locked_8": root / "offline/cases/p3_cases.jsonl",
        "holdout_24": root / "offline/cases/p3_holdout_24.jsonl",
    }

    report: dict[str, object] = {
        "baseUrl": args.base_url,
        "model": args.model,
        "suites": {},
    }

    total_passed = 0
    total_cases = 0
    all_case_latencies: list[float] = []
    all_llm_calls = 0

    for suite_name, cases_path in suites.items():
        out_dir = root / "offline/runs/m4_1_http_eval" / suite_name
        res = run_benchmark_suite(
            root,
            cases_path=cases_path,
            backends=[backend],
            out_dir=out_dir,
        )
        agg = next(iter(res["aggregates"].values()))
        latencies = [float(r["elapsedMs"]) for r in res["summaryRows"]]
        avg_per_call = round(
            float(agg["totalElapsedMs"]) / max(1, int(agg["totalLlmCalls"])),
            2,
        )
        suite_summary = {
            **agg,
            "avgCaseLatencyMs": round(statistics.mean(latencies), 2),
            "medianCaseLatencyMs": round(statistics.median(latencies), 2),
            "maxCaseLatencyMs": round(max(latencies), 2),
            "avgPerLlmCallMs": avg_per_call,
        }
        report["suites"][suite_name] = suite_summary  # type: ignore[index]
        total_passed += int(agg["passedCases"])
        total_cases += int(agg["totalCases"])
        all_case_latencies.extend(latencies)
        all_llm_calls += int(agg["totalLlmCalls"])
        print(
            f"[{suite_name}] {agg['passedCases']}/{agg['totalCases']} ({agg['passRate']*100:.1f}%) "
            f"| illegal={agg['totalIllegalAttempts']} execIllegal={agg['totalExecutedIllegalMutations']} "
            f"| avgCase={suite_summary['avgCaseLatencyMs']}ms avgCall={avg_per_call}ms "
            f"| tokens={agg['totalTokens']}",
            flush=True,
        )

    report["overall"] = {
        "passedCases": total_passed,
        "totalCases": total_cases,
        "passRate": round(total_passed / max(1, total_cases), 4),
        "totalLlmCalls": all_llm_calls,
        "avgCaseLatencyMs": round(statistics.mean(all_case_latencies), 2),
        "medianCaseLatencyMs": round(statistics.median(all_case_latencies), 2),
        "avgPerLlmCallMs": round(sum(all_case_latencies) / max(1, all_llm_calls), 2),
    }

    out_path = Path(args.out_json)
    if not out_path.is_absolute():
        out_path = root / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Saved report -> {out_path}")
    return 0 if total_passed == total_cases else 1


if __name__ == "__main__":
    raise SystemExit(main())
