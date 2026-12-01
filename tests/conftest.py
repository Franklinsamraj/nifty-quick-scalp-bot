import pytest

from quick_scalp_live import tick_age


@pytest.fixture(autouse=True)
def _fresh_tick_age():
    """Each test starts with a fresh tick (the age is module-wide, set by the runner's queue)."""
    tick_age.set_age(0.0)
    yield
    tick_age.set_age(0.0)
