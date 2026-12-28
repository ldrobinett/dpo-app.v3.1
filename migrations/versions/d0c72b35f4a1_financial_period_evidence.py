"""Persist immutable monthly forecast revisions and final input evidence."""
from alembic import op
import sqlalchemy as sa

revision = "d0c72b35f4a1"
down_revision = "b72d8f604a91"
branch_labels = None
depends_on = None
TABLE = "financial_period_evidence"


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table(TABLE):
        # The isolated SQLite pilot can install just this additive table without
        # stamping unrelated migrations; later Alembic upgrade verifies it.
        required = {"id", "store_id", "year", "month", "kind", "revision",
                    "captured_at", "actor_id", "payload", "payload_sha256"}
        columns = {column["name"] for column in inspector.get_columns(TABLE)}
        unique = {tuple(c["column_names"]) for c in inspector.get_unique_constraints(TABLE)}
        if required != columns or ("store_id", "year", "month", "kind", "revision") not in unique:
            raise RuntimeError("Existing financial_period_evidence table is incompatible. Review before upgrade.")
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("managed_store.id"), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("month", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("captured_at", sa.DateTime(), nullable=False),
        sa.Column("actor_id", sa.Integer()),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("payload_sha256", sa.String(64), nullable=False),
        sa.UniqueConstraint("store_id", "year", "month", "kind", "revision",
                            name="uq_financial_period_evidence_revision"),
        sa.CheckConstraint("month BETWEEN 1 AND 12", name="ck_financial_period_evidence_month"),
        sa.CheckConstraint("kind IN ('forecast', 'actual')", name="ck_financial_period_evidence_kind"),
        sa.CheckConstraint("revision >= 1", name="ck_financial_period_evidence_revision"),
    )


def downgrade():
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {TABLE} LIMIT 1")).first():
        raise RuntimeError("Financial evidence exists. Preserve and explicitly migrate it before downgrading.")
    op.drop_table(TABLE)
