from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.checkpoints import (
    InvalidConversationCheckpoint,
    checkpointer_connection_string,
    postgres_checkpoint_store,
)
from app.agents.context_resumption import resume_context_from_text
from app.agents.conversation_state import (
    CheckpointMessage,
    ConversationCheckpointState,
    PendingAction,
    RequestContext,
    confirm_pending_action,
    create_pending_action,
    create_request_context,
    empty_conversation_state,
)
from app.agents.mutation_tools import (
    AgentMutationTools,
    ConfirmProtectedActionInput,
    ProtectedActionUnavailable,
)
from app.agents.runtime import (
    AgentRuntimeContextFactory,
    protected_review_state_from_checkpoint,
)
from app.core.settings import get_settings
from app.db.session import get_database_engine
from app.dev.seed_catalog import seed_catalog
from app.models.conversation import Conversation
from app.models.quotation import OutboxJob, ProtectedReview, QuoteSubmission
from app.services.conversations import ConversationService
from app.services.quotations import QuotationService, QuoteReviewInvalid, QuoteVersionConflict
from app.services.sessions import GuestContext, SessionService


@pytest.mark.asyncio
async def test_checkpoint_persists_and_recovers_after_saver_restart() -> None:
    engine = get_database_engine()
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(bind=connection, expire_on_commit=False)
        try:
            guest = (
                await SessionService(session, get_settings()).bootstrap(raw_token=None)
            ).context
            conversation = await session.scalar(
                select(Conversation).where(Conversation.id == guest.conversation_id)
            )
            assert conversation is not None
            state = create_request_context(
                empty_conversation_state(session_id=guest.guest_session_id),
                RequestContext(topic="gloves", selected_sku="PPE-NIT-M"),
            )
            state = state.model_copy(
                update={"messages": (CheckpointMessage(role="user", content="Find gloves"),)}
            )
            assert state.active_request_id is not None
            request_id = state.active_request_id
            state = create_pending_action(
                state,
                PendingAction(
                    originating_request_id=request_id,
                    guest_session_id=guest.guest_session_id,
                    originating_client_message_id=uuid4(),
                    kind="quote_review",
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                    review_handle_id=uuid4(),
                    review_content_digest="a" * 64,
                    quote_version=1,
                ),
            )
            confirmation_id = uuid4()
            state = confirm_pending_action(
                state,
                request_id=request_id,
                accepted_client_message_id=confirmation_id,
            )
            database_url = get_settings().database_url
            async with postgres_checkpoint_store(database_url) as store:
                await store.save(conversation=conversation, state=state)
            async with postgres_checkpoint_store(database_url) as restarted_store:
                recovered = await restarted_store.load(conversation=conversation)
                assert recovered == state
                assert recovered is not None
                review_state = protected_review_state_from_checkpoint(
                    state=recovered,
                    guest=guest,
                    request_id=request_id,
                    accepted_client_message_id=confirmation_id,
                )
                assert state.pending_action is not None
                assert review_state.quote_review_id == state.pending_action.review_handle_id
                await restarted_store._saver.adelete_thread(conversation.langgraph_thread_id)  # noqa: SLF001
        finally:
            await session.close()
            await transaction.rollback()


@pytest.mark.asyncio
async def test_checkpoint_rejects_state_for_a_different_guest_session() -> None:
    engine = get_database_engine()
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(bind=connection, expire_on_commit=False)
        try:
            guest = (
                await SessionService(session, get_settings()).bootstrap(raw_token=None)
            ).context
            conversation = await session.scalar(
                select(Conversation).where(Conversation.id == guest.conversation_id)
            )
            assert conversation is not None
            async with postgres_checkpoint_store(get_settings().database_url) as store:
                with pytest.raises(InvalidConversationCheckpoint, match="session"):
                    await store.save(
                        conversation=conversation,
                        state=empty_conversation_state(session_id=uuid4()),
                    )
        finally:
            await session.close()
            await transaction.rollback()


@pytest.mark.asyncio
async def test_checkpoint_threads_are_isolated_by_conversation() -> None:
    engine = get_database_engine()
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(bind=connection, expire_on_commit=False)
        try:
            first_guest = (
                await SessionService(session, get_settings()).bootstrap(raw_token=None)
            ).context
            second_guest = (
                await SessionService(session, get_settings()).bootstrap(raw_token=None)
            ).context
            conversations = list(
                (
                    await session.scalars(
                        select(Conversation).where(
                            Conversation.id.in_(
                                (first_guest.conversation_id, second_guest.conversation_id)
                            )
                        )
                    )
                ).all()
            )
            assert len(conversations) == 2
            by_guest = {
                conversation.guest_session_id: conversation for conversation in conversations
            }
            first_state = create_request_context(
                empty_conversation_state(session_id=first_guest.guest_session_id),
                RequestContext(topic="first guest"),
            )
            second_state = create_request_context(
                empty_conversation_state(session_id=second_guest.guest_session_id),
                RequestContext(topic="second guest"),
            )
            async with postgres_checkpoint_store(get_settings().database_url) as store:
                await store.save(
                    conversation=by_guest[first_guest.guest_session_id], state=first_state
                )
                await store.save(
                    conversation=by_guest[second_guest.guest_session_id], state=second_state
                )
            async with postgres_checkpoint_store(get_settings().database_url) as restarted_store:
                assert (
                    await restarted_store.load(conversation=by_guest[first_guest.guest_session_id])
                    == first_state
                )
                assert (
                    await restarted_store.load(conversation=by_guest[second_guest.guest_session_id])
                    == second_state
                )
                await restarted_store._saver.adelete_thread(  # noqa: SLF001
                    by_guest[first_guest.guest_session_id].langgraph_thread_id
                )
                await restarted_store._saver.adelete_thread(  # noqa: SLF001
                    by_guest[second_guest.guest_session_id].langgraph_thread_id
                )
        finally:
            await session.close()
            await transaction.rollback()


def test_checkpointer_connection_requires_psycopg_postgres_url() -> None:
    assert (
        checkpointer_connection_string(
            "postgresql+psycopg://user:password@127.0.0.1:55432/medical_supply_test"
        )
        == "postgresql://user:password@127.0.0.1:55432/medical_supply_test"
    )
    with pytest.raises(ValueError):
        checkpointer_connection_string("sqlite:///unsafe.db")


@pytest.mark.asyncio
async def test_restarted_checkpoint_executes_one_review_submission_and_replays_safely() -> None:
    engine = get_database_engine()
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(bind=connection, expire_on_commit=False)
        try:
            guest, conversation, state, request_id, confirmation_id = await _pending_quote_review(
                session
            )
            recovered = await _save_and_restart(
                conversation=conversation, state=state, database_url=get_settings().database_url
            )

            runtime = await AgentRuntimeContextFactory(
                session, get_settings()
            ).build_for_pending_action(
                guest=guest,
                state=recovered,
                request_id=request_id,
                confirmation_client_message_id=confirmation_id,
            )
            tools = AgentMutationTools(runtime)
            first = await tools.submit_quote_request(
                ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
            )
            replay = await tools.submit_quote_request(
                ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
            )

            assert replay.reference == first.reference
            assert await session.scalar(select(func.count()).select_from(QuoteSubmission)) == 1
            assert await session.scalar(select(func.count()).select_from(OutboxJob)) == 1
        finally:
            await session.close()
            await transaction.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record_state", ["expired", "consumed", "invalidated", "digest", "version"]
)
async def test_restarted_checkpoint_revalidates_authoritative_quote_review(
    record_state: str,
) -> None:
    engine = get_database_engine()
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(bind=connection, expire_on_commit=False)
        try:
            guest, conversation, state, request_id, confirmation_id = await _pending_quote_review(
                session
            )
            review = await session.scalar(select(ProtectedReview))
            assert review is not None
            if record_state == "expired":
                review.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            elif record_state == "consumed":
                review.consumed_at = datetime.now(UTC)
            elif record_state == "invalidated":
                review.invalidated_at = datetime.now(UTC)
            elif record_state == "digest":
                review.content_json = {**review.content_json, "fulfillment": "delivery"}
            else:
                draft = await QuotationService(session, get_settings()).get_draft(guest=guest)
                assert draft is not None
                await QuotationService(session, get_settings()).add_line(
                    guest=guest,
                    sku="PPE-NIT-M",
                    quantity=1,
                    expected_version=draft.version,
                    operation_id=uuid4(),
                )

            recovered = await _save_and_restart(
                conversation=conversation, state=state, database_url=get_settings().database_url
            )
            runtime = await AgentRuntimeContextFactory(
                session, get_settings()
            ).build_for_pending_action(
                guest=guest,
                state=recovered,
                request_id=request_id,
                confirmation_client_message_id=confirmation_id,
            )
            expected_error = (
                QuoteVersionConflict if record_state == "version" else QuoteReviewInvalid
            )
            with pytest.raises(expected_error):
                await AgentMutationTools(runtime).submit_quote_request(
                    ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
                )
            assert await session.scalar(select(func.count()).select_from(QuoteSubmission)) == 0
            assert await session.scalar(select(func.count()).select_from(OutboxJob)) == 0
        finally:
            await session.close()
            await transaction.rollback()


@pytest.mark.asyncio
async def test_restarted_checkpoint_rejects_a_cross_session_review_handle() -> None:
    engine = get_database_engine()
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(bind=connection, expire_on_commit=False)
        try:
            guest, conversation, state, request_id, confirmation_id = await _pending_quote_review(
                session
            )
            recovered = await _save_and_restart(
                conversation=conversation, state=state, database_url=get_settings().database_url
            )
            other_guest = GuestContext(
                guest_session_id=uuid4(),
                conversation_id=uuid4(),
                expires_at=guest.expires_at,
            )

            with pytest.raises(ProtectedActionUnavailable):
                await AgentRuntimeContextFactory(session, get_settings()).build_for_pending_action(
                    guest=other_guest,
                    state=recovered,
                    request_id=request_id,
                    confirmation_client_message_id=confirmation_id,
                )
            assert other_guest.guest_session_id != guest.guest_session_id
        finally:
            await session.close()
            await transaction.rollback()


@pytest.mark.asyncio
async def test_restarted_checkpoint_restores_summaries_and_natural_language_resumption() -> None:
    engine = get_database_engine()
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(bind=connection, expire_on_commit=False)
        try:
            guest = (
                await SessionService(session, get_settings()).bootstrap(raw_token=None)
            ).context
            conversation = await session.scalar(
                select(Conversation).where(Conversation.id == guest.conversation_id)
            )
            assert conversation is not None
            state = create_request_context(
                empty_conversation_state(session_id=guest.guest_session_id),
                RequestContext(topic="Nitrile gloves", selected_sku="PPE-NIT-M"),
            )
            gloves_id = state.active_request_id
            state = create_request_context(state, RequestContext(topic="Wheelchair options"))
            recovered = await _save_and_restart(
                conversation=conversation, state=state, database_url=get_settings().database_url
            )

            result = resume_context_from_text(
                recovered,
                guest_session_id=guest.guest_session_id,
                text="Go back to the gloves we discussed.",
            )

            assert result.status == "resumed"
            assert result.state.active_request_id == gloves_id
            assert gloves_id is not None
            assert result.state.requests[gloves_id].summary is not None
        finally:
            await session.close()
            await transaction.rollback()


@pytest.mark.asyncio
async def test_context_switch_does_not_modify_or_delete_the_persistent_quote_draft() -> None:
    engine = get_database_engine()
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(bind=connection, expire_on_commit=False)
        try:
            guest, _, state, _, _ = await _pending_quote_review(session)
            draft_before = await QuotationService(session, get_settings()).get_draft(guest=guest)
            assert draft_before is not None
            state = create_request_context(state, RequestContext(topic="Wheelchair options"))

            result = resume_context_from_text(
                state,
                guest_session_id=guest.guest_session_id,
                text="Continue my previous request.",
            )
            draft_after = await QuotationService(session, get_settings()).get_draft(guest=guest)

            assert result.status == "resumed"
            assert draft_after == draft_before
        finally:
            await session.close()
            await transaction.rollback()


async def _pending_quote_review(
    session: AsyncSession,
) -> tuple[GuestContext, Conversation, ConversationCheckpointState, UUID, UUID]:
    await seed_catalog(session)
    settings = get_settings()
    guest = (await SessionService(session, settings).bootstrap(raw_token=None)).context
    conversation = await session.scalar(
        select(Conversation).where(Conversation.id == guest.conversation_id)
    )
    assert conversation is not None
    origin_id = uuid4()
    await ConversationService(session).append_user_message(
        guest=guest, text="Please review my quote.", client_message_id=origin_id
    )
    quotations = QuotationService(session, settings)
    draft = await quotations.add_line(
        guest=guest,
        sku="PPE-NIT-M",
        quantity=2,
        expected_version=0,
        operation_id=uuid4(),
    )
    await quotations.review_draft(
        guest=guest,
        expected_version=draft.version,
        contact={"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.test"},
        fulfillment="cali_pickup",
        delivery_city=None,
    )
    review = await session.scalar(select(ProtectedReview))
    assert review is not None
    confirmation_id = uuid4()
    await ConversationService(session).append_user_message(
        guest=guest, text="Yes, submit the reviewed quote.", client_message_id=confirmation_id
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
            originating_client_message_id=origin_id,
            kind="quote_review",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            review_handle_id=review.id,
            review_content_digest=review.content_digest,
            quote_version=draft.version,
        ),
    )
    return (
        guest,
        conversation,
        confirm_pending_action(
            state, request_id=request_id, accepted_client_message_id=confirmation_id
        ),
        request_id,
        confirmation_id,
    )


async def _save_and_restart(
    *, conversation: Conversation, state: ConversationCheckpointState, database_url: str
) -> ConversationCheckpointState:
    async with postgres_checkpoint_store(database_url) as store:
        await store.save(conversation=conversation, state=state)
    async with postgres_checkpoint_store(database_url) as restarted_store:
        recovered = await restarted_store.load(conversation=conversation)
        assert recovered is not None
        await restarted_store._saver.adelete_thread(conversation.langgraph_thread_id)  # noqa: SLF001
        return recovered
