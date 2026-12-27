# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Adopt a user-owned systemd vLLM or 1Cat-vLLM V2 service by inspecting its live argv and environment."""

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

ADOPT_UNIT_RE = re.compile(r"(?:1cat-vllm|onecat-studio|onecat)-[a-zA-Z0-9_.@-]+\.service")


def _is_native_v2_cmdline(argv: list[str]) -> bool:
    if not argv or "serve" not in argv:
        return False
    serve_idx = argv.index("serve")
    head = argv[:serve_idx]
    if any("vllm" in value for value in head):
        return False
    if any(Path(value).name in {"onecat", "onecat-v2"} for value in head):
        return True
    try:
        return runtimes.is_native_v2_binary(Path(argv[0]))
    except OSError:
        return False


def _is_native_v2_status(onecat_status: dict | None) -> bool:
    if not isinstance(onecat_status, dict):
        return False
    if onecat_status.get("runtime") in {"1cat-vllm-v2", "1catrt", "native_v2"}:
        return True
    if onecat_status.get("runtime_kind") in {"native_v2", "1catrt"}:
        return True
    if onecat_status.get("engine_kind") in {"native_v2", "1catrt"}:
        return True
    if onecat_status.get("native_v2") is True:
        return True
    engine_name = str(onecat_status.get("engine") or "").strip().lower()
    if engine_name.startswith(("onecat", "1catrt")):
        return True
    engine_ver = str(onecat_status.get("engine_version") or "").strip()
    if engine_ver.startswith("2."):
        return True
    model_meta = onecat_status.get("model")
    if isinstance(model_meta, dict) and str(model_meta.get("backend") or "").strip().lower() in {"native_v2", "1catrt"}:
        return True
    return False


def _parse_v2_serve_args(serve_args: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--model", default=None)
    parser.add_argument("--pack-dir", type=str, default=None)
    parser.add_argument("--cache-dir", type=str, default=None)
    parser.add_argument("--embed-from", type=str, default=None)
    parser.add_argument("--mmproj", type=str, default=None)
    parser.add_argument("--host", type=str, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--api-key", type=str, default=None)
    parser.add_argument("--served-model-name", "--served-name", dest="served_model_name", type=str, default=None)
    parser.add_argument("--tp", "--tensor-parallel-size", dest="tensor_parallel_size", type=int, default=1)
    parser.add_argument("--pp", "--pipeline-parallel-size", dest="pipeline_parallel_size", type=int, default=1)
    parser.add_argument("--kv-codec", type=str, default="fp16")
    parser.add_argument("--max-context", type=int, default=None)
    parser.add_argument("--prefill-chunk", type=int, default=4096)
    parser.add_argument("--max-concurrency", type=int, default=DEFAULT_MAX_NUM_SEQS)
    parser.add_argument("--gpu-memory-util", type=float, default=0.8)
    parser.add_argument("--hicache-gb", type=float, default=None)
    parser.add_argument("--l3-nvme-gb", type=float, default=None)
    parser.add_argument("--default-greedy", action="store_true")
    parser.add_argument("--force-include-usage", action="store_true")
    parser.add_argument("--default-chat-template-kwargs", type=str, default=None)
    parser.add_argument("--default-max-tokens", type=int, default=None)
    parser.add_argument("--request-timeout-s", type=int, default=None)
    parser.add_argument("--max-queue-depth", type=int, default=None)
    parser.add_argument("--max-body-mb", type=int, default=None)
    parser.add_argument("--lora", action="append", default=[])
    parser.add_argument("--compact-prefill-lane", action="store_true")
    parser.add_argument("--prefill-lane", action="store_true")
    parser.add_argument("--no-prefill-lane", action="store_true")
    parser.add_argument("--qsa-index", type=str, default=None)
    parser.add_argument("--schedule-policy", type=str, default=None)
    parser.add_argument("--radix-eviction-policy", type=str, default=None)
    parser.add_argument("--hybrid-checkpoints-level", type=str, default=None)
    parser.add_argument("--prefix-state-vram-ratio", type=float, default=None)
    parser.add_argument("--allowed-local-media-path", type=str, default=None)
    parser.add_argument("--allow-private-media-urls", action="store_true")
    parser.add_argument("--dflash2-dir", type=str, default=None)
    parser.add_argument("--dspark-dir", type=str, default=None)
    parser.add_argument("--mtp-steps", type=int, default=None)
    parser.add_argument("--min-sm-clock", type=str, default=None)
    parser.add_argument("--no-cudagraph", action="store_true")
    parser.add_argument("--no-spec-dynamic", action="store_true")
    args, extra = parser.parse_known_args(serve_args)
    if not args.model and extra and not extra[0].startswith("-"):
        args.model = extra.pop(0)
    if not args.model:
        raise ValueError("Could not determine model path from onecat serve command")
    return args, extra


def adopt_service(unit: str) -> dict:
    if not ADOPT_UNIT_RE.fullmatch(unit):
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
    is_v2 = _is_native_v2_cmdline(argv)
    is_v1 = "serve" in argv and any("vllm" in value for value in argv)
    if not is_v1 and not is_v2:
        raise ValueError("The service's main process is not a supported vLLM or 1Cat V2 server")
    current = engine.status()
    if current.get("state") == "ready" and current.get("pid") != pid:
        raise ValueError("Stop the currently managed instance before adopting another service")

    serve_args = argv[argv.index("serve") + 1 :]
    if is_v2:
        args, extra = _parse_v2_serve_args(serve_args)
        model_path = args.model
        explicit_served_name = args.served_model_name
        spec_cfg: dict | None = None
        if args.dflash2_dir or args.dspark_dir or args.mtp_steps is not None:
            spec_cfg = {}
            if args.dspark_dir:
                spec_cfg["method"] = "dspark"
                spec_cfg["dspark_dir"] = args.dspark_dir
            elif args.dflash2_dir:
                spec_cfg["method"] = "dflash2"
                spec_cfg["dflash2_dir"] = args.dflash2_dir
            else:
                spec_cfg["method"] = "mtp"
            if args.mtp_steps is not None:
                spec_cfg["num_speculative_tokens"] = args.mtp_steps
            if args.no_spec_dynamic:
                spec_cfg["dynamic"] = False
    else:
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
        args, extra = parser.parse_known_args(serve_args)
        model_path = args.model_path
        explicit_served_name = args.served_model_name
        spec_cfg = json.loads(args.speculative_config) if args.speculative_config else None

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
        if (key in allowed or key.startswith(("VLLM_", "ONECAT_")))
        and key not in {"VLLM_API_KEY", "ONECAT_API_KEY", "HF_TOKEN"}
        and not key.startswith("ONECAT_STUDIO_")
    }
    key = args.api_key or env.get("ONECAT_API_KEY") or env.get("VLLM_API_KEY")
    with httpx.Client(timeout=10, trust_env=False) as client:
        response = client.get(
            f"http://127.0.0.1:{args.port}/v1/models",
            headers={"Authorization": f"Bearer {key}"} if key else {},
        )
        response.raise_for_status()
        reported = response.json().get("data", [])
        served_model_name = explicit_served_name or (
            reported[0]["id"] if reported else (Path(model_path).name or "onecat-model")
        )
        if explicit_served_name and not any(m["id"] == explicit_served_name for m in reported):
            raise ValueError("Live API model does not match the service command")
        onecat_status = engine.read_onecat_status({"port": args.port, "api_key": key}, client)
        acceleration = engine.read_acceleration({"port": args.port, "api_key": key}, client)

    devices = gpu.snapshot()["gpus"]
    visible_raw = env.get("CUDA_VISIBLE_DEVICES", "").strip()
    visible = visible_raw.split(",") if visible_raw else []
    selected = []
    for item in visible:
        item = item.strip()
        if item.startswith("GPU-"):
            selected.append(item)
        elif item.isdigit():
            match = next((d for d in devices if d["index"] == int(item)), None)
            if match:
                selected.append(match["uuid"])
    if len(selected) != args.tensor_parallel_size and isinstance(onecat_status, dict):
        status_gpus = [str(u) for u in (onecat_status.get("gpu_uuids") or []) if u]
        if len(status_gpus) >= args.tensor_parallel_size:
            selected = status_gpus[: args.tensor_parallel_size]
    if len(selected) != args.tensor_parallel_size and is_v2 and not visible_raw:
        if len(devices) >= args.tensor_parallel_size:
            selected = [d["uuid"] for d in devices[: args.tensor_parallel_size]]
    if len(selected) != args.tensor_parallel_size:
        raise ValueError("Cannot determine the GPU UUID topology from this service")

    existing_runtime = next(
        (r for r in db.all_records("runtimes") if r.get("adopted_service") == unit), {}
    )
    exec_path = str(Path(argv[0]).absolute())
    runtime_payload = {
        "id": existing_runtime.get("id", "adopted-" + unit.removesuffix(".service")),
        "name": unit.removesuffix(".service"),
        "python_path": exec_path,
        "working_directory": process.cwd(),
        "environment": imported_env,
        "adopted_service": unit,
    }
    if is_v2:
        runtime_payload["kind"] = "native_v2"
        runtime_payload["binary_path"] = exec_path
    runtime = runtimes.inspect_runtime(runtime_payload)
    model = models.inspect_model(model_path)
    status_model = (onecat_status or {}).get("model") or {}
    if is_v2:
        max_ctx = args.max_context or int(status_model.get("max_model_len") or 32768)
        default_tpl_kwargs = None
        if args.default_chat_template_kwargs:
            try:
                parsed_tpl = json.loads(args.default_chat_template_kwargs)
                if isinstance(parsed_tpl, dict):
                    default_tpl_kwargs = parsed_tpl
            except ValueError:
                pass
        media_paths = (
            [p.strip() for p in args.allowed_local_media_path.split(",") if p.strip()]
            if args.allowed_local_media_path
            else []
        )
        profile = Profile(
            name=model["name"],
            runtime_id=runtime["id"],
            source="adopted",
            model_path=model_path,
            served_model_name=served_model_name,
            gpu_uuids=selected,
            tensor_parallel_size=args.tensor_parallel_size,
            dtype="half",
            quantization=None,
            kv_cache_dtype=args.kv_codec,
            max_model_len=max_ctx,
            max_num_batched_tokens=args.prefill_chunk,
            max_num_seqs=args.max_concurrency,
            gpu_memory_utilization=args.gpu_memory_util,
            attention_backend=None,
            enforce_eager=args.no_cudagraph,
            enable_prefix_caching=True,
            pack_dir=args.pack_dir,
            embed_from=args.embed_from,
            mmproj_path=args.mmproj,
            hicache_gb=float(args.hicache_gb or 0.0),
            hicache_mode=(
                "auto"
                if args.hicache_gb is None
                else ("off" if float(args.hicache_gb) <= 0.0 else "manual")
            ),
            l3_nvme_gb=args.l3_nvme_gb if args.l3_nvme_gb and args.l3_nvme_gb > 0 else None,
            default_greedy=bool(args.default_greedy),
            force_include_usage=bool(args.force_include_usage),
            default_chat_template_kwargs=default_tpl_kwargs,
            default_max_tokens=args.default_max_tokens,
            request_timeout_s=args.request_timeout_s,
            max_queue_depth=args.max_queue_depth,
            max_body_mb=args.max_body_mb,
            lora_adapters=list(args.lora or []),
            compact_prefill_lane=bool(args.compact_prefill_lane),
            prefill_lane=bool(args.prefill_lane and not args.no_prefill_lane),
            qsa_index=(
                args.qsa_index
                if args.qsa_index in {"replicated-fp16", "sharded-fp16", "sharded-int8"}
                else None
            ),
            schedule_policy=args.schedule_policy if args.schedule_policy in {"lpm", "fcfs"} else None,
            radix_eviction_policy=args.radix_eviction_policy if args.radix_eviction_policy in {"state_cost", "lru"} else None,
            hybrid_checkpoints_level=args.hybrid_checkpoints_level if args.hybrid_checkpoints_level in {"minimal", "fork_endpoint", "chunked"} else None,
            prefix_state_vram_ratio=args.prefix_state_vram_ratio,
            allowed_local_media_path=media_paths,
            allow_private_media_urls=bool(args.allow_private_media_urls),
            speculative_config=spec_cfg,
            extra_args=extra,
        ).model_dump()
    else:
        profile = Profile(
            name=model["name"],
            runtime_id=runtime["id"],
            source="adopted",
            model_path=model_path,
            served_model_name=served_model_name,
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
            speculative_config=spec_cfg,
            extra_args=extra,
        ).model_dump()
    profile["id"] = "adopted-" + unit.removesuffix(".service")
    db.put("profiles", profile["id"], profile)
    active_record = {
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
    }
    if onecat_status is not None:
        active_record["onecat_status"] = onecat_status
    if acceleration is not None:
        active_record["acceleration"] = acceleration
    db.put("engine", "active", active_record)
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
    """Auto-bind to a running 1Cat-vLLM V1 or V2 server when launched as its companion Studio.

    Triggered by ``ONECAT_STUDIO_ATTACH_PORT`` (set by ``vllm serve`` or ``onecat serve``).
    Pulls live model/hardware/acceleration metadata from ``/v1/models`` and
    ``/v1/1cat/status`` without reloading weights.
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
    tp = int(model_meta.get("tensor_parallel_size") or model_meta.get("tp_size") or max(1, len(raw_gpu_uuids)))
    if len(raw_gpu_uuids) >= tp:
        gpu_uuids = raw_gpu_uuids[:tp]
    else:
        gpu_uuids = []
    spec_meta = model_meta.get("speculative")
    spec_cfg = dict(spec_meta) if isinstance(spec_meta, dict) else None

    process_created = time.time()
    attach_python = ""
    attach_cmdline: list[str] = []
    if pid > 0:
        try:
            proc = psutil.Process(pid)
            process_created = proc.create_time()
            attach_cmdline = proc.cmdline()
            if attach_cmdline:
                attach_python = attach_cmdline[0]
        except psutil.Error:
            pid = 0

    display_name = Path(model_path).name or served_name
    model_path_obj = Path(model_path)
    if (
        (
            model_path_obj.is_dir()
            and (
                native_rt.config_path(model_path_obj).is_file()
                or (model_path_obj / "manifest.json").is_file()
            )
        )
        or (model_path_obj.is_file() and model_path_obj.suffix.lower() == ".gguf")
    ):
        try:
            models.inspect_model(model_path)
        except Exception:
            pass

    is_v2 = (
        os.environ.get("ONECAT_STUDIO_ATTACH_RUNTIME_KIND", "").strip().lower() == "native_v2"
        or _is_native_v2_status(onecat_status)
        or _is_native_v2_cmdline(attach_cmdline)
    )

    if is_v2:
        runtime_id = "attached-onecat-v2"
        engine_version = str((onecat_status or {}).get("engine_version") or "2.3.0")
        lib_dir = None
        if attach_python:
            try:
                from .runtime_environment import find_native_v2_backend_libs

                cand_parent = Path(attach_python).expanduser().resolve().parent
                for cand in (cand_parent, cand_parent.parent / "lib"):
                    if find_native_v2_backend_libs(cand):
                        lib_dir = str(cand)
                        break
            except OSError:
                pass
        db.put(
            "runtimes",
            runtime_id,
            {
                "id": runtime_id,
                "name": "Attached 1Cat-vLLM V2",
                "kind": "native_v2",
                "source": "adopted",
                "binary_path": attach_python,
                "python_path": attach_python,
                **({"lib_dir": lib_dir} if lib_dir else {}),
                "validated": True,
                "environment": {},
                "capabilities": {
                    "runtime_kind": "native_v2",
                    "engine_version": engine_version,
                    "distribution_version": engine_version,
                    "vllm_version": f"onecat-v2-{engine_version}",
                    "prompt_token_details": True,
                    "ple_offload": True,
                    "studio_bridge": {
                        "schema_version": "1cat-studio-bridge/v1",
                        "native_v2": True,
                        "zero_env_auto_profile": True,
                        "preflight_admission": True,
                        "status_endpoint": "/v1/1cat/status",
                        "acceleration_endpoint": "/v1/sm70/acceleration",
                        "protocols": [
                            "openai_chat",
                            "openai_completions",
                            "openai_responses",
                            "anthropic_messages",
                            "embeddings",
                        ],
                    },
                },
            },
        )
    else:
        runtime_id = "attached-vllm"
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
    profile_id = f"attached-onecat-v2-{port}" if is_v2 else f"attached-vllm-{port}"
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
        "kv_cache_dtype": str(
            (model_meta.get("kv_codec") if is_v2 else None)
            or model_meta.get("kv_cache_dtype")
            or ("fp16" if is_v2 else "auto")
        ),
        "max_model_len": int(model_meta.get("max_model_len") or model_meta.get("max_context") or 32768),
        "max_num_batched_tokens": 4096,
        "max_num_seqs": int(model_meta.get("max_concurrency") or model_meta.get("max_num_seqs") or DEFAULT_MAX_NUM_SEQS),
        "gpu_memory_utilization": 0.85,
        "attention_backend": None if is_v2 else "FLASH_ATTN_V100",
        "enforce_eager": False,
        "enable_prefix_caching": bool(model_meta.get("enable_prefix_caching", True)),
        "tool_calling": bool(
            is_v2
            or model_meta.get("enable_auto_tool_choice", False)
            or "--enable-auto-tool-choice" in attach_cmdline
        ),
        "tool_parser": str(model_meta.get("tool_call_parser") or "qwen3_coder"),
        "speculative_config": spec_cfg,
        "auto_profile": True,
        "extra_args": (
            ["--reasoning-parser", str(model_meta["reasoning_parser"])]
            if (not is_v2 and model_meta.get("reasoning_parser"))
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
