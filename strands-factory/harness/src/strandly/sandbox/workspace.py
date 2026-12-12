"""File tools confined to a directory explicitly selected at local launcher startup."""

from __future__ import annotations

import os
import stat
import uuid
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

from strands.sandbox.base import Sandbox
from strands.sandbox.types import ExecutionResult, FileInfo


class WorkspaceSandbox(Sandbox):
    """Provide read, write and edit operations within a selected OS directory."""

    def __init__(self, root: Path):
        self.root = root
        self.workdir = "/workspace"

    @staticmethod
    def parts(path: str) -> tuple[str, ...]:
        value = PurePosixPath(path)
        if value.is_absolute():
            value = value.relative_to("/workspace")
        if ".." in value.parts:
            raise ValueError("Choose a file inside the working folder")
        return value.parts

    @contextmanager
    def directory(self, parts: tuple[str, ...], *, create: bool = False) -> Iterator[int]:
        # Open each component relative to its already-open parent. A renamed link cannot redirect I/O.
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        fd = os.open(self.root, flags)
        try:
            for name in parts:
                if create:
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                child = os.open(name, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    async def read_file(self, path: str, **kwargs: Any) -> bytes:
        *parents, name = self.parts(path)
        with self.directory(tuple(parents)) as parent:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as file:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("Choose a regular file")
                data = file.read(16 * 1024 * 1024 + 1)
                if len(data) > 16 * 1024 * 1024:
                    raise ValueError("File exceeds 16 MiB")
                return data

    async def write_file(self, path: str, content: bytes, **kwargs: Any) -> None:
        *parents, name = self.parts(path)
        with self.directory(tuple(parents), create=True) as parent:
            temp = ".writing-" + uuid.uuid4().hex
            fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(content)
                os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
            finally:
                try:
                    os.unlink(temp, dir_fd=parent)
                except FileNotFoundError:
                    pass

    async def remove_file(self, path: str, **kwargs: Any) -> None:
        *parents, name = self.parts(path)
        with self.directory(tuple(parents)) as parent:
            os.unlink(name, dir_fd=parent)

    async def list_files(self, path: str, **kwargs: Any) -> list[FileInfo]:
        with self.directory(self.parts(path)) as parent, os.scandir(parent) as entries:
            return [FileInfo(name=e.name, is_dir=e.is_dir(follow_symlinks=False)) for e in entries]

    async def execute_streaming(self, command: str, **kwargs: Any) -> AsyncGenerator[Any, None]:
        yield ExecutionResult(1, "", "This workspace supports file tools only.")

    async def execute_code_streaming(
        self, code: str, language: str, **kwargs: Any
    ) -> AsyncGenerator[Any, None]:
        yield ExecutionResult(1, "", "This workspace supports file tools only.")

    def get_tools(self) -> list[Any]:
        return []
