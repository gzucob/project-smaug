"""Persist synchronization progress independently of financial revisions."""

import sqlalchemy as sa
from alembic import op

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None

_COLUMNS = {
    "stage": sa.String(40),
    "progress_current": sa.BigInteger(),
    "progress_total": sa.BigInteger(),
    "progress_unit": sa.String(16),
    "stage_started_at": sa.DateTime(timezone=True),
    "progress_updated_at": sa.DateTime(timezone=True),
    "retry_at": sa.DateTime(timezone=True),
    "error_code": sa.String(64),
    "last_successful_revision": sa.String(64),
}


def upgrade() -> None:
    for name, kind in _COLUMNS.items():
        op.add_column("price_refresh_status", sa.Column(name, kind))


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("price_refresh_status", name)
