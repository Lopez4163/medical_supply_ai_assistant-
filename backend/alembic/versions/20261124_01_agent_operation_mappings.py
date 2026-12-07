"""Add durable server-owned agent operation mappings."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261124_01"
down_revision: str | Sequence[str] | None = "20261123_01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "agent_operation_mappings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("guest_session_id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("client_message_id", sa.Uuid(), nullable=False),
        sa.Column("tool_name", sa.String(length=64), nullable=False),
        sa.Column("action_ordinal", sa.Integer(), nullable=False),
        sa.Column("operation_id", sa.Uuid(), nullable=False),
        sa.Column("payload_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("expected_version", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("action_ordinal >= 0", name="ck_agent_operation_mapping_ordinal"),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["guest_session_id"], ["guest_sessions.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "conversation_id",
            "client_message_id",
            "tool_name",
            "action_ordinal",
            name="uq_agent_operation_mapping_action",
        ),
        sa.UniqueConstraint("operation_id", name="uq_agent_operation_mapping_operation"),
    )
    op.create_index(
        "ix_agent_operation_mappings_guest_session_id",
        "agent_operation_mappings",
        ["guest_session_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_agent_operation_mappings_guest_session_id", table_name="agent_operation_mappings"
    )
    op.drop_table("agent_operation_mappings")
