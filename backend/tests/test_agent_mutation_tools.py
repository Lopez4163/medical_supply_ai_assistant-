from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.mutation_tools import (
    AddQuoteItemInput,
    AgentMutationTools,
    AgentOperationPayloadMismatch,
    AgentRuntimeContext,
    ConfirmProtectedActionInput,
    ProtectedActionUnavailable,
    ServerHeldReviewState,
)
from app.core.settings import get_settings
from app.db.session import get_database_engine, get_session_factory
from app.dev.seed_catalog import seed_catalog
from app.models.ai import AgentOperationMapping
from app.models.catalog import (
    InventoryItem,
    ProductCategory,
    ProductListing,
    SkuCompatibility,
    SkuVariant,
)
from app.models.conversation import Conversation, ConversationMessage, GuestSession
from app.models.quotation import (
    IdempotencyOperation,
    OutboxJob,
    ProtectedReview,
    QuoteDraft,
    QuoteDraftLine,
    QuoteSubmission,
)
from app.models.support import SupportInquiry, SupportReview
from app.schemas.quotations import DraftQuotePublic
from app.services.quotations import (
    QuotationService,
    QuoteReviewInvalid,
    QuoteSkuNotFound,
    QuoteVersionConflict,
)
from app.services.sessions import GuestContext, SessionService
from app.services.support import SupportInquiryService, SupportReviewInvalid


@pytest_asyncio.fixture
async def runtime() -> AsyncIterator[tuple[AsyncSession, GuestContext, AgentMutationTools]]:
    async with get_database_engine().connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        try:
            await seed_catalog(session)
            guest = (
                await SessionService(session, get_settings()).bootstrap(raw_token=None)
            ).context
            context = AgentRuntimeContext(
                guest=guest,
                client_message_id=uuid4(),
                session=session,
                quotations=QuotationService(session, get_settings()),
                support=SupportInquiryService(session, get_settings()),
            )
            yield session, guest, AgentMutationTools(context)
        finally:
            await session.close()
            await transaction.rollback()


def test_agent_tool_inputs_reject_identity_operation_and_review_fields() -> None:
    with pytest.raises(ValidationError):
        AddQuoteItemInput.model_validate(
            {"sku": "PPE-NIT-M", "quantity": 2, "operation_id": str(uuid4())}
        )
    with pytest.raises(ValidationError):
        ConfirmProtectedActionInput.model_validate(
            {"confirmation": True, "review_token": "model-controlled"}
        )


@pytest.mark.asyncio
async def test_add_replay_reuses_durable_operation_and_rejects_changed_payload(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools],
) -> None:
    session, _, tools = runtime
    first = await tools.add_quote_item(
        AddQuoteItemInput(sku="PPE-NIT-M", quantity=2), action_ordinal=0
    )
    replay = await tools.add_quote_item(
        AddQuoteItemInput(sku="PPE-NIT-M", quantity=2), action_ordinal=0
    )
    assert replay.version == first.version == 1
    assert replay.lines[0].requested_quantity == 2
    assert await session.scalar(select(func.count()).select_from(AgentOperationMapping)) == 1
    with pytest.raises(AgentOperationPayloadMismatch):
        await tools.add_quote_item(AddQuoteItemInput(sku="PPE-NIT-M", quantity=3), action_ordinal=0)
    with pytest.raises(ValueError, match="ordinal"):
        await tools.add_quote_item(
            AddQuoteItemInput(sku="PPE-NIT-M", quantity=2), action_ordinal=-1
        )


@pytest.mark.asyncio
async def test_failed_draft_mutation_rolls_back_its_operation_mapping(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools],
) -> None:
    session, _, tools = runtime
    with pytest.raises(QuoteSkuNotFound):
        await tools.add_quote_item(
            AddQuoteItemInput(sku="UNKNOWN-SKU", quantity=1), action_ordinal=0
        )
    assert await session.scalar(select(func.count()).select_from(AgentOperationMapping)) == 0
    assert await tools.get_draft_quote() is None


@pytest.mark.asyncio
async def test_concurrent_identical_first_attempts_share_operation_and_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guest, client_message_id, seeded_catalog = await _committed_guest_context()
    barrier = asyncio.Barrier(2)
    original = AgentMutationTools._load_mapping

    async def synchronized_load(
        self: AgentMutationTools, *, tool_name: str, action_ordinal: int
    ) -> AgentOperationMapping | None:
        mapping = await original(self, tool_name=tool_name, action_ordinal=action_ordinal)
        if mapping is None:
            await barrier.wait()
        return mapping

    monkeypatch.setattr(AgentMutationTools, "_load_mapping", synchronized_load)
    try:
        first, second = await asyncio.gather(
            _concurrent_add_attempt(guest, client_message_id, 2),
            _concurrent_add_attempt(guest, client_message_id, 2),
        )
        assert first.version == second.version == 1
        async with get_session_factory()() as session:
            mapping = await session.scalar(select(AgentOperationMapping))
            assert mapping is not None
            assert (
                await session.scalar(select(func.count()).select_from(AgentOperationMapping)) == 1
            )
            operation = await session.scalar(
                select(IdempotencyOperation).where(
                    IdempotencyOperation.operation_id == mapping.operation_id
                )
            )
            assert operation is not None
            assert await session.scalar(select(func.count()).select_from(QuoteDraftLine)) == 1
    finally:
        await _delete_committed_guest_context(guest, seeded_catalog=seeded_catalog)


@pytest.mark.asyncio
async def test_concurrent_changed_payloads_reject_the_loser_without_reusing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guest, client_message_id, seeded_catalog = await _committed_guest_context()
    barrier = asyncio.Barrier(2)
    original = AgentMutationTools._load_mapping

    async def synchronized_load(
        self: AgentMutationTools, *, tool_name: str, action_ordinal: int
    ) -> AgentOperationMapping | None:
        mapping = await original(self, tool_name=tool_name, action_ordinal=action_ordinal)
        if mapping is None:
            await barrier.wait()
        return mapping

    monkeypatch.setattr(AgentMutationTools, "_load_mapping", synchronized_load)
    try:
        outcomes = await asyncio.gather(
            _concurrent_add_attempt(guest, client_message_id, 2),
            _concurrent_add_attempt(guest, client_message_id, 3),
            return_exceptions=True,
        )
        assert sum(isinstance(outcome, AgentOperationPayloadMismatch) for outcome in outcomes) == 1
        assert sum(not isinstance(outcome, Exception) for outcome in outcomes) == 1
        async with get_session_factory()() as session:
            assert (
                await session.scalar(select(func.count()).select_from(AgentOperationMapping)) == 1
            )
            assert await session.scalar(select(func.count()).select_from(QuoteDraftLine)) == 1
    finally:
        await _delete_committed_guest_context(guest, seeded_catalog=seeded_catalog)


@pytest.mark.asyncio
async def test_protected_tools_fail_closed_without_server_held_review(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools],
) -> None:
    _, _, tools = runtime
    with pytest.raises(ProtectedActionUnavailable):
        await tools.submit_quote_request(
            ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
        )
    with pytest.raises(ProtectedActionUnavailable):
        await tools.submit_support_inquiry(
            ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
        )


@pytest.mark.asyncio
async def test_quote_submission_reuses_server_operation_id_and_creates_one_outbox_job(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools],
) -> None:
    session, guest, tools = runtime
    draft = await tools.add_quote_item(
        AddQuoteItemInput(sku="PPE-NIT-M", quantity=2), action_ordinal=0
    )
    await QuotationService(session, get_settings()).review_draft(
        guest=guest,
        expected_version=draft.version,
        contact={"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.test"},
        fulfillment="cali_pickup",
        delivery_city=None,
    )
    confirmation_id = uuid4()
    protected = AgentMutationTools(
        AgentRuntimeContext(
            guest=guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=await _quote_review_state(session, guest, draft.version, confirmation_id),
        )
    )
    first = await protected.submit_quote_request(
        ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
    )
    replay = await protected.submit_quote_request(
        ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
    )
    assert replay.reference == first.reference
    assert await session.scalar(select(func.count()).select_from(QuoteSubmission)) == 1
    assert await session.scalar(select(func.count()).select_from(OutboxJob)) == 1


@pytest.mark.asyncio
async def test_stale_or_expired_server_held_review_never_submits(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools],
) -> None:
    session, guest, tools = runtime
    draft = await tools.add_quote_item(
        AddQuoteItemInput(sku="PPE-NIT-M", quantity=2), action_ordinal=0
    )
    await QuotationService(session, get_settings()).review_draft(
        guest=guest,
        expected_version=draft.version,
        contact={"first_name": "Ada", "last_name": "Lovelace", "phone": "555-0100"},
        fulfillment="cali_pickup",
        delivery_city=None,
    )
    confirmation_id = uuid4()
    protected = AgentMutationTools(
        AgentRuntimeContext(
            guest=guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=await _quote_review_state(session, guest, draft.version, confirmation_id),
        )
    )
    stored_review = await session.scalar(select(ProtectedReview))
    assert stored_review is not None
    stored_review.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    with pytest.raises(QuoteReviewInvalid):
        await protected.submit_quote_request(
            ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
        )
    assert await session.scalar(select(func.count()).select_from(QuoteSubmission)) == 0


@pytest.mark.asyncio
async def test_quote_review_cannot_be_used_by_another_guest_session(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools],
) -> None:
    session, guest, tools = runtime
    draft = await tools.add_quote_item(
        AddQuoteItemInput(sku="PPE-NIT-M", quantity=2), action_ordinal=0
    )
    await QuotationService(session, get_settings()).review_draft(
        guest=guest,
        expected_version=draft.version,
        contact={"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.test"},
        fulfillment="cali_pickup",
        delivery_city=None,
    )
    other_guest = GuestContext(
        guest_session_id=uuid4(),
        conversation_id=uuid4(),
        expires_at=guest.expires_at,
    )
    confirmation_id = uuid4()
    other_tools = AgentMutationTools(
        AgentRuntimeContext(
            guest=other_guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=ServerHeldReviewState(
                quote_review_id=await session.scalar(select(ProtectedReview.id)),
                quote_guest_session_id=guest.guest_session_id,
                quote_expected_version=draft.version,
                quote_confirmed=True,
                quote_confirmation_client_message_id=confirmation_id,
            ),
        )
    )
    with pytest.raises(ProtectedActionUnavailable):
        await other_tools.submit_quote_request(
            ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
        )
    assert await session.scalar(select(func.count()).select_from(QuoteSubmission)) == 0
    assert await session.scalar(select(func.count()).select_from(OutboxJob)) == 0


@pytest.mark.asyncio
async def test_draft_mutation_invalidates_server_held_quote_review(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools],
) -> None:
    session, guest, tools = runtime
    draft = await tools.add_quote_item(
        AddQuoteItemInput(sku="PPE-NIT-M", quantity=2), action_ordinal=0
    )
    await QuotationService(session, get_settings()).review_draft(
        guest=guest,
        expected_version=draft.version,
        contact={"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.test"},
        fulfillment="cali_pickup",
        delivery_city=None,
    )
    confirmation_id = uuid4()
    protected = AgentMutationTools(
        AgentRuntimeContext(
            guest=guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=await _quote_review_state(session, guest, draft.version, confirmation_id),
        )
    )
    await tools.add_quote_item(AddQuoteItemInput(sku="PPE-NIT-M", quantity=1), action_ordinal=1)
    with pytest.raises(QuoteVersionConflict):
        await protected.submit_quote_request(
            ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
        )
    assert await session.scalar(select(func.count()).select_from(QuoteSubmission)) == 0


@pytest.mark.asyncio
async def test_consumed_server_held_quote_review_cannot_authorize_a_new_action(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools],
) -> None:
    session, guest, tools = runtime
    draft = await tools.add_quote_item(
        AddQuoteItemInput(sku="PPE-NIT-M", quantity=2), action_ordinal=0
    )
    await QuotationService(session, get_settings()).review_draft(
        guest=guest,
        expected_version=draft.version,
        contact={"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.test"},
        fulfillment="cali_pickup",
        delivery_city=None,
    )
    confirmation_id = uuid4()
    state = await _quote_review_state(session, guest, draft.version, confirmation_id)
    first = AgentMutationTools(
        AgentRuntimeContext(
            guest=guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=state,
        )
    )
    await first.submit_quote_request(
        ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
    )
    second = AgentMutationTools(
        AgentRuntimeContext(
            guest=guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=state,
        )
    )
    with pytest.raises(QuoteVersionConflict):
        await second.submit_quote_request(
            ConfirmProtectedActionInput(confirmation=True), action_ordinal=1
        )
    assert await session.scalar(select(func.count()).select_from(QuoteSubmission)) == 1


@pytest.mark.asyncio
async def test_support_submission_replays_one_inquiry_and_one_outbox_job(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools],
) -> None:
    session, guest, _ = runtime
    await SupportInquiryService(session, get_settings()).review(
        guest=guest,
        opt_in=True,
        reuse_contact=False,
        contact={"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.test"},
        subject="Synthetic support request",
        summary="Please explain the synthetic catalog experience.",
        conversation_context=None,
    )
    confirmation_id = uuid4()
    protected = AgentMutationTools(
        AgentRuntimeContext(
            guest=guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=await _support_review_state(session, guest, confirmation_id),
        )
    )
    first = await protected.submit_support_inquiry(
        ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
    )
    replay = await protected.submit_support_inquiry(
        ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
    )
    assert replay.reference == first.reference
    assert await session.scalar(select(func.count()).select_from(SupportInquiry)) == 1
    assert await session.scalar(select(func.count()).select_from(OutboxJob)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("review_state", ["expired", "stale"])
async def test_invalid_server_held_support_review_never_submits(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools], review_state: str
) -> None:
    session, guest, _ = runtime
    await SupportInquiryService(session, get_settings()).review(
        guest=guest,
        opt_in=True,
        reuse_contact=False,
        contact={"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.test"},
        subject="Synthetic support request",
        summary="Please explain the synthetic catalog experience.",
        conversation_context=None,
    )
    stored_review = await session.scalar(select(SupportReview))
    assert stored_review is not None
    if review_state == "expired":
        stored_review.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    else:
        stored_review.invalidated_at = datetime.now(UTC)
    confirmation_id = uuid4()
    protected = AgentMutationTools(
        AgentRuntimeContext(
            guest=guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=await _support_review_state(session, guest, confirmation_id),
        )
    )
    with pytest.raises(SupportReviewInvalid):
        await protected.submit_support_inquiry(
            ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
        )
    assert await session.scalar(select(func.count()).select_from(SupportInquiry)) == 0
    assert await session.scalar(select(func.count()).select_from(OutboxJob)) == 0


@pytest.mark.asyncio
async def test_consumed_and_cross_session_support_reviews_cannot_submit_again(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools],
) -> None:
    session, guest, _ = runtime
    await SupportInquiryService(session, get_settings()).review(
        guest=guest,
        opt_in=True,
        reuse_contact=False,
        contact={"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.test"},
        subject="Synthetic support request",
        summary="Please explain the synthetic catalog experience.",
        conversation_context=None,
    )
    confirmation_id = uuid4()
    state = await _support_review_state(session, guest, confirmation_id)
    first = AgentMutationTools(
        AgentRuntimeContext(
            guest=guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=state,
        )
    )
    await first.submit_support_inquiry(
        ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
    )
    consumed = AgentMutationTools(
        AgentRuntimeContext(
            guest=guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=state,
        )
    )
    with pytest.raises(SupportReviewInvalid):
        await consumed.submit_support_inquiry(
            ConfirmProtectedActionInput(confirmation=True), action_ordinal=1
        )
    other_guest = GuestContext(
        guest_session_id=uuid4(),
        conversation_id=uuid4(),
        expires_at=guest.expires_at,
    )
    cross_session = AgentMutationTools(
        AgentRuntimeContext(
            guest=other_guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=state,
        )
    )
    with pytest.raises(ProtectedActionUnavailable):
        await cross_session.submit_support_inquiry(
            ConfirmProtectedActionInput(confirmation=True), action_ordinal=0
        )
    assert await session.scalar(select(func.count()).select_from(SupportInquiry)) == 1
    assert await session.scalar(select(func.count()).select_from(OutboxJob)) == 1


@pytest.mark.asyncio
async def test_quote_retry_reconciles_an_already_committed_operation(
    runtime: tuple[AsyncSession, GuestContext, AgentMutationTools],
) -> None:
    session, guest, tools = runtime
    draft = await tools.add_quote_item(
        AddQuoteItemInput(sku="PPE-NIT-M", quantity=2), action_ordinal=0
    )
    await QuotationService(session, get_settings()).review_draft(
        guest=guest,
        expected_version=draft.version,
        contact={"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.test"},
        fulfillment="cali_pickup",
        delivery_city=None,
    )
    confirmation_id = uuid4()
    protected = AgentMutationTools(
        AgentRuntimeContext(
            guest=guest,
            client_message_id=confirmation_id,
            session=session,
            quotations=QuotationService(session, get_settings()),
            support=SupportInquiryService(session, get_settings()),
            review_state=await _quote_review_state(session, guest, draft.version, confirmation_id),
        )
    )
    confirmation = ConfirmProtectedActionInput(confirmation=True)
    operation_id, _ = await protected._operation_id(  # noqa: SLF001 - simulate lost response after commit.
        "submit_quote_request", 0, confirmation, draft.version
    )
    review_id = await session.scalar(select(ProtectedReview.id))
    assert review_id is not None
    committed = await QuotationService(session, get_settings()).submit_draft_by_review_id(
        guest=guest,
        review_id=review_id,
        expected_version=draft.version,
        operation_id=operation_id,
    )
    recovered = await protected.submit_quote_request(confirmation, action_ordinal=0)
    assert recovered.reference == committed.reference
    assert await session.scalar(select(func.count()).select_from(QuoteSubmission)) == 1
    assert await session.scalar(select(func.count()).select_from(OutboxJob)) == 1


async def _quote_review_state(
    session: AsyncSession,
    guest: GuestContext,
    expected_version: int,
    confirmation_id: UUID,
) -> ServerHeldReviewState:
    review_id = await session.scalar(
        select(ProtectedReview.id).where(ProtectedReview.guest_session_id == guest.guest_session_id)
    )
    assert review_id is not None
    return ServerHeldReviewState(
        quote_review_id=review_id,
        quote_guest_session_id=guest.guest_session_id,
        quote_expected_version=expected_version,
        quote_confirmed=True,
        quote_confirmation_client_message_id=confirmation_id,
    )


async def _support_review_state(
    session: AsyncSession, guest: GuestContext, confirmation_id: UUID
) -> ServerHeldReviewState:
    review_id = await session.scalar(
        select(SupportReview.id).where(SupportReview.guest_session_id == guest.guest_session_id)
    )
    assert review_id is not None
    return ServerHeldReviewState(
        support_review_id=review_id,
        support_guest_session_id=guest.guest_session_id,
        support_confirmed=True,
        support_confirmation_client_message_id=confirmation_id,
    )


async def _committed_guest_context() -> tuple[GuestContext, UUID, bool]:
    async with get_session_factory()() as session:
        seeded_catalog = not bool(
            await session.scalar(select(func.count()).select_from(ProductCategory))
        )
        await session.rollback()
        await seed_catalog(session)
        guest = (await SessionService(session, get_settings()).bootstrap(raw_token=None)).context
    return guest, uuid4(), seeded_catalog


async def _concurrent_add_attempt(
    guest: GuestContext, client_message_id: UUID, quantity: int
) -> DraftQuotePublic:
    async with get_session_factory()() as session:
        tools = AgentMutationTools(
            AgentRuntimeContext(
                guest=guest,
                client_message_id=client_message_id,
                session=session,
                quotations=QuotationService(session, get_settings()),
                support=SupportInquiryService(session, get_settings()),
            )
        )
        return await tools.add_quote_item(
            AddQuoteItemInput(sku="PPE-NIT-M", quantity=quantity), action_ordinal=0
        )


async def _delete_committed_guest_context(guest: GuestContext, *, seeded_catalog: bool) -> None:
    async with get_session_factory()() as session, session.begin():
        draft_ids = select(QuoteDraft.id).where(
            QuoteDraft.guest_session_id == guest.guest_session_id
        )
        await session.execute(
            delete(AgentOperationMapping).where(
                AgentOperationMapping.guest_session_id == guest.guest_session_id
            )
        )
        await session.execute(
            delete(IdempotencyOperation).where(
                IdempotencyOperation.guest_session_id == guest.guest_session_id
            )
        )
        await session.execute(delete(QuoteDraftLine).where(QuoteDraftLine.draft_id.in_(draft_ids)))
        await session.execute(
            delete(QuoteDraft).where(QuoteDraft.guest_session_id == guest.guest_session_id)
        )
        await session.execute(
            delete(ConversationMessage).where(
                ConversationMessage.conversation_id == guest.conversation_id
            )
        )
        await session.execute(delete(Conversation).where(Conversation.id == guest.conversation_id))
        await session.execute(delete(GuestSession).where(GuestSession.id == guest.guest_session_id))
        if seeded_catalog:
            await session.execute(delete(SkuCompatibility))
            await session.execute(delete(InventoryItem))
            await session.execute(delete(SkuVariant))
            await session.execute(delete(ProductListing))
            await session.execute(delete(ProductCategory))
