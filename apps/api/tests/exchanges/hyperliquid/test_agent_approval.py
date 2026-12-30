"""Agent approval outcomes. Fake info client. No network."""

from __future__ import annotations

import copy
from datetime import timedelta

import pytest
from tests.exchanges.hyperliquid.test_cancel import (
    _AGENT,
    _CLOCK,
    _KEY,
    _agents,
    _assert_safe,
    _session,
    _trading,
)

from pluri_api.domain.errors import ValidationFailed
from pluri_api.exchanges.hyperliquid.adapter import AgentApproval, AgentApprovalOutcome


def _blob(value: object) -> str:
    return f"{value!s}{value!r}"


async def test_check_agent_approval_approved_sets_valid_until_ms() -> None:
    adapter, info, *_rest = _trading()
    until = _CLOCK + timedelta(days=30)
    info.extra_agents = _agents(until)
    approval = await adapter.check_agent_approval(_session())
    assert approval.outcome is AgentApprovalOutcome.APPROVED
    assert approval.valid_until_ms == int(until.timestamp() * 1000)
    text = _blob(approval)
    assert _KEY not in text
    assert _AGENT.lower() not in text.lower()
    check = await adapter.validate_credentials(_session())
    assert check.ok is True
    _assert_safe(check)


async def test_missing_valid_until_fails_closed() -> None:
    adapter, info, *_rest = _trading()
    rows = _agents(_CLOCK + timedelta(days=30))
    row = copy.deepcopy(rows[0])
    assert isinstance(row, dict)
    del row["validUntil"]
    info.extra_agents = [row]
    approval = await adapter.check_agent_approval(_session())
    assert approval.outcome is AgentApprovalOutcome.NO_EXPIRY_INFO
    assert approval.valid_until_ms is None
    text = _blob(approval)
    assert _KEY not in text
    with pytest.raises(ValidationFailed, match="extraAgents response could not be read"):
        await adapter.validate_credentials(_session())


async def test_null_valid_until_fails_closed() -> None:
    adapter, info, *_rest = _trading()
    rows = _agents(_CLOCK + timedelta(days=30))
    row = copy.deepcopy(rows[0])
    assert isinstance(row, dict)
    row["validUntil"] = None
    info.extra_agents = [row]
    approval = await adapter.check_agent_approval(_session())
    assert approval.outcome is AgentApprovalOutcome.NO_EXPIRY_INFO
    with pytest.raises(ValidationFailed, match="extraAgents response could not be read"):
        await adapter.validate_credentials(_session())


async def test_check_agent_approval_other_outcomes() -> None:
    adapter, info, *_rest = _trading()
    info.extra_agents = _agents(_CLOCK + timedelta(days=30), address="0x" + "22" * 20)
    missing = await adapter.check_agent_approval(_session())
    assert missing.outcome is AgentApprovalOutcome.NOT_LISTED
    assert missing.valid_until_ms is None

    info.extra_agents = _agents(_CLOCK - timedelta(days=1))
    expired = await adapter.check_agent_approval(_session())
    assert expired.outcome is AgentApprovalOutcome.EXPIRED
    assert expired.valid_until_ms is None

    bad = await adapter.check_agent_approval(_session(secret="not-a-key"))
    assert bad.outcome is AgentApprovalOutcome.KEY_UNUSABLE

    other, other_info, *_rest = _trading()
    other_info.abstraction = "portfolio"
    other_info.extra_agents = _agents(_CLOCK + timedelta(days=30))
    mode = await other.check_agent_approval(_session())
    assert mode.outcome is AgentApprovalOutcome.ACCOUNT_MODE_UNSUPPORTED

    empty = AgentApproval(AgentApprovalOutcome.NOT_LISTED)
    assert _blob(empty) == "AgentApproval()AgentApproval()"
