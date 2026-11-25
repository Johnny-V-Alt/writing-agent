from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PACKAGE_HOME = Path(__file__).resolve().parents[1]


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


DEFAULT_NOVEL_ROOT = Path(r"D:\祺祥钱上流年")


@dataclass(frozen=True)
class Settings:
    home: Path
    novel_root: Path
    api_key: str
    base_url: str
    model: str
    writer_model: str
    embed_model: str
    chunk_chars: int
    chunk_overlap: int
    ocr_min_chars: int
    ocr_dpi: int

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def out_dir(self) -> Path:
        return self.home / "out"

    @property
    def skills_dir(self) -> Path:
        return self.home / "skills"

    @property
    def models_dir(self) -> Path:
        return self.home / ".models"

    @property
    def ocr_dir(self) -> Path:
        return self.data_dir / "ocr"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "index.db"

    @property
    def vectors_path(self) -> Path:
        return self.data_dir / "vectors.npy"

    @property
    def vector_ids_path(self) -> Path:
        return self.data_dir / "vector_ids.npy"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.out_dir, self.skills_dir, self.models_dir, self.ocr_dir):
            d.mkdir(parents=True, exist_ok=True)


_cache: tuple[float, Settings] | None = None


def get_settings() -> Settings:
    """按 .env 的修改时间缓存：改完配置直接生效，不用重启。"""
    global _cache
    home = Path(os.getenv("WAGENT_HOME") or PACKAGE_HOME)
    env = home / ".env"
    mtime = env.stat().st_mtime if env.exists() else 0.0
    if _cache is not None and _cache[0] == mtime:
        return _cache[1]
    load_dotenv(env, override=True)
    model = os.getenv("WAGENT_MODEL", "deepseek-chat")
    novel = Path(os.getenv("WAGENT_NOVEL_ROOT") or DEFAULT_NOVEL_ROOT)
    s = Settings(
        home=home,
        novel_root=novel,
        api_key=os.getenv("WAGENT_API_KEY", ""),
        base_url=os.getenv("WAGENT_BASE_URL", "https://api.deepseek.com/v1"),
        model=model,
        writer_model=os.getenv("WAGENT_WRITER_MODEL") or model,
        embed_model=os.getenv("WAGENT_EMBED_MODEL", "BAAI/bge-small-zh-v1.5"),
        chunk_chars=_int("WAGENT_CHUNK_CHARS", 1200),
        chunk_overlap=_int("WAGENT_CHUNK_OVERLAP", 120),
        ocr_min_chars=_int("WAGENT_OCR_MIN_CHARS", 40),
        ocr_dpi=_int("WAGENT_OCR_DPI", 200),
    )
    s.ensure_dirs()
    _cache = (mtime, s)
    return s
