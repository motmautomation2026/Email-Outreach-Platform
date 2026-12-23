"""A send to several recipients uses that many units of a mailbox's rolling
cap (ADR-0027 D7): reservation, release and the recovery rebuild."""

from __future__ import annotations

from datetime import UTC, datetime

import fakeredis
import pytest

from app.modules.rate_limit import key_builder
from app.modules.rate_limit.limiter import RedisRateLimiter
from app.modules.rate_limit.schemas import (
    RateLimitDenied,
    RatePolicySpec,
    RateReservationRequest,
    RateScopeKind,
)
from tests.test_rate_controller import _controller


@pytest.fixture
def client() -> fakeredis.FakeStrictRedis:
    c = fakeredis.FakeStrictRedis(decode_responses=True)
    c.set("rl:generation", "1")
    c.set("rl:status", "READY")
    return c


def _policy(kind: RateScopeKind, key: str, limit: int) -> RatePolicySpec:
    return RatePolicySpec(
        kind=kind,
        source_id=f"p-{key}",
        scope_key=key,
        unit="MESSAGE",
        window_seconds=86400,
        limit_value=limit,
    )


MAILBOX = _policy(RateScopeKind.MAILBOX, "mb1", 5)
CAMPAIGN = _policy(RateScopeKind.CAMPAIGN, "c1", 2)


def _bucket(policy: RatePolicySpec) -> str:
    return key_builder.bucket_key(
        policy.kind, policy.scope_key, policy.unit, policy.window_seconds
    )


def _reserve(limiter: RedisRateLimiter, mid: str, recipients: int, *policies):
    request = RateReservationRequest(
        message_id=mid, recipients=recipients, policies=policies
    )
    return limiter.reserve(request, expected_generation=1)


def test_quantity_per_kind() -> None:
    request = RateReservationRequest(message_id="m", recipients=3)
    assert request.quantity_for(RateScopeKind.MAILBOX) == 3
    assert request.quantity_for(RateScopeKind.PROVIDER) == 3
    assert request.quantity_for(RateScopeKind.PROVIDER_ACCOUNT) == 3
    assert request.quantity_for(RateScopeKind.CAMPAIGN) == 1
    assert request.quantity_for(RateScopeKind.WORKSPACE) == 1


def test_mailbox_counts_recipients_campaign_counts_emails(client) -> None:
    limiter = RedisRateLimiter(client=client)
    _reserve(limiter, "m1", 3, MAILBOX, CAMPAIGN)
    assert client.zcard(_bucket(MAILBOX)) == 3
    assert client.zcard(_bucket(CAMPAIGN)) == 1
    # 3 used of 5: another 3-recipient email does not fit, a 2-recipient one does.
    with pytest.raises(RateLimitDenied) as exc:
        _reserve(limiter, "m2", 3, MAILBOX)
    assert exc.value.denial.failing_kind == RateScopeKind.MAILBOX
    _reserve(limiter, "m3", 2, MAILBOX)
    assert client.zcard(_bucket(MAILBOX)) == 5


def test_release_returns_every_recipient_unit(client) -> None:
    limiter = RedisRateLimiter(client=client)
    reservation = _reserve(limiter, "m1", 4, MAILBOX)
    assert client.zcard(_bucket(MAILBOX)) == 4
    limiter.release(reservation.reservation_id)
    assert client.zcard(_bucket(MAILBOX)) == 0


def test_single_recipient_keeps_the_same_member_as_before(client) -> None:
    limiter = RedisRateLimiter(client=client)
    reservation = _reserve(limiter, "m1", 1, MAILBOX)
    assert client.zrange(_bucket(MAILBOX), 0, -1) == [reservation.reservation_id]


def test_recovery_rebuild_restores_every_recipient_unit() -> None:
    redis_client = fakeredis.FakeStrictRedis(decode_responses=True)
    controller, repository = _controller(redis_client)
    repository.list_open_tenant_policies.return_value = [
        {"id": "tp-1", "kind": "MAILBOX", "workspace_id": "w", "campaign_id": None,
         "mailbox_id": "mb1", "window_seconds": 86400}
    ]
    repository.list_recent_capacity_debit_scopes.return_value = [
        {"rate_scope_id": None, "tenant_rate_policy_id": "tp-1", "unit": "MESSAGE",
         "quantity": 3, "authorized_at": datetime.now(UTC), "window_kind": "ROLLING",
         "reservation_id": "res-1"}
    ]
    controller.bootstrap()
    bucket = key_builder.bucket_key(RateScopeKind.MAILBOX, "mb1", "MESSAGE", 86400)
    assert redis_client.zcard(bucket) == 3


def test_recovery_rebuild_counts_a_campaign_scope_once() -> None:
    """Every scope row of a debit carries its recipient count (the FK to
    capacity_debits requires it); the campaign scope still counts one email."""
    redis_client = fakeredis.FakeStrictRedis(decode_responses=True)
    controller, repository = _controller(redis_client)
    repository.list_open_tenant_policies.return_value = [
        {"id": "tp-2", "kind": "CAMPAIGN", "workspace_id": "w", "campaign_id": "c1",
         "mailbox_id": None, "window_seconds": 86400}
    ]
    repository.list_recent_capacity_debit_scopes.return_value = [
        {"rate_scope_id": None, "tenant_rate_policy_id": "tp-2", "unit": "MESSAGE",
         "quantity": 3, "authorized_at": datetime.now(UTC), "window_kind": "ROLLING",
         "reservation_id": "res-2"}
    ]
    controller.bootstrap()
    bucket = key_builder.bucket_key(RateScopeKind.CAMPAIGN, "c1", "MESSAGE", 86400)
    assert redis_client.zcard(bucket) == 1
