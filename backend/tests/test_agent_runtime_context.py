from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.conversation_state import (
    PendingAction,
    RequestContext,
    confirm_pending_action,
    create_pending_action,
    create_request_context,
    empty_conversation_state,
)
from app.agents.mutation_tools import ProtectedActionUnavailable
from app.agents.runtime import (
    AcceptedClientTurnAlreadyCompleted,
    AcceptedClientTurnInvalid,
    AgentRuntimeContextFactory,
    protected_review_state_from_checkpoint,
)
from app.core.settings import get_settings
from app.db.session import get_database_engine
from app.services.conversations import ConversationService
from app.services.sessions import GuestContext, SessionService


@pytest_asyncio.fixture
async def accepted_turn() -> AsyncIterator[tuple[AsyncSession, GuestContext, UUID]]:
    async with get_database_engine().connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        try:
            guest = (
                await SessionService(session, get_settings()).bootstrap(raw_token=None)
            ).context
            client_message_id = uuid4()
            await ConversationService(session).append_user_message(
                guest=guest, text="Please prepare a quote.", client_message_id=client_message_id
            )
            yield session, guest, client_message_id
        finally:
            await session.close()
            await transaction.rollback()


@pytest.mark.asyncio
async def test_runtime_factory_requires_an_uncompleted_accepted_user_turn(
    accepted_turn: tuple[AsyncSession, GuestContext, UUID],
) -> None:
    session, guest, opaque_id = accepted_turn
    client_message_id = opaque_id
    factory = AgentRuntimeContextFactory(session, get_settings())
    runtime = await factory.build(guest=guest, client_message_id=client_message_id)
    assert runtime.guest == guest
    assert runtime.client_message_id == client_message_id

    other_guest = GuestContext(
        guest_session_id=uuid4(),
        conversation_id=uuid4(),
        expires_at=guest.expires_at,
    )
    with pytest.raises(AcceptedClientTurnInvalid):
        await factory.build(guest=other_guest, client_message_id=client_message_id)
    with pytest.raises(AcceptedClientTurnInvalid):
        await factory.build(guest=guest, client_message_id=uuid4())

    await ConversationService(session).append_assistant_message(
        guest=guest, text="A reply was already committed.", elements=[]
    )
    with pytest.raises(AcceptedClientTurnAlreadyCompleted):
        await factory.build(guest=guest, client_message_id=client_message_id)

    confirmation_id = uuid4()
    await ConversationService(session).append_user_message(
        guest=guest, text="Yes, submit the reviewed request.", client_message_id=confirmation_id
    )
    state = create_request_context(
        empty_conversation_state(session_id=guest.guest_session_id), RequestContext(topic="quote")
    )
    assert state.active_request_id is not None
    request_id = state.active_request_id
    state = create_pending_action(
        state,
        PendingAction(
            originating_request_id=request_id,
            guest_session_id=guest.guest_session_id,
            originating_client_message_id=client_message_id,
            kind="quote_review",
            expires_at=datetime.now(UTC) + timedelta(minutes=1),
            review_handle_id=uuid4(),
            review_content_digest="a" * 64,
            quote_version=1,
        ),
    )
    state = confirm_pending_action(
        state, request_id=request_id, accepted_client_message_id=confirmation_id
    )
    protected = await factory.build_for_pending_action(
        guest=guest,
        state=state,
        request_id=request_id,
        confirmation_client_message_id=confirmation_id,
    )
    assert protected.client_message_id == confirmation_id
    with pytest.raises(ProtectedActionUnavailable):
        await factory.build_for_pending_action(
            guest=guest,
            state=state,
            request_id=request_id,
            confirmation_client_message_id=uuid4(),
        )

    await ConversationService(session).append_assistant_message(
        guest=guest, text="The confirmation turn was already completed.", elements=[]
    )
    with pytest.raises(AcceptedClientTurnAlreadyCompleted):
        await factory.build_for_pending_action(
            guest=guest,
            state=state,
            request_id=request_id,
            confirmation_client_message_id=confirmation_id,
        )


def test_pending_review_state_requires_the_bound_confirmation_and_session() -> None:
    session_id = uuid4()
    state = create_request_context(
        empty_conversation_state(session_id=session_id), RequestContext(topic="quote")
    )
    assert state.active_request_id is not None
    request_id = state.active_request_id
    confirmation_id = uuid4()
    action = PendingAction(
        originating_request_id=request_id,
        guest_session_id=session_id,
        originating_client_message_id=uuid4(),
        kind="quote_review",
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
        review_handle_id=uuid4(),
        review_content_digest="a" * 64,
        quote_version=2,
    )
    state = create_pending_action(state, action)
    state = confirm_pending_action(
        state,
        request_id=request_id,
        accepted_client_message_id=confirmation_id,
    )
    guest = GuestContext(
        guest_session_id=session_id,
        conversation_id=uuid4(),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    review_state = protected_review_state_from_checkpoint(
        state=state,
        guest=guest,
        request_id=request_id,
        accepted_client_message_id=confirmation_id,
    )
    assert review_state.quote_review_id == action.review_handle_id
    assert "token" not in state.model_dump_json().lower()
    with pytest.raises(ProtectedActionUnavailable):
        protected_review_state_from_checkpoint(
            state=state,
            guest=guest,
            request_id=request_id,
            accepted_client_message_id=uuid4(),
        )
    with pytest.raises(ProtectedActionUnavailable):
        protected_review_state_from_checkpoint(
            state=state,
            guest=GuestContext(
                guest_session_id=uuid4(),
                conversation_id=guest.conversation_id,
                expires_at=guest.expires_at,
            ),
            request_id=request_id,
            accepted_client_message_id=confirmation_id,
        )
