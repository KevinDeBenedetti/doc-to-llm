"""The bytes of uploaded documents and job outputs, on local disk (#86).

Keys are relative paths the job service builds from ids it generated; a key
is still checked to stay inside the store's directory. Object storage takes
this interface over when jobs move to workers (#133).
"""

import asyncio
import os
import shutil
from pathlib import Path


class FileStore:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root) or path == self.root:
            raise ValueError(f"File key {key!r} leaves the store")
        return path

    async def put(self, key: str, data: bytes) -> None:
        """Store `data` under `key`, whole or not at all."""
        await asyncio.to_thread(self._write, self._path(key), data)

    async def get(self, key: str) -> bytes:
        """The bytes under `key`; FileNotFoundError when there are none."""
        return await asyncio.to_thread(self._path(key).read_bytes)

    async def delete(self, key: str) -> None:
        """Delete the file or the directory under `key`; nothing when it is gone."""
        await asyncio.to_thread(self._remove, self._path(key))

    @staticmethod
    def _remove(path: Path) -> None:
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except FileNotFoundError:
            pass  # deleted already: by another process's purge

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        partial.write_bytes(data)
        # A reader sees the old file or the new one, never half of it.
        os.replace(partial, path)
