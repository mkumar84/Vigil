"""Versioned rule packs and a safe evaluator.

A rule's `when` is a tree of {all: [...]}, {any: [...]} and leaf conditions
{feature, op, value}. Nothing is evaluated as code, so a rule pack can't run
anything it shouldn't.
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import yaml

OPS = {
    "<=": lambda a, b: a <= b,
    "<": lambda a, b: a < b,
    ">=": lambda a, b: a >= b,
    ">": lambda a, b: a > b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    "between": lambda a, b: b[0] <= a <= b[1],
}

REFERRAL_THRESHOLD = 0.5


class RuleError(ValueError):
    pass


def validate_when(node, features: set[str] | None = None):
    if not isinstance(node, dict):
        raise RuleError("condition must be a mapping")
    if "all" in node or "any" in node:
        key = "all" if "all" in node else "any"
        if not isinstance(node[key], list) or not node[key]:
            raise RuleError(f"'{key}' needs a non-empty list")
        for ch in node[key]:
            validate_when(ch, features)
        return
    if set(node) != {"feature", "op", "value"}:
        raise RuleError(f"leaf needs feature, op, value: {node}")
    if node["op"] not in OPS:
        raise RuleError(f"unknown op {node['op']}")
    if features is not None and node["feature"] not in features:
        raise RuleError(f"unknown feature {node['feature']}")


def holds(node, f: dict) -> bool:
    if "all" in node:
        return all(holds(n, f) for n in node["all"])
    if "any" in node:
        return any(holds(n, f) for n in node["any"])
    v = f.get(node["feature"])
    if v is None:
        return False
    return OPS[node["op"]](v, node["value"])


def leaf_features(node) -> list[str]:
    if "all" in node or "any" in node:
        out = []
        for ch in node.get("all", node.get("any")):
            out += leaf_features(ch)
        return out
    return [node["feature"]]


@dataclass
class RulePack:
    version: int
    rules: list[dict]
    parent_version: int | None = None
    approved_by: str | None = None
    note: str = ""

    @classmethod
    def load(cls, path: str | Path) -> "RulePack":
        d = yaml.safe_load(Path(path).read_text())
        return cls.from_dict(d)

    @classmethod
    def from_dict(cls, d: dict) -> "RulePack":
        for r in d["rules"]:
            for k in ("id", "name", "when", "weight", "reason"):
                if k not in r:
                    raise RuleError(f"rule missing {k}")
            validate_when(r["when"])
            if not 0 < float(r["weight"]) <= 1:
                raise RuleError("weight must be in (0, 1]")
        return cls(d["version"], d["rules"], d.get("parent_version"), d.get("approved_by"), d.get("note", ""))

    def to_dict(self) -> dict:
        return {"version": self.version, "parent_version": self.parent_version,
                "approved_by": self.approved_by, "note": self.note, "rules": self.rules}

    def to_yaml(self) -> str:
        return yaml.safe_dump(self.to_dict(), sort_keys=False, allow_unicode=True)

    @property
    def hash(self) -> str:
        return hashlib.sha256(json.dumps(self.rules, sort_keys=True).encode()).hexdigest()[:16]

    def clone(self) -> "RulePack":
        return RulePack(self.version, copy.deepcopy(self.rules), self.parent_version, self.approved_by, self.note)

    def rule(self, rule_id: str) -> dict | None:
        return next((r for r in self.rules if r["id"] == rule_id), None)
