"""独立嵌入适配器。没有可用服务时明确失败，绝不返回零向量或随机向量冒充。"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from ..errors import AppError
from ..util import json_dumps, sha256_text
from .ollama import http_json


@dataclass
class EmbedResult:
    vectors: list[list[float]] = field(default_factory=list)
    dimensions: int = 0
    model_id: str = ""
    model_digest: str = ""
    normalized: bool = False
    provider_id: str = ""
    error: str | None = None


class OllamaEmbedding:
    provider_id = "ollama_embedding"
    adapter_version = "ollama_embedding.v1"

    def __init__(self, config: dict[str, Any], gate: Any) -> None:
        self.config = config
        self.gate = gate
        self.endpoint = str(config.get("endpoint") or "http://127.0.0.1:11434").rstrip("/")
        self.model = str(config.get("model") or "bge-m3")

    def probe(self) -> dict[str, Any]:
        try:
            res = self.embed(["测试"], purpose="query", expected_dimensions=0)
            return {
                "available": True,
                "provider_id": self.provider_id,
                "model_id": self.model,
                "dimensions": res.dimensions,
                "model_digest": res.model_digest,
                "normalized": res.normalized,
                "error": None,
            }
        except AppError as exc:
            return {"available": False, "provider_id": self.provider_id, "model_id": self.model,
                    "dimensions": 0, "error": exc.user_message}

    def embed(self, texts: list[str], purpose: str, expected_dimensions: int = 0) -> EmbedResult:
        self.gate.check(
            provider_id=self.provider_id,
            model_id=self.model,
            endpoint=self.endpoint,
            execution_location=str(self.config.get("execution_location") or "local"),
            stage="embedding",
            data_categories=["style_text"],
            allow_raw_excerpt=True,
            payload_text=json_dumps({"texts": texts, "purpose": purpose}),
            payload={"texts": texts, "purpose": purpose},
            content_text=json_dumps({"texts": texts, "purpose": purpose}),
        )
        try:
            # truncate=false：超长句/场景必须由调用方明确处理，禁止服务端静默截断后冒充成功
            data = http_json(f"{self.endpoint}/api/embed",
                             {"model": self.model, "input": texts, "truncate": False}, timeout=120)
        except Exception as exc:
            raise AppError("MODEL_UNAVAILABLE", stage="embedding", message=f"嵌入服务不可用: {exc}")
        embeddings = data.get("embeddings") or []
        return _validate(embeddings, self.provider_id, data.get("model") or self.model, expected_dimensions)


class OpenAICompatEmbedding:
    provider_id = "openai_compatible_embedding"
    adapter_version = "openai_compat_embedding.v1"

    def __init__(self, config: dict[str, Any], gate: Any) -> None:
        self.config = config
        self.gate = gate
        from .openai_compat import normalize_base
        self.endpoint = normalize_base(config.get("endpoint") or "http://127.0.0.1:8080")
        self.model = str(config.get("model") or "local-embedding")
        self.api_key = str(config.get("api_key") or "")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def probe(self) -> dict[str, Any]:
        try:
            res = self.embed(["测试"], purpose="query", expected_dimensions=0)
            return {
                "available": True,
                "provider_id": self.provider_id,
                "model_id": self.model,
                "dimensions": res.dimensions,
                "model_digest": res.model_digest,
                "normalized": res.normalized,
                "error": None,
            }
        except AppError as exc:
            return {"available": False, "provider_id": self.provider_id, "model_id": self.model,
                    "dimensions": 0, "error": exc.user_message}

    def embed(self, texts: list[str], purpose: str, expected_dimensions: int = 0) -> EmbedResult:
        self.gate.check(
            provider_id=self.provider_id,
            model_id=self.model,
            endpoint=self.endpoint,
            execution_location=str(self.config.get("execution_location") or "local"),
            stage="embedding",
            data_categories=["style_text"],
            allow_raw_excerpt=True,
            payload_text=json_dumps({"texts": texts, "purpose": purpose}),
            payload={"texts": texts, "purpose": purpose},
            content_text=json_dumps({"texts": texts, "purpose": purpose}),
        )
        try:
            data = http_json(
                f"{self.endpoint}/v1/embeddings",
                {"model": self.model, "input": texts},
                timeout=120,
                headers=self._headers(),
            )
        except Exception as exc:
            raise AppError("MODEL_UNAVAILABLE", stage="embedding", message=f"嵌入服务不可用: {exc}")
        vectors = [row.get("embedding") or [] for row in data.get("data", [])]
        return _validate(vectors, self.provider_id, data.get("model") or self.model, expected_dimensions)


def _validate(vectors: Any, provider_id: str, model_id: str, expected: int) -> EmbedResult:
    if not isinstance(vectors, list) or not vectors:
        raise AppError("MODEL_UNAVAILABLE", stage="embedding", message="嵌入服务返回空向量")
    dims = len(vectors[0])
    if dims == 0:
        raise AppError("MODEL_UNAVAILABLE", stage="embedding", message="嵌入服务返回零维向量")
    if expected and dims != expected:
        raise AppError("MODEL_SCHEMA_INVALID", stage="embedding",
                       message=f"嵌入维度 {dims} 与索引固定维度 {expected} 不符")
    for vec in vectors:
        if len(vec) != dims:
            raise AppError("MODEL_SCHEMA_INVALID", stage="embedding", message="嵌入向量维度不一致")
        if not all(isinstance(x, (int, float)) and math.isfinite(x) for x in vec):
            raise AppError("MODEL_SCHEMA_INVALID", stage="embedding", message="嵌入向量含非法数值")
        if all(abs(x) < 1e-12 for x in vec):
            raise AppError("MODEL_SCHEMA_INVALID", stage="embedding", message="嵌入服务返回零向量")
    normed = 0
    for vec in vectors:
        norm = math.sqrt(sum(x * x for x in vec))
        if abs(norm - 1.0) < 1e-3:
            normed += 1
    return EmbedResult(
        vectors=[[float(x) for x in vec] for vec in vectors],
        dimensions=dims,
        model_id=model_id,
        model_digest=f"embedding:{model_id}",
        normalized=normed == len(vectors),
        provider_id=provider_id,
    )


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)
