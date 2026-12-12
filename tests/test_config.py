import json

import pytest
from pydantic import ValidationError

from frontdesk.config import VERTICALS_DIR, TENANTS_DIR, Vertical, load_tenant, load_vertical


@pytest.mark.parametrize("vid", ["real_estate", "coaching"])
def test_shipped_verticals_load(vid):
    v = load_vertical(vid)
    assert v.id == vid
    assert v.hard_rules
    assert all("en" in q.ask for q in v.questions)


@pytest.mark.parametrize("vid", ["real_estate", "coaching"])
def test_every_question_has_marathi_and_hindi(vid):
    v = load_vertical(vid)
    for q in v.questions:
        assert {"en", "hi", "mr"} <= set(q.ask), q.key
    for f in v.followups:
        assert {"en", "hi", "mr"} <= set(f.message), f.key


@pytest.mark.parametrize("tid", ["demo-broker", "demo-coaching"])
def test_shipped_tenants_load(tid):
    tenant, vertical = load_tenant(tid)
    assert tenant.mode == "shadow"            # every client starts in shadow mode
    assert vertical.id == tenant.vertical


def test_all_tenant_files_valid():
    for path in TENANTS_DIR.glob("*.json"):
        load_tenant(path.stem)


def _base():
    return json.loads((VERTICALS_DIR / "real_estate.json").read_text(encoding="utf-8"))


def test_scoring_field_must_be_a_question():
    data = _base()
    data["scoring"]["signals"].append({"field": "nope", "points": 1})
    with pytest.raises(ValidationError, match="not a question key"):
        Vertical.model_validate(data)


def test_card_field_must_be_a_question():
    data = _base()
    data["card_fields"].append("nope")
    with pytest.raises(ValidationError, match="not a question key"):
        Vertical.model_validate(data)


def test_in_signal_needs_values():
    data = _base()
    data["scoring"]["signals"].append({"field": "budget", "when": "in", "points": 1})
    with pytest.raises(ValidationError, match="needs values"):
        Vertical.model_validate(data)


def test_thresholds_ordered():
    data = _base()
    data["scoring"]["warm_at"] = data["scoring"]["hot_at"]
    with pytest.raises(ValidationError, match="warm_at"):
        Vertical.model_validate(data)


def test_hard_rules_required():
    data = _base()
    data["hard_rules"] = []
    with pytest.raises(ValidationError, match="hard rule"):
        Vertical.model_validate(data)


def test_duplicate_question_keys_rejected():
    data = _base()
    data["questions"].append(data["questions"][0])
    with pytest.raises(ValidationError, match="unique"):
        Vertical.model_validate(data)


def test_owner_number_format(tmp_path):
    t = json.loads((TENANTS_DIR / "demo-broker.json").read_text(encoding="utf-8"))
    t["owner_whatsapp"] = "+91 98220 00000"
    (tmp_path / "bad.json").write_text(json.dumps(t), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_tenant("bad", base=tmp_path)
