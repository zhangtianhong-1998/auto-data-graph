"""Budget deadlines only tighten and expired charges still release reservations."""
import pytest

from auto_data_graph.errors import BudgetExceeded
from auto_data_graph.runtime.budget import BudgetAllocator, Cost


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr('auto_data_graph.runtime.budget.time.monotonic', lambda: now[0])
    return now


def budget(seconds=0.02):
    return BudgetAllocator(Cost(db_cu=10, llm_calls=10, llm_tokens=1000000,
                                memory_bytes=1000000, seconds=seconds))


def test_charge_after_deadline_records_actual_cost_and_releases_reservation(clock):
    allocation = budget()
    allocation.reserve('probe', Cost(db_cu=2))
    clock[0] += 0.08
    with pytest.raises(BudgetExceeded, match='wall_time_budget_exhausted'):
        allocation.charge(Cost(db_cu=1), 'probe')
    assert allocation.used.db_cu == 1
    assert allocation.snapshot()['reserved'] == {}


def test_external_deadline_can_only_tighten_and_expiry_stops_admission(clock):
    allocation = budget(10)
    assert allocation.tighten_deadline(102.0) == 102.0
    assert allocation.tighten_deadline(109.0) == 102.0
    assert allocation.deadline_monotonic == 102.0
    assert allocation.remaining_seconds() == 2
    clock[0] = 102.0
    with pytest.raises(BudgetExceeded, match='wall_time_budget_exhausted'):
        allocation.admit(Cost(llm_calls=1))
    for value in (float('inf'), float('nan')):
        with pytest.raises(ValueError, match='invalid_budget_deadline'):
            allocation.tighten_deadline(value)
