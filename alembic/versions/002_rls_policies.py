"""Enable fail-closed PostgreSQL Row-Level Security (RLS) on all tenant tables.

Revision ID: 002_rls_policies
Revises: 001_initial_schema
Create Date: 2026-12-05 00:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from shared.models import TENANT_SCOPED_TABLES

revision: str = "002_rls_policies"
down_revision: str | Sequence[str] | None = "001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POLICY_NAME = "tenant_isolation_policy"


def upgrade() -> None:
    """Enable and force fail-closed tenant RLS policies across all tenant-scoped tables."""
    for table in TENANT_SCOPED_TABLES:
        op.execute(sa.text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
        op.execute(
            sa.text(
                f"""
                CREATE POLICY {POLICY_NAME} ON {table}
                  USING (
                    tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
                  )
                  WITH CHECK (
                    tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
                  )
                """
            )
        )


def downgrade() -> None:
    """Remove tenant isolation RLS policies and disable RLS."""
    for table in reversed(TENANT_SCOPED_TABLES):
        op.execute(sa.text(f"DROP POLICY IF EXISTS {POLICY_NAME} ON {table}"))
        op.execute(sa.text(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY"))
