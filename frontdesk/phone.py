"""Indian phone number normalising, shared by the desk and the missed-call handler."""
from __future__ import annotations

import re


def normalize_in(number: str) -> str | None:
    """Indian mobile -> 91XXXXXXXXXX. Accepts 0XXXXXXXXXX, +91..., 91..., 10 digits."""
    d = re.sub(r"\D", "", number or "")
    if len(d) == 11 and d.startswith("0"):
        d = d[1:]
    if len(d) == 10:
        d = "91" + d
    if len(d) == 12 and d.startswith("91") and d[2] in "6789":
        return d
    return None
