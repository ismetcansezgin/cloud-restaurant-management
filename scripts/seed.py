"""Deterministic multi-tenant database seed script (Day 04).

Populates 2 demo restaurant tenants, 4 RBAC staff users per tenant (Argon2id),
12 dining tables per tenant, and 15 menu items per tenant (including 1 sold-out item).
Safe to execute repeatedly without creating duplicate rows.
"""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid5

ROOT_DIR = Path(__file__).resolve().parents[1]
SERVICES_DIR = ROOT_DIR / "services"
if str(SERVICES_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICES_DIR))

from shared.config import BaseServiceSettings  # noqa: E402
from shared.db import create_db_engine, create_session_factory  # noqa: E402
from shared.models import (  # noqa: E402
    MenuItem,
    RestaurantTable,
    TableStatus,
    Tenant,
    User,
    UserRole,
)
from shared.security import hash_password  # noqa: E402

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

SEED_NAMESPACE = UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")
DEFAULT_DEMO_PASSWORD = os.getenv("SEED_DEFAULT_PASSWORD", "DemoPass123!")


def _seed_uuid(kind: str, key: str) -> UUID:
    return uuid5(SEED_NAMESPACE, f"restaurant-saas:{kind}:{key}")


@dataclass(frozen=True, slots=True)
class SeedUserSpec:
    """Deterministic specification for a seeded staff user."""

    id: UUID
    full_name: str
    email: str
    role: UserRole


@dataclass(frozen=True, slots=True)
class SeedTableSpec:
    """Deterministic specification for a seeded dining table."""

    id: UUID
    table_number: int
    name: str
    capacity: int


@dataclass(frozen=True, slots=True)
class SeedMenuItemSpec:
    """Deterministic specification for a seeded menu item."""

    id: UUID
    name: str
    category: str
    description: str
    price: Decimal
    stock_qty: int
    is_available: bool = True


@dataclass(frozen=True, slots=True)
class SeedTenantSpec:
    """Deterministic specification for a demo restaurant tenant and its records."""

    id: UUID
    slug: str
    name: str
    currency: str
    tax_rate: Decimal
    users: tuple[SeedUserSpec, ...]
    tables: tuple[SeedTableSpec, ...]
    menu_items: tuple[SeedMenuItemSpec, ...]


@dataclass(frozen=True, slots=True)
class SeedSummary:
    """Counts of newly created vs already-existing records across all entities."""

    tenants_created: int
    tenants_existing: int
    users_created: int
    users_existing: int
    tables_created: int
    tables_existing: int
    menu_items_created: int
    menu_items_existing: int


_BISTRO_MENU: tuple[tuple[str, str, str, str, int], ...] = (
    ("Mercimek Corbasi", "Soup", "Traditional red lentil soup with lemon", "85.00", 40),
    ("Ezogelin Corbasi", "Soup", "Spiced bulgur and red lentil soup", "90.00", 30),
    ("Sigara Boregi", "Starter", "Crispy phyllo rolls stuffed with feta cheese", "115.00", 25),
    ("Humus", "Starter", "Warm chickpea puree with olive oil and sumac", "105.00", 20),
    ("Haydari", "Starter", "Strained yogurt dip with mint and garlic", "95.00", 28),
    ("Adana Kebap", "Main Course", "Charcoal-grilled spiced minced lamb kebab", "260.00", 24),
    ("Urfa Kebap", "Main Course", "Mild charcoal-grilled minced lamb kebab", "260.00", 18),
    ("Izgara Tavuk Sis", "Main Course", "Marinated chicken skewers with rice", "210.00", 30),
    ("Iskender Kebap", "Main Course", "Sliced doner over pita with tomato butter", "295.00", 15),
    ("Chef Special Lamb Shank", "Main Course", "Slow-braised lamb shank", "380.00", 0),
    ("Kunefe", "Dessert", "Hot shredded pastry with cheese and syrup", "165.00", 14),
    ("Fistikli Baklava", "Dessert", "Crispy layered pistachio baklava", "185.00", 22),
    ("Ayran", "Drink", "Chilled traditional salted yogurt drink", "40.00", 60),
    ("Turk Kahvesi", "Drink", "Traditional medium-roasted Turkish coffee", "65.00", 50),
    ("Limonata", "Drink", "Fresh house-made mint lemonade", "70.00", 35),
)

_AEGEAN_MENU: tuple[tuple[str, str, str, str, int], ...] = (
    ("Balik Corbasi", "Soup", "Aegean fish broth with herbs and lemon", "110.00", 25),
    ("Domates Corbasi", "Soup", "Roasted tomato soup with croutons", "85.00", 32),
    ("Kalamar Tava", "Starter", "Crispy fried calamari with tarator sauce", "220.00", 18),
    ("Girit Ezmesi", "Starter", "Cretan-style herb cheese and pistachio spread", "125.00", 24),
    ("Deniz Borulcesi", "Starter", "Samphire salad with garlic and olive oil", "115.00", 20),
    ("Grilled Sea Bass", "Main Course", "Whole chargrilled Aegean sea bass", "420.00", 0),
    ("Levrek Izgara", "Main Course", "Grilled sea bass fillet with arugula", "340.00", 16),
    ("Izgara Kofte", "Main Course", "Classic grilled meatballs with herb fries", "235.00", 26),
    ("Karides Guvec", "Main Course", "Baked garlic shrimp casserole with kasseri", "310.00", 12),
    ("Zeytinyagli Enginar", "Main Course", "Braised artichoke hearts in olive oil", "190.00", 14),
    ("Sutlac", "Dessert", "Oven-baked Aegean rice pudding", "130.00", 20),
    ("Incir Tatlisi", "Dessert", "Walnut-stuffed figs with clotted cream", "155.00", 15),
    ("Salgam", "Drink", "Traditional fermented black carrot juice", "45.00", 45),
    ("Taze Portakal Suyu", "Drink", "Freshly squeezed orange juice", "80.00", 40),
    ("Su (750ml)", "Drink", "Sparkling or still spring water bottle", "35.00", 80),
)


def _build_tables(slug: str) -> tuple[SeedTableSpec, ...]:
    capacities = (2, 2, 4, 4, 4, 4, 4, 4, 6, 6, 6, 2)
    return tuple(
        SeedTableSpec(
            id=_seed_uuid("table", f"{slug}:{idx}"),
            table_number=idx,
            name=f"Table {idx}",
            capacity=capacities[idx - 1],
        )
        for idx in range(1, 13)
    )


def _build_menu_items(
    slug: str,
    catalog: tuple[tuple[str, str, str, str, int], ...],
) -> tuple[SeedMenuItemSpec, ...]:
    return tuple(
        SeedMenuItemSpec(
            id=_seed_uuid("menu_item", f"{slug}:{name}"),
            name=name,
            category=category,
            description=description,
            price=Decimal(price_str),
            stock_qty=stock_qty,
            is_available=True,
        )
        for name, category, description, price_str, stock_qty in catalog
    )


def _build_users(slug: str, domain: str, staff_prefix: str) -> tuple[SeedUserSpec, ...]:
    roles = (
        (UserRole.WAITER, f"{staff_prefix} Waiter", f"waiter@{domain}"),
        (UserRole.CHEF, f"{staff_prefix} Chef", f"chef@{domain}"),
        (UserRole.CASHIER, f"{staff_prefix} Cashier", f"cashier@{domain}"),
        (UserRole.MANAGER, f"{staff_prefix} Manager", f"manager@{domain}"),
    )
    return tuple(
        SeedUserSpec(
            id=_seed_uuid("user", f"{slug}:{role.value}"),
            full_name=full_name,
            email=email,
            role=role,
        )
        for role, full_name, email in roles
    )


def build_seed_plan() -> tuple[SeedTenantSpec, ...]:
    """Return the deterministic seed dataset (2 tenants, 4 users, 12 tables, 15 items each)."""
    return (
        SeedTenantSpec(
            id=_seed_uuid("tenant", "bistro-istanbul"),
            slug="bistro-istanbul",
            name="Bistro Istanbul",
            currency="TRY",
            tax_rate=Decimal("0.1000"),
            users=_build_users("bistro-istanbul", "bistro.local", "Bistro"),
            tables=_build_tables("bistro-istanbul"),
            menu_items=_build_menu_items("bistro-istanbul", _BISTRO_MENU),
        ),
        SeedTenantSpec(
            id=_seed_uuid("tenant", "aegean-kitchen"),
            slug="aegean-kitchen",
            name="Aegean Kitchen",
            currency="TRY",
            tax_rate=Decimal("0.1000"),
            users=_build_users("aegean-kitchen", "aegean.local", "Aegean"),
            tables=_build_tables("aegean-kitchen"),
            menu_items=_build_menu_items("aegean-kitchen", _AEGEAN_MENU),
        ),
    )


async def seed_database(
    session: AsyncSession,
    *,
    default_password: str = DEFAULT_DEMO_PASSWORD,
) -> SeedSummary:
    """Idempotently populate tenants, staff users, dining tables, and menu items."""
    plan = build_seed_plan()
    password_hash = hash_password(default_password)

    tenants_created = tenants_existing = 0
    users_created = users_existing = 0
    tables_created = tables_existing = 0
    menu_items_created = menu_items_existing = 0

    for tenant_spec in plan:
        existing_tenant = await session.get(Tenant, tenant_spec.id)
        if existing_tenant is None:
            session.add(
                Tenant(
                    id=tenant_spec.id,
                    slug=tenant_spec.slug,
                    name=tenant_spec.name,
                    currency=tenant_spec.currency,
                    tax_rate=tenant_spec.tax_rate,
                    is_active=True,
                )
            )
            # Flush parent tenant before adding children (no ORM relationship() sort).
            await session.flush()
            tenants_created += 1
        else:
            tenants_existing += 1

        for user_spec in tenant_spec.users:
            existing_user = await session.get(User, user_spec.id)
            if existing_user is None:
                session.add(
                    User(
                        id=user_spec.id,
                        tenant_id=tenant_spec.id,
                        full_name=user_spec.full_name,
                        email=user_spec.email,
                        password_hash=password_hash,
                        role=user_spec.role.value,
                        is_active=True,
                    )
                )
                users_created += 1
            else:
                users_existing += 1

        for table_spec in tenant_spec.tables:
            existing_table = await session.get(RestaurantTable, table_spec.id)
            if existing_table is None:
                session.add(
                    RestaurantTable(
                        id=table_spec.id,
                        tenant_id=tenant_spec.id,
                        table_number=table_spec.table_number,
                        name=table_spec.name,
                        capacity=table_spec.capacity,
                        status=TableStatus.EMPTY.value,
                        qr_version=1,
                    )
                )
                tables_created += 1
            else:
                tables_existing += 1

        for item_spec in tenant_spec.menu_items:
            existing_item = await session.get(MenuItem, item_spec.id)
            if existing_item is None:
                session.add(
                    MenuItem(
                        id=item_spec.id,
                        tenant_id=tenant_spec.id,
                        name=item_spec.name,
                        category=item_spec.category,
                        description=item_spec.description,
                        price=item_spec.price,
                        stock_qty=item_spec.stock_qty,
                        is_available=item_spec.is_available,
                    )
                )
                menu_items_created += 1
            else:
                menu_items_existing += 1

    await session.flush()

    return SeedSummary(
        tenants_created=tenants_created,
        tenants_existing=tenants_existing,
        users_created=users_created,
        users_existing=users_existing,
        tables_created=tables_created,
        tables_existing=tables_existing,
        menu_items_created=menu_items_created,
        menu_items_existing=menu_items_existing,
    )


async def main() -> None:
    """Connect using DATABASE_ADMIN_URL and run deterministic database seeding."""
    settings = BaseServiceSettings()
    admin_url = os.getenv("DATABASE_ADMIN_URL") or settings.database_admin_url
    engine = create_db_engine(admin_url)
    session_factory = create_session_factory(engine)

    try:
        async with session_factory() as session:
            async with session.begin():
                summary = await seed_database(session)
        print(
            "[seed] Complete:",
            f"tenants(+{summary.tenants_created}/={summary.tenants_existing}),",
            f"users(+{summary.users_created}/={summary.users_existing}),",
            f"tables(+{summary.tables_created}/={summary.tables_existing}),",
            f"menu_items(+{summary.menu_items_created}/={summary.menu_items_existing})",
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
