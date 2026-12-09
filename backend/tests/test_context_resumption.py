from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.agents.context_resumption import (
    ContextSelectionUnavailable,
    project_model_context,
    resume_context_from_text,
)
from app.agents.conversation_state import (
    MAX_CONTEXT_SUMMARY_CHARACTERS,
    MAX_RECENT_MESSAGES,
    CheckpointMessage,
    PendingAction,
    RequestContext,
    append_checkpoint_messages,
    confirm_pending_action,
    create_pending_action,
    create_request_context,
    empty_conversation_state,
)


def test_switching_context_selectively_creates_a_bounded_safe_summary() -> None:
    session_id = uuid4()
    state = create_request_context(
        empty_conversation_state(session_id=session_id),
        RequestContext(
            topic="Nitrile gloves for a clinic",
            selected_sku="PPE-NIT-M",
            requested_quantity=24,
            filters={"size": "medium", "review_token": "never-project"},
            unanswered_clarification="Do you need medium or large? " * 30,
        ),
    )
    state = create_request_context(state, RequestContext(topic="Wheelchair options"))
    glove_context = next(
        context for context in state.requests.values() if context.topic.startswith("Nitrile")
    )

    assert glove_context.summary is not None
    assert len(glove_context.summary) <= MAX_CONTEXT_SUMMARY_CHARACTERS
    assert "PPE-NIT-M" in glove_context.summary
    assert "review_token" not in glove_context.summary
    assert "never-project" not in glove_context.summary


def test_model_projection_excludes_protected_checkpoint_fields_and_bounds_messages() -> None:
    session_id = uuid4()
    state = create_request_context(
        empty_conversation_state(session_id=session_id, draft_quote_id=uuid4()),
        RequestContext(topic="Gloves", selected_sku="PPE-NIT-M"),
    )
    assert state.active_request_id is not None
    state = create_pending_action(
        state,
        PendingAction(
            originating_request_id=state.active_request_id,
            guest_session_id=session_id,
            originating_client_message_id=uuid4(),
            kind="quote_review",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            review_handle_id=uuid4(),
            review_content_digest="a" * 64,
            quote_version=4,
        ),
    )
    state = append_checkpoint_messages(
        state,
        *(CheckpointMessage(role="tool", content="internal tool output") for _ in range(2)),
        *(CheckpointMessage(role="user", content=f"message {index}") for index in range(20)),
    )

    projection = project_model_context(state, guest_session_id=session_id)
    serialized = projection.model_dump_json()

    assert len(state.messages) == MAX_RECENT_MESSAGES
    assert len(projection.messages) == 6
    assert all(message.role in {"user", "assistant"} for message in projection.messages)
    for protected_field in (
        "review_handle_id",
        "originating_client_message_id",
        "quote_version",
        "draft_quote_id",
        "session_id",
        "pending_action",
    ):
        assert protected_field not in serialized


def test_unambiguous_resumption_moves_context_to_lru_tail_and_preserves_draft() -> None:
    session_id = uuid4()
    draft_id = uuid4()
    state = create_request_context(
        empty_conversation_state(session_id=session_id, draft_quote_id=draft_id),
        RequestContext(topic="Nitrile gloves", selected_sku="PPE-NIT-M"),
    )
    gloves_id = state.active_request_id
    state = create_request_context(state, RequestContext(topic="Wheelchair options"))

    result = resume_context_from_text(
        state, guest_session_id=session_id, text="Go back to the gloves we discussed."
    )

    assert result.status == "resumed"
    assert result.state.active_request_id == gloves_id
    assert result.state.request_order[-1] == gloves_id
    assert result.state.draft_quote_id == draft_id


def test_ambiguous_reference_requires_clarification_without_changing_active_context() -> None:
    session_id = uuid4()
    state = create_request_context(
        empty_conversation_state(session_id=session_id), RequestContext(topic="Wheelchair rental")
    )
    state = create_request_context(state, RequestContext(topic="Wheelchair accessories"))
    state = create_request_context(state, RequestContext(topic="Shipping details"))
    active_id = state.active_request_id

    result = resume_context_from_text(
        state, guest_session_id=session_id, text="What about the wheelchair from earlier?"
    )

    assert result.status == "ambiguous"
    assert result.state == state
    assert result.state.active_request_id == active_id
    assert result.clarification is not None


def test_sixth_context_evicts_lru_inactive_context_and_switch_rejects_stale_yes() -> None:
    session_id = uuid4()
    state = empty_conversation_state(session_id=session_id)
    contexts = [RequestContext(topic=f"topic {index}") for index in range(5)]
    for context in contexts:
        state = create_request_context(state, context)
    assert state.active_request_id == contexts[-1].id
    state = create_pending_action(
        state,
        PendingAction(
            originating_request_id=contexts[-1].id,
            guest_session_id=session_id,
            originating_client_message_id=uuid4(),
            kind="quote_review",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            review_handle_id=uuid4(),
            quote_version=1,
        ),
    )
    state = create_request_context(state, RequestContext(topic="topic 5"))

    assert len(state.requests) == 5
    assert contexts[0].id not in state.requests
    with pytest.raises(ValueError, match="No active pending action"):
        confirm_pending_action(
            state, request_id=contexts[-1].id, accepted_client_message_id=uuid4()
        )


def test_context_selection_rejects_a_foreign_session() -> None:
    state = create_request_context(
        empty_conversation_state(session_id=uuid4()), RequestContext(topic="Gloves")
    )

    with pytest.raises(ContextSelectionUnavailable):
        resume_context_from_text(
            state, guest_session_id=uuid4(), text="Continue my previous request."
        )
    with pytest.raises(ContextSelectionUnavailable):
        project_model_context(state, guest_session_id=uuid4())
