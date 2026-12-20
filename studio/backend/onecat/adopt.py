# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Adopt a user-owned systemd vLLM service by inspecting its live argv and environment."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

import httpx
import psutil

from . import db, engine, gpu, models, native_rt, runtimes
from .schemas import DEFAULT_MAX_NUM_SEQS, Profile


def adopt_service(unit: str) -> dict:
    if not re.fullmatch(r"(?:1cat-vllm|onecat-studio)-[a-zA-Z0-9_.@-]+\.service", unit):
        raise ValueError("Only 1Cat systemd user services can be adopted")
    result = subprocess.run(
        ["systemctl", "--user", "show", unit, "--property=MainPID", "--value"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    pid = int(result.stdout.strip() or 0)
    if not pid:
        raise ValueError("The service must be running before it can be adopted")
    process = psutil.Process(pid)
    if process.uids().real != os.getuid():
        raise ValueError("Service is not owned by the Studio user")
    argv = process.cmdline()
    if "serve" not in argv or not any("vllm" in value for value in argv):
        raise ValueError("The service's main process is not a supported vLLM server")
    current = engine.status()
    if current.get("state") == "ready" and current.get("pid") != pid:
        raise ValueError("Stop the currently managed instance before adopting another service")
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("model_path")
    options = {
        "--host": (str, "127.0.0.1"),
        "--port": (int, 8000),
        "--api-key": (str, None),
        "--served-model-name": (str, "onecat-model"),
        "--tensor-parallel-size": (int, 1),
        "--dtype": (str, "half"),
        "--quantization": (str, None),
        "--kv-cache-dtype": (str, "auto"),
        "--max-model-len": (int, 32768),
        "--max-num-batched-tokens": (int, 4096),
        "--max-num-seqs": (int, DEFAULT_MAX_NUM_SEQS),
        "--gpu-memory-utilization": (float, 0.8),
        "--attention-backend": (str, None),
        "--speculative-config": (str, None),
    }
    for flag, (type_, default) in options.items():
        parser.add_argument(flag, type=type_, default=default)
    parser.add_argument("--enforce-eager", action="store_true")
    parser.add_argument("--enable-prefix-caching", action="store_true", default=True)
    parser.add_argument(
        "--no-enable-prefix-caching", dest="enable_prefix_caching", action="store_false"
    )
    args, extra = parser.parse_known_args(argv[argv.index("serve") + 1 :])
    if args.host not in {"127.0.0.1", "0.0.0.0", "localhost"}:
        raise ValueError("Service does not expose a supported local endpoint")
    env = process.environ()
    allowed = {
        "PATH",
        "PYTHONPATH",
        "PYTHONNOUSERSITE",
        "CUDA_HOME",
        "CUDA_PATH",
        "CUDA_DEVICE_ORDER",
        "OMP_NUM_THREADS",
        "TORCHINDUCTOR_COMPILE_THREADS",
        "TRITON_CACHE_AUTOTUNING",
        "HF_HOME",
        "HF_DATASETS_CACHE",
        "LD_LIBRARY_PATH",
    }
    imported_env = {
        key: value
        for key, value in env.items()
        if (key in allowed or key.startswith("VLLM_")) and key not in {"VLLM_API_KEY", "HF_TOKEN"}
    }
    key = args.api_key or env.get("VLLM_API_KEY")
    with httpx.Client(timeout=10, trust_env=False) as client:
        response = client.get(
            f"http://127.0.0.1:{args.port}/v1/models",
            headers={"Authorization": f"Bearer {key}"} if key else {},
        )
        response.raise_for_status()
        reported = response.json().get("data", [])
        if not any(m["id"] == args.served_model_name for m in reported):
            raise ValueError("Live API model does not match the service command")
    devices = gpu.snapshot()["gpus"]
    visible = env.get("CUDA_VISIBLE_DEVICES", "").split(",")
    selected = []
    for item in visible:
        item = item.strip()
        if item.startswith("GPU-"):
            selected.append(item)
        elif item.isdigit():
            match = next((d for d in devices if d["index"] == int(item)), None)
            if match:
                selected.append(match["uuid"])
    if len(selected) != args.tensor_parallel_size:
        raise ValueError("Cannot determine the GPU UUID topology from this service")
    existing_runtime = next(
        (r for r in db.all_records("runtimes") if r.get("adopted_service") == unit), {}
    )
    runtime = runtimes.inspect_runtime(
        {
            "id": existing_runtime.get("id", "adopted-" + unit.removesuffix(".service")),
            "name": unit.removesuffix(".service"),
            "python_path": str(Path(argv[0]).absolute()),
            "working_directory": process.cwd(),
            "environment": imported_env,
            "adopted_service": unit,
        }
    )
    model = models.inspect_model(args.model_path)
    profile = Profile(
        name=model["name"],
        runtime_id=runtime["id"],
        source="adopted",
        model_path=args.model_path,
        served_model_name=args.served_model_name,
        gpu_uuids=selected,
        tensor_parallel_size=args.tensor_parallel_size,
        dtype=args.dtype,
        quantization=args.quantization,
        kv_cache_dtype=args.kv_cache_dtype,
        max_model_len=args.max_model_len,
        max_num_batched_tokens=args.max_num_batched_tokens,
        max_num_seqs=args.max_num_seqs,
        gpu_memory_utilization=args.gpu_memory_utilization,
        attention_backend=args.attention_backend,
        enforce_eager=args.enforce_eager,
        enable_prefix_caching=args.enable_prefix_caching,
        speculative_config=json.loads(args.speculative_config) if args.speculative_config else None,
        extra_args=extra,
    ).model_dump()
    profile["id"] = "adopted-" + unit.removesuffix(".service")
    db.put("profiles", profile["id"], profile)
    db.put(
        "engine",
        "active",
        {
            "state": "ready",
            "pid": pid,
            "process_created": process.create_time(),
            "port": args.port,
            "api_key": key,
            "profile_id": profile["id"],
            "profile": profile,
            "identity": engine.identity(profile),
            "runtime_id": runtime["id"],
            "started_at": process.create_time(),
            "last_request_at": time.time(),
            "systemd_unit": unit,
            "supervisor": "systemd_user",
            "adopted_service": True,
        },
    )
    if profile["speculative_config"] and not any(
        p.get("runtime_id") == runtime["id"] and p.get("served_model_name") == "onecat-target-only"
        for p in db.all_records("profiles")
    ):
        base = {
            **profile,
            "id": db.uid(),
            "name": profile["name"] + " · 基础推理",
            "served_model_name": "onecat-target-only",
            "speculative_config": None,
        }
        db.put("profiles", base["id"], base)
    return {"runtime_id": runtime["id"], "profile_id": profile["id"], "model_id": model["id"]}


def attach_from_env() -> dict | None:
    """Auto-bind to a running 1Cat-vLLM server when launched as its companion Studio.

    Triggered by ``ONECAT_STUDIO_ATTACH_PORT`` (set by ``vllm serve``'s
    ``CompanionStudioManager``). Pulls live model/hardware/acceleration metadata
    from ``/v1/models`` and ``/v1/1cat/status`` without reloading weights.
    """
    raw_port = os.environ.get("ONECAT_STUDIO_ATTACH_PORT", "").strip()
    if not raw_port:
        return None
    try:
        port = int(raw_port)
    except ValueError:
        return None
    if port <= 0:
        return None

    pid = int(os.environ.get("ONECAT_STUDIO_ATTACH_PID", "0") or 0)
    api_key = os.environ.get("ONECAT_STUDIO_ATTACH_API_KEY") or None
    env_model_name = os.environ.get("ONECAT_STUDIO_ATTACH_MODEL", "").strip()
    env_model_path = os.environ.get("ONECAT_STUDIO_ATTACH_MODEL_PATH", "").strip()
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    with httpx.Client(timeout=3, trust_env=False) as client:
        try:
            health = client.get(f"http://127.0.0.1:{port}/health", headers=headers)
            if not health.is_success:
                return None
            models_resp = client.get(f"http://127.0.0.1:{port}/v1/models", headers=headers)
            if not models_resp.is_success:
                return None
            reported = models_resp.json().get("data", [])
        except (httpx.HTTPError, ValueError, TypeError):
            return None

        served_name = env_model_name or (reported[0]["id"] if reported else "1cat-model")
        onecat_status = engine.read_onecat_status({"port": port, "api_key": api_key}, client)
        acceleration = engine.read_acceleration({"port": port, "api_key": api_key}, client)

    model_meta = (onecat_status or {}).get("model") or {}
    model_path = str(model_meta.get("model") or env_model_path or served_name)
    raw_gpu_uuids = list((onecat_status or {}).get("gpu_uuids") or [])
    tp = int(model_meta.get("tensor_parallel_size") or max(1, len(raw_gpu_uuids)))
    if len(raw_gpu_uuids) >= tp:
        gpu_uuids = raw_gpu_uuids[:tp]
    else:
        gpu_uuids = []
    spec_meta = model_meta.get("speculative")
    spec_cfg = dict(spec_meta) if isinstance(spec_meta, dict) else None

    process_created = time.time()
    if pid > 0:
        try:
            process_created = psutil.Process(pid).create_time()
        except psutil.Error:
            pid = 0

    display_name = Path(model_path).name or served_name
    if Path(model_path).is_dir() and native_rt.config_path(Path(model_path)).is_file():
        try:
            models.inspect_model(model_path)
        except Exception:
            pass

    runtime_id = "attached-vllm"
    attach_python = ""
    attach_cmdline: list[str] = []
    if pid > 0:
        try:
            attach_cmdline = psutil.Process(pid).cmdline()
            if attach_cmdline:
                attach_python = attach_cmdline[0]
        except psutil.Error:
            pass
    db.put(
        "runtimes",
        runtime_id,
        {
            "id": runtime_id,
            "name": "Attached 1Cat-vLLM",
            "source": "adopted",
            "python_path": attach_python,
            "environment": {},
            "capabilities": {
                "prompt_token_details": True,
                "studio_bridge": {
                    "schema_version": "1cat-studio-bridge/v1",
                    "zero_env_auto_profile": True,
                    "preflight_admission": True,
                    "status_endpoint": "/v1/1cat/status",
                },
            },
        },
    )

    raw_dtype = str(model_meta.get("dtype") or "half").replace("torch.", "").lower()
    mapped_dtype = (
        "half"
        if raw_dtype in {"float16", "fp16", "half"}
        else (raw_dtype if raw_dtype in {"bfloat16", "auto"} else "half")
    )
    profile_id = f"attached-vllm-{port}"
    profile = {
        "id": profile_id,
        "name": f"{display_name} (Attached)",
        "runtime_id": runtime_id,
        "source": "adopted",
        "model_path": model_path,
        "served_model_name": served_name,
        "gpu_uuids": gpu_uuids,
        "tensor_parallel_size": tp,
        "dtype": mapped_dtype,
        "quantization": model_meta.get("quantization"),
        "kv_cache_dtype": str(model_meta.get("kv_cache_dtype") or "auto"),
        "max_model_len": int(model_meta.get("max_model_len") or 32768),
        "max_num_batched_tokens": 4096,
        "max_num_seqs": DEFAULT_MAX_NUM_SEQS,
        "gpu_memory_utilization": 0.85,
        "attention_backend": "FLASH_ATTN_V100",
        "enforce_eager": False,
        "enable_prefix_caching": bool(model_meta.get("enable_prefix_caching", True)),
        "tool_calling": bool(
            model_meta.get("enable_auto_tool_choice", False)
            or "--enable-auto-tool-choice" in attach_cmdline
        ),
        "tool_parser": str(model_meta.get("tool_call_parser") or "qwen3_coder"),
        "speculative_config": spec_cfg,
        "auto_profile": True,
        "extra_args": (
            ["--reasoning-parser", str(model_meta["reasoning_parser"])]
            if model_meta.get("reasoning_parser")
            else []
        ),
    }
    db.put("profiles", profile_id, profile)
    active = {
        "state": "ready",
        "phase": "ready",
        "pid": pid or None,
        "process_created": process_created,
        "port": port,
        "api_key": api_key,
        "profile_id": profile_id,
        "profile": profile,
        "identity": engine.identity(profile),
        "runtime_id": runtime_id,
        "started_at": process_created,
        "ready_at": time.time(),
        "last_request_at": time.time(),
        "health_failures": 0,
        "attached_by_vllm": True,
        "acceleration": acceleration,
        "onecat_status": onecat_status,
    }
    db.put("engine", "active", active)
    return active


def reconcile():
    if os.environ.get("ONECAT_STUDIO_ATTACH_PORT"):
        current = engine.status()
        target_port = int(os.environ.get("ONECAT_STUDIO_ATTACH_PORT", "0") or 0)
        if current.get("state") != "ready" or current.get("port") != target_port:
            attach_from_env()
        return
    state = engine.status()
    if (
        state.get("adopted_service")
        and state.get("state") == "stopped"
        and not state.get("maintenance")
    ):
        try:
            adopt_service(state["systemd_unit"])
        except (ValueError, OSError, subprocess.SubprocessError, httpx.HTTPError, psutil.Error):
            # A boot-enabled original service may still be loading. Retry after
            # it publishes a healthy API, without starting a competing process.
            pass
