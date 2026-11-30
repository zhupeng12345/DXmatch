#!/usr/bin/env python3
"""Render the A2A flow and same-window simulator comparison for the reports."""

import argparse
import json
from pathlib import Path
import sys

import matplotlib.pyplot as plt


def architecture(output, export):
    fig, ax = plt.subplots(figsize=(7.3, 2.5))
    ax.set(xlim=(0, 10), ylim=(0, 4))
    ax.axis("off")
    boxes = (
        (1.15, 2.75, "Official simulator\nEvents and QoS", "#e3edf7"),
        (3.70, 2.75, "OpsAgent\nSnapshot diagnosis", "#e3edf7"),
        (6.30, 2.75, "ResCtlAgent\nModel and fallback", "#e2f2ee"),
        (8.85, 2.75, "Path tools\nQoS and capacity", "#e2f2ee"),
        (8.85, 0.85, "Path receipt\nSimulator commit", "#f8ede0"),
        (6.30, 0.85, "Audit trail\nPaths and decisions", "#f8ede0"),
        (3.70, 0.85, "Receive logs\nRX measurements", "#f8ede0"),
        (1.15, 0.85, "Official evaluator\nScores and status", "#f8ede0"),
    )
    for x, y, text, fill in boxes:
        ax.text(x, y, text, ha="center", va="center", fontsize=9.5, linespacing=1.35,
                bbox=dict(boxstyle="round,pad=0.55", fc=fill, ec="#a0acb6"))

    def arrow(start, end):
        ax.annotate("", end, start, arrowprops=dict(arrowstyle="->", lw=1.25, color="#415670"))

    for start, end in (((2.10, 2.75), (2.72, 2.75)), ((4.66, 2.75), (5.35, 2.75)),
                       ((7.27, 2.75), (7.97, 2.75)), ((8.85, 2.24), (8.85, 1.40)),
                       ((7.95, 0.85), (7.22, 0.85)), ((1.15, 1.72), (3.70, 1.39)),
                       ((2.72, 0.85), (2.10, 0.85)), ((6.30, 0.38), (1.15, 0.38))):
        arrow(start, end)
    ax.plot([1.15, 1.15], [2.23, 1.72], color="#415670", lw=1.25)
    ax.text(5, 3.45, "A2A work order", fontsize=9, ha="center", color="#415670")
    export(fig, basename=str(output / "architecture"), formats=["svg", "png"], dpi=300)


def comparison(result, output, export):
    names = {"p2-control": "Control", "p2-tuned-shared": "Shared + tuning", "p2-tuned-directional": "Directional + tuning"}
    rows = [row for row in result["runs"] if row["arm"] in names]
    if not rows:
        return
    fig, (rx_ax, score_ax) = plt.subplots(1, 2, figsize=(7.3, 3.3), layout="constrained")
    for index, row in enumerate(rows):
        for offset, window, color, marker in (
            (-0.11, "rxTestPreFault", "#0072B2", "o"), (0.11, "rxTestPostFault", "#D55E00", "D"),
        ):
            sample = row.get(window)
            if sample:
                rx_ax.scatter(index + offset, 100 * sample["qosSampleFraction"], color=color, marker=marker,
                              label={"rxTestPreFault": "10–180 s", "rxTestPostFault": "180–210 s"}[window] if index == 0 else None)
        official = row.get("officialEvaluation")
        if official:
            score = next((item for item in official["metrics"] if item["metricCode"] == "service"), None)
            if score and score["status"] == "valid":
                score_ax.scatter(index, 100 * float(score["rawValue"]), color="#009E73", marker="s")

    for ax in (rx_ax, score_ax):
        ax.set_xticks(range(len(rows)), [names[row["arm"]].replace(" + ", "\n+ ") for row in rows], fontsize=8)
        ax.set_ylim(0, 100)
        ax.set_xlim(-0.5, len(rows) - 0.5)
        ax.grid(axis="y", color="#dbdee3", lw=0.7)
        ax.set_axisbelow(True)
    rx_ax.set_ylabel("RX QoS met, service-seconds (%)")
    score_ax.set_ylabel("10010 service metric (%)")
    if rx_ax.get_legend_handles_labels()[0]:
        rx_ax.legend(loc="upper left", frameon=False, fontsize=8)
    export(fig, basename=str(output / "official_ab"), formats=["svg", "png"], dpi=300)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--figure-tool", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.figure_tool / "scripts"))
    from export_figure import export_figure
    from setup_style import setup_style

    setup_style(journal="general", lang="en")
    args.output.mkdir(parents=True, exist_ok=True)
    architecture(args.output, export_figure)
    if args.summary:
        comparison(json.loads(args.summary.read_text(encoding="utf-8")), args.output, export_figure)
    file_names = ["architecture.svg"] + (["official_ab.svg"] if args.summary else [])
    for name in file_names:
        svg = args.output / name
        svg.write_text("\n".join(line.rstrip() for line in svg.read_text(encoding="utf-8").splitlines()) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
