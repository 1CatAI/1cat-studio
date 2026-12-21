# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Model choices and request controls grounded in installed weights and recipes."""

from __future__ import annotations

import ast
import json
import re
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException

from . import db, native_rt


@lru_cache(maxsize=64)
def _template_support(files: tuple) -> tuple[bool, tuple[str, ...], bool, str, bool, str | None]:
    supported = False
    efforts = ()
    preserve = False
    mode = "enable_thinking"
    required = False
    declared_default = None
    for filename, _, _ in files:
        path = Path(filename)
        try:
            if path.stat().st_size > 10 * 1024 * 1024:
                continue
            text = path.read_text()
            if path.suffix == ".json":
                template = json.loads(text).get("chat_template", "")
                text = template if isinstance(template, str) else json.dumps(template)
            if "enable_thinking" in text:
                supported = True
                mode = "enable_thinking"
            if "preserve_thinking" in text:
                preserve = True
            # Only advertise levels explicitly accepted by the deployed template.
            accepted = re.search(r"\b(?:resolved_)?reasoning_effort\s+not\s+in\s+(\([^)]*\))", text)
            if accepted:
                values = ast.literal_eval(accepted[1])
                if isinstance(values, (tuple, list)):
                    efforts = tuple(v for v in ("low", "medium", "high", "xhigh", "max") if v in values)
            # Support Python chat encoders such as Qwen4 (encoding_qwen4.py).
            if not efforts:
                py_efforts = re.search(r"\bSUPPORTED_REASONING_EFFORTS\s*=\s*(\([^)]*\))", text)
                if py_efforts:
                    values = ast.literal_eval(py_efforts[1])
                    if isinstance(values, (tuple, list)):
                        efforts = tuple(v for v in ("low", "medium", "high", "xhigh", "max") if v in values)
            # Muse declares reasoning_effort_map without an off level. Inkling includes "none".
            if not efforts:
                effort_map = re.search(r"\b(?:reasoning_)?effort_map\s*=\s*(\{[^}]*\})", text)
                if effort_map:
                    mapping = ast.literal_eval(effort_map[1])
                    if isinstance(mapping, dict):
                        efforts = tuple(v for v in ("low", "medium", "high", "xhigh", "max") if v in mapping)
                        if efforts and not supported:
                            supported = True
                            mode = "reasoning_effort"
                            required = "none" not in mapping
                            default = re.search(
                                r"""\breasoning_effort\s*\|\s*default\(\s*['"](\w+)['"]""", text
                            )
                            if default and default[1] in efforts:
                                declared_default = default[1]
        except (OSError, ValueError, SyntaxError):
            continue
    return supported, efforts, preserve, mode, required and mode == "reasoning_effort", declared_default


def thinking_support(profile: dict) -> dict:
    path = profile.get("model_path")
    files = []
    if path:
        for name in (
            "chat_template.jinja",
            "tokenizer-compat/chat_template.jinja",
            "encoding_qwen4.py",
            "tokenizer_config.json",
        ):
            file = Path(path).expanduser() / name
            try:
                stat = file.stat()
                files.append((str(file), stat.st_mtime_ns, stat.st_size))
            except OSError:
                pass
    supported, efforts, preserve, mode, required, declared_default = _template_support(tuple(files))
    if not supported and path:
        folder = Path(path).expanduser()
        if (folder / "tekken.json").is_file() and (folder / "params.json").is_file():
            try:
                cfg = native_rt.read_config(folder / "params.json")
                if cfg.get("model_type") == "mistral5":
                    # Mistral 5 Tekken v15 exposes reasoning_effort in {"none", "low", "high", "max"}.
                    supported = True
                    efforts = ("low", "high", "max")
                    preserve = False
                    mode = "reasoning_effort"
                    required = False
                    declared_default = "high"
            except (OSError, ValueError):
                pass
    default_effort = declared_default or (
        "high"
        if "high" in efforts and (mode == "reasoning_effort" or "medium" not in efforts)
        else "xhigh"
        if "xhigh" in efforts
        else (efforts[-1] if efforts else None)
    )
    return {
        "supported": supported,
        "required": required,
        "mode": mode if supported else None,
        "efforts": list(efforts) if supported else [],
        "default_effort": default_effort,
        "preserve_thinking": supported and preserve,
        "reason": None
        if supported
        else "当前模型模板未声明思考开关 / This model template does not expose a thinking switch",
    }


@lru_cache(maxsize=64)
def _raw_think_tokens_for_file(filename: str, mtime_ns: int, size: int) -> bool:
    try:
        data = json.loads(Path(filename).read_text())
    except (OSError, ValueError):
        return False
    decoder = data.get("added_tokens_decoder")
    if not isinstance(decoder, dict):
        return False
    for meta in decoder.values():
        if isinstance(meta, dict) and meta.get("content") == "</think>":
            return bool(meta.get("special"))
    return False


def needs_raw_think_tokens(profile: dict) -> bool:
    """True when </think> is marked special in tokenizer_config (e.g. Qwen4).

    vLLM's default skip_special_tokens=True strips </think> before the
    reasoning parser sees it, dropping tokens in the speculative chunk that
    contains </think>. Passing skip_special_tokens=False and
    spaces_between_special_tokens=False preserves exact reasoning/content split.
    """
    path = profile.get("model_path")
    if not path:
        return False
    file = Path(path).expanduser() / "tokenizer_config.json"
    try:
        stat = file.stat()
    except OSError:
        return False
    return _raw_think_tokens_for_file(str(file), stat.st_mtime_ns, stat.st_size)


# Official Qwen3.x / Qwen4 model-card sampling presets:
# - Thinking mode:     temperature=1.0, top_p=0.95, top_k=20, min_p=0.0, presence_penalty=0.0, repetition_penalty=1.0
# - Non-thinking mode: temperature=0.7, top_p=0.80, top_k=20, min_p=0.0, presence_penalty=1.5, repetition_penalty=1.0
QWEN3_SAMPLING = {
    True: {"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0, "presence_penalty": 0.0, "repetition_penalty": 1.0},
    False: {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0.0, "presence_penalty": 1.5, "repetition_penalty": 1.0},
}

_QWEN_SAMPLING_MODEL_TYPES = {
    "qwen4_moe",
    "qwen4_moe_text",
    "qwen4_exp",
    "qwen4_exp_text",
    "qwen3_5",
    "qwen3_5_text",
    "qwen3_5_moe",
    "qwen3_5_moe_text",
    "qwen3",
    "qwen3_moe",
    "qwen3_next",
}


def recommended_sampling(profile: dict) -> dict | None:
    """The model card's sampling per thinking mode, or None when it is unknown."""
    from .catalog import entry

    sampling = (entry(profile.get("catalog_id")) or {}).get("sampling")
    if sampling:
        return {"thinking": dict(sampling), "instruct": dict(sampling)}
    args = [str(a) for a in profile.get("extra_args") or []]
    parser = next((v.split("=", 1)[1] for v in args if v.startswith("--reasoning-parser=")), None)
    if parser is None and "--reasoning-parser" in args[:-1]:
        parser = args[args.index("--reasoning-parser") + 1]
    if parser and parser.startswith("qwen3"):
        return {"thinking": dict(QWEN3_SAMPLING[True]), "instruct": dict(QWEN3_SAMPLING[False])}
    if profile.get("model_path"):
        cfg_file = Path(profile["model_path"]).expanduser() / "config.json"
        try:
            cfg = json.loads(cfg_file.read_text())
            text = cfg.get("text_config") if isinstance(cfg.get("text_config"), dict) else cfg
            model_type = str(text.get("model_type") or cfg.get("model_type") or "").lower()
            if model_type in _QWEN_SAMPLING_MODEL_TYPES:
                return {"thinking": dict(QWEN3_SAMPLING[True]), "instruct": dict(QWEN3_SAMPLING[False])}
        except (OSError, ValueError, AttributeError):
            pass
    return None


def sampling_for_request(profile: dict, chat_template_kwargs: dict | None = None) -> dict:
    """Return official model-card sampling parameters for the active thinking mode."""
    rec = recommended_sampling(profile)
    if not rec:
        return {}
    kwargs = chat_template_kwargs if isinstance(chat_template_kwargs, dict) else {}
    thinking = True
    if "enable_thinking" in kwargs and kwargs["enable_thinking"] is not None:
        thinking = bool(kwargs["enable_thinking"])
    elif str(kwargs.get("reasoning_effort") or "").lower() == "none":
        thinking = False
    return dict(rec["thinking"] if thinking else rec["instruct"])


def thinking_kwargs(profile: dict, thinking: bool | None, effort: str | None = None) -> dict:
    if thinking is None:
        return {}
    support = thinking_support(profile)
    if not support["supported"]:
        if thinking:
            raise HTTPException(
                409,
                "当前模型不支持切换思考，请选择支持此功能的模型 / Select a model with a thinking switch",
            )
        return {}
    if support.get("mode") == "reasoning_effort":
        if not thinking:
            # Older Studio clients send false for models whose controls were disabled.
            return {"reasoning_effort": support["efforts"][0] if support["required"] else "none"}
        chosen = effort if effort is not None else support.get("default_effort")
        if chosen is not None:
            if chosen not in support["efforts"]:
                raise HTTPException(
                    409, "当前模型不支持此思考强度 / This model does not support this thinking level"
                )
            return {"reasoning_effort": chosen}
        return {}
    result = {"enable_thinking": thinking}
    if thinking and support["preserve_thinking"]:
        # Past turns arrive without their reasoning (chat drops it; agents keep
        # it only for the current tool-call loop). Templates that would render
        # past reasoning (Qwen3.8) then show those answers alone instead of an
        # empty <think> block. Not sent with thinking off: the template renders
        # past answers exactly like the generation prompt that produced them,
        # which keeps them reusable from the prefix cache.
        result["preserve_thinking"] = False
    if thinking and effort is not None:
        if effort not in support["efforts"]:
            raise HTTPException(
                409, "当前模型不支持此思考强度 / This model does not support this thinking level"
            )
        result["reasoning_effort"] = effort
    return result


_DISABLE_REASONING_EFFORTS = frozenset({"none", "off", "disabled", "false"})
_REASONING_EFFORT_FALLBACKS: dict[str, tuple[str, ...]] = {
    "minimal": ("low", "medium", "high", "xhigh"),
    "low": ("low", "medium", "high", "xhigh"),
    "medium": ("medium", "high", "low", "xhigh"),
    "high": ("high", "medium", "xhigh", "low"),
    "xhigh": ("xhigh", "high", "medium", "low"),
    "max": ("xhigh", "high", "medium", "low"),
}


def normalize_api_reasoning_effort(profile: dict, body: dict) -> None:
    """Translate external OpenAI ``reasoning_effort`` values for vLLM and the active template.

    External OpenAI-compatible clients (e.g. ZCode, VS Code extensions, Codex) may send
    ``"off"``, ``"none"``, ``"disabled"``, ``"minimal"``, ``"medium"``, or ``"max"``:
    - vLLM's Pydantic request validator rejects ``"off"`` and ``"disabled"`` (422).
    - ``enable_thinking`` templates with a constrained effort set (e.g. Qwen4's
      ``('xhigh', 'high', 'low', 'off')``) reject ``"none"``, ``"minimal"``,
      ``"medium"``, and ``"max"`` (400).
    """
    raw = body.get("reasoning_effort")
    if not isinstance(raw, str):
        return
    value = raw.strip().lower()
    if not value:
        return
    support = thinking_support(profile)
    mode = support.get("mode")
    efforts = support.get("efforts") or []

    if value in _DISABLE_REASONING_EFFORTS:
        if support["supported"] and mode == "enable_thinking":
            body.pop("reasoning_effort", None)
            ctk = dict(body.get("chat_template_kwargs") or {})
            ctk.setdefault("enable_thinking", False)
            if isinstance(ctk.get("reasoning_effort"), str) and (
                ctk["reasoning_effort"].strip().lower() in _DISABLE_REASONING_EFFORTS
            ):
                ctk.pop("reasoning_effort", None)
            body["chat_template_kwargs"] = ctk
        elif value != "none":
            body["reasoning_effort"] = "none"
        return

    if not support["supported"] or not efforts:
        return
    if value in efforts:
        body["reasoning_effort"] = value
        return
    for candidate in _REASONING_EFFORT_FALLBACKS.get(value, ()):
        if candidate in efforts:
            body["reasoning_effort"] = candidate
            return


def identity(model: dict) -> dict:
    return {
        "name": model.get("name") or model.get("served_model_name") or "—",
        "repo_id": model.get("repo_id") or model.get("catalog_id"),
        "source": model.get("source"),
    }


def profile_identity(profile: dict) -> dict | None:
    if not profile.get("model_path"):
        return None
    path = Path(profile["model_path"]).expanduser().resolve()
    model = next(
        (m for m in db.all_records("models") if Path(m["path"]).expanduser().resolve() == path),
        None,
    )
    return identity(model or profile)


def choices(agent: bool = False) -> dict:
    from . import engine
    from .catalog import launch_defaults

    state = db.get("engine", "active", {})
    ready_list = engine.ready_instances()
    if not ready_list and state.get("state") == "ready":
        ready_list = [state]
    active_profile_ids = {i.get("profile_id") for i in ready_list if i.get("profile_id")}
    profiles = db.all_records("profiles")
    items = []
    for model in db.all_records("models"):
        if model.get("state") != "downloaded" or model.get("role") == "draft":
            continue
        path = Path(model["path"]).expanduser().resolve()
        matching = [
            p
            for p in profiles
            if p.get("model_path")
            and Path(p["model_path"]).expanduser().resolve() == path
            and (not agent or p.get("tool_calling"))
        ]
        matching.sort(
            key=lambda p: (
                p["id"] != model.get("default_profile_id"),
                p["id"] not in active_profile_ids,
                p["id"] != state.get("profile_id"),
                p.get("source") != "catalog-default",
                p["name"],
            )
        )
        running_match = next(
            (
                inst
                for inst in ready_list
                if (inst.get("profile") or {}).get("model_path")
                and Path(inst["profile"]["model_path"]).expanduser().resolve() == path
                and (not agent or (inst.get("profile") or {}).get("tool_calling"))
            ),
            None,
        )
        reason = None
        can_default = False
        if not path.is_dir() or not native_rt.config_path(path).is_file():
            reason = "模型文件已移动或不完整 / Model files are missing or incomplete"
            matching = []
        elif not matching:
            if model.get("catalog_id"):
                try:
                    defaults = launch_defaults(model["catalog_id"], model["id"])
                    can_default = defaults["can_create"] and (
                        not agent or bool((defaults["profile"] or {}).get("tool_calling"))
                    )
                    if not can_default:
                        reason = " · ".join(defaults["reasons"]) or (
                            "缺少工具调用配置 / A tool-calling recipe is required"
                            if agent
                            else "默认配置暂不可用 / Default recipe unavailable"
                        )
                except ValueError as error:
                    reason = str(error)
            else:
                from . import gpu

                has_zero_env = any(
                    r.get("validated")
                    and ((r.get("capabilities") or {}).get("studio_bridge") or {}).get(
                        "zero_env_auto_profile"
                    )
                    for r in db.all_records("runtimes")
                )
                native_model = model.get("model_type") in native_rt.MODEL_TYPES
                if native_model:
                    can_default = any(
                        r.get("validated") and native_rt.is_native(r) for r in db.all_records("runtimes")
                    ) and bool(gpu.snapshot().get("gpus"))
                    if not can_default:
                        reason = "需要 1CatRT 和可用显卡 / Requires 1CatRT and available GPUs"
                elif not agent and has_zero_env and gpu.snapshot().get("gpus"):
                    can_default = True
                else:
                    reason = "缺少适配此模型的启动配置 / No compatible launch recipe for this model"
        items.append(
            {
                "id": model["id"],
                **identity(model),
                "default_profile_id": model.get("default_profile_id"),
                "bytes": model.get("bytes"),
                "active": bool(running_match),
                "running_instance_id": engine.instance_id_of(running_match) if running_match else None,
                "running_profile_id": running_match.get("profile_id") if running_match else None,
                "running_served_model_name": (
                    (running_match.get("profile") or {}).get("served_model_name")
                    if running_match
                    else None
                ),
                "profiles": [{"id": p["id"], "name": p["name"]} for p in matching],
                "can_load": bool(matching or can_default),
                "reason": reason,
                "thinking": thinking_support({"model_path": str(path)}),
            }
        )
    return {"items": items, "thinking": thinking_support(state.get("profile") or {})}


def resolve_profile(model_id: str, profile_id: str | None = None, agent: bool = False) -> dict:
    """Never accept an unrelated profile or silently load companion draft weights."""
    from .catalog import create_default_profile
    from .engine import validate_profile

    choice = next((m for m in choices(agent)["items"] if m["id"] == model_id), None)
    if not choice:
        raise HTTPException(404, "已下载模型不存在 / Downloaded model not found")
    if not choice["can_load"]:
        raise HTTPException(409, choice["reason"])
    if profile_id and not any(p["id"] == profile_id for p in choice["profiles"]):
        raise HTTPException(
            409,
            "预设与模型或所需能力不匹配 / Profile does not match the model or required capabilities",
        )
    profile = (
        db.get("profiles", profile_id or choice["profiles"][0]["id"])
        if choice["profiles"]
        else create_default_profile(model_id)
    )
    if agent and not profile.get("tool_calling"):
        raise HTTPException(409, "Agent 需要工具调用 / Agent requires tool calling")
    # Runtimes are replaceable; a preset follows the validated runtime that is installed.
    from . import activation

    activation.ensure_runtime(profile)
    # All launch checks precede the job that would stop the current service.
    validate_profile(profile)
    return profile
