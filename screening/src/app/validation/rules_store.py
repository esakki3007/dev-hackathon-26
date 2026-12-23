"""The Vision rules store: rule texts, SIT state guidance and Model CP table.

The data lives in rules/vision_rules.json, produced from the business workbook by
scripts/extract_rules.py (which records the workbook's SHA-256). The engine reads it from
here, so a rule or SIT change is a data change and the file shows where it came from."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

RULES_FILE = Path(__file__).parent / "rules" / "vision_rules.json"


@dataclass(frozen=True)
class RuleDef:
    rule_code: str
    topic: str
    text: str
    requirement_ref: str
    open_questions: tuple[str, ...]


@dataclass(frozen=True)
class SitState:
    rgo: str
    blank_fields: tuple[str, ...]  # VISBEN fields that must be blank for this situs state


@dataclass(frozen=True)
class RulesStore:
    version: str
    source_file: str
    source_sha256: str
    rules: tuple[RuleDef, ...]
    sit: dict[str, SitState]
    model_cp: dict[str, str]  # Model CP No -> vendor name

    def rule(self, code: str) -> RuleDef:
        return next(r for r in self.rules if r.rule_code == code)

    def model_cp_for_vendor(self, vendor: str | None) -> str | None:
        v = (vendor or "").strip().lower()
        return next((no for no, name in self.model_cp.items() if name.lower() == v), None)

    @property
    def origin(self) -> str:
        return f"{self.source_file} (sha256 {self.source_sha256[:12]})"


def load_rules(path: Path = RULES_FILE) -> RulesStore:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return RulesStore(
        version=raw["version"],
        source_file=raw["source_file"],
        source_sha256=raw["source_sha256"],
        rules=tuple(
            RuleDef(
                r["rule_code"],
                r["topic"],
                r["text"],
                r["requirement_ref"],
                tuple(r.get("open_questions", [])),
            )
            for r in raw["rules"]
        ),
        sit={
            k.upper(): SitState(v["rgo"], tuple(v["blank_fields"]))
            for k, v in raw["sit_state_rules"].items()
        },
        model_cp={k: v["vendor"] for k, v in raw["model_cp"].items()},
    )


@lru_cache
def get_rules() -> RulesStore:
    return load_rules()
