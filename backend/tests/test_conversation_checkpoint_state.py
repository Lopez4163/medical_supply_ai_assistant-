from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.agents.conversation_state import (
    MAX_REQUEST_CONTEXTS,
    ConversationCheckpointState,
    PendingAction,
    RequestContext,
    activate_request_context,
    cancel_pending_action,
    confirm_pending_action,
    create_pending_action,
    create_request_context,
    empty_conversation_state,
    expire_pending_action,
    invalidate_pending_action,
    resume_request_context,
    update_request_context,
)


def test_context_creation_activation_and_lru_eviction_preserve_active_context() -> None:
    session_id = uuid4()
    state = empty_conversation_state(session_id=session_id)
    contexts = [RequestContext(topic=f"topic {index}") for index in range(MAX_REQUEST_CONTEXTS)]
    for context in contexts:
        state = create_request_context(state, context)

    state = activate_request_context(state, contexts[0].id)
    state = resume_request_context(state, contexts[1].id)
    replacement = RequestContext(topic="replacement")
    state = create_request_context(state, replacement)

    assert len(state.requests) == MAX_REQUEST_CONTEXTS
    assert state.active_request_id == replacement.id
    assert contexts[0].id in state.requests
    assert contexts[1].id in state.requests
    assert contexts[2].id not in state.requests
    assert state.request_order[-1] == replacement.id


def test_context_update_moves_context_to_lru_tail_without_mutating_other_contexts() -> None:
    state = empty_conversation_state(session_id=uuid4())
    first = RequestContext(topic="gloves")
    second = RequestContext(topic="shipping")
    state = create_request_context(state, first)
    state = create_request_context(state, second)

    updated = RequestContext(id=first.id, topic="gloves", selected_sku="PPE-NIT-M")
    result = update_request_context(state, updated)

    assert result.active_request_id == first.id
    assert result.requests[first.id].selected_sku == "PPE-NIT-M"
    assert result.requests[second.id].model_copy(update={"summary": None}) == second
    assert result.requests[second.id].summary is not None


def test_eviction_clears_a_pending_action_owned_by_the_evicted_context() -> None:
    session_id = uuid4()
    state = empty_conversation_state(session_id=session_id)
    contexts = [RequestContext(topic=f"topic {index}") for index in range(MAX_REQUEST_CONTEXTS)]
    for context in contexts:
        state = create_request_context(state, context)
    assert state.active_request_id == contexts[-1].id
    state = create_pending_action(
        state,
        PendingAction(
            originating_request_id=contexts[-1].id,
            guest_session_id=session_id,
            originating_client_message_id=uuid4(),
            kind="clarification",
            expires_at=datetime.now(UTC) + timedelta(minutes=1),
        ),
    )
    for context in contexts[:-1]:
        state = activate_request_context(state, context.id)

    result = create_request_context(state, RequestContext(topic="replacement"))

    assert contexts[-1].id not in result.requests
    assert result.pending_action is None


def test_pending_actions_are_session_and_request_bound_and_can_become_terminal() -> None:
    session_id = uuid4()
    state = create_request_context(
        empty_conversation_state(session_id=session_id), RequestContext(topic="quote")
    )
    assert state.active_request_id is not None
    now = datetime.now(UTC)
    action = PendingAction(
        originating_request_id=state.active_request_id,
        guest_session_id=session_id,
        originating_client_message_id=uuid4(),
        kind="quote_review",
        expires_at=now + timedelta(minutes=1),
        review_content_digest="a" * 64,
        quote_version=3,
    )
    pending = create_pending_action(state, action, now=now)
    assert pending.pending_action == action
    assert cancel_pending_action(pending, request_id=uuid4()) == pending
    cancelled = cancel_pending_action(pending, request_id=state.active_request_id).pending_action
    invalidated = invalidate_pending_action(
        pending, request_id=state.active_request_id
    ).pending_action
    expired = expire_pending_action(pending, now=now + timedelta(minutes=2)).pending_action
    assert cancelled is not None and cancelled.status == "cancelled"
    assert invalidated is not None and invalidated.status == "invalidated"
    assert expired is not None and expired.status == "expired"


def test_confirmation_is_bound_to_the_active_request_and_one_accepted_turn() -> None:
    session_id = uuid4()
    state = create_request_context(
        empty_conversation_state(session_id=session_id), RequestContext(topic="quote")
    )
    assert state.active_request_id is not None
    action = PendingAction(
        originating_request_id=state.active_request_id,
        guest_session_id=session_id,
        originating_client_message_id=uuid4(),
        kind="quote_review",
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    pending = create_pending_action(state, action)
    confirmation_id = uuid4()
    confirmed = confirm_pending_action(
        pending,
        request_id=state.active_request_id,
        accepted_client_message_id=confirmation_id,
    )
    assert confirmed.pending_action is not None
    assert confirmed.pending_action.confirmation_client_message_id == confirmation_id
    with pytest.raises(ValueError, match="different confirmation"):
        confirm_pending_action(
            confirmed,
            request_id=state.active_request_id,
            accepted_client_message_id=uuid4(),
        )


def test_pending_actions_reject_foreign_or_expired_bindings() -> None:
    state = create_request_context(
        empty_conversation_state(session_id=uuid4()), RequestContext(topic="support")
    )
    assert state.active_request_id is not None
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="session"):
        create_pending_action(
            state,
            PendingAction(
                originating_request_id=state.active_request_id,
                guest_session_id=uuid4(),
                originating_client_message_id=uuid4(),
                kind="support_review",
                expires_at=now + timedelta(minutes=1),
            ),
            now=now,
        )
    with pytest.raises(ValueError, match="expired"):
        create_pending_action(
            state,
            PendingAction(
                originating_request_id=state.active_request_id,
                guest_session_id=state.session_id,
                originating_client_message_id=uuid4(),
                kind="support_review",
                expires_at=now,
            ),
            now=now,
        )


def test_state_rejects_raw_review_token_fields_and_invalid_lru() -> None:
    session_id = uuid4()
    context = RequestContext(topic="catalog")
    with pytest.raises(ValidationError):
        PendingAction.model_validate(
            {
                "originating_request_id": str(context.id),
                "guest_session_id": str(session_id),
                "originating_client_message_id": str(uuid4()),
                "kind": "quote_review",
                "expires_at": datetime.now(UTC).isoformat(),
                "review_token": "must-not-persist",
            }
        )
    token_free = PendingAction(
        originating_request_id=context.id,
        guest_session_id=session_id,
        originating_client_message_id=uuid4(),
        kind="quote_review",
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
    ).model_dump_json()
    assert "review_token" not in token_free
    assert "must-not-persist" not in token_free
    with pytest.raises(ValidationError, match="Request order"):
        ConversationCheckpointState(
            session_id=session_id,
            active_request_id=context.id,
            requests={context.id: context},
            request_order=(),
        )
