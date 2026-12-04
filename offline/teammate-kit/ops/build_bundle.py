#!/usr/bin/env python3
"""Build the downloadable model and llama.cpp runtime bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import tempfile
import zipfile
from pathlib import Path


MODEL_NAME = "qwen2.5-0.5b-b03-sft-v2-q4_k_m.gguf"
MODEL_SHA256 = "b44b546ddcba039b36293e813c738e7c25812fc1241e844f6b538828ef25c9cc"
RUNTIME_KEYS = (
    "ubuntu-x64",
    "ubuntu-arm64",
    "macos-x64",
    "macos-arm64",
    "windows-x64",
    "windows-arm64",
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--model-license", type=Path, required=True)
    parser.add_argument("--runtimes", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source-commit", required=True)
    args = parser.parse_args()

    if not args.model.is_file():
        parser.error(f"Model file not found: {args.model}")
    if not args.model_license.is_file():
        parser.error(f"Model license file not found: {args.model_license}")
    if sha256(args.model) != MODEL_SHA256:
        parser.error("The supplied model does not match the registered SFT-v2 Q4_K_M weight.")
    for runtime in RUNTIME_KEYS:
        runtime_dir = args.runtimes / runtime
        server = "llama-server.exe" if runtime.startswith("windows-") else "llama-server"
        if not runtime_dir.is_dir() or not any(runtime_dir.rglob(server)):
            parser.error(f"Runtime is incomplete: {runtime}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="b03-offline-kit-") as temp_dir:
        bundle = Path(temp_dir) / "B03-Ops-Offline-Kit"
        model_dir = bundle / "model"
        model_dir.mkdir(parents=True)
        shutil.copy2(args.model, model_dir / MODEL_NAME)
        shutil.copy2(args.model_license, model_dir / "LICENSE-Apache-2.0.txt")
        shutil.copytree(args.runtimes, bundle / "runtimes")

        manifest = {
            "schemaVersion": 1,
            "kitVersion": "2026.12.04",
            "sourceCommit": args.source_commit,
            "model": {
                "file": MODEL_NAME,
                "name": "Qwen2.5-0.5B-B03-SFT-v2-Q4_K_M",
                "alias": "qwen2.5-0.5b-b03-sft-v2",
                "sha256": MODEL_SHA256,
                "sizeBytes": (model_dir / MODEL_NAME).stat().st_size,
                "license": "Apache-2.0",
            },
            "inferenceRuntime": {
                "project": "ggml-org/llama.cpp",
                "release": "b12977",
                "license": "MIT, with upstream platform license files kept beside the binaries",
            },
            "platforms": list(RUNTIME_KEYS),
        }
        (bundle / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (bundle / "README.txt").write_text(
            "B03 Ops offline model kit\n"
            "\n"
            "Model: Qwen2.5 0.5B B03 SFT-v2 Q4_K_M\n"
            f"Model SHA-256: {MODEL_SHA256}\n"
            "Model license: Apache-2.0 (included under model/).\n"
            "Runtime: llama.cpp b12977 CPU bundles for Windows, macOS and Linux.\n"
            "Extract this folder to offline/teammate-kit/ops/assets/.\n"
            "From the DXmatch repository root, run:\n"
            "  python offline/teammate-kit/ops/run_model.py\n",
            encoding="utf-8",
        )

        with zipfile.ZipFile(
            args.output,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=1,
            allowZip64=True,
        ) as archive:
            for path in sorted(bundle.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(bundle.parent))

    print(f"Created {args.output} ({args.output.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
