"""phone orders record the caller's consent to texts

Revision ID: 0036_order_sms_consent
Revises: 0035_store_tax_rate_optional
Create Date: 2026-12-28

The phone assistant asks after checkout whether it may text the caller about
the order (carrier A2P 10DLC verbal opt-in). The answer and its time are kept
on the order; texts are sent only when it is true.
"""
import sqlalchemy as sa
from alembic import op

revision = "0036_order_sms_consent"
down_revision = "0035_store_tax_rate_optional"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("sms_consent", sa.Boolean(), nullable=True))
    op.add_column("orders", sa.Column("sms_consent_at", sa.DateTime(timezone=False), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "sms_consent_at")
    op.drop_column("orders", "sms_consent")
