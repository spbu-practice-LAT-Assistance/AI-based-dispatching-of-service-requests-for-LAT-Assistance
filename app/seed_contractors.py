import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select, text

from database import Base, async_session
from models.contractor import Contractor, ContractorRating, ContractorServicePrice


def _default_truck_profiles(item: dict[str, Any]) -> tuple[dict[str, float], dict[str, float]]:
    """Подбирает валидные габаритно-весовые профили эвакуатора под специализацию исполнителя."""
    service_types = set(item.get("service_types") or [])
    vehicles_text = " ".join(item.get("vehicle_types") or []).lower()

    if "lcv_box_towing" in service_types:
        return (
            {"height_m": 3.1, "width_m": 2.45, "length_m": 8.2, "weight_t": 5.8, "max_weight_t": 11.9},
            {"height_m": 3.7, "width_m": 2.5, "length_m": 8.5, "weight_t": 9.3, "max_weight_t": 11.9},
        )
    if "компактный эвакуатор" in vehicles_text:
        return (
            {"height_m": 2.05, "width_m": 2.1, "length_m": 5.8, "weight_t": 2.9, "max_weight_t": 5.0},
            {"height_m": 2.45, "width_m": 2.15, "length_m": 6.0, "weight_t": 4.5, "max_weight_t": 5.0},
        )
    if service_types == {"vehicle_relocation"}:
        return (
            {"height_m": 2.5, "width_m": 2.1, "length_m": 6.0, "weight_t": 2.8, "max_weight_t": 5.0},
            {"height_m": 2.8, "width_m": 2.1, "length_m": 6.0, "weight_t": 3.5, "max_weight_t": 5.0},
        )
    return (
        {"height_m": 2.7, "width_m": 2.25, "length_m": 6.8, "weight_t": 3.8, "max_weight_t": 7.5},
        {"height_m": 3.3, "width_m": 2.3, "length_m": 7.0, "weight_t": 6.2, "max_weight_t": 7.5},
    )


class SeedRefusedError(RuntimeError):
    """The synthetic fixture requires an empty application schema."""


async def seed_contractors() -> None:
    sample_path = Path(__file__).resolve().parent.parent / "mock_data" / "sample_contractors.json"
    raw_items = json.loads(sample_path.read_text(encoding="utf-8"))

    tables = sorted(Base.metadata.tables.values(), key=lambda table: table.name)
    table_names = ", ".join(table.name for table in tables)
    prices_inserted = 0

    async with async_session.begin() as session:
        # A fresh snapshot after acquiring the locks sees any preceding writer's commit.
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        # Ordinary reads can continue. Serialize bootstraps and wait for operational
        # row lockers and writers before checking any application data.
        await session.execute(text(f"LOCK TABLE {table_names} IN EXCLUSIVE MODE"))
        has_rows = or_(*(select(1).select_from(table).exists() for table in tables))
        if await session.scalar(select(has_rows)):
            raise SeedRefusedError("Synthetic seed requires empty application tables")

        for item in raw_items:
            contractor_id = str(item["id"])
            default_empty, default_loaded = _default_truck_profiles(item)
            session.add(Contractor(
                id=contractor_id,
                name=item["company_name"],
                is_active=True,
                latitude=item.get("location_lat"),
                longitude=item.get("location_lon"),
                empty_profile=item.get("empty_profile") or default_empty,
                loaded_profile=item.get("loaded_profile") or default_loaded,
                contact_phone=item.get("contact_phone"),
                service_types=item.get("service_types", []),
                service_area=item.get("service_area", []),
                vehicle_types=item.get("vehicle_types", []),
                avg_response_minutes=item.get("avg_response_minutes"),
                active_requests_count=item.get("active_requests_count", 0),
                max_concurrent_requests=item.get("max_concurrent_requests", 1),
                is_available=item.get("is_available", True),
            ))

        # Insert the referenced contractors before their tariffs and ratings.
        await session.flush()

        for item in raw_items:
            contractor_id = str(item["id"])
            raw_rating = item.get("rating")
            if raw_rating is not None:
                session.add(ContractorRating(
                    contractor_id=contractor_id,
                    score=round(float(raw_rating) * 20.0, 2),
                    is_neutral=False,
                    note="Seed data",
                ))

            for service_type, price_data in (item.get("service_prices") or {}).items():
                session.add(ContractorServicePrice(
                    contractor_id=contractor_id,
                    service_type=service_type,
                    base_price=Decimal(str(price_data["base_price"])),
                    price_per_minute=Decimal(str(price_data["price_per_minute"])),
                ))
                prices_inserted += 1

    print(f"Готово: добавлено {len(raw_items)} исполнителей и {prices_inserted} тарифов.")


if __name__ == "__main__":
    try:
        asyncio.run(seed_contractors())
    except SeedRefusedError as exc:
        raise SystemExit(str(exc)) from None
