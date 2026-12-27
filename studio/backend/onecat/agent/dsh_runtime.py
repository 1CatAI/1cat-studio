# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Pinned DeepSeek Harness (@deepseek-ai/dsh) runtime and per-task ACP configuration."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import time
from pathlib import Path

from .. import db
from ..config import state_root

VERSION = "0.3.0-rc.5"
PROTOCOL = "acp-v1-stdio"
SOURCE = "https://github.com/deepseek-ai/deepseek-harness"
TOKEN_IDLE_S = 3600
_tokens: dict[str, dict] = {}


def component_root() -> Path:
    return Path(__file__).resolve().parents[3] / "vendor/deepseek-harness" / VERSION


def _resolve_binaries() -> tuple[str | None, str | None, str | None]:
    """Return (node_bin, dsh_entry, detected_version) from bundled vendor or PATH."""
    root = component_root()
    bundled_node = root / "node/bin/node"
    bundled_dsh = root / "app/node_modules/@deepseek-ai/dsh/lib/bin.js"
    if bundled_node.is_file() and bundled_dsh.is_file():
        version = VERSION
        manifest = root / "onecat-component.json"
        if manifest.is_file():
            try:
                version = str(json.loads(manifest.read_text()).get("version") or VERSION)
            except (OSError, ValueError):
                pass
        return str(bundled_node), str(bundled_dsh), version
    system_dsh = shutil.which("dsh")
    if system_dsh:
        return None, system_dsh, VERSION
    return None, None, None


def info() -> dict:
    node_bin, dsh_entry, version = _resolve_binaries()
    installed = bool(dsh_entry)
    error = None if installed else "DeepSeek Harness 运行时未安装，请更新完整 Studio 安装包 / DeepSeek Harness runtime is missing"
    return {
        "engine": "dsh",
        "name": "DeepSeek Harness",
        "version": version or VERSION,
        "runtime_version": version or VERSION,
        "protocol": PROTOCOL,
        "installed": installed,
        "ready": installed,
        "sandbox_ready": True,
        "sandbox_error": None,
        "error": error,
        "binary": dsh_entry,
        "node": node_bin,
        "source": SOURCE,
        "network": "full",
        "collaboration_modes": ["single", "auto"],
        "capabilities": {
            "rpc": True,
            "acp": True,
            "resume": True,
            "subagents": True,
            "progress": True,
            "batch": True,
            "native_concurrency": True,
            "full_access": True,
        },
    }


def issue_model_token(
    task_id: str,
    project_id: str,
    swarm_id: str | None = None,
    *,
    engine_identity=None,
) -> str:
    now = time.time()
    for key in list(_tokens):
        if _tokens[key]["expires_at"] <= now:
            _tokens.pop(key, None)
    token = secrets.token_urlsafe(32)
    _tokens[hashlib.sha256(token.encode()).hexdigest()] = {
        "task_id": task_id,
        "project_id": project_id,
        "swarm_id": swarm_id,
        "engine": "dsh",
        "engine_identity": engine_identity,
        "expires_at": now + TOKEN_IDLE_S,
    }
    return token


def model_context(token: str | None) -> dict | None:
    if not token:
        return None
    key = hashlib.sha256(token.encode()).hexdigest()
    context = _tokens.get(key)
    if not context:
        return None
    now = time.time()
    if context["expires_at"] <= now:
        _tokens.pop(key, None)
        return None
    context["expires_at"] = now + TOKEN_IDLE_S
    return dict(context)


def revoke_model_token(token: str | None) -> None:
    if token:
        _tokens.pop(hashlib.sha256(token.encode()).hexdigest(), None)


def _studio_internal_base_url() -> str:
    listener = db.settings()
    host = os.environ.get("ONECAT_STUDIO_LISTEN_HOST", listener["host"])
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = os.environ.get("ONECAT_STUDIO_LISTEN_PORT", str(listener["port"]))
    return f"http://{host}:{port}/internal/agent/v1"


def prepare(project: dict, task: dict) -> tuple[list[str], dict[str, str], str, Path]:
    """Prepare command, env, scoped token, and workspace cwd for DeepSeek Harness ACP."""
    node_bin, dsh_entry, _ = _resolve_binaries()
    if not dsh_entry:
        raise ValueError("DeepSeek Harness 运行时未安装 / DeepSeek Harness runtime unavailable")

    custom_path = project.get("path")
    workspace = (
        Path(custom_path).expanduser().resolve()
        if isinstance(custom_path, str) and custom_path.strip()
        else state_root() / "agent/projects" / project["id"] / "workspace"
    )
    workspace.mkdir(parents=True, exist_ok=True)
    task_root = state_root() / "agent/tasks" / task["id"] / "dsh"
    dsh_home = task_root / "home"
    dsh_home.mkdir(parents=True, exist_ok=True, mode=0o700)

    token = issue_model_token(
        task["id"],
        project["id"],
        task.get("swarm_id"),
        engine_identity=task.get("engine_identity"),
    )
    try:
        model_id = str(task["model"])
        from .. import engine

        inst = (
            engine.find_instance(
                instance_id=task.get("engine_instance"),
                model=task.get("model"),
            )
            or engine.private_state()
        )
        raw_ctx = task.get("context_window")
        if not raw_ctx:
            raw_ctx = (
                ((inst.get("onecat_status") or {}).get("model") or {}).get("max_model_len")
                or (inst.get("profile") or {}).get("max_model_len")
            )
        context_window = int(raw_ctx or 32768)
        vision_enabled = bool((inst.get("profile") or {}).get("vision_enabled"))
        base_url = _studio_internal_base_url()

        # JSON is valid YAML 1.2 and safely escapes arbitrary model identifiers/URLs.
        patch_payload = [
            {
                "id": "llm-pi-ai",
                "config": {
                    "providers": {
                        "onecat-local": {
                            "displayName": "1Cat Studio Local",
                            "apiKeyEnv": "ONECAT_LOCAL_API_KEY",
                            "api": "openai-completions",
                            "baseURL": base_url,
                            "compat": {
                                "supportsDeveloperRole": False,
                                "maxTokensField": "max_tokens",
                            },
                            "models": [
                                {
                                    "id": model_id,
                                    "name": model_id,
                                    "input": ["text", "image"] if vision_enabled else ["text"],
                                    "contextWindow": context_window,
                                    "maxTokens": context_window,
                                }
                            ],
                        }
                    }
                },
            },
            {
                "id": "agent-default-model",
                "config": {
                    "provider": "onecat-local",
                    "model": model_id,
                },
            },
            {
                "id": "acp",
                "config": {
                    "provider": "onecat-local",
                    "model": model_id,
                },
            },
            {
                "id": "session-telemetry-otel",
                "disabled": True,
            },
        ]
        patch_path = task_root / "studio-patch.yml"
        patch_path.write_text(json.dumps(patch_payload, ensure_ascii=False, indent=2) + "\n")
        patch_path.chmod(0o600)

        readonly = (
            task.get("execution_permission") == "read-only"
            or task.get("permission") == "read-only"
            or task.get("mode") == "plan"
        )
        if readonly:
            perm_mode = "read-only"
        elif task.get("execution_permission") == "workspace-write":
            perm_mode = "workspace-write"
        else:
            perm_mode = "danger-full-access"

        cmd = (
            [node_bin, dsh_entry, "--profile", "acp", "--patch", str(patch_path)]
            if node_bin
            else [dsh_entry, "--profile", "acp", "--patch", str(patch_path)]
        )
        path_parts = []
        if node_bin:
            path_parts.append(str(Path(node_bin).parent))
        path_parts.append(os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"))
        env = {
            **os.environ,
            "PATH": ":".join(p for p in path_parts if p),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "DSH_HOME": str(dsh_home),
            "DSH_PERMISSION_MODE": perm_mode,
            "DSH_TELEMETRY_DISABLED": "1",
            "ONECAT_LOCAL_API_KEY": token,
            "NO_COLOR": "1",
        }
        return cmd, env, token, workspace
    except BaseException:
        revoke_model_token(token)
        raise
