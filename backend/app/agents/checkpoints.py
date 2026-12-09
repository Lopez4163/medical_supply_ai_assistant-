"""PostgreSQL-backed persistence for validated AI-04 conversation state."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import CheckpointMetadata, empty_checkpoint
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from app.agents.conversation_state import ConversationCheckpointState
from app.models.conversation import Conversation

_STATE_CHANNEL = "conversation_state"
_CHECKPOINT_NAMESPACE = "notiventa/conversation"


class InvalidConversationCheckpoint(Exception):
    """A persisted checkpoint cannot safely be used as executable conversation state."""


def checkpointer_connection_string(database_url: str) -> str:
    """Convert the SQLAlchemy psycopg URL to the libpq form used by the official saver."""
    url = make_url(database_url)
    if url.drivername != "postgresql+psycopg" or not url.host or not url.database:
        raise ValueError("A PostgreSQL psycopg database URL is required for checkpoints.")
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


class ConversationCheckpointStore:
    """Persist checkpoint-authoritative state under the app-owned conversation thread ID."""

    def __init__(self, saver: AsyncPostgresSaver) -> None:
        self._saver = saver

    async def save(
        self, *, conversation: Conversation, state: ConversationCheckpointState
    ) -> RunnableConfig:
        self._validate_conversation_state(conversation=conversation, state=state)
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"][_STATE_CHANNEL] = state.model_dump(mode="json")
        checkpoint["channel_versions"][_STATE_CHANNEL] = checkpoint["id"]
        checkpoint["updated_channels"] = [_STATE_CHANNEL]
        metadata = cast(
            CheckpointMetadata,
            {"source": "update", "step": 0, "writes": None, "parents": {}},
        )
        return await self._saver.aput(
            self._config(conversation),
            checkpoint,
            metadata,
            {_STATE_CHANNEL: checkpoint["id"]},
        )

    async def load(self, *, conversation: Conversation) -> ConversationCheckpointState | None:
        stored = await self._saver.aget_tuple(self._config(conversation))
        if stored is None:
            return None
        value = stored.checkpoint["channel_values"].get(_STATE_CHANNEL)
        if not isinstance(value, dict):
            raise InvalidConversationCheckpoint("Checkpoint state payload is unavailable.")
        try:
            state = ConversationCheckpointState.model_validate(value)
        except ValidationError as error:
            raise InvalidConversationCheckpoint("Checkpoint state payload is invalid.") from error
        self._validate_conversation_state(conversation=conversation, state=state)
        return state

    @staticmethod
    def _config(conversation: Conversation) -> RunnableConfig:
        return {
            "configurable": {
                "thread_id": conversation.langgraph_thread_id,
                "checkpoint_ns": _CHECKPOINT_NAMESPACE,
            }
        }

    @staticmethod
    def _validate_conversation_state(
        *, conversation: Conversation, state: ConversationCheckpointState
    ) -> None:
        if state.session_id != conversation.guest_session_id:
            raise InvalidConversationCheckpoint("Checkpoint session does not match conversation.")


@asynccontextmanager
async def postgres_checkpoint_store(
    database_url: str,
) -> AsyncIterator[ConversationCheckpointStore]:
    """Create an injected saver. Alembic, not this function, owns schema setup."""
    async with AsyncPostgresSaver.from_conn_string(
        checkpointer_connection_string(database_url)
    ) as saver:
        yield ConversationCheckpointStore(saver)
