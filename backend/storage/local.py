from __future__ import annotations

import os
from io import BufferedReader
from pathlib import Path

from backend.config import settings
from backend.storage.base import (
    StorageBackend,
    StorageObjectNotFound,
    StorageUnavailable,
)


class LocalStorage(StorageBackend):
    """Filesystem backend with strict root containment checks."""

    name = "local"

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root or settings.storage_root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        candidate = (self.root / key).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise ValueError("storage key escapes storage root")
        return candidate

    def save(self, key: str, content: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def open(self, key: str) -> BufferedReader:
        try:
            return self._path(key).open("rb")
        except FileNotFoundError:
            raise StorageObjectNotFound("storage_object_not_found") from None
        except OSError:
            raise StorageUnavailable("storage_unavailable") from None

    def verification_token(self, key: str, *, stream=None) -> str | None:
        try:
            stat = os.fstat(stream.fileno()) if stream is not None else self._path(key).stat()
        except (OSError, AttributeError):
            return None
        return f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_ctime_ns}:{stat.st_mtime_ns}"

    def delete(self, key: str) -> None:
        path = self._path(key)
        if path.exists():
            path.unlink()

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def list_keys(self, prefix: str) -> list[str]:
        root = self._path(prefix)
        if not root.exists():
            return []
        if not root.is_dir():
            return [prefix] if root.is_file() else []
        return sorted(
            path.relative_to(self.root).as_posix()
            for path in root.rglob("*")
            if path.is_file()
        )

    def ready(self) -> bool:
        return self.root.is_dir()
