"""artisan coverage radius is optional (NULL = no limit)

Revision ID: b7d2e9f4a1c6
Revises: a4c8e2f6b1d9
Create Date: 2026-12-14
"""

import sqlalchemy as sa

from alembic import op

revision = "b7d2e9f4a1c6"
down_revision = "a4c8e2f6b1d9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "artisan_profiles",
        "service_radius_km",
        existing_type=sa.Float(),
        nullable=True,
        server_default=None,
    )
    # 10 km was the column default, so it is treated as never chosen.
    op.execute(
        "UPDATE artisan_profiles SET service_radius_km = NULL WHERE service_radius_km = 10.0"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE artisan_profiles SET service_radius_km = 10.0 WHERE service_radius_km IS NULL"
    )
    op.alter_column(
        "artisan_profiles",
        "service_radius_km",
        existing_type=sa.Float(),
        nullable=False,
        server_default="10.0",
    )
