"""Ollama 本地协议适配器（真实 HTTP，不做业务逻辑）。"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from typing import Any

from ..errors import AppError
from ..util import estimate_tokens, json_dumps
from .base import GenerateRequest, GenerateResult, capabilities, count_message_tokens

ADAPTER_VERSION = "ollama.v1"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """本地适配器不跟随重定向，避免被本机服务带到非本机地址。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect blocked", headers, fp)


def http_json(url: str, payload: dict[str, Any] | None = None, timeout: float = 30.0,
              headers: dict[str, str] | None = None) -> Any:
    data = None
    merged = {"Content-Type": "application/json"}
    if headers:
        merged.update(headers)
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=merged, method="POST" if data else "GET")
    # 忽略环境代理并拒绝重定向：实际请求只能落在登记的本机地址
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    return json.loads(body)


def strip_thinking(text: str) -> tuple[str, bool]:
    found = bool(re.search(r"<(think|thinking|reasoning)>", text))
    cleaned = re.sub(r"<(think|thinking|reasoning)>.*?</\1>", "", text, flags=re.S | re.I)
    return cleaned.strip(), found


class OllamaProvider:
    provider_id = "ollama"

    def __init__(self, config: dict[str, Any], gate: Any) -> None:
        self.config = config
        self.gate = gate
        self.endpoint = str(config.get("endpoint") or "http://127.0.0.1:11434").rstrip("/")
        self.model = str(config.get("model") or "qwen2.5:7b")

    def capabilities(self, health: str = "ready") -> dict[str, Any]:
        cfg = self.config
        return capabilities(
            provider_id=self.provider_id,
            adapter_version=ADAPTER_VERSION,
            endpoint_identity=self.endpoint,
            execution_location=str(cfg.get("execution_location") or "local"),
            model_id=self.model,
            model_digest=str(cfg.get("model_digest") or f"ollama-model:{self.model}"),
            tokenizer_id=str(cfg.get("tokenizer_id") or "provider-selected-tokenizer"),
            declared_context_tokens=int(cfg.get("declared_context_tokens") or 8192),
            tested_context_tokens=int(cfg.get("tested_context_tokens") or 8192),
            max_output_tokens=int(cfg.get("max_output_tokens") or 2048),
            supports_schema=True,
            schema_subset=["type", "object", "properties", "required", "items", "enum", "const"],
            supports_json=True,
            supports_streaming=False,
            supports_cancel=False,
            supports_seed=True,
            thinking_output_behavior="inline think tags stripped",
            health=health,
            observed_runtime=f"ollama http {self.endpoint}",
        )

    def probe(self) -> dict[str, Any]:
        try:
            data = http_json(f"{self.endpoint}/api/tags", timeout=5)
            names = [m.get("name") for m in data.get("models", [])]
            caps = self.capabilities("ready" if self.model in names or not names else "degraded")
            caps["installed_models"] = names
            return caps
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            caps = self.capabilities("unavailable")
            caps["error"] = f"无法连接 {self.endpoint}: {exc}"
            return caps

    def generate(self, req: GenerateRequest) -> GenerateResult:
        caps = self.capabilities()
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
        )
        started = time.time()
        options: dict[str, Any] = {
            "temperature": req.temperature,
            "num_predict": req.max_output_tokens,
            "num_ctx": int(self.config.get("tested_context_tokens")
                           or self.config.get("declared_context_tokens") or 8192),
        }
        if req.seed is not None:
            options["seed"] = req.seed
        # 本地小模型长文会整段复读；仅在配置显式给出时收紧重复惩罚，默认沿用 Ollama 自带值。
        for key in ("repeat_penalty", "repeat_last_n"):
            if self.config.get(key) is not None:
                options[key] = self.config[key]
        body: dict[str, Any] = {
            "model": self.model,
            "messages": req.messages,
            "stream": False,
            "options": options,
        }
        if req.response_mode == "json":
            body["format"] = req.json_schema or "json"
        try:
            data = http_json(f"{self.endpoint}/api/chat", body, timeout=float(self.config.get("timeout_seconds", 300)))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            code = "MODEL_OOM" if exc.code in (500, 503) and "memory" in detail.lower() else "MODEL_UNAVAILABLE"
            raise AppError(code, stage=req.stage, detail=detail)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AppError("MODEL_UNAVAILABLE", stage=req.stage, detail=str(exc))

        content = (data.get("message") or {}).get("content", "")
        content, had_think = strip_thinking(content)
        done_reason = data.get("done_reason") or "stop"
        finish = "length" if done_reason == "length" else ("cancelled" if done_reason == "cancelled" else "stop")
        parsed = None
        schema_valid = False
        error = None
        if req.response_mode == "json":
            try:
                parsed = json.loads(content)
                schema_valid = True
            except json.JSONDecodeError as exc:
                error = f"JSON 解析失败: {exc}"
        else:
            schema_valid = True
        return GenerateResult(
            text=content,
            parsed=parsed,
            finish_reason=finish,
            usage={
                "input_tokens": data.get("prompt_eval_count"),
                "output_tokens": data.get("eval_count"),
                "estimated_input": count_message_tokens(req.messages),
            },
            elapsed_ms=int((time.time() - started) * 1000),
            provider_id=self.provider_id,
            model_id=data.get("model") or self.model,
            model_digest=str(data.get("model_digest") or f"ollama-model:{self.model}"),
            schema_valid=schema_valid,
            error=error,
            fingerprint=f"ollama.v1:{self.model}:{caps['model_digest']}",
        )
