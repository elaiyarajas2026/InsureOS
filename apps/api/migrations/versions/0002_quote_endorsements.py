"""quotes.endorsements: endorsement codes required by the underwriting decision (Phase 3)

Revision ID: 0002_quote_endorsements
Revises: 0001_initial
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_quote_endorsements"
down_revision: Union[str, Sequence[str], None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
    with op.batch_alter_table("quotes") as batch:
        batch.add_column(sa.Column("endorsements", json_type, nullable=True))
    op.execute("UPDATE quotes SET endorsements = '[]' WHERE endorsements IS NULL")
    with op.batch_alter_table("quotes") as batch:
        batch.alter_column("endorsements", existing_type=json_type, nullable=False)


def downgrade() -> None:
    with op.batch_alter_table("quotes") as batch:
        batch.drop_column("endorsements")
