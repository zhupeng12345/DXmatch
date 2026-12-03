"""Wait for a running simulation instance and run the resource controller."""

from http.client import HTTPException
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request


MAX_RESTARTS = 3


def allocate_output(session_dir):
    """Keep the traces of each controller process in a distinct directory."""
    target = session_dir
    attempt = 0
    while True:
        try:
            target.mkdir(parents=True)
            return target
        except FileExistsError:
            attempt += 1
            target = session_dir / f"restart-{attempt:02d}"


def wait_for_ops_agent(http, ops_url, timeout_sec):
    """Wait for the companion ops-agent HTTP /health endpoint without relying on Podman healthchecks."""
    if timeout_sec <= 0:
        return True
    health_url = ops_url.rstrip("/") + "/health"
    deadline = time.monotonic() + timeout_sec
    logged_wait = False
    while True:
        try:
            with http.open(health_url, timeout=2) as response:
                status = getattr(response, "status", 200)
                if 200 <= status < 300:
                    print(f"[run_agent] ops-agent ready ({health_url} -> HTTP {status})", flush=True)
                    return True
        except (OSError, ValueError, HTTPException) as exc:
            if not logged_wait:
                print(f"[run_agent] waiting for ops-agent at {health_url} ({type(exc).__name__})", flush=True)
                logged_wait = True
        if time.monotonic() >= deadline:
            print(f"[run_agent] ops-agent health wait timed out after {timeout_sec:.0f}s; continuing", flush=True)
            return False
        time.sleep(1)


def probe_open_api_session(http, sim_url, open_token):
    """Fallback detector using official /api/open/v1 when /sdn-ui/meta is unavailable."""
    base = sim_url.rstrip("/")
    if not base.endswith("/api/open/v1"):
        base = base + "/api/open/v1"
    headers = {"Accept": "application/json", "X-Agent-Id": "b03-supervisor"}
    if open_token:
        headers["X-Open-Token"] = open_token

    req = urllib.request.Request(f"{base}/services?status=running&page=1&size=5", headers=headers)
    with http.open(req, timeout=5) as resp:
        payload = json.load(resp)
    if int(payload.get("code", -1)) != 0:
        return None
    services = (payload.get("data") or {}).get("services") or []
    if not services:
        return None

    instance_id = None
    t0_ts_us = None
    try:
        ev_req = urllib.request.Request(f"{base}/events?sinceTsUs=0&limit=5", headers=headers)
        with http.open(ev_req, timeout=5) as ev_resp:
            ev_payload = json.load(ev_resp)
        events = (ev_payload.get("data") or {}).get("events") or []
        for ev in events:
            ev_p = ev.get("payload") or {}
            if ev_p.get("instanceId"):
                instance_id = str(ev_p["instanceId"])
            if ev.get("tsUs") and t0_ts_us is None:
                t0_ts_us = int(ev["tsUs"])
    except (OSError, ValueError, KeyError, HTTPException):
        pass

    ts_us = int(payload.get("tsUs") or int(time.time() * 1_000_000))
    return {
        "status": "running",
        "instanceId": instance_id or f"openapi-{ts_us // 1_000_000}",
        "t0TsUs": t0_ts_us or ts_us,
    }


def main():
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    ops_url = os.environ.get("B03_OPS_AGENT_URL", "http://ops-agent:8080")
    wait_ops_sec = float(os.environ.get("B03_WAIT_OPS_HEALTH_SEC") or 0)
    if wait_ops_sec > 0:
        wait_for_ops_agent(http, ops_url, wait_ops_sec)

    metadata_url = os.environ["B03_UI_URL"].rstrip("/") + "/sdn-ui/meta"
    process = None
    previous_session = None
    restart_count = 0
    next_start = None
    last_state_log = None
    try:
        while True:
            run = None
            try:
                with http.open(metadata_url, timeout=5) as response:
                    run = json.load(response)["run"]
            except (OSError, ValueError, KeyError, HTTPException) as exc:
                if os.environ.get("B03_ENABLE_OPEN_API_FALLBACK") == "1":
                    try:
                        run = probe_open_api_session(http, os.environ["B03_SIM_URL"], os.environ.get("B03_OPEN_TOKEN", ""))
                    except (OSError, ValueError, KeyError, HTTPException):
                        run = None
                if run is None:
                    state_msg = f"ui-unavailable:{type(exc).__name__}"
                    if state_msg != last_state_log:
                        print(f"[run_agent] waiting on {metadata_url} ({type(exc).__name__})", flush=True)
                        last_state_log = state_msg
                    time.sleep(2)
                    continue

            current_session = (run.get("instanceId"), run.get("t0TsUs"))
            active = run.get("status") == "running" and all(current_session)
            state_msg = f"status={run.get('status')} instance={current_session[0]}"
            if state_msg != last_state_log:
                print(f"[run_agent] {state_msg}", flush=True)
                last_state_log = state_msg

            if process is not None and (not active or current_session != previous_session):
                stop(process)
                process = None
            if active and current_session != previous_session:
                previous_session = current_session
                restart_count = 0
                next_start = time.monotonic()
            if active and process is not None:
                exit_code = process.poll()
                if exit_code is not None:
                    process = None
                    if exit_code != 0 and restart_count < MAX_RESTARTS:
                        restart_count += 1
                        delay = 2 ** restart_count
                        next_start = time.monotonic() + delay
                        print(f"Controller exited ({exit_code}); restart {restart_count}/{MAX_RESTARTS} in {delay}s", flush=True)
                    elif exit_code != 0:
                        print(f"Controller exited ({exit_code}); restart limit reached for {current_session[0]}", flush=True)

            if active and next_start is not None and time.monotonic() >= next_start:
                identifier, t0 = current_session
                target = allocate_output(Path("output") / f"{identifier}-{t0}")
                print(f"[run_agent] starting run-online for instance={identifier} t0={t0} out={target}", flush=True)
                command = [
                    sys.executable, "-m", "b03_offline", "run-online", "--project-root", ".",
                    "--ops-agent-url", ops_url, "--sim-url", os.environ["B03_SIM_URL"],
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
                    if rx_reroute_cooldown := os.environ.get("B03_RX_REROUTE_COOLDOWN"):
                        command.extend(["--rx-reroute-cooldown", rx_reroute_cooldown])
                if os.environ.get("B03_STOP_AFTER_DECISIONS") == "1":
                    command.append("--stop-after-decisions")
                if path_submit_timeout := os.environ.get("B03_PATH_SUBMIT_TIMEOUT"):
                    command.extend(["--path-submit-timeout", path_submit_timeout])
                if os.environ.get("B03_PRIORITIZE_TOPOLOGY_EVENTS") == "1":
                    command.append("--prioritize-topology-events")
                if os.environ.get("B03_POLL_EVENTS_DURING_CONFIRMATION") == "1":
                    command.append("--poll-events-during-confirmation")
                if os.environ.get("B03_PARALLEL_SERVICE_DETAILS") == "1":
                    command.append("--parallel-service-details")
                    if detail_workers := os.environ.get("B03_DETAIL_WORKERS"):
                        command.extend(["--detail-workers", detail_workers])
                if os.environ.get("B03_CONGESTION_RELIEF") == "1":
                    command.append("--congestion-relief")
                    if defer_cooldown := os.environ.get("B03_DEFER_COOLDOWN"):
                        command.extend(["--defer-cooldown", defer_cooldown])
                process = subprocess.Popen(command)
                next_start = None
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
