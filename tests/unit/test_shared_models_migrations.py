"""Unit tests validating SQLAlchemy 2.0 ORM models and Alembic SQL migrations."""

from __future__ import annotations

import io
from contextlib import redirect_stdout
from pathlib import Path

from alembic import command
from alembic.config import Config

from shared.models import TENANT_SCOPED_TABLES, AuditLog, Base

ROOT_DIR = Path(__file__).resolve().parents[2]


def _render_alembic_sql(fn_name: str, revision: str) -> str:
    buffer = io.StringIO()
    cfg = Config(str(ROOT_DIR / "alembic.ini"), stdout=buffer)
    cfg.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    with redirect_stdout(buffer):
        if fn_name == "upgrade":
            command.upgrade(cfg, revision, sql=True)
        else:
            command.downgrade(cfg, revision, sql=True)
    return buffer.getvalue()


def test_metadata_contains_all_required_tables_and_tenant_fks() -> None:
    expected_tables = {"tenants", *TENANT_SCOPED_TABLES}
    assert set(Base.metadata.tables.keys()) == expected_tables

    for table_name in TENANT_SCOPED_TABLES:
        table = Base.metadata.tables[table_name]
        assert "tenant_id" in table.c, f"{table_name} must define tenant_id"
        assert not table.c.tenant_id.nullable
        fk_targets = {fk.column.table.name for fk in table.c.tenant_id.foreign_keys}
        assert "tenants" in fk_targets


def test_critical_schema_columns_constraints_and_indexes() -> None:
    # AuditLog maps Python `metadata_` to DB column `"metadata"` for raw SQL compatibility.
    assert "metadata" in AuditLog.__table__.c
    assert "metadata_" not in AuditLog.__table__.c

    # Rotatable QR version on tables.
    tables_tbl = Base.metadata.tables["tables"]
    assert "qr_version" in tables_tbl.c

    # Idempotency unique constraint on (tenant_id, key).
    idem_tbl = Base.metadata.tables["idempotency_keys"]
    idem_uniques = {c.name for c in idem_tbl.constraints if hasattr(c, "columns")}
    assert "uq_idempotency_keys_tenant_key" in idem_uniques

    # Idempotent stock ledger unique constraint on (job_id, menu_item_id).
    ledger_tbl = Base.metadata.tables["stock_ledger"]
    ledger_uniques = {c.name for c in ledger_tbl.constraints if hasattr(c, "columns")}
    assert "uq_stock_ledger_job_item" in ledger_uniques

    # KDS FIFO queue index on orders(tenant_id, status, created_at).
    orders_tbl = Base.metadata.tables["orders"]
    order_indexes = {idx.name: [col.name for col in idx.columns] for idx in orders_tbl.indexes}
    assert order_indexes["ix_orders_tenant_status_created_at"] == [
        "tenant_id",
        "status",
        "created_at",
    ]


def test_alembic_offline_upgrade_and_downgrade_sql() -> None:
    upgrade_sql = _render_alembic_sql("upgrade", "head")
    assert "CREATE EXTENSION IF NOT EXISTS pgcrypto" in upgrade_sql
    for table_name in ("tenants", *TENANT_SCOPED_TABLES):
        assert f"CREATE TABLE {table_name}" in upgrade_sql

    for table_name in TENANT_SCOPED_TABLES:
        assert f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY" in upgrade_sql
        assert f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY" in upgrade_sql
        assert f"CREATE POLICY tenant_isolation_policy ON {table_name}" in upgrade_sql

    assert "NULLIF(current_setting('app.tenant_id', true), '')::uuid" in upgrade_sql
    assert "CONSTRAINT ck_users_role_valid" in upgrade_sql
    assert "ck_users_ck_users_role_valid" not in upgrade_sql

    downgrade_sql = _render_alembic_sql("downgrade", "head:base")
    for table_name in TENANT_SCOPED_TABLES:
        assert f"DROP POLICY IF EXISTS tenant_isolation_policy ON {table_name}" in downgrade_sql
        assert f"DROP TABLE {table_name}" in downgrade_sql
    assert "DROP TABLE tenants" in downgrade_sql
