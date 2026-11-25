from __future__ import annotations

from typing import Iterable, Optional

import numpy as np

from ..config import Settings, get_settings

_model = None
_model_name: str | None = None


def get_model(settings: Optional[Settings] = None):
    """本地 ONNX 嵌入模型，首次调用会下载到 .models/。"""
    global _model, _model_name
    s = settings or get_settings()
    if _model is None or _model_name != s.embed_model:
        from fastembed import TextEmbedding

        s.models_dir.mkdir(parents=True, exist_ok=True)
        _model = TextEmbedding(model_name=s.embed_model, cache_dir=str(s.models_dir))
        _model_name = s.embed_model
    return _model


def embed_texts(texts: Iterable[str], settings: Optional[Settings] = None, batch_size: int = 16) -> np.ndarray:
    items = [t if t.strip() else "空白" for t in texts]
    if not items:
        return np.zeros((0, 0), dtype=np.float32)
    model = get_model(settings)
    vecs = np.asarray(list(model.embed(items, batch_size=batch_size)), dtype=np.float32)
    return _normalize(vecs)


def embed_query(text: str, settings: Optional[Settings] = None) -> np.ndarray:
    return embed_texts([text], settings)[0]


def _normalize(v: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(v, axis=-1, keepdims=True)
    return (v / np.maximum(norm, 1e-12)).astype(np.float32)


def to_blob(vec: np.ndarray) -> bytes:
    return np.asarray(vec, dtype=np.float32).tobytes()


def from_blob(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)
