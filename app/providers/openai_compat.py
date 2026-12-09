"""OpenAI 兼容本地服务适配器（llama.cpp server、vLLM、LM Studio 等）。

可选 DeepSeek 方言：只有显式声明 thinking_protocol=deepseek 时才发送
thinking/reasoning_effort，绝不把方言字段发给通用 OpenAI 兼容服务。
"""
from __future__ import annotations

import json
import copy
import time
from typing import Any

from ..errors import AppError
from ..util import json_dumps
from .base import (GenerateRequest, GenerateResult, capabilities, count_message_tokens,
                   split_usage, validate_business_schema)
from .ollama import http_json, strip_thinking
from .secrets import resolve_secret

ADAPTER_VERSION = "openai_compat.v1"

# 只允许这些键进入请求体；配置里的 api_key 等字段不会被序列化
ALLOWED_BODY_KEYS = ("model", "messages", "temperature", "max_tokens", "stream",
                     "seed", "thinking", "reasoning_effort", "response_format")
THINKING_TYPES = ("enabled", "disabled")
REASONING_EFFORTS = ("none", "low", "high", "max")

# Provider 的 finish_reason → 明确协议状态；未知状态不当成功
FINISH_STATUS = {
    "stop": "stop",
    "length": "length",
    "content_filter": "content_filter",
    "insufficient_system_resource": "resource",
    "aborted": "aborted",
    "abort": "aborted",
    "cancelled": "aborted",
    "cancel": "aborted",
    "tool_calls": "tool_calls",
    "function_call": "tool_calls",
}


def supports_deepseek_thinking(config: dict[str, Any]) -> bool:
    """仅当显式声明 DeepSeek 扩展时才发送 thinking 字段，通用兼容端不发。"""
    return bool(config.get("supports_thinking")) and str(config.get("thinking_protocol") or "") == "deepseek"


def normalize_base(endpoint: str) -> str:
    """把根地址、/v1、末尾斜杠统一为不带 /v1 的基址。"""
    base = str(endpoint or "").strip().rstrip("/")
    while base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    return base


def _api_url(base: str, path: str) -> str:
    return f"{normalize_base(base)}/v1/{path}"


def _thinking_value(raw: Any, stage: str = "provider_config") -> str:
    if raw is None or str(raw).strip() == "":
        return "disabled"
    if isinstance(raw, bool):
        return "enabled" if raw else "disabled"
    value = str(raw).strip().lower()
    if value not in THINKING_TYPES:
        raise AppError("VALIDATION_ERROR", stage=stage,
                       message=f"thinking 只能是 {'/'.join(THINKING_TYPES)}，收到 {raw}")
    return value


def resolve_thinking_config(config: dict[str, Any]) -> dict[str, Any]:
    """解析显式方言配置；thinking 显式给出时优先于 reasoning_effort。"""
    protocol = supports_deepseek_thinking(config)
    requested = config.get("thinking")
    effort_raw = config.get("reasoning_effort", config.get("effort"))
    if effort_raw not in (None, "") and str(effort_raw).strip().lower() not in REASONING_EFFORTS:
        raise AppError("VALIDATION_ERROR", stage="provider_config",
                       message=f"reasoning_effort 只能是 {'/'.join(REASONING_EFFORTS)}，收到 {effort_raw}")
    if protocol and requested in (None, ""):
        # 显式声明 DeepSeek 方言时按 05 的初始配置默认开启思考；可显式关闭
        thinking_type = "enabled"
    else:
        thinking_type = _thinking_value(requested)
    effort = None
    if protocol and thinking_type == "enabled" and effort_raw not in (None, ""):
        effort = str(effort_raw).strip().lower()
    return {"protocol": protocol, "type": thinking_type,
            "enabled": thinking_type == "enabled", "effort": effort}


def build_chat_body(*, model: str, messages: list[dict[str, str]], temperature: float,
                    max_tokens: int, seed: int | None, thinking: dict[str, Any],
                    response_mode: str, json_schema: dict[str, Any] | None,
                    stage: str, send_seed: bool = True) -> dict[str, Any]:
    """白名单序列化：thinking 模式下不发送 temperature（官方说明其不生效）。"""
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "stream": False,
    }
    if not thinking["enabled"]:
        body["temperature"] = float(temperature)
    if seed is not None and send_seed:
        body["seed"] = int(seed)
    if thinking["protocol"]:
        body["thinking"] = {"type": thinking["type"]}
        if thinking["enabled"] and thinking["effort"]:
            body["reasoning_effort"] = thinking["effort"]
    if response_mode == "json":
        if json_schema and not thinking["protocol"]:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": f"{stage}_output", "schema": json_schema},
            }
        else:
            body["response_format"] = {"type": "json_object"}
    return {key: value for key, value in body.items() if key in ALLOWED_BODY_KEYS}


class OpenAICompatProvider:
    provider_id = "openai_compatible"

    def __init__(self, config: dict[str, Any], gate: Any) -> None:
        self.config = config
        self.gate = gate
        self.endpoint = normalize_base(config.get("endpoint") or "http://127.0.0.1:8080")
        self.model = str(config.get("model") or "local-model")
        self.api_key = resolve_secret(config)
        self.thinking = resolve_thinking_config(config)

    def capabilities(self, health: str = "ready") -> dict[str, Any]:
        cfg = self.config
        return capabilities(
            provider_id=self.provider_id,
            adapter_version=ADAPTER_VERSION,
            endpoint_identity=self.endpoint,
            execution_location=str(cfg.get("execution_location") or "local"),
            model_id=self.model,
            model_digest=str(cfg.get("model_digest") or f"openai-compat:{self.model}"),
            tokenizer_id=str(cfg.get("tokenizer_id") or "provider-selected-tokenizer"),
            declared_context_tokens=int(cfg.get("declared_context_tokens") or 8192),
            tested_context_tokens=int(cfg.get("tested_context_tokens") or 8192),
            max_output_tokens=int(cfg.get("max_output_tokens") or 2048),
            supports_schema=bool(cfg.get("supports_schema", False)),
            schema_subset=["type", "object", "properties", "required"],
            supports_json=True,
            supports_streaming=False,
            supports_cancel=False,
            supports_seed=bool(cfg.get("supports_seed", True)),
            thinking_output_behavior=("separate reasoning_tokens" if self.thinking["protocol"]
                                      else "inline think tags stripped"),
            health=health,
            observed_runtime=f"openai-compatible http {self.endpoint}",
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def probe(self) -> dict[str, Any]:
        import urllib.error
        import urllib.request

        try:
            if "api.deepseek.com" in self.endpoint and not self.api_key:
                caps = self.capabilities("unavailable")
                caps["error"] = "本机进程未能读取 DeepSeek 凭据，请使用保存凭据的当前用户运行。"
                return caps
            data = http_json(_api_url(self.endpoint, "models"), timeout=5, headers=self._headers())
            caps = self.capabilities("ready")
            caps["installed_models"] = [m.get("id") for m in data.get("data", [])]
            caps["model_metadata"] = [m for m in data.get("data", []) if m.get("id") == self.model]
            return caps
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            caps = self.capabilities("unavailable")
            caps["error"] = f"无法连接 {self.endpoint}: {exc}"
            return caps

    def generate(self, req: GenerateRequest) -> GenerateResult:
        caps = self.capabilities()
        if "api.deepseek.com" in self.endpoint and not self.api_key:
            raise AppError("SECRET_MISSING",stage=req.stage)
        # Freeze the exact protocol body before privacy checks. A gate callback
        # cannot mutate req.messages after approval to change what is sent.
        thinking = self.thinking
        body = build_chat_body(
            model=self.model, messages=json.loads(json_dumps(req.messages)), temperature=req.temperature,
            max_tokens=req.max_output_tokens, seed=req.seed, thinking=thinking,
            response_mode=req.response_mode, json_schema=req.json_schema,
            stage=req.stage, send_seed=bool(self.config.get("supports_seed", not thinking["protocol"])),
        )
        frozen_payload = copy.deepcopy(req.payload)
        self.gate.check(
            provider_id=self.provider_id,
            model_id=self.model,
            endpoint=self.endpoint,
            execution_location=caps["execution_location"],
            stage=req.stage,
            data_categories=req.data_categories,
            allow_raw_excerpt=bool(req.allow_raw_excerpt or req.payload.get("style_references")),
            payload_text=json_dumps(req.payload),
            scope={"book_id": req.book_id, "request_id": req.request_id},
            payload=frozen_payload,
            messages=body["messages"],
            content_text=json_dumps(body),
        )
        started = time.time()
        try:
            data = http_json(_api_url(self.endpoint, "chat/completions"), body,
                             timeout=float(self.config.get("timeout_seconds", 300)),
                             headers=self._headers())
        except __import__("urllib.error", fromlist=["HTTPError"]).HTTPError as exc:
            code = {401: "MODEL_AUTH_FAILED", 403: "MODEL_AUTH_FAILED", 402: "MODEL_BALANCE_REQUIRED",
                    429: "MODEL_RATE_LIMITED"}.get(exc.code, "MODEL_PROTOCOL_INVALID" if exc.code < 500 else "MODEL_UNAVAILABLE")
            raise AppError(code, stage=req.stage, detail={"http_status": exc.code})
        except Exception as exc:  # do not echo request headers or credentials
            raise AppError("MODEL_UNAVAILABLE", stage=req.stage, detail=str(exc))

        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        tool_calls = message.get("tool_calls") or []
        raw_finish = str(choice.get("finish_reason") or "")
        status = FINISH_STATUS.get(raw_finish, raw_finish or "unknown")
        usage_out = split_usage(
            {**(data.get('usage') or {}), 'estimated_input':count_message_tokens(req.messages)},
            provider_id=self.provider_id,declared_context_tokens=caps['declared_context_tokens'],
            tested_context_tokens=caps['tested_context_tokens'],thinking_behavior=caps['thinking_output_behavior'])
        response_meta={'finish_reason':raw_finish or 'unknown','usage':usage_out,
            'model':str(data.get('model') or self.model),'sent_output_tokens':int(body['max_tokens']),
            'provider_elapsed_ms':int((time.time()-started)*1000)}
        if tool_calls or status == "tool_calls":
            # 本轮不引入工具调用：拒绝为可诊断协议结果，绝不执行任何工具
            raise AppError(
                "MODEL_TOOL_CALLS_UNEXPECTED", stage=req.stage,
                detail={**response_meta,"finish_reason": raw_finish or "tool_calls",
                        "tool_calls": [str((t.get("function") or {}).get("name") or "") for t in tool_calls],
                        "executed": False},
            )

        content = message.get("content")
        content = "" if content is None else str(content)
        reasoning = str(message.get("reasoning_content") or "")
        inline_think = ""
        content, had_inline = strip_thinking(content)
        if had_inline:
            inline_think = "inline_think_tags_stripped"
        thinking_text = reasoning

        if status == "length":
            raise AppError("MODEL_OUTPUT_TRUNCATED", stage=req.stage,
                           detail=response_meta)
        if status == "resource":
            raise AppError("MODEL_RESOURCE_INTERRUPTED", stage=req.stage,
                           detail=response_meta)
        if status == "content_filter":
            raise AppError("MODEL_CONTENT_FILTERED", stage=req.stage,
                           detail=response_meta)
        if status == "aborted":
            raise AppError("MODEL_CANCELLED", stage=req.stage,
                           detail=response_meta)
        if status != "stop":
            raise AppError("MODEL_PROTOCOL_INVALID", stage=req.stage,
                           detail={**response_meta,"finish_reason": raw_finish or "unknown",
                                   "reason": "未知 finish_reason，不当作成功"})
        if content.strip() == "":
            # 官方明确 content 可能全为空格且 finish_reason=stop；空白不是成功
            raise AppError("MODEL_EMPTY_CONTENT", stage=req.stage,
                           detail={**response_meta,"finish_reason": raw_finish or "stop",
                                   "content_blank": True,
                                   "thinking_only": bool(thinking_text or inline_think)})

        parsed = None
        json_parsed = False
        business_schema = "not_provided"
        schema_valid = True
        error = None
        if req.response_mode == "json":
            try:
                parsed = json.loads(content)
                json_parsed = True
            except json.JSONDecodeError as exc:
                error = f"JSON 解析失败: {exc}"
                schema_valid = False
            if json_parsed and isinstance(req.json_schema, dict) and req.json_schema:
                issues = validate_business_schema(parsed, req.json_schema)
                business_schema = "invalid" if issues else "valid"
                schema_valid = business_schema == "valid"
                if issues:
                    error = "业务结构不合法: " + issues[0]
        protocol_status = {
            "request_path": "/v1/chat/completions",
            "finish_reason": status,
            "raw_finish_reason": raw_finish or "stop",
            "content_chars": len(content),
            "json_parsed": json_parsed,
            "business_schema": business_schema,
            "thinking_protocol": "deepseek" if thinking["protocol"] else "none",
            "thinking_enabled": thinking["enabled"],
            "reasoning_effort": thinking["effort"] if thinking["enabled"] else None,
            "thinking_chars": len(thinking_text),
            "inline_think_tags": inline_think,
            "temperature_applied": not thinking["enabled"],
            "seed_applied": "seed" in body,
            "tool_calls": 0,
            "system_fingerprint": data.get("system_fingerprint"),
            "request_body_hash": __import__("hashlib").sha256(json_dumps(body).encode("utf-8")).hexdigest(),
            "max_output_tokens": int(body["max_tokens"]),
            "profile_id": self.config.get("profile_id"),
            "role": self.config.get("role"),
        }
        return GenerateResult(
            text=content,
            parsed=parsed,
            finish_reason=status,
            usage=usage_out,
            elapsed_ms=int((time.time() - started) * 1000),
            provider_id=self.provider_id,
            model_id=data.get("model") or self.model,
            model_digest=caps["model_digest"],
            schema_valid=schema_valid,
            error=error,
            fingerprint=f"openai_compat.v1:{self.model}:{caps['model_digest']}",
            thinking_text="",
            json_parsed=json_parsed,
            business_schema=business_schema,
            protocol_status=protocol_status,
        )
