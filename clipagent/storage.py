"""Object storage. Phase 1: local disk under DATA_DIR/media. Keys are POSIX-style relative
paths so an S3-compatible backend (R2/MinIO) can replace this class without schema changes."""
from __future__ import annotations

import shutil
from pathlib import Path

from .config import get_settings


class LocalStorage:
    def __init__(self, root: Path | None = None):
        self.root = root or get_settings().media_dir
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if self.root.resolve() not in p.parents and p != self.root.resolve():
            raise ValueError(f"key escapes storage root: {key}")
        return p

    def dir(self, key: str) -> Path:
        p = self.path(key)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def key_for(self, path: Path) -> str:
        return path.resolve().relative_to(self.root.resolve()).as_posix()

    def put_file(self, src: Path, key: str) -> str:
        dst = self.path(key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return key

    def exists(self, key: str | None) -> bool:
        return bool(key) and self.path(key).exists()

    def delete_prefix(self, key: str) -> None:
        p = self.path(key)
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()


def storage() -> LocalStorage:
    return LocalStorage()
