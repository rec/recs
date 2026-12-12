import os
import time
from pathlib import Path

ACTIVE_SIZE_CACHE_SECONDS = 1.0


class FileList(list[Path]):
    """Cache closed files permanently and active encodings for one second."""

    _count = 0
    _total_size = 0
    _last_size_time = float('-inf')
    _last_size = 0

    def finish(self) -> None:
        self._total_size = self.total_size
        self._count = len(self)
        self._last_size = self._total_size
        self._last_size_time = float('-inf')

    @property
    def total_size(self) -> int:
        return self._total_size + sum(_getsize(p) for p in self[self._count :])

    @property
    def cached_total_size(self) -> int:
        if len(self) == self._count:
            return self._total_size
        now = time.monotonic()
        if now - self._last_size_time >= ACTIVE_SIZE_CACHE_SECONDS:
            self._last_size_time = now
            self._last_size = self.total_size
        return self._last_size

    def remove_path(self, path: Path) -> None:
        self.remove(path)
        self._last_size_time = float('-inf')


def _getsize(p: Path) -> int:
    try:
        return os.path.getsize(p)
    except FileNotFoundError:
        return 0
