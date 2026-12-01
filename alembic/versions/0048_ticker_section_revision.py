"""Invalidate the UI revision when a ticker section is published."""

from collections.abc import Sequence

from alembic import op

revision: str = "0048"
down_revision: str | None = "0047"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TRIGGER ticker_sections_ui_revision
        AFTER INSERT OR UPDATE OR DELETE ON ticker_sections
        FOR EACH ROW EXECUTE FUNCTION bump_ui_data_revision()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER ticker_sections_ui_revision ON ticker_sections")
