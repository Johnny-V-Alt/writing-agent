"""统一阶段请求：同一 ResolvedStageRequest 驱动预算检查、发包与记录。

之前的检查阶段按 900 预留、实际请求 4096，预算与真实请求不一致；本模块要求
输出预留等于实际请求的 max_output_tokens，并在发包前用同一对象核对上下文。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .base import count_message_tokens
from ..errors import AppError
from ..prompts import build_messages
from ..util import estimate_tokens, json_dumps, sha256_text

ROLE_FOR_STAGE = {
    "brief": "writer",
    "plan": "writer",
    "draft": "writer",
    "revise": "writer",
    "trial": "writer",
    "effect_fragment": "writer",
    "plot_verify": "verifier",
    "impact_verify": "verifier",
    "quality_review": "verifier",
    "memory_verify": "verifier",
    "check": "verifier",
    "extract": "writer",
    "rule_review": "style_analyzer",
    "style_review": "verifier",
    "readability_review": "verifier",
    "draft_scene": "writer",
    "revise_scene": "writer",
    "style_profile": "style_analyzer",
    "corpus_analyze": "style_analyzer",
}
ROLES = ("writer", "verifier", "style_analyzer")


class BudgetExceeded(Exception):
    def __init__(self, message: str, detail: dict[str, Any]) -> None:
        super().__init__(message)
        self.detail = detail


@dataclass
class ResolvedStageRequest:
    stage: str
    payload: dict[str, Any]
    messages: list[dict[str, str]] = field(default_factory=list)
    response_mode: str = "json"
    temperature: float = 0.3
    max_output_tokens: int = 2048
    input_tokens: int = 0
    safety_margin: int = 256
    tested_context_tokens: int = 8192
    method: str = "estimated"

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.max_output_tokens + self.safety_margin

    def budget_record(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "input_tokens": self.input_tokens,
            "output_reserve": self.max_output_tokens,
            "max_output_tokens": self.max_output_tokens,
            "safety_margin": self.safety_margin,
            "tested_context_tokens": self.tested_context_tokens,
            "total_upper_bound": self.total_tokens,
            "method": self.method,
        }


def profile_fingerprint(profile: dict[str, Any]) -> str:
    """同一 profile 配置产生固定指纹；不因调用次数或温度变化而改变。"""
    identity = {k: profile.get(k) for k in (
        "adapter", "model", "model_digest", "backend_revision", "endpoint",
        "execution_location", "tested_context_tokens", "declared_context_tokens",
        "max_output_tokens", "default_output_tokens", "stage_output_tokens",
        "temperature", "seed", "thinking", "supports_thinking", "thinking_protocol",
        "reasoning_effort", "supports_schema", "supports_seed")}
    return "profile:sha256:" + sha256_text(json_dumps(identity))


@dataclass
class ResolvedRoleRequest(ResolvedStageRequest):
    role: str = "writer"
    profile_id: str = ""
    profile_fingerprint: str = ""
    adapter: str = "mock"
    model_id: str = ""
    endpoint: str = ""
    declared_context_tokens: int = 0
    supports_thinking: bool = False
    thinking_enabled: bool = False
    formal_submit: bool = True
    qualification: str = "qualified"
    capabilities: dict[str, Any] = field(default_factory=dict)
    json_schema: dict[str, Any] | None = None

    @property
    def actual_output_limit(self) -> int:
        return self.max_output_tokens

    def budget_record(self) -> dict[str, Any]:
        record = super().budget_record()
        record.update({
            "role": self.role,
            "profile_id": self.profile_id,
            "profile_fingerprint": self.profile_fingerprint,
            "adapter": self.adapter,
            "model_id": self.model_id,
            "declared_context_tokens": self.declared_context_tokens,
            "declared_source": "provider_declared",
            "tested_source": "measured_or_configured",
            "thinking_enabled": self.thinking_enabled,
            "formal_submit": self.formal_submit,
            "qualification": self.qualification,
        })
        return record

    def to_generate_request(self, *, data_categories: list[str] | None = None,
                            allow_raw_excerpt: bool = False, job_id: str = "",
                            book_id: str = "", request_id: str = "") -> Any:
        from .base import GenerateRequest

        categories = list(data_categories or ["novel_memory", "user_directive", "style_rules"])
        if str(self.payload.get("body") or "").strip():
            categories.append("novel_body")
        if self.payload.get("style_references") or self.payload.get("sample_chunks") \
                or self.payload.get("excerpts"):
            categories.append("style_text")
        return GenerateRequest(
            stage=self.stage,
            messages=self.messages,
            payload=self.payload,
            response_mode=self.response_mode,
            temperature=self.temperature,
            max_output_tokens=self.actual_output_limit,
            json_schema=self.json_schema,
            data_categories=categories,
            allow_raw_excerpt=bool(allow_raw_excerpt),
            job_id=job_id,
            book_id=book_id,
            request_id=request_id,
        )


def assert_formal_submit(resolved: ResolvedRoleRequest) -> None:
    """未通过资格评测的请求只能用于受控测试，不能进入正式提交链。"""
    if not resolved.formal_submit:
        raise AppError(
            "MODEL_QUALIFICATION_REQUIRED", stage=resolved.stage,
            message=f"{resolved.role} 角色模型未通过资格评测，不能正式提交。",
            detail={"role": resolved.role, "profile_id": resolved.profile_id,
                    "profile_fingerprint": resolved.profile_fingerprint,
                    "qualification": resolved.qualification},
        )


def resolve_role_stage(stage: str, profiles: dict[str, Any], routes: dict[str, Any], *,
                       payload: dict[str, Any] | None = None,
                       response_mode: str = "json", temperature: float | None = None,
                       max_output_tokens: int | None = None,
                       require_fit: bool = True,
                       allow_unqualified: bool = False) -> ResolvedRoleRequest:
    """按 stage→role→profile 顺序解析唯一请求；不可用角色直接报错，不做同类回退。"""
    role = ROLE_FOR_STAGE.get(str(stage))
    if role is None:
        raise AppError("VALIDATION_ERROR", stage=stage,
                       message=f"未知阶段 {stage}，无法映射到 writer/verifier/style_analyzer。")
    candidates = [str(x) for x in (routes.get(role) or []) if str(x).strip()]
    if not candidates:
        raise AppError("MODEL_ROLE_UNAVAILABLE", stage=stage,
                       message=f"角色 {role} 没有可用模型配置，已暂停；不会回退到其他模型。",
                       detail={"role": role, "stage": stage})
    profile_id = candidates[0]
    profile = profiles.get(profile_id)
    if not isinstance(profile, dict):
        raise AppError("MODEL_ROLE_UNAVAILABLE", stage=stage,
                       message=f"角色 {role} 指向的 profile {profile_id} 不存在，已暂停；不会回退到其他模型。",
                       detail={"role": role, "profile_id": profile_id})
    healthy = str(profile.get("health") or "ready")
    if healthy not in ("ready", "unknown"):
        raise AppError("MODEL_ROLE_UNAVAILABLE", stage=stage,
                       message=f"角色 {role} 的 profile {profile_id} 当前不可用（{healthy}）。",
                       detail={"role": role, "profile_id": profile_id, "health": healthy})

    qualified_roles = [str(x) for x in (profile.get("qualified_roles") or [])]
    qualified = bool(profile.get("qualified", True)) and (not qualified_roles or role in qualified_roles)
    if not qualified and not allow_unqualified:
        raise AppError(
            "MODEL_QUALIFICATION_REQUIRED", stage=stage,
            message=f"角色 {role} 的 profile {profile_id} 未通过资格评测，不能正式提交。",
            detail={"role": role, "profile_id": profile_id,
                    "profile_fingerprint": profile_fingerprint(profile)},
        )

    tested = int(profile.get("tested_context_tokens") or 8192)
    ceiling = int(profile.get("max_output_tokens") or 2048)
    requested = int(max_output_tokens or profile.get("default_output_tokens") or ceiling)
    # 预留与实际请求共用这一个值，避免检查阶段 900、真实请求 4096 的错位
    output_limit = min(requested, ceiling)
    temps = profile.get("temperature") if isinstance(profile.get("temperature"), dict) else {}
    resolved = ResolvedRoleRequest(
        stage=stage,
        payload=dict(payload or {}),
        role=role,
        profile_id=profile_id,
        profile_fingerprint=profile_fingerprint(profile),
        adapter=str(profile.get("adapter") or "mock"),
        model_id=str(profile.get("model") or ""),
        endpoint=str(profile.get("endpoint") or ""),
        declared_context_tokens=int(profile.get("declared_context_tokens") or 0),
        supports_thinking=bool(profile.get("supports_thinking")),
        thinking_enabled=bool(profile.get("supports_thinking")),
        response_mode=response_mode,
        temperature=float(temperature if temperature is not None
                          else temps.get(stage, temps.get("default", 0.3))),
        max_output_tokens=output_limit,
        safety_margin=max(256, int(tested * 0.04)),
        tested_context_tokens=tested,
        method="estimated",
        formal_submit=bool(qualified),
        qualification="qualified" if qualified else "unqualified_controlled",
        capabilities={k: profile.get(k) for k in (
            "adapter", "model", "model_digest", "execution_location", "supported_roles",
            "supports_schema", "supports_json", "supports_streaming", "supports_seed")},
    )
    resolved.messages = build_messages(stage, resolved.payload)
    resolved.input_tokens = count_message_tokens(resolved.messages)
    # 结构化输出的 schema 文本同样占输入预算，发包时走 response_format
    raw_schema = resolved.payload.get("json_schema")
    if isinstance(raw_schema, dict) and raw_schema:
        resolved.json_schema = raw_schema
        resolved.input_tokens += estimate_tokens(json_dumps(raw_schema))
    if require_fit and resolved.total_tokens > tested:
        raise BudgetExceeded(
            "输入与输出预留超出已验证上下文",
            {"resolved": resolved.budget_record(),
             "overflow_tokens": resolved.total_tokens - tested})
    return resolved


def resolve_stage_request(stage: str, payload: dict[str, Any], config: dict[str, Any], *,
                          response_mode: str = "json", temperature: float = 0.3,
                          max_output_tokens: int | None = None,
                          require_fit: bool = True) -> ResolvedStageRequest:
    """构造唯一请求对象；输出预留与真实请求使用同一个 max_output_tokens。"""
    cfg = config or {}
    tested = int(cfg.get("tested_context_tokens") or 8192)
    requested_output = int(max_output_tokens or cfg.get("max_output_tokens") or 2048)
    margin = max(256, int(tested * 0.04))
    resolved = ResolvedStageRequest(
        stage=stage, payload=payload, response_mode=response_mode,
        temperature=float(temperature), max_output_tokens=requested_output,
        safety_margin=margin, tested_context_tokens=tested,
    )
    resolved.messages = build_messages(stage, payload)
    resolved.input_tokens = count_message_tokens(resolved.messages)
    if require_fit and resolved.total_tokens > tested:
        raise BudgetExceeded(
            "输入与输出预留超出已验证上下文",
            {"resolved": resolved.budget_record(), "overflow_tokens":
             resolved.total_tokens - tested})
    return resolved
