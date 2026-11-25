"""Provider 注册与探测。"""
from __future__ import annotations

from typing import Any

from .base import EgressGate
from .embedding import OllamaEmbedding, OpenAICompatEmbedding
from .mock import MockProvider
from .ollama import OllamaProvider
from .openai_compat import OpenAICompatProvider


def get_generation(db: Any, stage: str | None = None) -> Any:
    if stage is not None:
        from .runtime import provider_for_stage
        return provider_for_stage(db, stage)
    config = db.get_config("generation", {}) or {}
    gate = EgressGate(db)
    adapter = str(config.get("adapter") or "mock")
    if adapter == "ollama":
        return OllamaProvider(config, gate)
    if adapter in ("openai_compatible", "openai", "llamacpp"):
        return OpenAICompatProvider(config, gate)
    return MockProvider(config, gate)


def get_embedding(db: Any) -> Any:
    config = db.get_config("embedding", {}) or {}
    adapter = str(config.get("adapter") or "none")
    gate = EgressGate(db)
    if adapter == "ollama":
        return OllamaEmbedding(config, gate)
    if adapter in ("openai_compatible", "openai", "llamacpp"):
        return OpenAICompatEmbedding(config, gate)
    return None


def probe_all(db: Any) -> dict[str, Any]:
    gen = db.get_config("generation", {}) or {}
    emb = db.get_config("embedding", {}) or {}
    gate = EgressGate(db)
    adapter = str(gen.get("adapter") or "mock")
    if adapter == "ollama":
        generation = OllamaProvider(gen, gate).probe()
    elif adapter in ("openai_compatible", "openai", "llamacpp"):
        generation = OpenAICompatProvider(gen, gate).probe()
    else:
        generation = MockProvider(gen, gate).capabilities()
        generation["mock"] = True
    adapter_e = str(emb.get("adapter") or "none")
    if adapter_e == "ollama":
        embedding = OllamaEmbedding(emb, gate).probe()
    elif adapter_e in ("openai_compatible", "openai", "llamacpp"):
        embedding = OpenAICompatEmbedding(emb, gate).probe()
    else:
        embedding = {
            "available": False,
            "provider_id": "none",
            "model_id": "",
            "dimensions": 0,
            "error": "未配置嵌入模型；检索将明确降级为关键词/元数据模式",
        }
    return {"generation": generation, "embedding": embedding, "privacy_mode": db.get_config("privacy", {}).get("mode")}
