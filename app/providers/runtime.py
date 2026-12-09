"""The production stage-to-profile seam shared by chapters and style learning."""
from __future__ import annotations
from typing import Any
from ..errors import AppError
from .request_resolver import ROLE_FOR_STAGE

DEEPSEEK_OUTPUT = {"memory_verify": 8192, "plot_verify": 8192, "impact_verify": 8192}


def config_for_stage(db: Any, stage: str) -> dict[str, Any]:
    base = dict(db.get_config("generation", {}) or {})
    role = ROLE_FOR_STAGE.get(stage, "writer")
    profiles, routes = base.get("profiles"), base.get("roles")
    if profiles and routes:
        choices = routes.get(role) or []
        if isinstance(choices, str):
            choices = [choices]
        profile_id = str(choices[0]) if choices else ""
        if not profile_id or not isinstance(profiles.get(profile_id), dict):
            raise AppError("MODEL_ROLE_UNAVAILABLE", stage=stage, message=f"{role} 没有可用模型配置。")
        selected = dict(profiles[profile_id])
        # A named profile is complete; it must not inherit another profile's Key,
        # model or endpoint from the global configuration.
        cfg = {k: v for k, v in base.items() if k not in (
            "profiles", "roles", "api_key", "secret_ref", "endpoint", "model", "adapter")}
        cfg.update(selected)
    else:
        cfg = dict(base)
        profile_id = "default:" + role
    role_options = (base.get("role_thinking") or {}).get(role) or {}
    if role_options:
        cfg.update(role_options)
    stage_map=cfg.get("stage_thinking") or {}
    if not isinstance(stage_map,dict):
        raise AppError("VALIDATION_ERROR",stage=stage,message="阶段思考设置必须为对象。")
    stage_options=stage_map.get(stage) or {}
    if (not isinstance(stage_options,dict) or set(stage_options)-{"thinking","reasoning_effort"}):
        raise AppError("VALIDATION_ERROR",stage=stage,message="阶段思考设置仅接受 thinking/reasoning_effort，不允许改变模型或凭据。")
    cfg.update(stage_options)
    cfg["role"] = role
    cfg["profile_id"] = profile_id
    if cfg.get("thinking_protocol") == "deepseek":
        cfg["supports_thinking"] = True
        cfg.setdefault("thinking", "enabled")
        cfg.setdefault("reasoning_effort", "high")
        cfg.setdefault("secret_ref", "env:DEEPSEEK_API_KEY")
        cfg.setdefault("supports_seed", False)
        desired = int((cfg.get("stage_output_tokens") or {}).get(stage)
                      or DEEPSEEK_OUTPUT.get(stage, 12288))
        cfg["max_output_tokens"] = min(desired, int(cfg.get("max_output_tokens") or 12288))
    else:
        output = (cfg.get("stage_output_tokens") or {}).get(stage)
        if output:
            cfg["max_output_tokens"] = min(int(output), int(cfg.get("max_output_tokens") or output))
    return cfg


def provider_for_stage(db: Any, stage: str) -> Any:
    from .base import EgressGate
    from .mock import MockProvider
    from .ollama import OllamaProvider
    from .openai_compat import OpenAICompatProvider
    cfg = config_for_stage(db, stage)
    gate = EgressGate(db)
    adapter = str(cfg.get("adapter") or "mock")
    if adapter == "mock":
        return MockProvider(cfg, gate)
    if adapter == "ollama":
        return OllamaProvider(cfg, gate)
    if adapter in ("openai_compatible", "openai", "llamacpp"):
        return OpenAICompatProvider(cfg, gate)
    raise AppError("MODEL_ROLE_UNAVAILABLE", stage=stage, message="模型适配器不可用。")
