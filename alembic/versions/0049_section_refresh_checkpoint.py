"""Track the source evidence published for ticker sections."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0049"
down_revision: str | None = "0048"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("refresh_checkpoint", sa.Column("section_sources", sa.JSON()))


def downgrade() -> None:
    op.drop_column("refresh_checkpoint", "section_sources")
