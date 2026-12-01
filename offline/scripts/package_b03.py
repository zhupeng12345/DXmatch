#!/usr/bin/env python3
"""Build the B03 code, inference and experiment-evidence archives."""

import argparse
from contextlib import contextmanager
from pathlib import Path
import json
import re
import shutil
import subprocess
import tarfile
import tempfile


PREFIX = "资源受限环境下通信网络资源管控智能体"
OFFLINE = Path(__file__).resolve().parents[1]
DEPLOY = OFFLINE / "deploy"
LOADER = '''#!/bin/sh
set -eu
cd "$(dirname "$0")"
for archive in ./*.tar; do
    docker load -i "$archive"
done
'''


@contextmanager
def build_archive(output, name):
    complete = output / f"{name}.tar.gz"
    partial = output / f".{name}.part"
    if complete.exists():
        raise FileExistsError(complete)
    try:
        with tarfile.open(partial, "w:gz", compresslevel=3) as archive:
            yield archive
        partial.replace(complete)
    finally:
        partial.unlink(missing_ok=True)
    print(complete, flush=True)


def package_agents(args):
    root_name = f"code-{args.team}"
    with tempfile.TemporaryDirectory(dir=args.output) as scratch:
        root = Path(scratch) / root_name
        source = root / "source"
        images = root / "images"
        runtime = root / "docker"
        source.mkdir(parents=True)
        images.mkdir()
        (runtime / "volumes" / "output").mkdir(parents=True)
        for directory in ("b03_offline", "scripts", "tests", "cases", "web", "deploy"):
            shutil.copytree(OFFLINE / directory, source / directory, ignore=shutil.ignore_patterns("__pycache__"))
        teammate_runtime = source / "teammate" / "运维agent"
        teammate_runtime.mkdir(parents=True)
        shutil.copyfile(OFFLINE / "teammate" / "运维agent" / "qos_route.py", teammate_runtime / "qos_route.py")
        shutil.copyfile(OFFLINE / "README.md", source / "README.md")
        save_images(images, args.team.lower(), ("ops-agent", "resctl-agent"))
        stage_compose(runtime, "agents", {
            "B03_TEAM_ID": args.team.lower(),
            "B03_UI_URL": "http://host.docker.internal:10000",
            "B03_SIM_URL": "http://host.docker.internal:10100",
            "B03_OPEN_TOKEN": "",
            "B03_LLM_URL": "http://host.docker.internal:10110/v1",
            "B03_LLM_KEY": "",
            "B03_LLM_MODEL": "qwen2.5-0.5b-b03-sft-v2",
            "B03_CAPACITY_MODE": args.capacity_mode,
            "B03_PRIORITY_POLICY": args.priority_policy,
            "B03_HEADROOM": args.bandwidth_headroom,
            "B03_RX_TRIGGER": int(args.enable_rx_trigger),
        })
        with build_archive(args.output, f"{PREFIX}代码包-{args.team}-{args.date}") as archive:
            archive.add(root, root_name)


def package_inference(args):
    root_name = f"llm-{args.team}"
    with tempfile.TemporaryDirectory(dir=args.output) as scratch:
        root = Path(scratch) / root_name
        images = root / "images"
        runtime = root / "docker"
        images.mkdir(parents=True)
        (runtime / "volumes" / "models").mkdir(parents=True)
        save_images(images, args.team.lower(), ("inference",))
        stage_compose(runtime, "inference", {"B03_TEAM_ID": args.team.lower(), "B03_MODEL_PORT": 18080, "B03_MODEL_THREADS": 8})
        with build_archive(args.output, f"{PREFIX}大模型服务包-{args.team}-{args.date}") as archive:
            archive.add(root, root_name)
            archive.add(args.model, f"{root_name}/docker/volumes/models/{args.model.name}")


def package_evidence(args):
    scenarios = set()
    with build_archive(args.output, f"{PREFIX}实验留痕材料包-{args.team}-{args.date}") as archive:
        for run in args.runs:
            info = json.loads((run / "instance.json").read_text(encoding="utf-8"))
            suite, scene, script, instance = (info[key] for key in ("suiteId", "scenarioId", "scriptId", "instanceId"))
            if (suite, scene) not in scenarios:
                archive.add(args.simulator / "data" / "scenarios" / suite / scene, f"data/scenarios/{suite}/{scene}")
                scenarios.add((suite, scene))
            log_path = args.simulator / "logs" / suite / scene / script / instance
            archive.add(log_path, f"logs/{suite}/{scene}/{script}/{instance}")
            for file in sorted(run.iterdir()):
                if file.suffix in {".json", ".jsonl", ".png"}:
                    archive.add(file, f"evidence/{run.name}/{file.name}")
        for extra in args.include:
            archive.add(extra, f"evidence/{extra.name}")


def save_images(destination, team, names):
    loader = destination / "load-images.sh"
    loader.write_text(LOADER, encoding="utf-8")
    loader.chmod(0o755)
    for role in names:
        name = f"{role}-{team}"
        if team != "b03-local":
            subprocess.run(["docker", "tag", f"{role}-b03-local:latest", f"{name}:latest"], check=True)
        subprocess.run(["docker", "save", "-o", str(destination / f"{name}.tar"), f"{name}:latest"], check=True)


def stage_compose(runtime, label, environment):
    shutil.copyfile(DEPLOY / f"{label}.compose.yml", runtime / "compose.yml")
    (runtime / ".env").write_text("".join(f"{key}={value}\n" for key, value in environment.items()), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--team", required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--simulator", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--capacity-mode", default="undirected_shared")
    parser.add_argument("--priority-policy", default="priority_only")
    parser.add_argument("--bandwidth-headroom", type=float, default=0)
    parser.add_argument("--enable-rx-trigger", action="store_true")
    parser.add_argument("--include", action="append", type=Path, default=[])
    parser.add_argument("--only", choices=("code", "model", "evidence"))
    parser.add_argument("runs", type=Path, nargs="*")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", args.team) or not re.fullmatch(r"[0-9]{8}", args.date):
        parser.error("invalid team identifier or date")
    if args.only in (None, "evidence") and not args.runs:
        parser.error("at least one run is required for evidence")
    args.output.mkdir(parents=True, exist_ok=True)
    for name, pack in (("code", package_agents), ("model", package_inference), ("evidence", package_evidence)):
        if args.only in (None, name):
            pack(args)


if __name__ == "__main__":
    main()
