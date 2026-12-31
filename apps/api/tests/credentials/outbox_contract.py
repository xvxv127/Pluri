"""Shared outbox-store contract. Importable by memory and Postgres tests."""

from __future__ import annotations

import pytest

from pluri_api.credentials.outbox import OutboxDraft

NOW = 1_000
ECHO = "must-not-appear-in-the-error"


def draft(
    *,
    dedupe_key: str = "notice-1",
    kind: str = "NOTICE",
    payload_kind: str = "AGENT_EXPIRING_SOON",
    severity: str | None = None,
    detail: dict | None = None,
    user_id: str = "user-1",
) -> OutboxDraft:
    return OutboxDraft(
        kind=kind,
        dedupe_key=dedupe_key,
        user_id=user_id,
        payload_kind=payload_kind,
        severity=severity,
        detail={"days_left": 7} if detail is None else detail,
    )


async def check_enqueue_dedupe(store) -> None:
    first = await store.enqueue(draft(), NOW)
    assert first is True
    second = await store.enqueue(draft(detail={"days_left": 1}), NOW + 5)
    assert second is False
    due = await store.list_due(NOW, 10)
    assert len(due) == 1
    assert due[0].dedupe_key == "notice-1"
    assert due[0].detail == {"days_left": 7}
    assert due[0].status == "PENDING"
    assert due[0].attempts == 0
    assert due[0].created_ms == NOW
    assert due[0].next_attempt_ms == NOW
    assert due[0].sent_ms is None


async def check_list_due_order_and_limit(store) -> None:
    await store.enqueue(draft(dedupe_key="later"), NOW + 20)
    await store.enqueue(draft(dedupe_key="earlier"), NOW)
    await store.enqueue(draft(dedupe_key="middle"), NOW + 10)
    due = await store.list_due(NOW + 20, 2)
    assert [item.dedupe_key for item in due] == ["earlier", "middle"]
    later = await store.list_due(NOW + 19, 10)
    assert [item.dedupe_key for item in later] == ["earlier", "middle"]
    with pytest.raises(ValueError, match="limit must be between 1 and 200"):
        await store.list_due(NOW, 0)
    with pytest.raises(ValueError, match="limit must be between 1 and 200"):
        await store.list_due(NOW, 201)


async def check_mark_sent_final(store) -> None:
    await store.enqueue(draft(), NOW)
    due = await store.list_due(NOW, 1)
    item_id = due[0].id
    await store.mark_sent(item_id, NOW + 1)
    assert await store.list_due(NOW + 1, 10) == []
    await store.mark_sent(item_id, NOW + 2)
    await store.record_failure(item_id, NOW + 50, 3)
    assert await store.list_due(NOW + 50, 10) == []
    again = await store.enqueue(draft(), NOW + 3)
    assert again is False


async def check_record_failure_reaches_max_attempts(store) -> None:
    await store.enqueue(draft(), NOW)
    item_id = (await store.list_due(NOW, 1))[0].id
    await store.record_failure(item_id, NOW + 10, 2)
    due = await store.list_due(NOW + 10, 10)
    assert len(due) == 1
    assert due[0].status == "PENDING"
    assert due[0].attempts == 1
    assert due[0].next_attempt_ms == NOW + 10
    await store.record_failure(item_id, NOW + 20, 2)
    assert await store.list_due(NOW + 20, 10) == []
    await store.record_failure(item_id, NOW + 30, 4)
    due = await store.list_due(NOW + 30, 10)
    assert len(due) == 1
    assert due[0].status == "PENDING"
    assert due[0].attempts == 3
    assert due[0].next_attempt_ms == NOW + 30


async def check_sent_row_untouched(store) -> None:
    await store.enqueue(draft(), NOW)
    item_id = (await store.list_due(NOW, 1))[0].id
    await store.mark_sent(item_id, NOW + 1)
    await store.record_failure(item_id, NOW + 99, 1)
    assert await store.list_due(NOW + 99, 10) == []
    assert await store.enqueue(draft(detail={"days_left": 0}), NOW + 2) is False


async def check_bad_detail_rejected(store) -> None:
    with pytest.raises(ValueError, match="detail is not allowed") as extra:
        await store.enqueue(draft(detail={"email": ECHO}), NOW)
    assert ECHO not in str(extra.value)
    with pytest.raises(ValueError, match="detail is not allowed") as flag:
        await store.enqueue(draft(detail={"days_left": True}), NOW)
    assert "True" not in str(flag.value)
    huge = {"count": 1, "window_s": 1, "days_left": int("9" * 2100)}
    with pytest.raises(ValueError, match="detail is not allowed") as size:
        await store.enqueue(draft(detail=huge), NOW)
    assert "9" * 20 not in str(size.value)
    assert await store.list_due(NOW, 10) == []


SHARED_CHECKS = [
    check_enqueue_dedupe,
    check_list_due_order_and_limit,
    check_mark_sent_final,
    check_record_failure_reaches_max_attempts,
    check_sent_row_untouched,
    check_bad_detail_rejected,
]
