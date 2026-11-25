"""通用工具：ID、哈希、文本统计、JSON、时间。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any

ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    """生成短 ID，如 bk-1a2b3c4d。"""
    raw = secrets.token_hex(8)
    return f"{prefix}-{raw}"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def count_unicode_nonspace(text: str) -> int:
    """count_policy=unicode_nonspace_v1：NFC 后 Unicode code point，排除所有空白。"""
    normalized = unicodedata.normalize("NFC", text or "")
    return sum(1 for ch in normalized if not ch.isspace())


def count_han(text: str) -> int:
    return sum(1 for ch in (text or "") if "\u4e00" <= ch <= "\u9fff")


HAN_RE = re.compile(r"[\u4e00-\u9fff]")


def normalize_ws(text: str) -> str:
    """仅统一换行，不做风格性改写。"""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def evidence_span(artifact_type: str, artifact_id: str, artifact_hash: str,
                  start: int, end: int) -> dict[str, Any]:
    """构造契约要求的 EvidenceSpan（Unicode code point 半开区间）。"""
    return {
        "artifact_type": artifact_type,
        "artifact_id": artifact_id,
        "artifact_hash": artifact_hash,
        "start": max(0, int(start)),
        "end": max(1, int(end)),
        "offset_unit": "unicode_codepoint",
    }


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def json_loads(value: Any, default: Any = None) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list, int, float, bool)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def ensure_dir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def atomic_write_text(path: str, text: str) -> None:
    ensure_dir(os.path.dirname(path))
    tmp = f"{path}.tmp-{secrets.token_hex(4)}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def normalize_for_fingerprint(text: str) -> str:
    """复用检测用规范化：去空白/标点/全角差异，仅保留文字与数字。"""
    normalized = unicodedata.normalize("NFC", text or "")
    keep = []
    for ch in normalized:
        if ch.isspace():
            continue
        if ch.isalnum() or HAN_RE.match(ch):
            keep.append(ch)
    return "".join(keep).lower()


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def estimate_tokens(text: str) -> int:
    """粗略 token 估算；明确标记为 estimated，不伪装精确计数。"""
    if not text:
        return 0
    han = count_han(text)
    others = len(text) - han
    return int(han * 1.5 + others * 0.35) + 1


def sleep_ms(ms: int) -> None:
    time.sleep(max(0, ms) / 1000.0)


def safe_filename(name: str) -> str:
    base = os.path.basename(name or "sample")
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base).strip() or "sample"
    return base[:120]
