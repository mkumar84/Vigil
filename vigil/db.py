"""Postgres schema (SQLite works for local tests). Twelve tables from the PRD plus
memory files and traces."""
from __future__ import annotations

import os
from datetime import datetime, timezone

from sqlalchemy import (JSON, Boolean, Column, DateTime, Float, ForeignKey, Integer, MetaData,
                        String, Table, Text, create_engine, event)

md = MetaData()


def now():
    return datetime.now(timezone.utc)


claims = Table("claims", md,
    Column("claim_id", String, primary_key=True),
    Column("day", Integer, index=True),
    Column("received_date", String),
    Column("product", String),
    Column("claimant", String),
    Column("age_band", String),
    Column("region", String),
    Column("employer", String),
    Column("dx_group", String))

documents = Table("documents", md,
    Column("doc_id", String, primary_key=True),
    Column("claim_id", String, index=True),
    Column("doc_type", String),
    Column("received_date", String),
    Column("ocr_text", Text))

events = Table("events", md,
    Column("event_id", Integer, primary_key=True, autoincrement=True),
    Column("type", String, index=True),
    Column("payload", JSON),
    Column("dedupe_key", String, unique=True),
    Column("status", String, default="pending", index=True),   # pending | done | failed
    Column("attempts", Integer, default=0),
    Column("error", Text),
    Column("created_at", DateTime(timezone=True), default=now),
    Column("processed_at", DateTime(timezone=True)))

timers = Table("timers", md,
    Column("timer_id", Integer, primary_key=True, autoincrement=True),
    Column("kind", String),                # schedule | follow_up
    Column("name", String),
    Column("due_at", DateTime(timezone=True), index=True),
    Column("payload", JSON),
    Column("status", String, default="scheduled"))

rule_packs = Table("rule_packs", md,
    Column("version", Integer, primary_key=True),
    Column("parent_version", Integer),
    Column("approved_by", String),
    Column("note", Text),
    Column("yaml", Text),
    Column("rules", JSON),
    Column("hash", String),
    Column("is_live", Boolean, default=False),
    Column("published_day", Integer),
    Column("created_at", DateTime(timezone=True), default=now))

scores = Table("scores", md,
    Column("score_id", Integer, primary_key=True, autoincrement=True),
    Column("claim_id", String, index=True),
    Column("pack_version", Integer),
    Column("score", Float),
    Column("refer", Boolean, index=True),
    Column("fired", JSON),
    Column("security_flags", JSON),
    Column("features", JSON),
    Column("day", Integer),
    Column("trace_id", String),
    Column("created_at", DateTime(timezone=True), default=now))

outcomes = Table("outcomes", md,
    Column("claim_id", String, primary_key=True),
    Column("outcome", String),             # confirmed | cleared
    Column("source", String),              # referral | audit | employer_report | tip
    Column("closed_day", Integer))

proposals = Table("proposals", md,
    Column("proposal_id", String, primary_key=True),
    Column("kind", String),
    Column("rule_id", String),
    Column("draft", JSON),                 # the change: when, added, support...
    Column("rationale", Text),
    Column("backtest_before", JSON),
    Column("backtest_after", JSON),
    Column("dev_before", JSON),
    Column("dev_after", JSON),
    Column("expected_live_before", Float),
    Column("expected_live_after", Float),
    Column("net_benefit", Float),
    Column("signature", Text),
    Column("pack_version", Integer),
    Column("status", String, index=True),  # pending | approved | rejected | superseded
    Column("proposed_day", Integer),
    Column("decided_day", Integer),
    Column("decided_by", String),
    Column("reason", Text),
    Column("published_version", Integer),
    Column("healing", JSON),
    Column("created_at", DateTime(timezone=True), default=now),
    Column("decided_at", DateTime(timezone=True)))

backtests = Table("backtests", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("proposal_id", String, index=True),
    Column("dataset", String),
    Column("dataset_hash", String),
    Column("precision", Float),
    Column("recall", Float),
    Column("decoy_rate", Float),
    Column("fairness_ratio", Float))

audit_receipts = Table("audit_receipts", md,
    Column("receipt_id", Integer, primary_key=True, autoincrement=True),
    Column("action", String, index=True),
    Column("actor", String),
    Column("before", JSON),
    Column("after", JSON),
    Column("trace_id", String),
    Column("day", Integer),
    Column("at", DateTime(timezone=True), default=now))

golden_labels = Table("golden_labels", md,
    Column("claim_id", String, primary_key=True),
    Column("split", String, index=True),
    Column("is_fraud", Boolean),
    Column("pattern", String),
    Column("is_decoy", Boolean),
    Column("rationale", Text),
    Column("version", String))

memory_files = Table("memory_files", md,
    Column("path", String, primary_key=True),
    Column("content", Text),
    Column("version", Integer, default=1),
    Column("updated_at", DateTime(timezone=True), default=now))

traces = Table("traces", md,
    Column("trace_id", String, primary_key=True),
    Column("kind", String, index=True),    # scoring | nightly | publish | replay
    Column("started_at", DateTime(timezone=True), default=now),
    Column("ended_at", DateTime(timezone=True)),
    Column("spans", JSON),
    Column("status", String))

daily_metrics = Table("daily_metrics", md,
    Column("day", Integer, primary_key=True),
    Column("claims", Integer),
    Column("referrals", Integer),
    Column("digest", Integer),
    Column("pack", Integer),
    Column("labelled", Integer),
    Column("proposals", Integer))

drift_alerts = Table("drift_alerts", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("day", Integer),
    Column("rule_id", String),
    Column("hits", Integer),
    Column("mean_30d", Float))

kv = Table("kv", md,
    Column("key", String, primary_key=True),
    Column("value", JSON))


def engine(url: str | None = None):
    url = url or os.environ.get("DATABASE_URL", "sqlite:///vigil.db")
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    eng = create_engine(url, pool_pre_ping=True, future=True)
    if url.startswith("sqlite"):
        @event.listens_for(eng, "connect")
        def _fk(dbapi_conn, _):
            dbapi_conn.execute("PRAGMA journal_mode=WAL")
    return eng


def init(eng):
    md.create_all(eng)
    # additive migration for databases created before the healing column existed
    from sqlalchemy import inspect, text
    cols = {c["name"] for c in inspect(eng).get_columns("proposals")}
    if "healing" not in cols:
        with eng.begin() as conn:
            conn.execute(text("ALTER TABLE proposals ADD COLUMN healing JSON"))
