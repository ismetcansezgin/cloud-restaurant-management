"""Domain logic for bills, bill_items aggregation, tax/subtotal math, and revenue reports.

All monetary arithmetic uses `decimal.Decimal` quantized with `ROUND_HALF_UP` to 2 decimal places
so totals match `docs/api-contract.md` §6 and `NFR-8` with zero IEEE-754 floating-point drift.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from uuid import UUID

from shared.models import OrderSource, OrderStatus, PaymentMethod

MONEY_QUANT = Decimal("0.01")
TAX_RATE_QUANT = Decimal("0.0001")
ZERO_MONEY = Decimal("0.00")

ACTIVE_UNPAID_ORDER_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.PENDING,
        OrderStatus.PREPARING,
        OrderStatus.READY,
        OrderStatus.DELIVERED,
    }
)
CLOSABLE_ORDER_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.READY,
        OrderStatus.DELIVERED,
    }
)
BLOCKING_ORDER_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.PENDING,
        OrderStatus.PREPARING,
    }
)
EXCLUDED_ORDER_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.CANCELLED,
        OrderStatus.PAID,
    }
)


class BillingDomainError(ValueError):
    """Base domain error raised on invalid billing inputs or invariant violations."""


class NoOpenOrdersError(BillingDomainError):
    """Raised when attempting to close a bill on a table with zero unpaid active orders."""


class UnreadyOrdersBlockingCloseError(BillingDomainError):
    """Raised when attempting to close a bill while pending/preparing orders exist (Alt Flow A)."""

    def __init__(
        self,
        blocking_orders: tuple[BlockingOrderRecord, ...],
        message: str = "Cannot close bill while table has orders not yet Ready or Delivered.",
    ) -> None:
        super().__init__(message)
        self.blocking_orders = blocking_orders


class InvalidDateRangeError(BillingDomainError):
    """Raised when a revenue report query supplies `from > to` or an invalid range."""


@dataclass(frozen=True, slots=True)
class OrderItemInput:
    """Line item snapshot from an order (`order_items` row)."""

    menu_item_id: UUID
    name: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal | None = None


@dataclass(frozen=True, slots=True)
class OrderSnapshot:
    """Minimal order projection required for bill preview, eligibility, and receipt rendering."""

    order_id: UUID
    source: OrderSource
    status: OrderStatus
    created_at: datetime
    items: tuple[OrderItemInput, ...] = ()


@dataclass(frozen=True, slots=True)
class BlockingOrderRecord:
    """Unready order blocking cashier checkout (Scenario 2 Alt Flow A)."""

    order_id: UUID
    status: OrderStatus
    created_at: datetime


@dataclass(frozen=True, slots=True)
class BillItemCalculation:
    """Aggregated printable check line item (`bill_items` domain view)."""

    menu_item_id: UUID
    name: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal


@dataclass(frozen=True, slots=True)
class TaxTotals:
    """Exact subtotal, tax rate, tax amount, and grand total for a check."""

    subtotal: Decimal
    tax_rate: Decimal
    tax_amount: Decimal
    grand_total: Decimal
    currency: str


@dataclass(frozen=True, slots=True)
class BillCalculation:
    """Complete bill preview & checkout readiness calculation for a table's active orders."""

    orders: tuple[OrderSnapshot, ...]
    blocking_orders: tuple[BlockingOrderRecord, ...]
    closable_order_ids: tuple[UUID, ...]
    items: tuple[BillItemCalculation, ...]
    totals: TaxTotals
    can_close: bool
    open_order_count: int
    unready_order_count: int
    last_order_at: datetime | None


@dataclass(frozen=True, slots=True)
class ClosedBillRecord:
    """Minimal closed bill projection required for revenue aggregation (`FR-9`)."""

    bill_id: UUID
    payment_method: PaymentMethod
    subtotal: Decimal
    tax_amount: Decimal
    grand_total: Decimal
    closed_at: datetime


@dataclass(frozen=True, slots=True)
class SoldItemRecord:
    """Sold order line belonging to a closed bill within the reporting window."""

    menu_item_id: UUID
    name: str
    quantity: int
    line_total: Decimal


@dataclass(frozen=True, slots=True)
class DailyRevenuePointCalculation:
    """Single UTC calendar day revenue aggregate in `daily_series`."""

    day: date
    revenue: Decimal
    bill_count: int


@dataclass(frozen=True, slots=True)
class TopSellingItemCalculation:
    """Aggregated top-selling menu item in a revenue report."""

    menu_item_id: UUID
    name: str
    quantity_sold: int
    total_revenue: Decimal


@dataclass(frozen=True, slots=True)
class RevenueReportCalculation:
    """Complete revenue report calculation aligned with `docs/api-contract.md` §6.6."""

    date_from: date
    date_to: date
    currency: str
    total_revenue: Decimal
    total_subtotal: Decimal
    total_tax: Decimal
    closed_bill_count: int
    average_bill_value: Decimal
    cash_total: Decimal
    card_total: Decimal
    daily_series: tuple[DailyRevenuePointCalculation, ...]
    top_items: tuple[TopSellingItemCalculation, ...]


def _to_decimal(value: Decimal | str | int, *, field_name: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        raise BillingDomainError(
            f"{field_name} must be Decimal, int, or decimal string (got {type(value).__name__})."
        )
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise BillingDomainError(f"Invalid decimal value for {field_name}: {value!r}") from exc
    if not parsed.is_finite():
        raise BillingDomainError(f"{field_name} must be a finite decimal value.")
    return parsed


def quantize_money(amount: Decimal | str | int, *, field_name: str = "amount") -> Decimal:
    """Round a monetary value to 2 decimal places using `ROUND_HALF_UP`."""
    quantized = _to_decimal(amount, field_name=field_name).quantize(
        MONEY_QUANT,
        rounding=ROUND_HALF_UP,
    )
    return ZERO_MONEY if quantized == ZERO_MONEY else quantized


def format_money(amount: Decimal | str | int) -> str:
    """Serialize a monetary amount as an exact 2-decimal string (e.g., `'450.00'`)."""
    return f"{quantize_money(amount):.2f}"


def normalize_tax_rate(rate: Decimal | str | int) -> Decimal:
    """Validate and quantize a tax rate in `[0.0000, 1.0000]`."""
    parsed = _to_decimal(rate, field_name="tax_rate")
    if parsed < Decimal("0") or parsed > Decimal("1"):
        raise BillingDomainError(f"tax_rate must be between 0 and 1 (got {parsed}).")
    quantized = parsed.quantize(TAX_RATE_QUANT, rounding=ROUND_HALF_UP)
    return Decimal("0.0000") if quantized == 0 else quantized


def format_tax_rate(rate: Decimal | str | int) -> str:
    """Format tax rate keeping at least 2 decimal places (e.g. `0.1000` -> `'0.10'`)."""
    normalized = normalize_tax_rate(rate)
    text = f"{normalized:.4f}"
    while len(text.split(".")[1]) > 2 and text.endswith("0"):
        text = text[:-1]
    return text


def normalize_currency(currency: str) -> str:
    """Validate and normalize a 3-letter ISO-4217 currency code."""
    cleaned = currency.strip().upper()
    if len(cleaned) != 3 or not cleaned.isalpha():
        raise BillingDomainError(f"Invalid 3-letter currency code: {currency!r}")
    return cleaned


def format_utc_iso(dt: datetime) -> str:
    """Format a datetime as ISO 8601 UTC ending in `'Z'`."""
    utc_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return utc_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def coerce_order_status(status: OrderStatus | str) -> OrderStatus:
    """Normalize a string or enum order status."""
    return status if isinstance(status, OrderStatus) else OrderStatus(status)


def coerce_order_source(source: OrderSource | str) -> OrderSource:
    """Normalize a string or enum order source."""
    return source if isinstance(source, OrderSource) else OrderSource(source)


def coerce_payment_method(method: PaymentMethod | str) -> PaymentMethod:
    """Normalize a string or enum payment method."""
    return method if isinstance(method, PaymentMethod) else PaymentMethod(method)


def aggregate_bill_items(items: Iterable[OrderItemInput]) -> tuple[BillItemCalculation, ...]:
    """Aggregate order line items into printable `bill_items`.

    Items are grouped by `(menu_item_id, quantized_unit_price)` so that:
    - Multiple orders of the same item at the same unit price combine cleanly on one receipt line.
    - Historical unit prices remain exact if a manager updates menu pricing mid-service.
    """
    grouped: dict[tuple[UUID, Decimal], tuple[str, int, Decimal]] = {}

    for item in items:
        if item.quantity <= 0:
            raise BillingDomainError(
                f"Order item quantity must be > 0 for {item.name!r} (got {item.quantity})."
            )
        unit_price = quantize_money(item.unit_price, field_name="unit_price")
        if unit_price < ZERO_MONEY:
            raise BillingDomainError(
                f"Order item unit_price must be >= 0 for {item.name!r} (got {unit_price})."
            )

        expected_line = quantize_money(unit_price * item.quantity, field_name="line_total")
        if item.line_total is not None:
            actual_line = quantize_money(item.line_total, field_name="line_total")
            if actual_line != expected_line:
                raise BillingDomainError(
                    f"Order item line_total mismatch for {item.name!r}: "
                    f"expected {expected_line}, got {actual_line}."
                )

        key = (item.menu_item_id, unit_price)
        if key in grouped:
            existing_name, existing_qty, existing_total = grouped[key]
            grouped[key] = (
                existing_name,
                existing_qty + item.quantity,
                quantize_money(existing_total + expected_line),
            )
        else:
            grouped[key] = (item.name, item.quantity, expected_line)

    result = [
        BillItemCalculation(
            menu_item_id=menu_item_id,
            name=name,
            quantity=quantity,
            unit_price=unit_price,
            line_total=line_total,
        )
        for (menu_item_id, unit_price), (name, quantity, line_total) in grouped.items()
    ]
    result.sort(key=lambda row: (row.name.casefold(), row.unit_price, str(row.menu_item_id)))
    return tuple(result)


def calculate_tax_totals(
    subtotal: Decimal | str | int,
    tax_rate: Decimal | str | int = Decimal("0.10"),
    currency: str = "TRY",
) -> TaxTotals:
    """Compute exact subtotal, tax_amount (`ROUND_HALF_UP`), and grand_total."""
    clean_subtotal = quantize_money(subtotal, field_name="subtotal")
    if clean_subtotal < ZERO_MONEY:
        raise BillingDomainError(f"subtotal must be >= 0 (got {clean_subtotal}).")

    clean_rate = normalize_tax_rate(tax_rate)
    clean_currency = normalize_currency(currency)
    tax_amount = quantize_money(clean_subtotal * clean_rate, field_name="tax_amount")
    grand_total = quantize_money(clean_subtotal + tax_amount, field_name="grand_total")

    return TaxTotals(
        subtotal=clean_subtotal,
        tax_rate=clean_rate,
        tax_amount=tax_amount,
        grand_total=grand_total,
        currency=clean_currency,
    )


def _normalize_order_snapshot(order: OrderSnapshot) -> OrderSnapshot:
    return OrderSnapshot(
        order_id=order.order_id,
        source=coerce_order_source(order.source),
        status=coerce_order_status(order.status),
        created_at=(
            order.created_at.replace(tzinfo=UTC)
            if order.created_at.tzinfo is None
            else order.created_at.astimezone(UTC)
        ),
        items=tuple(order.items),
    )


def calculate_table_bill(
    orders: Iterable[OrderSnapshot],
    *,
    tax_rate: Decimal | str | int = Decimal("0.10"),
    currency: str = "TRY",
) -> BillCalculation:
    """Calculate a table's live check preview and checkout eligibility.

    Per `docs/api-contract.md` §6.3–6.4:
    - Excludes `cancelled` and `paid` orders.
    - Marks `pending` and `preparing` orders as `blocking_orders`.
    - Sets `can_close = True` iff at least one active order exists and `blocking_orders` is empty.
    - Aggregates all active orders' line items into `bill_items` and computes tax + grand total.
    """
    normalized = [_normalize_order_snapshot(order) for order in orders]
    active_orders = [
        order for order in normalized if order.status in ACTIVE_UNPAID_ORDER_STATUSES
    ]
    active_orders.sort(key=lambda o: (o.created_at, str(o.order_id)))

    blocking_orders = tuple(
        BlockingOrderRecord(
            order_id=order.order_id,
            status=order.status,
            created_at=order.created_at,
        )
        for order in active_orders
        if order.status in BLOCKING_ORDER_STATUSES
    )
    closable_order_ids = tuple(
        order.order_id for order in active_orders if order.status in CLOSABLE_ORDER_STATUSES
    )

    all_items = [item for order in active_orders for item in order.items]
    bill_items = aggregate_bill_items(all_items)
    subtotal = sum((row.line_total for row in bill_items), start=ZERO_MONEY)
    totals = calculate_tax_totals(subtotal, tax_rate=tax_rate, currency=currency)

    last_order_at = max((o.created_at for o in active_orders), default=None)
    can_close = len(active_orders) > 0 and len(blocking_orders) == 0

    return BillCalculation(
        orders=tuple(active_orders),
        blocking_orders=blocking_orders,
        closable_order_ids=closable_order_ids,
        items=bill_items,
        totals=totals,
        can_close=can_close,
        open_order_count=len(active_orders),
        unready_order_count=len(blocking_orders),
        last_order_at=last_order_at,
    )


def calculate_closed_bill_items(
    paid_orders: Iterable[OrderSnapshot],
    *,
    tax_rate: Decimal | str | int = Decimal("0.10"),
    currency: str = "TRY",
) -> tuple[tuple[BillItemCalculation, ...], TaxTotals, tuple[UUID, ...]]:
    """Reconstruct aggregated receipt items and totals for an already-closed bill."""
    normalized = [_normalize_order_snapshot(order) for order in paid_orders]
    normalized.sort(key=lambda o: (o.created_at, str(o.order_id)))
    bill_items = aggregate_bill_items(item for order in normalized for item in order.items)
    subtotal = sum((row.line_total for row in bill_items), start=ZERO_MONEY)
    totals = calculate_tax_totals(subtotal, tax_rate=tax_rate, currency=currency)
    order_ids = tuple(order.order_id for order in normalized)
    return bill_items, totals, order_ids


def assert_bill_closable(calculation: BillCalculation) -> None:
    """Enforce Scenario 2 checkout preconditions before persisting a closed bill."""
    if calculation.open_order_count == 0:
        raise NoOpenOrdersError("No open unpaid orders found for this table.")
    if calculation.blocking_orders:
        raise UnreadyOrdersBlockingCloseError(calculation.blocking_orders)


def calculate_revenue_report(
    bills: Iterable[ClosedBillRecord],
    sold_items: Iterable[SoldItemRecord],
    *,
    date_from: date,
    date_to: date,
    currency: str = "TRY",
    top_limit: int = 10,
) -> RevenueReportCalculation:
    """Aggregate closed bills and sold items into a zero-filled `FR-9` revenue report."""
    if date_from > date_to:
        raise InvalidDateRangeError(
            f"'from' date ({date_from.isoformat()}) must not be after 'to' date "
            f"({date_to.isoformat()})."
        )
    if top_limit < 1:
        raise BillingDomainError(f"top_limit must be >= 1 (got {top_limit}).")

    clean_currency = normalize_currency(currency)

    daily_revenue: dict[date, Decimal] = {}
    daily_counts: dict[date, int] = {}
    cursor = date_from
    while cursor <= date_to:
        daily_revenue[cursor] = ZERO_MONEY
        daily_counts[cursor] = 0
        cursor += timedelta(days=1)

    total_revenue = ZERO_MONEY
    total_subtotal = ZERO_MONEY
    total_tax = ZERO_MONEY
    cash_total = ZERO_MONEY
    card_total = ZERO_MONEY
    closed_bill_count = 0

    for bill in bills:
        utc_closed = (
            bill.closed_at.replace(tzinfo=UTC)
            if bill.closed_at.tzinfo is None
            else bill.closed_at.astimezone(UTC)
        )
        bill_day = utc_closed.date()
        if bill_day < date_from or bill_day > date_to:
            continue

        grand_total = quantize_money(bill.grand_total, field_name="grand_total")
        subtotal = quantize_money(bill.subtotal, field_name="subtotal")
        tax_amount = quantize_money(bill.tax_amount, field_name="tax_amount")
        payment_method = coerce_payment_method(bill.payment_method)

        total_revenue = quantize_money(total_revenue + grand_total)
        total_subtotal = quantize_money(total_subtotal + subtotal)
        total_tax = quantize_money(total_tax + tax_amount)
        closed_bill_count += 1

        if payment_method == PaymentMethod.CASH:
            cash_total = quantize_money(cash_total + grand_total)
        else:
            card_total = quantize_money(card_total + grand_total)

        daily_revenue[bill_day] = quantize_money(daily_revenue[bill_day] + grand_total)
        daily_counts[bill_day] += 1

    average_bill_value = (
        quantize_money(total_revenue / Decimal(closed_bill_count))
        if closed_bill_count > 0
        else ZERO_MONEY
    )

    daily_series = tuple(
        DailyRevenuePointCalculation(
            day=day,
            revenue=daily_revenue[day],
            bill_count=daily_counts[day],
        )
        for day in sorted(daily_revenue.keys())
    )

    item_totals: dict[UUID, tuple[str, int, Decimal]] = {}
    for sold in sold_items:
        if sold.quantity <= 0:
            raise BillingDomainError(
                f"Sold item quantity must be > 0 for {sold.name!r} (got {sold.quantity})."
            )
        line_rev = quantize_money(sold.line_total, field_name="line_total")
        if sold.menu_item_id in item_totals:
            name, qty, rev = item_totals[sold.menu_item_id]
            item_totals[sold.menu_item_id] = (
                name,
                qty + sold.quantity,
                quantize_money(rev + line_rev),
            )
        else:
            item_totals[sold.menu_item_id] = (sold.name, sold.quantity, line_rev)

    sorted_items = sorted(
        (
            TopSellingItemCalculation(
                menu_item_id=menu_item_id,
                name=name,
                quantity_sold=qty,
                total_revenue=rev,
            )
            for menu_item_id, (name, qty, rev) in item_totals.items()
        ),
        key=lambda row: (-row.quantity_sold, -row.total_revenue, row.name.casefold()),
    )

    return RevenueReportCalculation(
        date_from=date_from,
        date_to=date_to,
        currency=clean_currency,
        total_revenue=total_revenue,
        total_subtotal=total_subtotal,
        total_tax=total_tax,
        closed_bill_count=closed_bill_count,
        average_bill_value=average_bill_value,
        cash_total=cash_total,
        card_total=card_total,
        daily_series=daily_series,
        top_items=tuple(sorted_items[:top_limit]),
    )
