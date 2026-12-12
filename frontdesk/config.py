"""Vertical + tenant configuration.

A *vertical* (verticals/<id>.json) describes a line of business: what to ask a
new enquiry, how to score it, what the owner's lead card shows, which follow-ups
exist and which hard rules the AI must never break.

A *tenant* (tenants/<id>.json) is one paying client: business facts, the FAQ the
AI may answer from, the owner's WhatsApp number and whether replies need the
owner's approval (shadow mode).

Adding a client = writing a tenant file. Adding a niche = writing a vertical
file. Neither needs code.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parent.parent
VERTICALS_DIR = ROOT / "verticals"
TENANTS_DIR = ROOT / "tenants"

Lang = Literal["en", "hi", "mr"]


class Question(BaseModel):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    ask: dict[Lang, str]                 # the question, per language
    required: bool = False               # lead card shows "missing" if absent
    choices: list[str] | None = None     # optional fixed answers

    @field_validator("ask")
    @classmethod
    def _english_required(cls, v: dict) -> dict:
        if "en" not in v:
            raise ValueError("every question needs an English version")
        return v


class Signal(BaseModel):
    """One scoring rule: if the field matches, add points."""
    field: str
    when: Literal["present", "in"] = "present"
    values: list[str] | None = None      # for when == "in" (case-insensitive)
    points: int

    @model_validator(mode="after")
    def _values_for_in(self) -> "Signal":
        if self.when == "in" and not self.values:
            raise ValueError(f"signal on '{self.field}': when='in' needs values")
        return self


class Scoring(BaseModel):
    signals: list[Signal]
    hot_at: int
    warm_at: int

    @model_validator(mode="after")
    def _thresholds(self) -> "Scoring":
        if self.warm_at >= self.hot_at:
            raise ValueError("warm_at must be lower than hot_at")
        return self


class Followup(BaseModel):
    key: str
    after_hours: int = Field(gt=0)       # hours after the trigger
    trigger: str                         # e.g. "visit_booked", "no_reply"
    message: dict[Lang, str]

    @model_validator(mode="after")
    def _inside_window(self) -> "Followup":
        # WhatsApp only allows free-form messages within 24 h of the customer's
        # last message; later nudges would need an approved template.
        if self.trigger == "no_reply" and self.after_hours > 23:
            raise ValueError("no_reply follow-ups must fire within 23 hours (24-hour window)")
        return self


class Vertical(BaseModel):
    id: str
    name: str
    lead_noun: str                       # "buyer", "parent" — used on the card
    questions: list[Question]
    scoring: Scoring
    card_fields: list[str]
    followups: list[Followup] = []
    hard_rules: list[str]
    handoff_keywords: list[str]          # any of these -> a human replies

    @model_validator(mode="after")
    def _references_exist(self) -> "Vertical":
        keys = {q.key for q in self.questions}
        if len(keys) != len(self.questions):
            raise ValueError("question keys must be unique")
        for s in self.scoring.signals:
            if s.field not in keys:
                raise ValueError(f"scoring field '{s.field}' is not a question key")
        for f in self.card_fields:
            if f not in keys:
                raise ValueError(f"card field '{f}' is not a question key")
        if not self.hard_rules:
            raise ValueError("a vertical needs at least one hard rule")
        return self


class FAQ(BaseModel):
    q: str
    a: str


class Tenant(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9-]+$")
    business_name: str
    vertical: str
    city: str
    owner_name: str
    owner_whatsapp: str = Field(pattern=r"^91\d{10}$")   # E.164 without '+'
    languages: list[Lang] = ["en"]
    mode: Literal["shadow", "auto"] = "shadow"
    facts: list[str]                     # short true statements about the business
    faq: list[FAQ]
    not_offered: list[str] = []          # things the AI must never claim

    @field_validator("faq")
    @classmethod
    def _faq_not_empty(cls, v: list[FAQ]) -> list[FAQ]:
        if not v:
            raise ValueError("a tenant needs at least one FAQ entry")
        return v


def _read(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def load_vertical(vertical_id: str, base: Path = VERTICALS_DIR) -> Vertical:
    return Vertical.model_validate(_read(base / f"{vertical_id}.json"))


def load_tenant(
    tenant_id: str,
    base: Path = TENANTS_DIR,
    verticals: Path = VERTICALS_DIR,
) -> tuple[Tenant, Vertical]:
    tenant = Tenant.model_validate(_read(base / f"{tenant_id}.json"))
    vertical = load_vertical(tenant.vertical, verticals)
    return tenant, vertical
