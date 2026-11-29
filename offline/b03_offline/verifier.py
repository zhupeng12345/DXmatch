"""独立验收校验器。

不信任路径搜索模块返回的指标缓存：独立从原始文件加载拓扑、业务与事件，
在全新的内存副本上复核事件前后旧路径以及每条搜索候选路径的连通性、无环性与五项 QoS，
并核对原始 JSON 文件在运行前后 SHA-256 一致。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .data_loader import CaseSpec, load_scenario, sha256_file
from .graph import NetworkGraph
from .path_search import SEARCH_STATUS_FOUND, SearchResult
from .qos import evaluate_path


@dataclass(frozen=True)
class IndependentVerificationResult:
    passed: bool
    verdict: str
    checks: dict[str, bool]
    source_files_unchanged: bool
    source_hashes_before: dict[str, str]
    source_hashes_after: dict[str, str]
    verified_candidates: list[dict[str, Any]]
    selected_replacement_path: dict[str, Any] | None
    notes: list[str]
    failure_reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "verdict": self.verdict,
            "checks": dict(self.checks),
            "sourceFilesUnchanged": self.source_files_unchanged,
            "sourceHashesBefore": dict(self.source_hashes_before),
            "sourceHashesAfter": dict(self.source_hashes_after),
            "verifiedCandidateCount": len(self.verified_candidates),
            "verifiedCandidates": self.verified_candidates,
            "selectedReplacementPath": self.selected_replacement_path,
            "notes": list(self.notes),
            "failureReasons": list(self.failure_reasons),
        }


def compute_source_hashes(topology_path: Path, service_path: Path, script_path: Path) -> dict[str, str]:
    return {
        "topology": sha256_file(topology_path),
        "service": sha256_file(service_path),
        "script": sha256_file(script_path),
    }


def verify_case_result(
    *,
    case_spec: CaseSpec,
    project_root: Path,
    search_result: SearchResult,
    source_hashes_before: dict[str, str],
) -> IndependentVerificationResult:
    """独立从原始数据复算并验收 P0 用例运行结果。"""
    scenario_dir = (project_root / case_spec.scenario_dir).resolve()
    fresh_scenario = load_scenario(scenario_dir, case_spec.script_file)
    source_hashes_after = compute_source_hashes(
        fresh_scenario.topology_path,
        fresh_scenario.service_path,
        fresh_scenario.script_path,
    )
    source_files_unchanged = source_hashes_before == source_hashes_after

    service = fresh_scenario.services[case_spec.service_id]
    event = fresh_scenario.events[case_spec.event_index]

    pre_graph = NetworkGraph.from_scenario(fresh_scenario)
    post_graph = pre_graph.clone()
    post_graph.apply_link_param_change(event)

    pre_eval = evaluate_path(pre_graph, service, case_spec.initial_path_link_ids, require_simple=True)
    post_eval = evaluate_path(post_graph, service, case_spec.initial_path_link_ids, require_simple=True)

    checks: dict[str, bool] = {}
    failure_reasons: list[str] = []
    notes: list[str] = [
        "独立校验器未读取 service-paths.json，也未限定必须选中候选 2；任何连续、无环、可用且满足全部五项 QoS 的路线均视为通过。",
        "验收结论仅针对单业务配置参数复算，不代表仿真在线收发实测或官方比赛得分。",
    ]

    checks["sourceFilesUnchanged"] = source_files_unchanged
    if not source_files_unchanged:
        failure_reasons.append("原始场景文件 SHA-256 在运行前后发生变化")

    checks["searchDidNotUseReferenceFile"] = not search_result.used_reference_paths_file
    if search_result.used_reference_paths_file:
        failure_reasons.append("路径搜索读取了参考路径文件 service-paths.json")

    checks["preEventInitialPathValid"] = pre_eval.passed
    if not pre_eval.passed:
        failure_reasons.append(f"事件前初始路径未通过复算: {'; '.join(pre_eval.failure_reasons())}")

    post_violation_metrics = [v.metric for v in post_eval.qos_violations]
    checks["postEventInitialPathDegraded"] = (not post_eval.passed) and ("ber" in post_violation_metrics)
    if not checks["postEventInitialPathDegraded"]:
        failure_reasons.append(
            f"事件后初始路径未复现预期的误码超限（当前 passed={post_eval.passed}, violations={post_violation_metrics}）"
        )

    verified_candidates: list[dict[str, Any]] = []
    all_candidates_valid = True
    for candidate in search_result.candidates:
        re_eval = evaluate_path(post_graph, service, candidate.evaluation.link_ids, require_simple=True)
        entry = {
            "rank": candidate.rank,
            "linkIds": list(re_eval.link_ids),
            "nodeIds": list(re_eval.node_ids),
            "hopCount": len(re_eval.link_ids),
            "passed": re_eval.passed,
            "metrics": re_eval.metrics.to_dict() if re_eval.metrics else None,
            "failureReasons": re_eval.failure_reasons(),
        }
        verified_candidates.append(entry)
        if not re_eval.passed:
            all_candidates_valid = False
            failure_reasons.append(
                f"候选路径 #{candidate.rank} ({' -> '.join(re_eval.link_ids)}) 独立复算失败: "
                f"{'; '.join(re_eval.failure_reasons())}"
            )

    checks["foundAtLeastOneAlternative"] = (
        search_result.status == SEARCH_STATUS_FOUND and len(verified_candidates) >= 1
    )
    if not checks["foundAtLeastOneAlternative"]:
        failure_reasons.append(
            f"未找到可用替代路径（searchStatus={search_result.status}, reason={search_result.failure_reason}）"
        )

    checks["allReturnedCandidatesVerified"] = all_candidates_valid and len(verified_candidates) >= 1

    passed = all(checks.values())
    selected = verified_candidates[0] if (passed and verified_candidates) else None
    verdict = "PASS" if passed else "FAIL"

    return IndependentVerificationResult(
        passed=passed,
        verdict=verdict,
        checks=checks,
        source_files_unchanged=source_files_unchanged,
        source_hashes_before=source_hashes_before,
        source_hashes_after=source_hashes_after,
        verified_candidates=verified_candidates,
        selected_replacement_path=selected,
        notes=notes,
        failure_reasons=failure_reasons,
    )
