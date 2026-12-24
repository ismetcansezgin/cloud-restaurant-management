"""Manager-only audit log query and CSV export routes (NFR-11)."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth import CurrentUser, require_manager
from shared.db import get_tenant_db_session
from shared.models import AuditLog

from .schemas import AuditLogEntryOut, AuditLogExportFormat, AuditLogListResponse

router = APIRouter(prefix="/api/v1/audit-logs", tags=["audit-logs"])

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_CSV_HEADERS = (
    "id",
    "tenant_id",
    "user_id",
    "action",
    "entity_type",
    "entity_id",
    "metadata",
    "created_at",
)


def _format_utc_z(dt: datetime) -> str:
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_date_bound(raw: str, *, end_of_day: bool) -> tuple[datetime, bool]:
    """Parse an ISO 8601 date or timestamp into a UTC bound and exclusivity flag."""
    value = raw.strip()
    if not value:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "Invalid 'from'/'to' date or timestamp. "
                "Expected ISO 8601 format (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ)."
            ),
        )

    try:
        if _DATE_ONLY_RE.match(value):
            parsed_date = date.fromisoformat(value)
            day_start = datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=UTC)
            if end_of_day:
                return day_start + timedelta(days=1), True
            return day_start, False

        parsed_dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "Invalid 'from'/'to' date or timestamp. "
                "Expected ISO 8601 format (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ)."
            ),
        ) from exc

    if parsed_dt.tzinfo is None:
        parsed_dt = parsed_dt.replace(tzinfo=UTC)
    else:
        parsed_dt = parsed_dt.astimezone(UTC)
    return parsed_dt, False


def _to_audit_log_out(row: AuditLog) -> AuditLogEntryOut:
    created_at = row.created_at or datetime.now(UTC)
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    else:
        created_at = created_at.astimezone(UTC)

    metadata = dict(row.metadata_) if isinstance(row.metadata_, dict) else {}
    return AuditLogEntryOut(
        id=row.id,
        tenant_id=row.tenant_id,
        user_id=row.user_id,
        action=row.action,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        metadata=metadata,
        created_at=created_at,
    )


def _iter_audit_csv(rows: Sequence[AuditLog]) -> Iterator[str]:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(_CSV_HEADERS)
    yield buffer.getvalue()
    buffer.seek(0)
    buffer.truncate(0)

    for row in rows:
        created_at = row.created_at or datetime.now(UTC)
        metadata = row.metadata_ if isinstance(row.metadata_, dict) else {}
        writer.writerow(
            [
                str(row.id),
                str(row.tenant_id),
                str(row.user_id) if row.user_id is not None else "",
                row.action,
                row.entity_type,
                str(row.entity_id),
                json.dumps(metadata, sort_keys=True, separators=(",", ":")),
                _format_utc_z(created_at),
            ]
        )
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    response_model=AuditLogListResponse,
    responses={200: {"content": {"text/csv": {}}}},
)
async def list_audit_logs(
    response: Response,
    current_user: Annotated[CurrentUser, Depends(require_manager)],
    session: Annotated[AsyncSession, Depends(get_tenant_db_session)],
    action: Annotated[str | None, Query()] = None,
    from_date: Annotated[str | None, Query(alias="from")] = None,
    to_date: Annotated[str | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    export_format: Annotated[
        AuditLogExportFormat,
        Query(alias="format"),
    ] = AuditLogExportFormat.JSON,
) -> AuditLogListResponse | StreamingResponse:
    """Query tenant-scoped audit logs with optional filters and JSON/CSV export (NFR-11)."""
    conditions: list[Any] = [AuditLog.tenant_id == current_user.tenant_id]

    if action is not None:
        normalized_action = action.strip().upper()
        if normalized_action:
            conditions.append(AuditLog.action == normalized_action)

    from_bound: datetime | None = None
    to_bound: datetime | None = None
    to_exclusive = False

    if from_date is not None:
        from_bound, _ = _parse_date_bound(from_date, end_of_day=False)
        conditions.append(AuditLog.created_at >= from_bound)

    if to_date is not None:
        to_bound, to_exclusive = _parse_date_bound(to_date, end_of_day=True)
        if to_exclusive:
            conditions.append(AuditLog.created_at < to_bound)
        else:
            conditions.append(AuditLog.created_at <= to_bound)

    if from_bound is not None and to_bound is not None:
        if (to_exclusive and from_bound >= to_bound) or (
            not to_exclusive and from_bound > to_bound
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="'from' must not be later than 'to'.",
            )

    rows_stmt = (
        select(AuditLog)
        .where(*conditions)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .offset(offset)
        .limit(limit)
    )

    if export_format == AuditLogExportFormat.CSV:
        rows = (await session.execute(rows_stmt)).scalars().all()
        return StreamingResponse(
            _iter_audit_csv(rows),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="audit-logs.csv"',
                "Cache-Control": "no-store",
            },
        )

    count_stmt = select(func.count(AuditLog.id)).where(*conditions)
    total = int((await session.execute(count_stmt)).scalar_one() or 0)
    rows = (await session.execute(rows_stmt)).scalars().all()
    response.headers["Cache-Control"] = "no-store"
    return AuditLogListResponse(
        total=total,
        items=[_to_audit_log_out(row) for row in rows],
    )
