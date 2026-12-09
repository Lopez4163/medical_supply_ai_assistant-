"""Trusted AI-04 runtime construction and checkpoint-bound protected action recovery.

This module deliberately accepts only server-persisted identifiers.  A future public
LangGraph ChatService must append and accept a customer turn before calling the
factory; model output is never an authority for identity, confirmation, or reviews.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.conversation_state import ConversationCheckpointState
from app.agents.mutation_tools import (
    AgentRuntimeContext,
    ProtectedActionUnavailable,
    ServerHeldReviewState,
)
from app.core.settings import Settings
from app.models.conversation import Conversation, ConversationMessage
from app.services.quotations import QuotationService
from app.services.sessions import GuestContext
from app.services.support import SupportInquiryService


class AcceptedClientTurnInvalid(Exception):
    """A client message is not an accepted user turn in the authenticated conversation."""


class AcceptedClientTurnAlreadyCompleted(AcceptedClientTurnInvalid):
    """A completed client turn must replay its saved assistant response, not execute again."""


class AgentRuntimeContextFactory:
    """Build mutation-tool context from trusted persistence under the caller transaction."""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._settings = settings

    async def build(
        self,
        *,
        guest: GuestContext,
        client_message_id: UUID,
        review_state: ServerHeldReviewState | None = None,
    ) -> AgentRuntimeContext:
        conversation = await self._scoped_conversation(guest=guest)
        user_message = await self._accepted_user_turn(
            conversation=conversation,
            client_message_id=client_message_id,
            require_uncompleted=True,
        )
        assert user_message.client_message_id == client_message_id
        return self._runtime(
            guest=guest, client_message_id=client_message_id, review_state=review_state
        )

    async def build_for_pending_action(
        self,
        *,
        guest: GuestContext,
        state: ConversationCheckpointState,
        request_id: UUID,
        confirmation_client_message_id: UUID,
    ) -> AgentRuntimeContext:
        """Build a protected runtime only after both bound turns are persisted and scoped."""
        review_state = protected_review_state_from_checkpoint(
            state=state,
            guest=guest,
            request_id=request_id,
            accepted_client_message_id=confirmation_client_message_id,
        )
        action = state.pending_action
        assert action is not None  # checked by protected_review_state_from_checkpoint above
        conversation = await self._scoped_conversation(guest=guest)
        await self._accepted_user_turn(
            conversation=conversation,
            client_message_id=action.originating_client_message_id,
            require_uncompleted=False,
        )
        await self._accepted_user_turn(
            conversation=conversation,
            client_message_id=confirmation_client_message_id,
            require_uncompleted=True,
        )
        return self._runtime(
            guest=guest,
            client_message_id=confirmation_client_message_id,
            review_state=review_state,
        )

    async def _scoped_conversation(self, *, guest: GuestContext) -> Conversation:
        conversation = await self._session.scalar(
            select(Conversation)
            .where(
                Conversation.id == guest.conversation_id,
                Conversation.guest_session_id == guest.guest_session_id,
            )
            .with_for_update()
        )
        if conversation is None:
            raise AcceptedClientTurnInvalid
        return conversation

    async def _accepted_user_turn(
        self,
        *,
        conversation: Conversation,
        client_message_id: UUID,
        require_uncompleted: bool,
    ) -> ConversationMessage:
        user_message = await self._session.scalar(
            select(ConversationMessage)
            .where(
                ConversationMessage.conversation_id == conversation.id,
                ConversationMessage.client_message_id == client_message_id,
                ConversationMessage.role == "user",
                ConversationMessage.message_kind == "turn",
            )
            .with_for_update()
        )
        if user_message is None:
            raise AcceptedClientTurnInvalid
        if not require_uncompleted:
            return user_message
        completed = await self._session.scalar(
            select(ConversationMessage.id).where(
                ConversationMessage.conversation_id == conversation.id,
                ConversationMessage.server_ordinal == user_message.server_ordinal + 1,
                ConversationMessage.role == "assistant",
            )
        )
        if completed is not None:
            raise AcceptedClientTurnAlreadyCompleted
        return user_message

    def _runtime(
        self,
        *,
        guest: GuestContext,
        client_message_id: UUID,
        review_state: ServerHeldReviewState | None,
    ) -> AgentRuntimeContext:
        return AgentRuntimeContext(
            guest=guest,
            client_message_id=client_message_id,
            session=self._session,
            quotations=QuotationService(self._session, self._settings),
            support=SupportInquiryService(self._session, self._settings),
            review_state=review_state or ServerHeldReviewState(),
        )


def protected_review_state_from_checkpoint(
    *,
    state: ConversationCheckpointState,
    guest: GuestContext,
    request_id: UUID,
    accepted_client_message_id: UUID,
    now: datetime | None = None,
) -> ServerHeldReviewState:
    """Translate one confirmed checkpoint action into opaque, server-held review data.

    The deterministic quotation/support services revalidate the referenced database
    review while holding their locks.  This function therefore never reconstructs a
    public token, trusts model text, or treats a bare affirmative as confirmation.
    """
    action = state.pending_action
    current_time = now or datetime.now(UTC)
    if (
        state.session_id != guest.guest_session_id
        or state.active_request_id != request_id
        or action is None
        or action.status != "pending"
        or action.originating_request_id != request_id
        or action.guest_session_id != guest.guest_session_id
        or action.expires_at <= current_time
        or action.confirmation_client_message_id != accepted_client_message_id
        or action.review_handle_id is None
    ):
        raise ProtectedActionUnavailable
    if action.kind == "quote_review":
        if action.quote_version is None:
            raise ProtectedActionUnavailable
        return ServerHeldReviewState(
            quote_review_id=action.review_handle_id,
            quote_guest_session_id=guest.guest_session_id,
            quote_expected_version=action.quote_version,
            quote_confirmed=True,
            quote_confirmation_client_message_id=accepted_client_message_id,
        )
    if action.kind == "support_review":
        return ServerHeldReviewState(
            support_review_id=action.review_handle_id,
            support_guest_session_id=guest.guest_session_id,
            support_confirmed=True,
            support_confirmation_client_message_id=accepted_client_message_id,
        )
    raise ProtectedActionUnavailable
