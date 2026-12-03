import pytest

from backend.app.core.rate_limit import rate_limiter


@pytest.fixture(autouse=True)
def reset_rate_limiter_between_tests():
    """Keep sliding-window rate limits isolated across tests."""
    rate_limiter.reset()
    yield
    rate_limiter.reset()

