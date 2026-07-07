"""Add Duffel as a flight booking provider.

Revision ID: 031_add_duffel_booking_provider
Revises: 030_add_cancelled_to_trip_status
"""

from typing import Sequence, Union

from alembic import op


revision: str = "031_add_duffel_booking_provider"
down_revision: Union[str, None] = "030_add_cancelled_to_trip_status"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TYPE booking_provider ADD VALUE IF NOT EXISTS 'duffel'")


def downgrade() -> None:
    # PostgreSQL cannot remove an enum value without recreating the type.
    pass
