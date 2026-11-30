#!/usr/bin/env python3
"""Submit a recorded simulator instance to the official evaluation API."""

import argparse
import json
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eval-url", required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--config-id")
    args = parser.parse_args()
    root = args.run_dir
    instance = json.loads((root / "instance.json").read_text(encoding="utf-8"))
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = args.eval_url.rstrip("/") + "/api/v1"

    def api(path, body=None):
        req = urllib.request.Request(
            base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"},
        )
        try:
            with http.open(req, timeout=20) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{path}: HTTP {error.code} {error.read().decode()}") from error
        if result.get("error"):
            raise RuntimeError(f"{path}: {result['error']}")
        return result["data"]

    def save(name, data):
        (root / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    keys = ("suiteId", "scenarioId", "scriptId", "instanceId")
    instances = api("/instances?pageSize=100")["items"]
    matches = [item for item in instances if all(item.get(k) == instance[k] for k in keys)]
    if len(matches) != 1:
        raise RuntimeError(f"evaluation platform returned {len(matches)} matching instances")
    state = matches[0]
    save("official-instance.json", state)
    key = state["instanceKey"]
    config_id = args.config_id or next(
        config["id"] for config in api("/scoring-configs")["items"] if config["isSystem"]
    )

    submission = root / "official-submission.json"
    if submission.exists():
        task = json.loads(submission.read_text(encoding="utf-8"))
    else:
        deadline = time.monotonic() + 120
        while True:
            try:
                task = api("/evaluations", {"configId": config_id, "instanceKey": key})
                break
            except RuntimeError as error:
                if '"readiness":"waiting"' not in str(error) or time.monotonic() >= deadline:
                    save("official-error.json", {"error": str(error)})
                    raise
                time.sleep(5)
        save("official-submission.json", task)
    task_id = task["taskId"]
    task_url = "/evaluations/" + urllib.parse.quote(task_id, safe="")
    print(f"Evaluation {task_id}", flush=True)
    deadline = time.monotonic() + 480
    while time.monotonic() < deadline:
        task = api(task_url)
        status = str(task.get("status", "")).lower()
        if status and status not in {"pending", "running", "processing", "queued", "submitted", "created"}:
            break
        time.sleep(4)
    save("official-task.json", task)
    for name in ("score", "metrics"):
        try:
            save(f"official-{name}.json", api(f"{task_url}/{name}"))
        except RuntimeError as error:
            save(f"official-{name}-error.json", {"error": str(error)})
    print("Task state:", task.get("status"), flush=True)


if __name__ == "__main__":
    main()
