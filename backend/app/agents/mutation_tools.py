"""Fail-closed, trusted-runtime wrappers for agent-driven quote and support actions."""

from __future__ import annotations

import hashlib
import json
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ai import AgentOperationMapping
from app.schemas.quotations import DraftQuotePublic, QuoteSubmissionPublic
from app.schemas.support import SupportInquiryPublic
from app.services.quotations import QuotationService
from app.services.sessions import GuestContext
from app.services.support import SupportInquiryService


class AgentToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AddQuoteItemInput(AgentToolInput):
    sku: str = Field(min_length=1, max_length=64)
    quantity: int = Field(strict=True, gt=0)


class UpdateQuoteItemInput(AgentToolInput):
    line_id: UUID
    quantity: int = Field(strict=True, gt=0)
    mode: Literal["replace", "increment"]


class RemoveQuoteItemInput(AgentToolInput):
    line_id: UUID


class ConfirmProtectedActionInput(AgentToolInput):
    confirmation: Literal[True]


class AgentOperationPayloadMismatch(Exception):
    """The same accepted turn/action was attempted with changed business data."""


class ProtectedActionUnavailable(Exception):
    """No server-held, confirmed review state authorizes this protected action."""


@dataclass(frozen=True)
class ServerHeldReviewState:
    """Opaque database review handles; raw tokens never enter agent state or tool fields."""

    quote_review_id: UUID | None = None
    quote_guest_session_id: UUID | None = None
    quote_expected_version: int | None = None
    quote_confirmed: bool = False
    quote_confirmation_client_message_id: UUID | None = None
    support_review_id: UUID | None = None
    support_guest_session_id: UUID | None = None
    support_confirmed: bool = False
    support_confirmation_client_message_id: UUID | None = None


@dataclass(frozen=True)
class AgentRuntimeContext:
    """Trusted request context injected by a future ChatService, never by a model.

    AI-04 must construct this only after it verifies that ``client_message_id`` is an
    accepted user turn belonging to ``guest.conversation_id``.
    """

    guest: GuestContext
    client_message_id: UUID
    session: AsyncSession
    quotations: QuotationService
    support: SupportInquiryService
    review_state: ServerHeldReviewState = field(default_factory=ServerHeldReviewState)


class AgentMutationTools:
    """Six documented mutation/draft wrappers sharing the direct-API service layer."""

    def __init__(self, runtime: AgentRuntimeContext) -> None:
        self._runtime = runtime

    async def add_quote_item(
        self, value: AddQuoteItemInput, *, action_ordinal: int
    ) -> DraftQuotePublic:
        async with self._transaction():
            draft = await self._runtime.quotations.get_draft(guest=self._runtime.guest)
            operation_id, expected_version = await self._operation_id(
                "add_quote_item", action_ordinal, value, draft.version if draft else 0
            )
            assert expected_version is not None
            return await self._runtime.quotations.add_line(
                guest=self._runtime.guest,
                sku=value.sku,
                quantity=value.quantity,
                expected_version=expected_version,
                operation_id=operation_id,
            )

    async def update_quote_item(
        self, value: UpdateQuoteItemInput, *, action_ordinal: int
    ) -> DraftQuotePublic:
        async with self._transaction():
            draft = await self._require_draft()
            operation_id, expected_version = await self._operation_id(
                "update_quote_item", action_ordinal, value, draft.version
            )
            assert expected_version is not None
            return await self._runtime.quotations.update_line(
                guest=self._runtime.guest,
                line_id=value.line_id,
                quantity=value.quantity,
                mode=value.mode,
                expected_version=expected_version,
                operation_id=operation_id,
            )

    async def remove_quote_item(
        self, value: RemoveQuoteItemInput, *, action_ordinal: int
    ) -> DraftQuotePublic:
        async with self._transaction():
            draft = await self._require_draft()
            operation_id, expected_version = await self._operation_id(
                "remove_quote_item", action_ordinal, value, draft.version
            )
            assert expected_version is not None
            return await self._runtime.quotations.remove_line(
                guest=self._runtime.guest,
                line_id=value.line_id,
                expected_version=expected_version,
                operation_id=operation_id,
            )

    async def get_draft_quote(self) -> DraftQuotePublic | None:
        return await self._runtime.quotations.get_draft(guest=self._runtime.guest)

    async def submit_quote_request(
        self, value: ConfirmProtectedActionInput, *, action_ordinal: int
    ) -> QuoteSubmissionPublic:
        state = self._runtime.review_state
        if (
            not value.confirmation
            or not state.quote_confirmed
            or state.quote_review_id is None
            or state.quote_guest_session_id != self._runtime.guest.guest_session_id
            or state.quote_confirmation_client_message_id != self._runtime.client_message_id
        ):
            raise ProtectedActionUnavailable
        if state.quote_expected_version is None:
            raise ProtectedActionUnavailable
        async with self._transaction():
            operation_id, _ = await self._operation_id(
                "submit_quote_request", action_ordinal, value, state.quote_expected_version
            )
            reconciled = await self._runtime.quotations.reconcile_submission(
                guest=self._runtime.guest, operation_id=operation_id
            )
            if reconciled is not None:
                return reconciled
            return await self._runtime.quotations.submit_draft_by_review_id(
                guest=self._runtime.guest,
                review_id=state.quote_review_id,
                expected_version=state.quote_expected_version,
                operation_id=operation_id,
            )

    async def submit_support_inquiry(
        self, value: ConfirmProtectedActionInput, *, action_ordinal: int
    ) -> SupportInquiryPublic:
        state = self._runtime.review_state
        if (
            not value.confirmation
            or not state.support_confirmed
            or state.support_review_id is None
            or state.support_guest_session_id != self._runtime.guest.guest_session_id
            or state.support_confirmation_client_message_id != self._runtime.client_message_id
        ):
            raise ProtectedActionUnavailable
        async with self._transaction():
            operation_id, _ = await self._operation_id(
                "submit_support_inquiry", action_ordinal, value, None
            )
            reconciled = await self._runtime.support.reconcile(
                guest=self._runtime.guest, operation_id=operation_id
            )
            if reconciled is not None:
                return reconciled
            return await self._runtime.support.submit_by_review_id(
                guest=self._runtime.guest,
                review_id=state.support_review_id,
                operation_id=operation_id,
            )

    async def _require_draft(self) -> DraftQuotePublic:
        draft = await self._runtime.quotations.get_draft(guest=self._runtime.guest)
        if draft is None:
            raise ProtectedActionUnavailable
        return draft

    def _transaction(self) -> AbstractAsyncContextManager[object]:
        session = self._runtime.session
        return session.begin_nested() if session.in_transaction() else session.begin()

    async def _operation_id(
        self,
        tool_name: str,
        action_ordinal: int,
        value: AgentToolInput,
        expected_version: int | None,
    ) -> tuple[UUID, int | None]:
        if action_ordinal < 0:
            raise ValueError("Agent action ordinal must not be negative.")
        fingerprint = hashlib.sha256(
            json.dumps(
                value.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        mapping = await self._load_mapping(tool_name=tool_name, action_ordinal=action_ordinal)
        if mapping is not None:
            return self._validated_existing_mapping(mapping=mapping, fingerprint=fingerprint)

        operation_id = uuid4()
        try:
            # A missing row cannot be locked. Keep the insert in its own savepoint so a
            # simultaneous winner does not abort the caller's protected transaction.
            async with self._runtime.session.begin_nested():
                self._runtime.session.add(
                    AgentOperationMapping(
                        guest_session_id=self._runtime.guest.guest_session_id,
                        conversation_id=self._runtime.guest.conversation_id,
                        client_message_id=self._runtime.client_message_id,
                        tool_name=tool_name,
                        action_ordinal=action_ordinal,
                        operation_id=operation_id,
                        payload_fingerprint=fingerprint,
                        expected_version=expected_version,
                    )
                )
                await self._runtime.session.flush()
        except IntegrityError as error:
            if not self._is_action_mapping_conflict(error):
                raise
            mapping = await self._load_mapping(tool_name=tool_name, action_ordinal=action_ordinal)
            if mapping is None:
                raise
            return self._validated_existing_mapping(mapping=mapping, fingerprint=fingerprint)
        return operation_id, expected_version

    async def _load_mapping(
        self, *, tool_name: str, action_ordinal: int
    ) -> AgentOperationMapping | None:
        return await self._runtime.session.scalar(
            select(AgentOperationMapping)
            .where(
                AgentOperationMapping.conversation_id == self._runtime.guest.conversation_id,
                AgentOperationMapping.client_message_id == self._runtime.client_message_id,
                AgentOperationMapping.tool_name == tool_name,
                AgentOperationMapping.action_ordinal == action_ordinal,
            )
            .with_for_update()
        )

    def _validated_existing_mapping(
        self, *, mapping: AgentOperationMapping, fingerprint: str
    ) -> tuple[UUID, int | None]:
        if mapping.guest_session_id != self._runtime.guest.guest_session_id:
            raise ProtectedActionUnavailable
        if mapping.payload_fingerprint != fingerprint:
            raise AgentOperationPayloadMismatch
        return mapping.operation_id, mapping.expected_version

    @staticmethod
    def _is_action_mapping_conflict(error: IntegrityError) -> bool:
        original = error.orig
        diagnostic = getattr(original, "diag", None)
        return (
            getattr(original, "sqlstate", None) == "23505"
            and getattr(diagnostic, "constraint_name", None) == "uq_agent_operation_mapping_action"
        )
