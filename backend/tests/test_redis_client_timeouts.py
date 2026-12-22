"""I-90: every long-lived Redis client has socket timeouts, so a stalled Redis
fails fast (RedisError -> each caller's fail-closed path) instead of hanging a
worker that may be holding a database connection. No Redis is contacted."""

from __future__ import annotations

from unittest.mock import MagicMock

from app.core.config import REDIS_SOCKET_TIMEOUT_SECONDS, Settings
from app.modules.personalization.budget import RedisRpmLimiter
from app.modules.rate_limit.controller import RateController
from app.modules.rate_limit.limiter import RedisRateLimiter


def _kwargs(client) -> dict:
    return client.connection_pool.connection_kwargs


def _assert_timeouts(client) -> None:
    kwargs = _kwargs(client)
    assert kwargs["socket_timeout"] == REDIS_SOCKET_TIMEOUT_SECONDS == 5.0
    assert kwargs["socket_connect_timeout"] == REDIS_SOCKET_TIMEOUT_SECONDS


def test_rate_limiter_redis_client_has_timeouts() -> None:
    _assert_timeouts(RedisRateLimiter(settings=Settings.current())._client)


def test_rate_controller_redis_client_has_timeouts() -> None:
    _assert_timeouts(RateController(MagicMock(), settings=Settings.current())._redis)


def test_personalization_budget_redis_client_has_timeouts() -> None:
    budget = RedisRpmLimiter(redis_url="redis://localhost:6379/0", limit_per_minute=5)
    _assert_timeouts(budget._client)
