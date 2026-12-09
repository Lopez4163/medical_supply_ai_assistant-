"""Validated, checkpoint-authoritative internal conversation state for AI-04."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_REQUEST_CONTEXTS = 5
MAX_RECENT_MESSAGES = 20
MAX_CONTEXT_SUMMARY_CHARACTERS = 600


class _StateModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CheckpointMessage(_StateModel):
    """A bounded, prompt-eligible message; customer history remains separately persisted."""

    role: Literal["user", "assistant", "tool", "system"]
    content: str = Field(min_length=1, max_length=2_000)


class RequestContext(_StateModel):
    """Non-authoritative conversational references for one natural-language topic."""

    id: UUID = Field(default_factory=uuid4)
    topic: str = Field(min_length=1, max_length=160)
    filters: dict[str, str | int | float | bool | None] = Field(default_factory=dict, max_length=20)
    selected_sku: str | None = Field(default=None, max_length=64)
    requested_quantity: int | None = Field(default=None, strict=True, gt=0)
    summary: str | None = Field(default=None, max_length=MAX_CONTEXT_SUMMARY_CHARACTERS)
    unanswered_clarification: str | None = Field(default=None, max_length=1_000)


class PendingAction(_StateModel):
    """Server-held workflow metadata. Raw review tokens are intentionally absent."""

    id: UUID = Field(default_factory=uuid4)
    originating_request_id: UUID
    guest_session_id: UUID
    originating_client_message_id: UUID
    kind: Literal["clarification", "quote_review", "support_review"]
    expires_at: datetime
    status: Literal["pending", "cancelled", "expired", "invalidated"] = "pending"
    confirmation_client_message_id: UUID | None = None
    required_fields: tuple[str, ...] = ()
    review_content_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    review_handle_id: UUID | None = None
    quote_version: int | None = Field(default=None, strict=True, ge=0)

    @model_validator(mode="after")
    def requires_timezone_aware_expiry(self) -> PendingAction:
        if self.expires_at.tzinfo is None:
            raise ValueError("Pending action expiry must be timezone-aware.")
        return self


class ConversationCheckpointState(_StateModel):
    """The LangGraph checkpoint payload; it is the sole executable-state authority."""

    messages: tuple[CheckpointMessage, ...] = Field(default=(), max_length=MAX_RECENT_MESSAGES)
    active_request_id: UUID | None = None
    requests: dict[UUID, RequestContext] = Field(
        default_factory=dict, max_length=MAX_REQUEST_CONTEXTS
    )
    request_order: tuple[UUID, ...] = Field(default=(), max_length=MAX_REQUEST_CONTEXTS)
    pending_action: PendingAction | None = None
    session_id: UUID
    draft_quote_id: UUID | None = None

    @model_validator(mode="after")
    def validates_internal_references(self) -> ConversationCheckpointState:
        request_ids = set(self.requests)
        if any(context.id != request_id for request_id, context in self.requests.items()):
            raise ValueError("Request context keys must match their context IDs.")
        if (
            len(set(self.request_order)) != len(self.request_order)
            or set(self.request_order) != request_ids
        ):
            raise ValueError("Request order must contain every request exactly once.")
        if not request_ids and self.active_request_id is not None:
            raise ValueError("An empty state cannot have an active request.")
        if request_ids and self.active_request_id is None:
            raise ValueError("A non-empty state requires an active request.")
        if self.active_request_id is not None and self.active_request_id not in request_ids:
            raise ValueError("Active request must exist in the request set.")
        if self.active_request_id is not None and self.request_order[-1] != self.active_request_id:
            raise ValueError("Active request must be the most recently used request.")
        if self.pending_action is not None:
            if self.pending_action.guest_session_id != self.session_id:
                raise ValueError("Pending action must be bound to the checkpoint session.")
            if self.pending_action.originating_request_id not in request_ids:
                raise ValueError("Pending action must belong to a saved request.")
        return self


def empty_conversation_state(
    *, session_id: UUID, draft_quote_id: UUID | None = None
) -> ConversationCheckpointState:
    return ConversationCheckpointState(session_id=session_id, draft_quote_id=draft_quote_id)


def create_request_context(
    state: ConversationCheckpointState, context: RequestContext
) -> ConversationCheckpointState:
    """Create and activate a context, evicting only the oldest inactive one at capacity."""
    requests = _summarize_active_context(state)
    order = list(state.request_order)
    pending_action = state.pending_action
    if context.id in requests:
        raise ValueError("Request context already exists.")
    if len(requests) >= MAX_REQUEST_CONTEXTS:
        eviction_id = next(
            (request_id for request_id in order if request_id != state.active_request_id), None
        )
        if eviction_id is None:
            raise ValueError("Cannot evict the active request context.")
        del requests[eviction_id]
        order.remove(eviction_id)
        if pending_action is not None and pending_action.originating_request_id == eviction_id:
            # A pending action cannot outlive its originating context. Its caller has no
            # valid request to resume, so removing it is the fail-closed invalidation.
            pending_action = None
    requests[context.id] = context
    order.append(context.id)
    return _replace_state(
        state,
        requests=requests,
        request_order=tuple(order),
        active_request_id=context.id,
        pending_action=pending_action,
    )


def activate_request_context(
    state: ConversationCheckpointState, request_id: UUID
) -> ConversationCheckpointState:
    """Activate an existing topic and record its LRU use without changing business records."""
    if request_id not in state.requests:
        raise ValueError("Request context does not exist.")
    requests = (
        _summarize_active_context(state)
        if request_id != state.active_request_id
        else state.requests
    )
    order = [item for item in state.request_order if item != request_id]
    order.append(request_id)
    return _replace_state(
        state, requests=requests, active_request_id=request_id, request_order=tuple(order)
    )


def resume_request_context(
    state: ConversationCheckpointState, request_id: UUID
) -> ConversationCheckpointState:
    """Natural-language matching belongs to the graph; resumption itself is deterministic."""
    return activate_request_context(state, request_id)


def update_request_context(
    state: ConversationCheckpointState, context: RequestContext
) -> ConversationCheckpointState:
    """Replace one validated context and mark it recently used after a meaningful update."""
    if context.id not in state.requests:
        raise ValueError("Request context does not exist.")
    requests = deepcopy(state.requests)
    requests[context.id] = context
    updated = _replace_state(state, requests=requests)
    return activate_request_context(updated, context.id)


def append_checkpoint_messages(
    state: ConversationCheckpointState, *messages: CheckpointMessage
) -> ConversationCheckpointState:
    """Keep only the bounded tail used as non-authoritative conversational context."""
    return _replace_state(state, messages=(*state.messages, *messages)[-MAX_RECENT_MESSAGES:])


def compact_request_context(context: RequestContext) -> RequestContext:
    """Create a bounded hint from safe request fields, never business or authorization state."""
    parts = [f"Topic: {context.topic.strip()}"]
    if context.selected_sku:
        parts.append(f"Product interest: {context.selected_sku}")
    if context.requested_quantity is not None:
        parts.append(f"Requested quantity: {context.requested_quantity}")
    safe_filters = [
        f"{key}={value}"
        for key, value in sorted(context.filters.items())
        if _is_safe_summary_filter(key)
    ][:5]
    if safe_filters:
        parts.append(f"Constraints: {', '.join(safe_filters)}")
    if context.unanswered_clarification:
        parts.append(f"Unresolved question: {context.unanswered_clarification.strip()}")
    return context.model_copy(update={"summary": "; ".join(parts)[:MAX_CONTEXT_SUMMARY_CHARACTERS]})


def create_pending_action(
    state: ConversationCheckpointState, action: PendingAction, *, now: datetime | None = None
) -> ConversationCheckpointState:
    """Bind a new pending action to the currently active request and trusted session."""
    current_time = now or datetime.now(UTC)
    if action.expires_at <= current_time:
        raise ValueError("Pending action must not already be expired.")
    if action.guest_session_id != state.session_id:
        raise ValueError("Pending action session does not match checkpoint session.")
    if action.originating_request_id != state.active_request_id:
        raise ValueError("Pending action must originate from the active request.")
    if state.pending_action is not None and state.pending_action.status == "pending":
        raise ValueError("A pending action already exists.")
    return _replace_state(state, pending_action=action)


def expire_pending_action(
    state: ConversationCheckpointState, *, now: datetime | None = None
) -> ConversationCheckpointState:
    """Mark an elapsed action terminal without allowing it to authorize a later response."""
    action = state.pending_action
    current_time = now or datetime.now(UTC)
    if action is None or action.status != "pending" or action.expires_at > current_time:
        return state
    return _replace_state(state, pending_action=action.model_copy(update={"status": "expired"}))


def cancel_pending_action(
    state: ConversationCheckpointState, *, request_id: UUID
) -> ConversationCheckpointState:
    """Cancel only the action owned by the indicated request, preserving other context."""
    action = state.pending_action
    if action is None or action.originating_request_id != request_id or action.status != "pending":
        return state
    return _replace_state(state, pending_action=action.model_copy(update={"status": "cancelled"}))


def invalidate_pending_action(
    state: ConversationCheckpointState, *, request_id: UUID
) -> ConversationCheckpointState:
    """Invalidate a request-bound action after its reviewed content or version changes."""
    action = state.pending_action
    if action is None or action.originating_request_id != request_id or action.status != "pending":
        return state
    return _replace_state(state, pending_action=action.model_copy(update={"status": "invalidated"}))


def confirm_pending_action(
    state: ConversationCheckpointState,
    *,
    request_id: UUID,
    accepted_client_message_id: UUID,
    now: datetime | None = None,
) -> ConversationCheckpointState:
    """Bind an explicit confirmation to one accepted turn in the active request only."""
    action = state.pending_action
    current_time = now or datetime.now(UTC)
    if (
        action is None
        or action.status != "pending"
        or action.expires_at <= current_time
        or action.originating_request_id != request_id
        or state.active_request_id != request_id
    ):
        raise ValueError("No active pending action can accept this confirmation.")
    if (
        action.confirmation_client_message_id is not None
        and action.confirmation_client_message_id != accepted_client_message_id
    ):
        raise ValueError("Pending action is already bound to a different confirmation turn.")
    return _replace_state(
        state,
        pending_action=action.model_copy(
            update={"confirmation_client_message_id": accepted_client_message_id}
        ),
    )


def _replace_state(
    state: ConversationCheckpointState, **updates: object
) -> ConversationCheckpointState:
    values = state.model_dump(mode="python")
    values.update(updates)
    return ConversationCheckpointState.model_validate(values)


def _summarize_active_context(state: ConversationCheckpointState) -> dict[UUID, RequestContext]:
    """Summarize only on a context transition and only when a fresh summary is needed."""
    if state.active_request_id is None:
        return state.requests
    active = state.requests[state.active_request_id]
    if active.summary is not None:
        return state.requests
    requests = deepcopy(state.requests)
    requests[active.id] = compact_request_context(active)
    return requests


def _is_safe_summary_filter(key: str) -> bool:
    normalized = key.casefold()
    protected_terms = ("token", "secret", "session", "credential", "operation", "review", "auth")
    return not any(term in normalized for term in protected_terms)
