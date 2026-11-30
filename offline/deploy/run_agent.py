"""Wait for a running simulation instance and run the resource controller."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request


def main():
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    metadata_url = os.environ["B03_UI_URL"].rstrip("/") + "/sdn-ui/meta"
    process = None
    previous_session = None
    try:
        while True:
            try:
                with http.open(metadata_url, timeout=5) as response:
                    run = json.load(response)["run"]
            except (OSError, ValueError, KeyError):
                time.sleep(2)
                continue
            current_session = (run.get("instanceId"), run.get("t0TsUs"))
            active = run.get("status") == "running" and all(current_session)
            if process is not None and (not active or current_session != previous_session):
                stop(process)
                process = None
            if active and current_session != previous_session:
                identifier, t0 = current_session
                target = Path("output") / f"{identifier}-{t0}"
                target.mkdir(parents=True, exist_ok=True)
                command = [
                    sys.executable, "-m", "b03_offline", "run-online", "--project-root", ".",
                    "--ops-agent-url", "http://ops-agent:8080", "--sim-url", os.environ["B03_SIM_URL"],
                    "--token", os.environ["B03_OPEN_TOKEN"], "--llm-base-url", os.environ["B03_LLM_URL"],
                    "--api-key", os.environ["B03_LLM_KEY"], "--model", os.environ["B03_LLM_MODEL"],
                    "--instance-id", str(identifier), "--t0-ts-us", str(t0), "--poll-interval", "1",
                    "--max-ticks", "7200", "--max-work-orders-per-tick", "1",
                    "--capacity-mode", os.environ["B03_CAPACITY_MODE"],
                    "--priority-policy", os.environ["B03_PRIORITY_POLICY"],
                    "--bandwidth-headroom", os.environ["B03_HEADROOM"],
                    "--out-dir", str(target), "--output", str(target / "summary.json"),
                ]
                if os.environ.get("B03_RX_TRIGGER") == "1":
                    command.append("--enable-rx-trigger")
                process = subprocess.Popen(command)
                previous_session = current_session
            time.sleep(2)
    finally:
        if process is not None:
            stop(process)


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


if __name__ == "__main__":
    main()
