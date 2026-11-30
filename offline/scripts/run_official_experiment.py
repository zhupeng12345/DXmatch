#!/usr/bin/env python3
"""Run one official simulator experiment and stop it even on failure."""

import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request


def request(http, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with http.open(req, timeout=6) as response:
        return json.load(response)


def interrupt(*_):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ui-url", required=True)
    parser.add_argument("--logs", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--suite", default="sce20261031-conf02")
    parser.add_argument("--scene", default="sce01")
    parser.add_argument("--script", default="script-01")
    parser.add_argument("--seconds", type=float, default=215)
    parser.add_argument("--max-log-mib", type=int, default=455, help="maximum size of any single official log")
    parser.add_argument("--attach-start", action="store_true")
    parser.add_argument("online_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not (token := os.environ.get("B03_OPEN_TOKEN")):
        parser.error("B03_OPEN_TOKEN is required")
    if args.seconds <= 0 or not 0 < args.max_log_mib < 500:
        parser.error("require --seconds > 0 and 0 < --max-log-mib < 500")

    output = args.out.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if (output / "instance.json").exists():
        parser.error("output already contains another experiment")
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    ui = args.ui_url.rstrip("/") + "/sdn-ui/"

    def save(name, data):
        (output / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    scene = dict(suite=args.suite, scene=args.scene, script=args.script)
    initial = request(http, ui + "meta")
    if args.attach_start:
        if (initial.get("job") or {}).get("action") != "start" or initial.get("last") is None:
            parser.error("there is no pending start to attach to")
        if any(initial["last"].get(key) != value for key, value in scene.items()):
            parser.error("pending start is for a different script")
    elif initial["run"]["status"] != "idle" or (initial.get("job") or {}).get("phase") not in (None, "done", "error"):
        parser.error("simulator is busy")

    signal.signal(signal.SIGTERM, interrupt)
    proc = None
    started = False
    try:
        if not args.attach_start:
            save("start.json", request(http, ui + "start", scene))
        started = True
        start_deadline = time.monotonic() + 625
        while time.monotonic() < start_deadline:
            try:
                meta = request(http, ui + "meta")
            except urllib.error.HTTPError as exc:
                if exc.code not in (502, 503, 504):
                    raise
                time.sleep(1)
                continue
            run = meta["run"]
            if run.get("status") == "running" and (run.get("suiteId"), run.get("scenarioId"), run.get("scriptId")) == tuple(scene.values()):
                break
            if (meta.get("job") or {}).get("phase") == "error":
                raise RuntimeError(meta["job"].get("detail", "failed to start"))
            time.sleep(0.5)
        else:
            raise TimeoutError("simulator did not begin the experiment")
        log_path = args.logs.resolve() / args.suite / args.scene / args.script / run["instanceId"]
        save("instance.json", run)
        print(f"Running {run['instanceId']}", flush=True)
        online_args = args.online_args[1:] if args.online_args[:1] == ["--"] else args.online_args
        command = [
            sys.executable, "-m", "b03_offline", "run-online", "--token", token,
            "--out-dir", str(output), "--output", str(output / "summary.json"),
            "--instance-id", str(run["instanceId"]), "--t0-ts-us", str(run["t0TsUs"]),
            "--duration-sec", str(args.seconds), "--max-ticks", "1000", *online_args,
        ]
        run_started = time.monotonic()
        reason = "runner exited"
        with (output / "runner.stdout.log").open("w") as stdout, (output / "runner.stderr.log").open("w") as stderr:
            proc = subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stdout=stdout, stderr=stderr)
            while proc.poll() is None:
                largest_log = max((f.stat().st_size for f in log_path.rglob("*") if f.is_file()), default=0)
                if largest_log >= args.max_log_mib * 1024**2:
                    reason = "individual log size limit"
                    break
                if shutil.disk_usage(args.logs).free < 2 * 1024**3:
                    reason = "low disk space"
                    break
                if time.monotonic() - run_started > args.seconds + 25:
                    reason = "wall time limit"
                    break
                time.sleep(1)
        save("run-window.json", {
            "exitCode": proc.poll(), "secondsSinceRunning": round(time.monotonic() - run_started, 2),
            "reason": reason, "instanceId": run["instanceId"], "logPath": str(log_path),
        })
        print(reason, flush=True)
        return proc.poll() if proc.poll() is not None else 2
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
        if started:
            for attempt in range(3):
                try:
                    response = request(http, ui + "stop", {})
                    save("stop.json", response)
                    if response.get("ok"):
                        print("Stop accepted", flush=True)
                        break
                except (OSError, urllib.error.URLError) as exc:
                    print(f"Stop attempt {attempt + 1}: {exc}", file=sys.stderr, flush=True)
                time.sleep(1)
            else:
                print("Failed to stop simulator", file=sys.stderr)
        if proc and proc.poll() is None:
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    raise SystemExit(main())
