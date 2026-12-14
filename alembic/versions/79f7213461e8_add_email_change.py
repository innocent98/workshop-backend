"""add email change codes and session token version

Revision ID: 79f7213461e8
Revises: b7d2e9f4a1c6
Create Date: 2026-12-14

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "79f7213461e8"
down_revision: Union[str, None] = "b7d2e9f4a1c6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("token_version", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column("otps", sa.Column("target_email", sa.String(length=255), nullable=True))
    op.execute("ALTER TYPE otptype ADD VALUE IF NOT EXISTS 'email_change'")


def downgrade() -> None:
    # Postgres cannot drop one enum value, so the type is rebuilt without it.
    op.execute("DELETE FROM otps WHERE otp_type = 'email_change'")
    op.execute("ALTER TYPE otptype RENAME TO otptype_old")
    op.execute("CREATE TYPE otptype AS ENUM ('phone_verification', 'password_reset')")
    op.execute("ALTER TABLE otps ALTER COLUMN otp_type TYPE otptype USING otp_type::text::otptype")
    op.execute("DROP TYPE otptype_old")
    op.drop_column("otps", "target_email")
    op.drop_column("users", "token_version")
