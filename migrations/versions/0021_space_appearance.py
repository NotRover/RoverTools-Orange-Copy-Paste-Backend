"""Add spaces.icon and spaces.color

The owner can choose a space's tile, an icon and a colour that every member
sees. Both hold keys from the client's own icon and colour sets, not values,
and NULL means the client's automatic pick, so existing spaces look as they do
until their owner chooses.

Additive, nullable, non-destructive.

Revision ID: 0021
Revises: 0020
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: Union[str, None] = "0020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("spaces", sa.Column("icon", sa.Text(), nullable=True))
    op.add_column("spaces", sa.Column("color", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("spaces", "color")
    op.drop_column("spaces", "icon")
