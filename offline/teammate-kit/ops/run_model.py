#!/usr/bin/env python3
"""Start the bundled Qwen2.5 0.5B B03 SFT-v2 model on the local machine."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import subprocess
import sys
from pathlib import Path


EXPECTED_MODEL_SHA256 = "b44b546ddcba039b36293e813c738e7c25812fc1241e844f6b538828ef25c9cc"
MODEL_NAME = "qwen2.5-0.5b-b03-sft-v2-q4_k_m.gguf"
MODEL_ALIAS = "qwen2.5-0.5b-b03-sft-v2"
DEFAULT_BUNDLE = Path(__file__).resolve().parent / "assets" / "B03-Ops-Offline-Kit"


def runtime_key() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    is_arm = machine in {"arm64", "aarch64"}

    if system == "windows":
        return "windows-arm64" if is_arm else "windows-x64"
    if system == "darwin":
        return "macos-arm64" if is_arm else "macos-x64"
    if system == "linux":
        return "ubuntu-arm64" if is_arm else "ubuntu-x64"
    raise RuntimeError(f"Unsupported operating system: {platform.system()} {machine}")


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as model_file:
        for chunk in iter(lambda: model_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_server(runtime_dir: Path) -> Path:
    executable = "llama-server.exe" if os.name == "nt" else "llama-server"
    matches = sorted(runtime_dir.rglob(executable))
    if not matches:
        raise FileNotFoundError(f"No {executable} found below {runtime_dir}")
    return matches[0]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle-root", type=Path, default=DEFAULT_BUNDLE)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--threads", type=int, default=min(8, os.cpu_count() or 4))
    parser.add_argument("--ctx-size", type=int, default=8192)
    args = parser.parse_args()

    model_path = args.bundle_root / "model" / MODEL_NAME
    runtime_dir = args.bundle_root / "runtimes" / runtime_key()
    if not model_path.is_file():
        parser.error(f"Model is missing. Extract the release bundle to {args.bundle_root}")
    if not runtime_dir.is_dir():
        parser.error(f"Bundled runtime is missing for {runtime_key()}: {runtime_dir}")

    actual_hash = file_sha256(model_path)
    if actual_hash != EXPECTED_MODEL_SHA256:
        parser.error(f"Model SHA-256 mismatch: expected {EXPECTED_MODEL_SHA256}, got {actual_hash}")

    server = find_server(runtime_dir)
    if os.name != "nt":
        server.chmod(server.stat().st_mode | 0o111)
    library_path = str(server.parent)
    env = os.environ.copy()
    if sys.platform == "darwin":
        env["DYLD_LIBRARY_PATH"] = library_path + os.pathsep + env.get("DYLD_LIBRARY_PATH", "")
    elif os.name != "nt":
        env["LD_LIBRARY_PATH"] = library_path + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    else:
        env["PATH"] = library_path + os.pathsep + env.get("PATH", "")

    command = [
        str(server),
        "--model", str(model_path),
        "--alias", MODEL_ALIAS,
        "--host", args.host,
        "--port", str(args.port),
        "--ctx-size", str(args.ctx_size),
        "--threads", str(args.threads),
        "--jinja",
        "--parallel", "1",
        "--no-webui",
        "--n-gpu-layers", "0",
    ]
    print(f"Model SHA-256 verified {actual_hash}", flush=True)
    print(f"Local API http://{args.host}:{args.port}/v1", flush=True)
    print(f"Model alias {MODEL_ALIAS}", flush=True)
    try:
        return subprocess.call(command, cwd=server.parent, env=env)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
