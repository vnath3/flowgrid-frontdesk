import pytest

from frontdesk.desk import FrontDesk
from frontdesk.store import Store


@pytest.fixture
def make(tmp_path):
    from tests.test_desk import PNID, FakeWA

    def _make(llm, wa=None, mode="shadow"):
        wa = wa or FakeWA()
        desk = FrontDesk.from_map(wa, Store(tmp_path / "t.db"), llm, {PNID: "demo-broker"})
        desk.tenants[PNID].tenant = desk.tenants[PNID].tenant.model_copy(update={"mode": mode})
        return desk, wa
    return _make
