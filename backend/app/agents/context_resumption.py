"""Deterministic context resumption and safe model-facing checkpoint projections."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.agents.conversation_state import (
    MAX_CONTEXT_SUMMARY_CHARACTERS,
    ConversationCheckpointState,
    RequestContext,
    activate_request_context,
    compact_request_context,
)

MAX_MODEL_MESSAGES = 6
MAX_MODEL_MESSAGE_CHARACTERS = 800
MAX_INACTIVE_CONTEXT_METADATA = 4
_RESUMPTION_CUES = ("go back", "what about", "continue", "previous", "earlier", "discussed")
_REFERENCE_STOP_WORDS = {
    "about",
    "back",
    "continue",
    "discussed",
    "earlier",
    "from",
    "go",
    "my",
    "previous",
    "request",
    "the",
    "to",
    "we",
    "what",
}


class ContextSelectionUnavailable(Exception):
    """The supplied state cannot be selected for the trusted guest session."""


@dataclass(frozen=True)
class ContextSelectionResult:
    status: Literal["resumed", "ambiguous", "no_match"]
    state: ConversationCheckpointState
    clarification: str | None = None


class ModelContextMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=MAX_MODEL_MESSAGE_CHARACTERS)


class InactiveContextMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    topic: str = Field(min_length=1, max_length=160)
    summary: str = Field(min_length=1, max_length=MAX_CONTEXT_SUMMARY_CHARACTERS)


class ModelContextProjection(BaseModel):
    """Untrusted prompt material deliberately separated from executable checkpoint state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    messages: tuple[ModelContextMessage, ...] = Field(max_length=MAX_MODEL_MESSAGES)
    active_summary: str | None = Field(default=None, max_length=MAX_CONTEXT_SUMMARY_CHARACTERS)
    inactive_contexts: tuple[InactiveContextMetadata, ...] = Field(
        default=(), max_length=MAX_INACTIVE_CONTEXT_METADATA
    )


def resume_context_from_text(
    state: ConversationCheckpointState, *, guest_session_id: UUID, text: str
) -> ContextSelectionResult:
    """Resume one unambiguous stored topic without allowing text to authorize an action."""
    _require_session(state=state, guest_session_id=guest_session_id)
    normalized = _normalize(text)
    if not normalized or not any(cue in normalized for cue in _RESUMPTION_CUES):
        return ContextSelectionResult(status="no_match", state=state)
    inactive_ids = [item for item in state.request_order if item != state.active_request_id]
    matches = [
        request_id
        for request_id in inactive_ids
        if _matches_reference(state.requests[request_id], normalized)
    ]
    if not matches and _is_targetless_resumption(normalized):
        matches = inactive_ids
    if len(matches) == 1:
        return ContextSelectionResult(
            status="resumed", state=activate_request_context(state, matches[0])
        )
    if len(matches) > 1:
        topics = ", ".join(state.requests[request_id].topic for request_id in matches[:3])
        return ContextSelectionResult(
            status="ambiguous",
            state=state,
            clarification=(
                f"I found more than one earlier request: {topics}. Which one do you mean?"
            ),
        )
    return ContextSelectionResult(status="no_match", state=state)


def project_model_context(
    state: ConversationCheckpointState, *, guest_session_id: UUID
) -> ModelContextProjection:
    """Project only bounded conversational hints; never expose executable protected state."""
    _require_session(state=state, guest_session_id=guest_session_id)
    active = state.requests.get(state.active_request_id) if state.active_request_id else None
    active_summary = _summary_for_prompt(active) if active is not None else None
    inactive = [
        state.requests[request_id]
        for request_id in reversed(state.request_order)
        if request_id != state.active_request_id
    ][:MAX_INACTIVE_CONTEXT_METADATA]
    messages: list[ModelContextMessage] = []
    for message in state.messages[-MAX_MODEL_MESSAGES:]:
        if message.role == "user":
            messages.append(
                ModelContextMessage(
                    role="user", content=message.content[:MAX_MODEL_MESSAGE_CHARACTERS]
                )
            )
        elif message.role == "assistant":
            messages.append(
                ModelContextMessage(
                    role="assistant", content=message.content[:MAX_MODEL_MESSAGE_CHARACTERS]
                )
            )
    return ModelContextProjection(
        messages=tuple(messages),
        active_summary=active_summary,
        inactive_contexts=tuple(
            InactiveContextMetadata(topic=context.topic, summary=_summary_for_prompt(context))
            for context in inactive
        ),
    )


def _require_session(*, state: ConversationCheckpointState, guest_session_id: UUID) -> None:
    if state.session_id != guest_session_id:
        raise ContextSelectionUnavailable


def _summary_for_prompt(context: RequestContext) -> str:
    return context.summary or compact_request_context(context).summary or context.topic


def _matches_reference(context: RequestContext, text: str) -> bool:
    candidates = f"{context.topic} {context.selected_sku or ''}".casefold()
    candidate_tokens = set(re.findall(r"[a-z0-9]+", candidates))
    reference_tokens = {
        token for token in re.findall(r"[a-z0-9]+", text) if token not in _REFERENCE_STOP_WORDS
    }
    return bool(candidate_tokens & reference_tokens)


def _is_targetless_resumption(text: str) -> bool:
    tokens = set(re.findall(r"[a-z0-9]+", text))
    return not (tokens - _REFERENCE_STOP_WORDS)


def _normalize(text: str) -> str:
    return " ".join(text.casefold().split())
