"""Minimal run tracing: every run gets a trace id and a list of timed spans."""
from __future__ import annotations

import time
import uuid
from contextlib import contextmanager

from sqlalchemy import insert, update

from .db import traces, now


class Trace:
    def __init__(self, conn, kind: str):
        self.conn = conn
        self.id = f"{kind[:3]}-{uuid.uuid4().hex[:12]}"
        self.kind = kind
        self.spans: list[dict] = []
        conn.execute(insert(traces).values(trace_id=self.id, kind=kind, spans=[], status="running"))

    @contextmanager
    def span(self, name: str, **attrs):
        t0 = time.perf_counter()
        rec = {"name": name, **attrs}
        try:
            yield rec
            rec["ok"] = True
        except Exception as e:
            rec["ok"] = False
            rec["error"] = repr(e)
            raise
        finally:
            rec["ms"] = round((time.perf_counter() - t0) * 1000, 2)
            self.spans.append(rec)

    def end(self, status: str = "ok"):
        self.conn.execute(update(traces).where(traces.c.trace_id == self.id)
                          .values(spans=self.spans, status=status, ended_at=now()))
