"""Lead scoring and the owner's WhatsApp lead card."""
from __future__ import annotations

from typing import Literal

from frontdesk.config import Vertical

Heat = Literal["hot", "warm", "cold"]
HEAT_LABEL = {"hot": "🔥 Hot", "warm": "🟡 Warm", "cold": "⚪ Cold"}


def score(fields: dict[str, str], vertical: Vertical) -> tuple[int, Heat]:
    pts = 0
    for s in vertical.scoring.signals:
        val = (fields.get(s.field) or "").strip()
        if not val:
            continue
        if s.when == "present":
            pts += s.points
        elif val.lower() in {v.lower() for v in s.values or []}:
            pts += s.points
    heat: Heat = "hot" if pts >= vertical.scoring.hot_at else "warm" if pts >= vertical.scoring.warm_at else "cold"
    return pts, heat


def _label(key: str) -> str:
    return key.replace("_", " ").capitalize()


def mask_phone(number: str) -> str:
    return number if len(number) < 6 else f"{number[:2]} {number[2:7]} {number[7:]}"


def lead_card(fields: dict[str, str], customer: str, vertical: Vertical,
              profile_name: str | None = None, note: str = "") -> str:
    """Plain-text card (WhatsApp body limit 1024 for button messages is respected by the caller)."""
    pts, heat = score(fields, vertical)
    name = fields.get("name") or fields.get("parent_name") or profile_name or "Unknown"
    lines = [f"{HEAT_LABEL[heat]} {vertical.lead_noun} lead: {name}", f"📞 +{mask_phone(customer)}"]
    required = {q.key for q in vertical.questions if q.required}
    for key in vertical.card_fields:
        if key in ("name", "parent_name"):
            continue
        val = fields.get(key)
        if val:
            lines.append(f"• {_label(key)}: {val}")
        elif key in required:
            lines.append(f"• {_label(key)}: (not yet asked)")
    if note:
        lines.append(f"ℹ️ {note}")
    lines.append(f"Score {pts} · reply on WhatsApp within the hour")
    return "\n".join(lines)
