"""Customer licences and the payments received for them.

Revision ID: e2a2026b1230
Revises: e1a2026b1230
Create Date: 2026-12-30

Every existing customer gets a complimentary licence to 31 March 2027, the end of
the extended free trial, so nobody starts out without one: each payroll bureau,
and each company no bureau runs. The demo workspace gets none, and neither does a
desktop install, whose licence is the signed file it was activated with.
"""

from datetime import date, datetime, timezone

from alembic import op
from flask import current_app
import sqlalchemy as sa

revision = "e2a2026b1230"
down_revision = "e1a2026b1230"
branch_labels = None
depends_on = None

COVERED_UNTIL = date(2027, 3, 31)
DEFAULT_LIMIT = 500
NOTE = "Added when licences were introduced, so an existing customer was covered from the start."


def upgrade():
    licence = op.create_table(
        "licence",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("client_company_id", sa.Integer(),
                  sa.ForeignKey("client_company.id", name="fk_licence_company")),
        sa.Column("bureau_id", sa.Integer(), sa.ForeignKey("bureau.id", name="fk_licence_bureau")),
        sa.Column("plan", sa.String(20), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("employee_limit", sa.Integer(), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=False),
        sa.Column("amount", sa.Float()),
        sa.Column("notes", sa.Text()),
        sa.Column("suspended_at", sa.DateTime()),
        sa.Column("suspended_reason", sa.String(255)),
        sa.Column("created_by_id", sa.Integer(), sa.ForeignKey("user.id", name="fk_licence_created_by")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("(client_company_id IS NULL) <> (bureau_id IS NULL)",
                           name="ck_licence_one_holder"),
        sa.CheckConstraint("ends_on > starts_on", name="ck_licence_dates"),
    )
    op.create_index("ix_licence_client_company_id", "licence", ["client_company_id"])
    op.create_index("ix_licence_bureau_id", "licence", ["bureau_id"])
    op.create_table(
        "licence_payment",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("licence_id", sa.Integer(),
                  sa.ForeignKey("licence.id", name="fk_licence_payment_licence"), nullable=False),
        sa.Column("amount", sa.Float(), nullable=False),
        sa.Column("method", sa.String(20), nullable=False),
        sa.Column("reference", sa.String(80)),
        sa.Column("received_on", sa.Date(), nullable=False),
        sa.Column("recorded_by_id", sa.Integer(),
                  sa.ForeignKey("user.id", name="fk_licence_payment_recorded_by")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_licence_payment_licence_id", "licence_payment", ["licence_id"])
    _cover_existing_customers(licence)


def _cover_existing_customers(licence):
    today = datetime.now(timezone.utc).date()
    if current_app.config["IS_DESKTOP"] or today >= COVERED_UNTIL:
        return
    bind = op.get_bind()
    company = sa.table("client_company", sa.column("id"), sa.column("bureau_id"),
                       sa.column("bureau_home"), sa.column("is_demo"))
    bureau = sa.table("bureau", sa.column("id"), sa.column("is_demo"))
    employee = sa.table("employee", sa.column("client_company_id"), sa.column("status"))

    heads = dict(bind.execute(
        sa.select(employee.c.client_company_id, sa.func.count())
        .where(employee.c.status == "Active").group_by(employee.c.client_company_id)
    ).all())
    companies = bind.execute(sa.select(company)).mappings().all()
    base = {"kind": "complimentary", "starts_on": today, "ends_on": COVERED_UNTIL, "notes": NOTE,
            "created_at": datetime.now(timezone.utc).replace(tzinfo=None)}
    rows = []
    for row in bind.execute(sa.select(bureau)).mappings():
        if row["is_demo"]:
            continue
        run = [c for c in companies if c["bureau_id"] == row["id"]]
        # A company that only runs its own payroll is set up as its own bureau.
        own_only = bool(run) and all(c["bureau_home"] for c in run)
        staff = sum(heads.get(c["id"], 0) for c in run)
        rows.append(dict(base, bureau_id=row["id"], client_company_id=None,
                         plan="enterprise" if own_only else "bureau",
                         employee_limit=max(DEFAULT_LIMIT, staff)))
    for row in companies:
        if row["is_demo"] or row["bureau_id"] is not None:
            continue
        rows.append(dict(base, client_company_id=row["id"], bureau_id=None, plan="enterprise",
                         employee_limit=max(DEFAULT_LIMIT, heads.get(row["id"], 0))))
    if rows:
        op.bulk_insert(licence, rows)


def downgrade():
    op.drop_table("licence_payment")
    op.drop_table("licence")
