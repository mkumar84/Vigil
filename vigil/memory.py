"""File-style memory in durable storage, with read-only handles for scoring runs.

Paths: index.md (loaded at the start of every run), rules/live.yaml,
notes/patterns.md, ledger/outcomes.md. Only the publish step gets a writable
handle; anything that reads claim documents gets a read-only one.
"""
from __future__ import annotations

from sqlalchemy import select, insert, update

from .db import memory_files, now


class MemoryWriteDenied(PermissionError):
    pass


class Memory:
    def __init__(self, conn, writable: bool = False, actor: str = ""):
        self.conn = conn
        self.writable = writable
        self.actor = actor

    def index(self) -> str:
        return self.read("index.md") or ""

    def read(self, path: str) -> str | None:
        row = self.conn.execute(select(memory_files.c.content).where(memory_files.c.path == path)).first()
        return row[0] if row else None

    def list(self) -> list[dict]:
        rows = self.conn.execute(select(memory_files.c.path, memory_files.c.version, memory_files.c.updated_at)).all()
        return [dict(r._mapping) for r in rows]

    def write(self, path: str, content: str):
        if not self.writable:
            raise MemoryWriteDenied(f"read-only memory: {path} not written")
        row = self.conn.execute(select(memory_files.c.version).where(memory_files.c.path == path)).first()
        if row:
            self.conn.execute(update(memory_files).where(memory_files.c.path == path)
                              .values(content=content, version=row[0] + 1, updated_at=now()))
        else:
            self.conn.execute(insert(memory_files).values(path=path, content=content, version=1))

    def append(self, path: str, line: str):
        self.write(path, (self.read(path) or "") + line.rstrip() + "\n")


def read_only(conn) -> Memory:
    return Memory(conn, writable=False)


def writable(conn, actor: str) -> Memory:
    return Memory(conn, writable=True, actor=actor)


INDEX = """# Vigil memory index
- rules/live.yaml: the live rule pack (written only by the publish step)
- notes/patterns.md: patterns learned and the proposals behind them
- ledger/outcomes.md: running counts of investigation outcomes by source
Scoring runs read this memory and cannot write it.
"""
